"""
Regressões automatizadas do backend.

Cobrem o que a suíte e2e não verifica: rotas registradas uma única vez, respostas
sem erro de servidor nas rotas GET, arquivos estáticos do frontend, proteções de
rede e de caminho, contrato frontend x backend e a sincronização do miniplayer
com o Discord Rich Presence. Rodam offline, com dados em pasta temporária
(fixture ``isolated_data``).
"""

import ast
import os
import re
import subprocess
import sys
import types
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

BACKEND_DIR = Path(__file__).resolve().parents[1]
FRONTEND_DIR = BACKEND_DIR.parent / "frontend"
LOCAL_ORIGIN = "http://localhost:8000"
FOREIGN_ORIGIN = "https://untrusted.example"
# Rotas GET que fazem chamada externa: ficam fora do teste de fumaça.
GET_ROUTES_SKIPPED = {"/check_update"}
# Endpoints que o frontend chama mas o backend nunca implementou. Enquanto
# existirem, esses botoes falham. Se um deles for implementado ou a chamada for
# removida do frontend, retire-o da lista para o teste exigir a correspondencia.
# Removidos em 2026-12-12 junto com o AudioTrimmerModal (código sem uso):
# /api/trim_audio e /stream/{} não são mais chamados por ninguém.
# 2026-12-12: os três endpoints pendentes foram implementados (desligar o app,
# scrobble do Last.fm e biblioteca do Studio) e a lista ficou vazia.
KNOWN_MISSING_ENDPOINTS = {}
MINIPLAYER_STATE = {
    "title": "Faixa de teste",
    "artist": "Artista de teste",
    "cover_url": "https://example.org/capa.jpg",
    "isPlaying": True,
    "progress": 12.0,
    "duration": 180.0,
}


@pytest.fixture(scope="module")
def client(isolated_data):
    from main import desktop_and_mobile_app

    with TestClient(desktop_and_mobile_app, base_url=LOCAL_ORIGIN) as test_client:
        yield test_client


@pytest.fixture
def discord_rpc(monkeypatch):
    """discord_rpc importa pypresence no topo; os testes nao dependem dele instalado."""
    import sys
    import types

    stub = types.ModuleType("pypresence")
    stub.Presence = lambda client_id: None
    monkeypatch.setitem(sys.modules, "pypresence", stub)
    import discord_rpc as module

    return module


def api_routes(application):
    """Rotas na ordem em que o servidor as consulta, incluindo as dos routers."""
    for route in application.routes:
        nested = getattr(route, "original_router", None)
        if nested is not None:
            yield from api_routes(nested)
        elif isinstance(route, APIRoute):
            yield route


def path_segments(path):
    return [segment for segment in path.split("/")[1:] if segment]


def segments_match(template, concrete):
    """Compara uma rota do backend (``/x/{id}``) com um caminho do frontend (``/x/{}``)."""
    expected = path_segments(template)
    given = path_segments(concrete)
    return len(expected) == len(given) and all(
        part.startswith("{") or part == other or other == "{}" for part, other in zip(expected, given)
    )


# ── Rotas ──────────────────────────────────────────────────────────────────────


def test_routes_are_registered_once(client):
    from main import app, mobile_app

    duplicates = []
    for name, application in (("desktop", app), ("mobile", mobile_app)):
        seen = {}
        for route in api_routes(application):
            for method in route.methods - {"HEAD", "OPTIONS"}:
                handlers = seen.setdefault((method, route.path), [])
                handlers.append(f"{route.endpoint.__module__}.{route.endpoint.__name__}")
        duplicates += [
            f"{name} {method} {path}: {', '.join(handlers)}"
            for (method, path), handlers in seen.items()
            if len(handlers) > 1
        ]
    assert not duplicates, (
        "Rotas registradas mais de uma vez (só a primeira responde): " + "; ".join(duplicates)
    )


def test_get_routes_answer_without_server_error(client):
    from main import app

    failures = []
    checked = 0
    for route in api_routes(app):
        if "GET" not in route.methods or "{" in route.path or route.path in GET_ROUTES_SKIPPED:
            continue
        checked += 1
        response = client.get(route.path)
        if response.status_code >= 500:
            failures.append(f"GET {route.path} -> {response.status_code}")
    assert checked >= 25, f"Menos rotas GET verificadas do que o esperado: {checked}"
    assert not failures, "\n".join(failures)


