"""
Lumina - Suite de Testes Automatizados E2E Reais (pytest)
Testa endpoints, persistência, WebSocket, busca/info no YouTube e download real com limpeza.
Em backend/, instale requirements-test.txt e execute:
    .venv\\Scripts\\python.exe -m pytest
Acrescente --run-live para rodar os testes que dependem do YouTube.
"""

import io
import os
import sys
import time
import zipfile
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

# Garante que backend/ esteja no sys.path mesmo se chamado de fora
BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

SHORT_YT_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
SHORT_YT_ID = "jNQXAC9IVRw"
DESKTOP_WS_URL = "ws://localhost:8000/ws"


@pytest.fixture(scope="module")
def client(isolated_data):
    from main import desktop_and_mobile_app

    with TestClient(desktop_and_mobile_app, base_url="http://localhost:8000") as c:
        yield c


# ── 1. Saúde e Versão ──────────────────────────────────────────────────────────

def test_health_and_version(client):
    r = client.get("/version")
    assert r.status_code == 200
    assert r.json()["version"] == "4.2.0"

    assert client.get("/api/logs").status_code == 200
    assert client.get("/terms/status").status_code == 200
    assert client.get("/auth_status").status_code == 200


# ── 2. Configurações e Persistência ────────────────────────────────────────────

def test_settings_miniplayer_hotkey_roundtrip(client):
    orig = client.get("/api/settings/miniplayer_hotkey")
    assert orig.status_code == 200
    prev_hotkey = orig.json().get("hotkey", "ctrl+shift+m")

    try:
        res = client.post("/api/settings/miniplayer_hotkey", json={"hotkey": "ctrl+alt+m"})
        assert res.status_code == 200
        assert res.json()["hotkey"] == "ctrl+alt+m"

        check = client.get("/api/settings/miniplayer_hotkey")
        assert check.status_code == 200
        assert check.json()["hotkey"] == "ctrl+alt+m"
    finally:
        client.post("/api/settings/miniplayer_hotkey", json={"hotkey": prev_hotkey})


def test_settings_lastfm_roundtrip(client):
    orig = client.get("/api/settings/lastfm")
    assert orig.status_code == 200
    prev_user = orig.json().get("username", "")

    try:
        res = client.post("/api/settings/lastfm", json={"username": "__lumina_test_user__"})
        assert res.status_code == 200

        check = client.get("/api/settings/lastfm")
        assert check.status_code == 200
        assert check.json()["username"] == "__lumina_test_user__"
    finally:
        client.post("/api/settings/lastfm", json={"username": prev_user})


def test_settings_core_endpoints(client):
    r_conc = client.get("/api/settings/concurrent_downloads")
    assert r_conc.status_code == 200
    assert "value" in r_conc.json()

    r_min = client.get("/api/settings/start_minimized")
    assert r_min.status_code == 200
    assert "value" in r_min.json()

    r_dir = client.get("/api/settings/download_folder")
    assert r_dir.status_code == 200
    assert "folder" in r_dir.json()


def test_app_uses_temporary_database_and_downloads(client, isolated_data):
    from database import DB_PATH

    assert Path(DB_PATH) == isolated_data / "downloads.db"
    assert Path(DB_PATH).is_file()
    folder = Path(client.get("/api/settings/download_folder").json()["folder"])
    assert folder == isolated_data / "downloads"
    assert folder.is_dir()


# ── 3. Biblioteca, Favoritos, Presets, Studio e Sync ───────────────────────────

def test_favorites_roundtrip(client):
    test_vid = "__TEST_VID_999__"
    try:
        add_r = client.post(
            "/api/favorites/add",
            json={"video_id": test_vid, "title": "[TESTE] Track", "file_path": "nonexistent.mp3"},
        )
        assert add_r.status_code == 200

        chk = client.get(f"/api/favorites/check/{test_vid}")
        assert chk.status_code == 200
        assert chk.json().get("is_favorite") is True

        del_r = client.delete(f"/api/favorites/{test_vid}")
        assert del_r.status_code == 200

        chk2 = client.get(f"/api/favorites/check/{test_vid}")
        assert chk2.status_code == 200
        assert chk2.json().get("is_favorite") is False
    finally:
        client.delete(f"/api/favorites/{test_vid}")


