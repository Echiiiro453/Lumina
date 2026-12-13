"""
Integração com o Last.fm (API 2.0).

O Last.fm não aceita usuário e senha: o usuário autoriza o app uma vez no
navegador e o app guarda uma chave de sessão, que vale até o usuário revogá-la
nas configurações dele. Fluxo (roteiro oficial para aplicativos de desktop):

  1. GET  /api/lastfm/status   -> diz se há chave de API configurada e se já está conectado
  2. POST /api/lastfm/connect  -> abre o navegador para o usuário autorizar
  3. POST /api/lastfm/poll     -> a tela consulta até a autorização terminar
  4. POST /api/scrobble        -> registra a faixa quando passa da metade

A chave e o segredo da API vêm das variáveis de ambiente LUMINA_LASTFM_KEY e
LUMINA_LASTFM_SECRET, ou do arquivo lastfm_key.txt na pasta de dados, no formato
"chave\nsegredo". O scrobble exige os dois; sem eles a tela explica o que falta.
"""

import hashlib
import os
import time
import webbrowser
from pathlib import Path
from urllib.parse import urlencode

import requests

from utils import get_data_dir

API_ROOT = "https://ws.audioscrobbler.com/2.0/"
AUTH_URL = "https://www.last.fm/api/auth"
USER_AGENT = "Lumina/4.2"
HTTP_TIMEOUT = 10

# Em andamento: no máximo uma autorização por vez.
_pending = {"token": None, "started": 0.0}


def _key_file():
    return Path(get_data_dir()) / "lastfm_key.txt"


def api_credentials():
    """Devolve (chave, segredo) ou (None, None) se não configurados."""
    key = os.environ.get("LUMINA_LASTFM_KEY", "").strip()
    secret = os.environ.get("LUMINA_LASTFM_SECRET", "").strip()
    if key and secret:
        return key, secret
    try:
        lines = [line.strip() for line in _key_file().read_text(encoding="utf-8").splitlines() if line.strip()]
    except OSError:
        return None, None
    if len(lines) >= 2:
        return lines[0], lines[1]
    return None, None


def _signed(params, secret):
    """Assinatura exigida pela API: parâmetros em ordem alfabética, concatenados
    com o segredo no fim e resumidos em MD5."""
    ordered = "".join(f"{name}{params[name]}" for name in sorted(params))
    return hashlib.md5((ordered + secret).encode("utf-8")).hexdigest()


def _call(params, secret, http_method="POST", requires_auth=True):
    query = dict(params)
    query["api_key"] = params["api_key"]
    if requires_auth:
        query["sk"] = params["sk"]
    query["format"] = "json"
    query["api_sig"] = _signed({k: str(v) for k, v in query.items() if k != "format"}, secret)
    try:
        response = requests.request(
            http_method,
            API_ROOT,
            data=query if http_method == "POST" else None,
            params=None if http_method == "POST" else query,
            headers={"User-Agent": USER_AGENT},
            timeout=HTTP_TIMEOUT,
        )
    except requests.RequestException as error:
        return {"error": {"message": f"Sem conexão com o Last.fm: {error}"}}
    try:
        return response.json()
    except ValueError:
        return {"error": {"message": f"Resposta inesperada do Last.fm (HTTP {response.status_code})"}}


def _setting(key, default=""):
    from database import get_conn

    conn = get_conn()
    try:
        row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default
    finally:
        conn.close()


def _save_setting(key, value):
    from database import get_conn

    conn = get_conn()
    try:
        conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)", (key, value))
        conn.commit()
    finally:
        conn.close()


def status():
    key, secret = api_credentials()
    session_key = _setting("lastfm_session_key")
    return {
        "configured": bool(key and secret),
        "connected": bool(session_key),
        "username": _setting("lastfm_username") if session_key else "",
        "pending": bool(_pending["token"]) and time.time() - _pending["started"] < 3600,
    }


def connect():
    """Inicia a autorização: gera o token e abre o navegador."""
    key, secret = api_credentials()
    if not key or not secret:
        return {"ok": False, "detail": "Chave de API do Last.fm não configurada."}
    reply = _call({"method": "auth.gettoken", "api_key": key}, secret, http_method="GET", requires_auth=False)
    token = reply.get("token")
    if not token:
        return {"ok": False, "detail": reply.get("error", {}).get("message", "Falha ao obter o token de autorização.")}
    _pending.update({"token": token, "started": time.time()})
    webbrowser.open(f"{AUTH_URL}?{urlencode({'api_key': key, 'token': token})}")
    return {"ok": True}


def poll():
    """Confere se o usuário já autorizou; se sim, guarda a chave de sessão."""
    token = _pending["token"]
    if not token:
        return {"connected": bool(_setting("lastfm_session_key")), "detail": "Nenhuma autorização em andamento."}
    key, secret = api_credentials()
    if not key or not secret:
        return {"connected": False, "detail": "Chave de API do Last.fm não configurada."}
    reply = _call({"method": "auth.getsession", "api_key": key, "token": token}, secret, http_method="GET", requires_auth=False)
    session = reply.get("session")
    if not session:
        # Erro 14 (token não autorizado ainda) é o estado normal enquanto o usuário não aprova.
        return {"connected": False, "detail": reply.get("error", {}).get("message", "Aguardando autorização.")}
    _save_setting("lastfm_session_key", session["key"])
    _save_setting("lastfm_username", session.get("name", ""))
    _pending["token"] = None
    return {"connected": True, "username": session.get("name", "")}


def disconnect():
    _save_setting("lastfm_session_key", "")
    _save_setting("lastfm_username", "")
    _pending["token"] = None
    return {"ok": True}


def scrobble(artist, title, album="", duration=0):
    key, secret = api_credentials()
    session_key = _setting("lastfm_session_key")
    if not key or not secret or not session_key:
        return {"ok": False, "detail": "Last.fm não conectado."}
    params = {
        "method": "track.scrobble",
        "api_key": key,
        "sk": session_key,
        "artist": artist,
        "track": title,
        "timestamp": str(int(time.time())),
    }
    if album:
        params["album"] = album
    if duration:
        params["duration"] = str(int(duration))
    reply = _call(params, secret)
    if reply.get("error"):
        return {"ok": False, "detail": reply["error"].get("message", "Erro do Last.fm.")}
    return {"ok": True}