def test_frontend_api_paths_exist_in_the_backend(client):
    """Todo caminho de API escrito literalmente no frontend precisa ter rota no backend."""
    from starlette.routing import Mount

    from main import app, mobile_app

    templates = (
        [route.path for route in api_routes(app)]
        + [route.path for route in api_routes(mobile_app)]
        + ["/ws"]
    )
    # Pastas servidas como arquivo estatico, fora das rotas de API. A raiz do site
    # tambem e um Mount (caminho vazio) e fica de fora, senao qualquer caminho passaria.
    mounts = [
        route.path
        for route in app.routes
        if isinstance(route, Mount) and route.path not in ("", "/")
    ]
    static_dirs = {path.name for path in (FRONTEND_DIR / "public").iterdir() if path.is_dir()}
    call = re.compile(
        r"(?:fetch|\.get|\.post|\.put|\.delete|\.patch|getApiUrl)\(\s*(`[^`]*`|'[^'\n]*'|\"[^\"\n]*\")"
    )
    known, unknown = 0, {}
    for path in sorted((FRONTEND_DIR / "src").rglob("*.js*")):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for found in call.finditer(line):
                literal = found.group(1)[1:-1].strip()
                # `${apiUrl}/x`, `http://host:8000/x` e `${protocolo}//${host}:8000/x` viram `/x`.
                literal = re.sub(r"^\$\{[^}]*\}", "", literal)
                literal = re.sub(r"^(?:https?:)?//[^/]+", "", literal)
                if not literal.startswith("/") or literal in ("/", "//"):
                    continue
                literal = re.sub(r"\$\{[^}]*\}", "{}", literal).split("?")[0].split("#")[0].rstrip("/") or "/"
                if any(segments_match(template, literal) for template in templates):
                    known += 1
                elif any(literal == mount or literal.startswith(mount + "/") for mount in mounts):
                    known += 1
                elif path_segments(literal)[0] in static_dirs:
                    known += 1
                else:
                    unknown.setdefault(literal, []).append(f"{path.relative_to(FRONTEND_DIR)}:{number}")
    assert known >= 50, f"Poucas chamadas reconhecidas na leitura do frontend: {known}"
    assert set(unknown) == set(KNOWN_MISSING_ENDPOINTS), (
        "Chamadas sem rota fora da lista de pendencias: "
        f"{sorted(set(unknown) - set(KNOWN_MISSING_ENDPOINTS))}. "
        "Chamadas da lista que deixaram de existir: "
        f"{sorted(set(KNOWN_MISSING_ENDPOINTS) - set(unknown))}. Detalhes: {unknown}"
    )


# ── Arquivos estáticos ─────────────────────────────────────────────────────────


def test_index_references_only_served_files(client):
    index = client.get("/")
    assert index.status_code == 200
    assert "text/html" in index.headers["content-type"]
    missing = []
    for asset in re.findall(r'(?:src|href)="([^"]+)"', index.text):
        if asset.startswith(("http:", "https:", "data:")):
            continue
        if client.get("/" + asset.lstrip("./")).status_code != 200:
            missing.append(asset)
    assert missing == [], f"index.html referencia arquivos que não são servidos: {missing}"


def test_worklets_are_served_as_javascript(client):
    names = sorted(path.name for path in (FRONTEND_DIR / "public").glob("*-processor.js"))
    names.append("lumina-mastering.js")
    assert len(names) > 10, names
    broken = []
    for name in names:
        response = client.get(f"/{name}")
        if response.status_code != 200 or "javascript" not in response.headers["content-type"]:
            broken.append(f"{name} -> {response.status_code} {response.headers.get('content-type')}")
    assert broken == [], "\n".join(broken)


def test_static_copy_matches_frontend_public():
    """`backend/static` é o que o executável serve: não pode divergir de `frontend/public`."""
    public = FRONTEND_DIR / "public"
    static = BACKEND_DIR / "static"
    names = sorted(
        path.name for path in public.iterdir() if path.is_file() and path.suffix in {".js", ".html"}
    )
    stale = [
        name
        for name in names
        if not (static / name).is_file()
        or (static / name).read_bytes() != (public / name).read_bytes()
    ]
    assert names and not stale, (
        "backend/static difere de frontend/public (rode npm run build): " + ", ".join(stale)
    )


# ── Proteções de rede ──────────────────────────────────────────────────────────


def test_foreign_host_header_is_rejected(client):
    assert client.get("/version", headers={"Host": "untrusted.example"}).status_code == 400


def test_cross_origin_write_is_rejected(client):
    current = client.get("/api/settings/miniplayer_hotkey").json()["hotkey"]
    response = client.post(
        "/api/settings/miniplayer_hotkey",
        json={"hotkey": "ctrl+alt+f9"},
        headers={"Origin": FOREIGN_ORIGIN},
    )
    assert response.status_code == 403
    assert client.get("/api/settings/miniplayer_hotkey").json()["hotkey"] == current