def test_library_history_studio_sync(client):
    assert client.get("/api/library").status_code == 200
    assert client.get("/api/history").status_code == 200
    assert client.get("/presets").status_code == 200
    assert client.get("/api/subscriptions").status_code == 200
    assert client.get("/api/studio/jobs").status_code == 200
    assert client.get("/api/voice/status").status_code == 200

    sync = client.get("/api/db/sync")
    assert sync.status_code == 200
    assert sync.json().get("status") == "ok"


# ── 4. VoiceEngine (resiliência) ───────────────────────────────────────────────

def test_voice_engine_instantiation():
    from voice_engine import VoiceEngine

    ve = VoiceEngine(callback=lambda payload: None)
    assert ve.get_status() == "stopped"


# ── 5. WebSocket /ws ───────────────────────────────────────────────────────────

def test_websocket_broadcast(client):
    with client.websocket_connect(DESKTOP_WS_URL) as ws:
        payload = ws.receive_json()
        assert isinstance(payload, dict)


def test_mobile_sync_requires_desktop_approval(client, isolated_data, monkeypatch):
    from main import desktop_and_mobile_app
    from routers import mobile

    async def search(request):
        return [{"title": request.query}]

    monkeypatch.setattr(mobile, "search_youtube", search)
    monkeypatch.setattr(mobile, "get_local_ip", lambda: "192.0.2.1")
    address = client.get("/api/network/ip").json()
    mobile_url = f"http://{address['ip']}:{address['mobile_port']}"
    token = client.post("/api/mobile/token/create").json()["token"]
    params = {"token": token}
    request_body = {"url": "https://example.org/track", "title": "Enviado do celular"}
    (isolated_data / "downloads" / "track.mp3").write_bytes(b"test audio")

    async def mobile_request(method, path, **kwargs):
        transport = httpx.ASGITransport(app=desktop_and_mobile_app, client=("192.0.2.10", 5000))
        async with httpx.AsyncClient(transport=transport, base_url=mobile_url) as phone:
            return await phone.request(method, path, **kwargs)

    def phone(method, path, **kwargs):
        return client.portal.call(lambda: mobile_request(method, path, **kwargs))

    for path in ("/", "/version", "/api/settings/download_folder", "/data/downloads.db", "/docs"):
        assert phone("GET", path).status_code == 404
    assert phone("GET", "/version", headers={"Host": "localhost:8000"}).status_code == 404
    assert phone("POST", "/api/mobile/token/create").status_code == 404
    assert phone("POST", "/api/mobile/token/approve", params=params).status_code == 404
    assert client.post("/api/mobile/token/approve", params=params).status_code == 400

    assert phone("GET", "/api/mobile", params=params, headers={"User-Agent": "Android"}).status_code == 200
    assert client.get("/api/mobile/token/status", params=params).json()["device_name"] == "Android"
    assert phone("GET", "/api/downloads/list", params=params).status_code == 403
    assert phone("POST", "/api/mobile/search", params=params, json={"query": "Track"}).status_code == 403
    assert phone("POST", "/api/mobile/download", params=params, json=request_body).status_code == 403

    assert client.post("/api/mobile/token/approve", params=params, headers={"Origin": mobile_url}).status_code == 403
    assert client.post("/api/mobile/token/approve", params=params).status_code == 200
    files = phone("GET", "/api/downloads/list", params=params).json()["files"]
    assert [item["name"] for item in files] == ["track.mp3"]
    assert phone("POST", "/api/mobile/search", params=params, json={"query": "Track"}).json() == [{"title": "Track"}]

    with client.websocket_connect(DESKTOP_WS_URL) as ws:
        assert phone("POST", "/api/mobile/download", params=params, json=request_body).status_code == 200
        messages = (ws.receive_json() for _ in range(3))
        event = next((message for message in messages if message.get("type") == "REMOTE_DOWNLOAD"), None)
        assert event is not None
        assert event["video"]["url"] == request_body["url"]

    started = phone("POST", "/api/downloads/zip/start", params=params, json={"files": ["track.mp3"]})
    assert started.status_code == 200
    job_id = started.json()["job_id"]
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status = phone("GET", f"/api/downloads/zip/status/{job_id}", params=params).json()["status"]
        if status != "processing":
            break
        time.sleep(0.05)
    assert status == "done"
    response = phone("GET", f"/api/downloads/zip/download/{job_id}", params=params)
    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.read("track.mp3") == b"test audio"