def test_cross_origin_websocket_is_closed(client):
    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect("ws://localhost:8000/ws", headers={"Origin": FOREIGN_ORIGIN}) as ws:
            ws.receive_json()
    assert closed.value.code == 1008


# ── Proteção de caminhos ───────────────────────────────────────────────────────


def test_paths_outside_the_library_are_rejected(client, tmp_path, monkeypatch):
    outside = tmp_path / "fora-da-biblioteca.txt"
    outside.write_text("conteudo", encoding="utf-8")
    library = client.get("/api/settings/download_folder").json()["folder"]
    relative = os.path.relpath(outside, library)
    opened = []
    monkeypatch.setattr(os, "startfile", lambda *args, **kwargs: opened.append(args), raising=False)

    for file_path in (str(outside), relative):
        response = client.post("/api/open_external", json={"file_path": file_path})
        assert response.status_code == 400, file_path
    assert opened == []

    response = client.post("/api/convert", json={"input_path": str(outside), "output_format": "mp3"})
    assert response.status_code == 400


# ── Inicialização do backend ───────────────────────────────────────────────────

AI_PACKAGES = {"torch", "torchaudio", "demucs", "shazamio", "sounddevice", "vosk"}


def test_backend_loads_without_ai_libraries(isolated_data):
    """Studio, Shazam e voz só carregam quando usados.

    É isso que mantém a inicialização em cerca de 2 s e 60 MB, em vez de
    6 s e 250 MB com torch, torchaudio e demucs importados no início.
    """
    code = (
        "import sys; sys.modules['keyboard'] = None\n"
        "import main\n"
        f"loaded = sorted({{m.split('.')[0] for m in sys.modules}} & {AI_PACKAGES!r})\n"
        "print(loaded)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=BACKEND_DIR,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-500:]
    assert ast.literal_eval(result.stdout.strip().splitlines()[-1]) == []


def test_voice_dependencies_load_on_first_use(monkeypatch):
    import voice_engine

    monkeypatch.setattr(voice_engine, "sd", None)
    monkeypatch.setattr(voice_engine, "Model", None)
    monkeypatch.setattr(voice_engine, "KaldiRecognizer", None)

    # Sem as bibliotecas instaladas: avisa e segue sem quebrar.
    monkeypatch.setitem(sys.modules, "sounddevice", None)
    monkeypatch.setitem(sys.modules, "vosk", None)
    assert voice_engine.load_audio_dependencies() is False
    assert voice_engine.sd is None

    # Com as bibliotecas disponíveis: carrega uma vez e reusa.
    sounddevice = types.ModuleType("sounddevice")
    vosk = types.ModuleType("vosk")
    vosk.Model = object
    vosk.KaldiRecognizer = object
    monkeypatch.setitem(sys.modules, "sounddevice", sounddevice)
    monkeypatch.setitem(sys.modules, "vosk", vosk)
    assert voice_engine.load_audio_dependencies() is True
    assert voice_engine.sd is sounddevice
    assert voice_engine.Model is object and voice_engine.KaldiRecognizer is object


# ── Processadores de áudio ─────────────────────────────────────────────────────


@pytest.mark.parametrize("script_name", ["dsp-processors-check.mjs", "loudness-check.mjs", "graphic-eq-check.mjs"])
def test_audio_processors_match_reference_responses(script_name):
    """Roda tests/manual/dsp-processors-check.mjs: cada AudioWorklet é executado com
    sinais conhecidos e comparado com a resposta de referência (reverb, crossover,
    loudness, graves em mono, saturação e tetos de segurança).
    """
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node não instalado")
    script = BACKEND_DIR.parent / "tests" / "manual" / script_name
    result = subprocess.run(
        [node, str(script)],
        cwd=BACKEND_DIR.parent,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    assert result.returncode == 0, (result.stdout + result.stderr)[-1500:]


# ── Estratégias de download ────────────────────────────────────────────────────


def test_sabr_strategy_is_skipped_for_trim_requests():
    """O downloader SABR não suporta recortes: com recorte, o método é pulado."""
    from downloader import strategies_for
    from routers.downloads import DownloadRequest

    plain = DownloadRequest(url="https://www.youtube.com/watch?v=aqz-KE-bpKQ", quality="2160p", mode="video")
    names = [strategy["name"] for strategy in strategies_for(plain)]
    assert "sabr_live" in names, names
    assert names[0] == "ytdlp_default"

    trimmed = DownloadRequest(
        url="https://www.youtube.com/watch?v=aqz-KE-bpKQ",
        quality="2160p",
        mode="video",
        start_time="0:01",
        end_time="0:02",
    )
    names = [strategy["name"] for strategy in strategies_for(trimmed)]
    assert "sabr_live" not in names, names
    assert "ytdlp_default" in names
    assert "fallback_quality" in names


# ── Miniplayer e Discord Rich Presence ─────────────────────────────────────────


def test_miniplayer_state_reaches_the_window_and_discord(client, monkeypatch, discord_rpc):
    updates = []
    monkeypatch.setattr(discord_rpc, "update_presence", lambda **kwargs: updates.append(kwargs))

    assert client.post("/api/miniplayer/state", json=MINIPLAYER_STATE).status_code == 200
    shown = client.get("/api/miniplayer/state").json()
    assert (shown["title"], shown["artist"], shown["isPlaying"], shown["progress"]) == (
        MINIPLAYER_STATE["title"],
        MINIPLAYER_STATE["artist"],
        True,
        MINIPLAYER_STATE["progress"],
    )
    assert updates == [
        {
            "title": "Faixa de teste",
            "artist": "Artista de teste",
            "is_playing": True,
            "cover_url": "https://example.org/capa.jpg",
        }
    ]

    # Capa que não é URL http(s) não vai para o Discord.
    assert client.post(
        "/api/miniplayer/state", json={**MINIPLAYER_STATE, "cover_url": "arquivo.jpg"}
    ).status_code == 200
    assert updates[-1]["cover_url"] is None


def test_miniplayer_sync_survives_discord_failures(client, monkeypatch, discord_rpc):
    def failing_update(**kwargs):
        raise RuntimeError("Discord fechado")

    monkeypatch.setattr(discord_rpc, "update_presence", failing_update)
    response = client.post("/api/miniplayer/state", json={**MINIPLAYER_STATE, "isPlaying": False})
    assert response.status_code == 200
    assert client.get("/api/miniplayer/state").json()["isPlaying"] is False


def test_discord_rpc_does_not_reconnect_on_every_update(monkeypatch, discord_rpc):
    attempts = []
    monkeypatch.setattr(discord_rpc, "_connected", False)
    monkeypatch.setattr(discord_rpc, "_next_connect_attempt", 0.0)
    monkeypatch.setattr(discord_rpc, "connect_rpc", lambda: attempts.append(1))
    for _ in range(5):
        discord_rpc.update_presence("Faixa", "Artista", True)
    assert len(attempts) == 1


# ── Desligar, Last.fm e biblioteca do Studio ──────────────────────────────────


def test_lastfm_signature_vector():
    """Assinatura MD5 do Last.fm: parâmetros em ordem alfabética + segredo no fim."""
    import lastfm

    params = {"method": "track.scrobble", "artist": "Capital Inicial", "track": "Sinal Fechado"}
    assert lastfm._signed(params, "c0d1g0 d0 t3st3") == "a96c45012c9b58446bf118092f327147"


def test_lastfm_endpoints_without_connection(client, monkeypatch):
    monkeypatch.delenv("LUMINA_LASTFM_KEY", raising=False)
    monkeypatch.delenv("LUMINA_LASTFM_SECRET", raising=False)

    status = client.get("/api/lastfm/status")
    assert status.status_code == 200
    assert status.json() == {"configured": False, "connected": False, "username": "", "pending": False}

    res = client.post("/api/scrobble", json={"artist": "Capital Inicial", "title": "Sinal Fechado"})
    assert res.status_code == 400
    assert "não conectado" in res.json()["detail"]


def test_studio_library_lists_separated_tracks(client):
    from utils import get_studio_dir

    track_dir = Path(get_studio_dir()) / "htdemucs" / "Faixa de Teste"
    track_dir.mkdir(parents=True, exist_ok=True)
    (track_dir / "vocals.mp3").write_bytes(b"x" * 500)
    (track_dir / "no_vocals.mp3").write_bytes(b"y" * 2049)

    res = client.get("/api/studio_library")
    assert res.status_code == 200
    entry = next(item for item in res.json()["library"] if item["track"] == "Faixa de Teste")
    assert entry["model"] == "htdemucs"
    assert entry["created_at"] > 0
    sizes = {stem["name"]: stem["size"] for stem in entry["stems"]}
    assert sizes == {"vocals.mp3": "500 B", "no_vocals.mp3": "2.0 KB"}
    assert entry["stems"][0]["path"].startswith("AppMusica_Studio/htdemucs/Faixa de Teste/")


# ── Scrap de playlists: helpers do magic_parsers ──────────────────────────────


def test_spotify_entity_artists_from_track_and_playlist_entities():
    from magic_parsers import _spotify_entity_artists

    track = {"name": "Faixa", "artists": [{"name": "Artista A"}, {"name": "Artista B"}]}
    assert _spotify_entity_artists(track) == "Artista A, Artista B"
    playlist = {"subtitle": "Artista A, Artista B"}
    assert _spotify_entity_artists(playlist) == "Artista A, Artista B"
    assert _spotify_entity_artists({}) == ""


def test_apple_clean_title_strips_storefront_suffixes():
    from magic_parsers import _apple_clean_title

    assert _apple_clean_title("\u200eToday's Hits - Playlist - Apple Music") == "Today's Hits"
    assert _apple_clean_title("Hits do momento \u2014 playlist \u2014 Apple\u00a0Music") == "Hits do momento"
    assert _apple_clean_title("After Hours on Apple Music") == "After Hours"
    assert _apple_clean_title("Nome da musica - Song - Apple Music") == "Nome da musica"
    assert _apple_clean_title("") == ""


def test_apple_entries_from_serialized_data():
    import json

    from magic_parsers import _apple_entries_from_serialized

    payload = {"data": [{
        "sections": [
            {"items": [
                {"id": "track-lockup - pl.x - 1", "title": "Faixa Um", "artistName": "Artista Um", "duration": 187000},
                {"id": "track-lockup - pl.x - 2", "title": "Faixa Dois", "artistName": "Artista Dois", "duration": 201000},
                {"id": "album-lockup - al.y", "title": "Album Solto", "artistName": "Artista Um", "duration": 0},
            ]},
            {"items": [
                {"id": "track-lockup - pl.x - 1", "title": "Faixa Um", "artistName": "Artista Um", "duration": 187000},
            ]},
        ],
    }]}
    html = (
        '<script type="application/json" id="serialized-server-data">'
        + json.dumps(payload)
        + "</script>"
    )
    entries = _apple_entries_from_serialized(html)
    assert len(entries) == 2  # álbum de fora e faixa repetida não entram
    assert entries[0]["title"] == "Artista Um Faixa Um"
    assert entries[0]["duration"] == 187
    assert entries[0]["url"] == "ytsearch1:Artista Um Faixa Um audio"

    assert _apple_entries_from_serialized("<html>sem script</html>") == []


# ── Spotify: playlist completa via pathfinder ─────────────────────────────────


def _item_pathfinder(indice):
    return {
        "itemV2": {
            "data": {
                "name": f"Faixa {indice}",
                "artists": {"items": [{"profile": {"name": f"Artista {indice}"}}]},
                "trackDuration": {"totalMilliseconds": 100000 + indice},
            }
        }
    }


def test_spotify_playlist_full_paginates_until_total(monkeypatch):
    import magic_parsers

    chamadas = []

    def pagina_fake(uri, offset, token):
        chamadas.append((uri, offset, token))
        if offset == 0:
            return [_item_pathfinder(i) for i in range(100)], 137
        if offset == 100:
            return [_item_pathfinder(i) for i in range(100, 137)], 137
        return [], 137

    monkeypatch.setattr(magic_parsers, "_spotify_pathfinder_page", pagina_fake)
    entries = magic_parsers._spotify_playlist_full("abc123", "token-teste")

    assert chamadas == [("spotify:playlist:abc123", 0, "token-teste"), ("spotify:playlist:abc123", 100, "token-teste")]
    assert len(entries) == 137
    assert entries[0]["title"] == "Artista 0 Faixa 0"
    assert entries[0]["duration"] == 100
    assert entries[0]["url"] == "ytsearch1:Artista 0 Faixa 0 audio"
    assert entries[136]["title"] == "Artista 136 Faixa 136"


def test_spotify_playlist_full_returns_none_when_a_page_fails(monkeypatch):
    import magic_parsers

    monkeypatch.setattr(magic_parsers, "_spotify_pathfinder_page", lambda uri, offset, token: (None, None))
    assert magic_parsers._spotify_playlist_full("abc", "tok") is None


def test_spotify_embed_token_reads_anonymous_session():
    from magic_parsers import _spotify_embed_token

    dados = {"props": {"pageProps": {"state": {"settings": {"session": {"accessToken": "abc", "isAnonymous": True}}}}}}
    assert _spotify_embed_token(dados) == "abc"
    assert _spotify_embed_token({}) is None
    assert _spotify_embed_token({"props": {"pageProps": {"state": {}}}}) is None