# ── 6. Busca e Metadados Reais (YouTube via yt-dlp) ────────────────────────────

@pytest.mark.live
def test_real_youtube_search(client):
    r = client.post("/search", json={"query": "Me at the zoo", "limit": 3})
    assert r.status_code == 200
    data = r.json()
    items = data if isinstance(data, list) else data.get("results", [])
    assert len(items) > 0
    assert "title" in items[0]


@pytest.mark.live
def test_real_youtube_info(client):
    r = client.post("/info", json={"url": SHORT_YT_URL})
    assert r.status_code == 200
    data = r.json()
    assert "title" in data
    assert "zoo" in data["title"].lower()


@pytest.mark.live
def test_real_youtube_info_hd_resolutions(client):
    r = client.post("/info", json={"url": "https://www.youtube.com/watch?v=pok8H_KF1FA"})
    assert r.status_code == 200, f"Status {r.status_code}: {r.text}"
    data = r.json()
    resolutions = data.get("resolutions", [])
    assert resolutions and max(resolutions) >= 720, f"Apenas baixa resolução encontrada: {resolutions}"


# ── 7. Download Real + Cancelamento ────────────────────────────────────────────

@pytest.mark.live
def test_download_cancel_flow(client):
    r = client.post(
        "/download",
        json={"url": SHORT_YT_URL, "format": "mp3", "mode": "audio", "title": "[TESTE] Cancel"},
    )
    assert r.status_code == 200
    job_id = r.json()["job_id"]

    cancel_r = client.post(f"/download/cancel/{job_id}")
    assert cancel_r.status_code == 200
    assert cancel_r.json()["status"] == "cancelled"

    status_r = client.get(f"/download/status/{job_id}")
    assert status_r.status_code == 200
    assert status_r.json()["status"] == "cancelled"
    assert status_r.json()["error_code"] == "CANCELLED"


@pytest.mark.live
def test_real_audio_download_mp3(client, isolated_data):
    r = client.post(
        "/download",
        json={
            "url": SHORT_YT_URL,
            "format": "mp3",
            "mode": "audio",
            "quality": "best",
            "video_id": SHORT_YT_ID,
        },
    )
    assert r.status_code == 200
    job_id = r.json()["job_id"]

    deadline = time.monotonic() + 120
    final_state = None
    while time.monotonic() < deadline:
        sr = client.get(f"/download/status/{job_id}")
        assert sr.status_code == 200
        st = sr.json()
        if st["status"] in ("done", "error", "cancelled"):
            final_state = st
            break
        time.sleep(1.0)

    assert final_state is not None, "Timeout aguardando conclusão do download real"
    assert final_state["status"] == "done", f"Download falhou: {final_state.get('error')}"
    downloads_dir = isolated_data / "downloads"
    downloaded_file = (downloads_dir / final_state["filename"]).resolve()
    assert downloaded_file.is_relative_to(downloads_dir)
    assert downloaded_file.is_file(), f"Arquivo não encontrado: {downloaded_file}"
    assert downloaded_file.stat().st_size > 10_000, "Arquivo MP3 gerado está vazio ou pequeno demais"


# ── 8. Vídeo acima de 1080p (trecho curto, medido com o ffprobe) ─────────────


@pytest.mark.live
def test_real_video_download_above_1080p(tmp_path):
    """Com as opções do app, o método padrão precisa entregar 2160p em um vídeo que oferece essa altura."""
    import shutil
    import subprocess

    import yt_dlp
    from downloader import build_ydl_opts_for_strategy
    from routers.downloads import DownloadRequest

    if not shutil.which("ffprobe"):
        pytest.skip("ffprobe não instalado")
    request = DownloadRequest(
        url="https://www.youtube.com/watch?v=aqz-KE-bpKQ",
        quality="2160p",
        mode="video",
        video_codec="auto",
    )
    options = dict(build_ydl_opts_for_strategy("live-2160p", request, {"name": "ytdlp_default", "use_cookies": True}))

    class Quiet:
        def debug(self, message):
            pass

        def warning(self, message):
            pass

        def error(self, message):
            pass

    options.update(
        {
            "logger": Quiet(),
            "quiet": True,
            "writethumbnail": False,
            "sleep_interval": 0,
            "max_sleep_interval": 0,
            "outtmpl": str(tmp_path / "trecho.%(ext)s"),
        }
    )
    options.pop("progress_hooks", None)
    # Baixa só os 4 primeiros segundos: o suficiente para medir a resolução do arquivo.
    options["download_ranges"] = lambda info_dict, ydl: [{"start_time": 0, "end_time": 4}]
    with yt_dlp.YoutubeDL(options) as ydl:
        ydl.extract_info(request.url, download=True)

    videos = [path for path in tmp_path.iterdir() if path.suffix == ".mp4"]
    assert videos, "nenhum arquivo de vídeo foi gerado"
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=height",
            "-of",
            "csv=p=0",
            str(videos[0]),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    height = int(probe.stdout.strip() or 0)
    assert height >= 1440, f"O arquivo saiu em {height}p; era esperado acima de 1080p"


# ── 9. SABR pelo próprio mecanismo do app (exige o yt-dlp do ramo SABR) ────────


@pytest.mark.live
def test_real_sabr_strategy_selects_sabr_formats():
    """A estratégia sabr_live deve escolher vídeo e áudio pelo protocolo SABR.

    Depende do yt-dlp do ramo feat/youtube/sabr (pinado em requirements.txt):
    com o yt-dlp oficial não existe download por SABR e este teste falha.
    """
    import yt_dlp

    from downloader import build_ydl_opts_for_strategy
    from routers.downloads import DownloadRequest

    request = DownloadRequest(
        url="https://www.youtube.com/watch?v=aqz-KE-bpKQ",
        quality="2160p",
        mode="video",
        video_codec="auto",
    )
    strategy = {
        "name": "sabr_live",
        "sabr": True,
        "use_cookies": True,
        "extractor_args_override": {
            "youtubepot-bgutilhttp": {"base_url": ["http://127.0.0.1:4416"]},
            "youtube": {"formats": ["duplicate"]},
        },
    }
    options = dict(build_ydl_opts_for_strategy("live-sabr", request, strategy))

    class Quiet:
        def debug(self, message):
            pass

        def warning(self, message):
            pass

        def error(self, message):
            pass

    options.update({"logger": Quiet(), "quiet": True, "writethumbnail": False})
    options.pop("progress_hooks", None)
    assert "[protocol=sabr]" in options["format"], options["format"]

    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(request.url, download=False)
    chosen = info.get("requested_formats") or [info]
    video = next((f for f in chosen if f.get("vcodec") != "none"), {})
    audio = next((f for f in chosen if f.get("acodec") != "none"), {})
    assert video.get("protocol") == "sabr", f"vídeo escolhido: {video.get('format_id')} {video.get('protocol')}"
    assert (video.get("height") or 0) >= 1440, f"altura escolhida: {video.get('height')}"
    assert audio.get("protocol") == "sabr", f"áudio escolhido: {audio.get('format_id')} {audio.get('protocol')}"
