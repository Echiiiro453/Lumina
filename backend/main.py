from fastapi import FastAPI, HTTPException, Request, File, UploadFile, WebSocket, WebSocketDisconnect, BackgroundTasks
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, FileResponse, HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import Optional, List
import os
import sys
import json
import time
import uuid
import shutil
import asyncio
import tempfile
import zipfile
import threading

# O registro de tipos de arquivo continua na inicializacao: o modulo so define funcoes.
try:
    import register_windows
except ImportError:
    pass


def _optional_ai_imports():
    """Nunca e chamada: mantem os imports visiveis ao PyInstaller sem paga-los no inicio.

    demucs, torch e torchaudio (Studio) e shazamio (Shazam Lab) custavam cerca de
    3.5 s e boa parte da memoria ao iniciar, embora o Demucs rode em outro
    processo. O build_exe.py tambem coleta esses pacotes com --collect-all.
    """
    import demucs  # noqa: F401
    import torch  # noqa: F401
    import torchaudio  # noqa: F401
    import shazamio  # noqa: F401


# SECRET CLI INTERCEPT FOR DEMUCS:
# This allows the compiled Lumina.exe to act as the "demucs" CLI
if len(sys.argv) > 1 and sys.argv[1] == "--run-demucs":
    import demucs.separate
    # Pass all arguments after --run-demucs to demucs
    # e.g. Lumina.exe --run-demucs file.mp3 -n htdemucs_6s ...
    demucs.separate.main(sys.argv[2:])
    sys.exit(0)

# SECRET CLI INTERCEPT FOR SPOTIFY:
# Run spotipy fetching in a completely isolated process to prevent crashes
if len(sys.argv) > 1 and sys.argv[1] == "--run-spotify":
    try:
        from magic_parsers import _spotipy_fetch
        url_type = sys.argv[2]
        item_id = sys.argv[3]
        res = _spotipy_fetch(url_type, item_id)
        # Retorna o JSON da tupla resultante. Se der erro, captura na exception
        print(json.dumps(res))
    except Exception as e:
        print(json.dumps({"error": str(e)}))
    sys.exit(0)

import collections
from datetime import datetime
from urllib.request import Request as URLRequest, urlopen
import re
import yt_dlp
from dataclasses import asdict

from utils import get_base_dir, get_resource_path, get_data_dir, get_downloads_dir, get_cookies_path
from database import init_db, get_conn, get_downloaded_ids, mark_missing_db, get_download_record, sync_db_with_disk, add_favorite, remove_favorite, get_favorites, is_favorite
from voice_engine import VoiceEngine
from websocket_manager import manager
from downloader import jobs, download_queue, worker_loop, MAX_CONCURRENT_DOWNLOADS, JobState
from urllib.parse import urlparse

app = FastAPI()

# R2.4: padroniza o payload de erro HTTP como {"detail": ..., "code": ...}.
# `code` é lido do header X-Error-Code (setado por helpers que sabem classificar, ex:
# cookies/limite); quando ausente fica null — 100% retrocompatível (quem lê só `detail`
# continua funcionando). Não intercepta ValidationError (FastAPI já tem handler próprio).
@app.exception_handler(HTTPException)
async def _http_exception_handler(request: Request, exc: HTTPException):
    code = getattr(exc, "headers", None) or {}
    if isinstance(code, dict):
        code = code.get("X-Error-Code")
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail, "code": code},
    )

from routers.downloads import router as downloads_router
from routers.library import router as library_router
from routers.settings import router as settings_router
from routers.mobile import MOBILE_SYNC_PORT, mobile_router, router as mobile_desktop_router
from routers.studio import router as studio_router
from routers.stream import router as stream_router

app.include_router(downloads_router)
app.include_router(library_router)
app.include_router(settings_router)
app.include_router(mobile_desktop_router)
app.include_router(studio_router)
app.include_router(stream_router)


desktop_origins = [
    f"http://{host}:{port}"
    for host in ("localhost", "127.0.0.1", "[::1]")
    for port in (3000, 5173, 8000)
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=desktop_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])


@app.middleware("http")
async def restrict_desktop_writes(request: Request, call_next):
    origin = request.headers.get("origin")
    if request.method not in ("GET", "HEAD", "OPTIONS") and origin is not None and origin not in desktop_origins:
        return JSONResponse({"detail": "Origem não autorizada"}, status_code=403)
    return await call_next(request)


mobile_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
mobile_app.add_exception_handler(HTTPException, _http_exception_handler)
mobile_app.include_router(mobile_router)


async def desktop_and_mobile_app(scope, receive, send):
    # Uvicorn supplies the local socket address, independent of Host and forwarded headers.
    target = mobile_app if scope["type"] != "lifespan" and scope["server"][1] == MOBILE_SYNC_PORT else app
    await target(scope, receive, send)

# --- VOICE ENGINE INTEGRATION ---
import asyncio

main_loop = None

# O loop é inicializado no evento startup principal

def on_voice_command(action_data):
    try:
        if main_loop:
            asyncio.run_coroutine_threadsafe(manager.broadcast_json(action_data), main_loop)
    except Exception as e:
        print(f"Voice trigger error: {e}")

voice_engine = VoiceEngine(on_voice_command)
# --------------------------------


APP_VERSION = "4.2.0"
GITHUB_REPO = "Echiiiro453/youtubeMusicDownload"

log_buffer = collections.deque(maxlen=500)

class LogInterceptor:
    def __init__(self, original_stream):
        self.original_stream = original_stream

    def write(self, text):
        self.original_stream.write(text)
        if text.strip():
            # Remove ANSI color codes for the web viewer
            clean_text = re.sub(r'\x1b\[[0-9;]*m', '', text)
            # Filter known harmless yt-dlp noise to keep the UI log clean
            _noise = [
                'No supported JavaScript runtime could be found',
                'Only deno is enabled by default',
                'YouTube extraction without a JS runtime has been deprecated',
                'js-runtimes RUNTIME[:PATH]',
                'yt-dlp/wiki/EJS',
                'Skipping unsupported client "tv_embedded"',
                'Skipping unsupported client "web_embedded"',
            ]
            if any(n in clean_text for n in _noise):
                return
            log_buffer.append(clean_text)

    def flush(self):
        self.original_stream.flush()
        
    def __getattr__(self, attr):
        return getattr(self.original_stream, attr)

sys.stdout = LogInterceptor(sys.stdout)
sys.stderr = LogInterceptor(sys.stderr)

@app.get("/api/logs")
async def get_logs():
    return {"logs": list(log_buffer)}

@app.get("/api/db/sync")
async def sync_db():
    """Syncs the DB with disk, marking deleted files as 'missing'."""
    from utils import get_downloads_dir
    result = sync_db_with_disk(get_downloads_dir(), force=True)
    return {"status": "ok", **result}

@app.get("/version")
async def get_version():
    return {"version": APP_VERSION}

class TelemetryData(BaseModel):
    source: str
    message: str
    level: str = "info"

@app.post("/api/telemetry")
async def api_telemetry(data: TelemetryData):
    """
    Recebe logs em tempo real do frontend (DSP/React) e imprime no CMD.
    Útil para debugar a pipeline de áudio sem precisar abrir o DevTools (F12).
    """
    colors = {
        "info": "\033[96m",   # Ciano
        "warn": "\033[93m",   # Amarelo
        "error": "\033[91m",  # Vermelho
        "success": "\033[92m" # Verde
    }
    reset = "\033[0m"
    color = colors.get(data.level, reset)
    
    print(f"{color}[{data.source.upper()}] {data.message}{reset}")
    return {"status": "ok"}

@app.get("/check_update")
async def check_update():
    import urllib.request
    import json
    try:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
            headers={'User-Agent': 'Mozilla/5.0'}
        )
        with urllib.request.urlopen(req) as response:
            data = json.loads(response.read().decode())
            latest_version = data.get("tag_name", "").replace("v", "")
            
            # Simple version comparison (assumes format x.y.z)
            current_parts = [int(p) for p in APP_VERSION.split(".")]
            latest_parts = [int(p) for p in latest_version.split(".")]
            
            update_available = False
            for i in range(max(len(current_parts), len(latest_parts))):
                c = current_parts[i] if i < len(current_parts) else 0
                l = latest_parts[i] if i < len(latest_parts) else 0
                if l > c:
                    update_available = True
                    break
                elif c > l:
                    break

            return {
                "update_available": update_available,
                "current_version": APP_VERSION,
                "latest_version": latest_version,
                "release_notes": data.get("body", "Sem notas de lançamento disponíveis."),
                "download_url": data.get("html_url", f"https://github.com/{GITHUB_REPO}/releases/latest")
            }
    except Exception as e:
        print(f"Update check failed: {e}")
        return {"update_available": False, "error": str(e)}
@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    origin = websocket.headers.get("origin")
    if origin is not None and origin not in desktop_origins:
        await websocket.close(code=1008)
        return

    await manager.connect(websocket)
    import os
    if "LUMINA_INITIAL_FILE" in os.environ:
        try:
            await websocket.send_json({"type": "PLAY_EXTERNAL", "file_path": os.environ["LUMINA_INITIAL_FILE"]})
            del os.environ["LUMINA_INITIAL_FILE"]
        except Exception:
            pass
    try:
        while True:
            data = await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(websocket)

async def ws_broadcast_loop():
    while True:
        await asyncio.sleep(1)
        if manager.active_connections:
            jobs_data = {job_id: asdict(state) for job_id, state in jobs.items()}
            await manager.broadcast_json(jobs_data)

bgutil_process = None
background_tasks: List[asyncio.Task] = []

@app.on_event("startup")
async def startup_event():
    global main_loop, bgutil_process
    main_loop = asyncio.get_running_loop()
    
    init_db()
    
    # Start BGUtil Node Server
    try:
        import subprocess
        from utils import get_resource_path, get_data_dir
        
        server_dir = get_resource_path("bgutil_server")
        server_path = os.path.join(server_dir, "build", "main.js")
        
        node_exe = get_resource_path("node.exe")
        if not os.path.exists(node_exe):
            node_exe = "node"
            
        log_path = os.path.join(get_data_dir(), "bgutil_node.log")
        log_file = open(log_path, "w")
        
        # Ocultar janela no Windows
        CREATE_NO_WINDOW = 0x08000000 if os.name == 'nt' else 0
        bgutil_process = subprocess.Popen(
            [node_exe, server_path],
            stdout=log_file,
            stderr=subprocess.STDOUT,
            cwd=server_dir,
            creationflags=CREATE_NO_WINDOW
        )
        print("[Startup] BGUtil PO Token Server started on port 4416")
    except Exception as e:
        print(f"[Startup] Error starting BGUtil Server: {e}")
    
    # Initialize download_sem from database so it respects the saved user settings on boot
    import downloader
    effective_concurrency = downloader.MAX_CONCURRENT_DOWNLOADS  # fallback (4)
    try:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT value FROM app_settings WHERE key = 'concurrent_downloads'")
        row = cur.fetchone()
        conn.close()
        if row:
            value = max(1, min(8, int(row['value'])))
            downloader.download_sem = asyncio.Semaphore(value)
            effective_concurrency = value
            print(f"[Startup] Concurrent downloads restored to {value}")
    except Exception as e:
        print(f"[Startup] Error loading concurrent downloads setting: {e}")

    # Spawn exactly as many workers as the configured concurrency limit. Antes havia um
    # pool fixo de 20 corrotinas worker_loop competindo pelo semáforo — funcionalmente o
    # limite efetivo já era o do semáforo, mas ficavam 20 tarefas ociosas sempre (mesmo
    # com limite=1). Agora o nº de workers acompanha o limite configurado.
    worker_count = effective_concurrency
    for _ in range(worker_count):
        background_tasks.append(asyncio.create_task(worker_loop()))
    background_tasks.append(asyncio.create_task(ws_broadcast_loop()))
    
    # Start Playlist Monitor
    try:
        import subscriptions
        monitor_task = subscriptions.start_monitor()
        if monitor_task:
            background_tasks.append(monitor_task)
        print("[Startup] Playlist Monitor started")
    except Exception as e:
        print(f"[Startup] Error starting Playlist Monitor: {e}")

    try:
        import keyboard
        import webview
        
        # Le o atalho salvo do banco de dados
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT value FROM app_settings WHERE key = 'miniplayer_hotkey'")
        row = cur.fetchone()
        conn.close()
        
        global current_miniplayer_hotkey
        if row and row[0]:
            current_miniplayer_hotkey = row[0]
            
        keyboard.add_hotkey(current_miniplayer_hotkey, toggle_miniplayer)
        print(f"[Startup] Hotkey {current_miniplayer_hotkey} registered for Mini Player")
    except Exception as e:
        print(f"[Startup] Error registering hotkey: {e}")

@app.on_event("shutdown")
async def shutdown_event():
    global bgutil_process
    for task in background_tasks:
        task.cancel()
    if background_tasks:
        await asyncio.gather(*background_tasks, return_exceptions=True)
        background_tasks.clear()
    if bgutil_process:
        try:
            bgutil_process.terminate()
            print("[Shutdown] BGUtil PO Token Server terminated")
        except:
            pass


class InfoRequest(BaseModel):
    url: str
    limit: int = 50


class RetryRequest(BaseModel):
    playlist_id: str
    video_id: str

# --- Subscriptions API ---
import subscriptions

# --- Tag Editor API ---
import tag_editor as _tag_editor
import miniplayer as _miniplayer

app.include_router(_miniplayer.router)

current_miniplayer_hotkey = "ctrl+shift+m"
miniplayer_visible = [True]

def toggle_miniplayer():
    import webview
    for w in webview.windows:
        if w.title == "Lumina Mini":
            if miniplayer_visible[0]:
                w.hide()
                miniplayer_visible[0] = False
            else:
                w.show()
                miniplayer_visible[0] = True
            return
    api_open_miniplayer()
    miniplayer_visible[0] = True

@app.post("/api/miniplayer/open")
def api_open_miniplayer():
    import webview
    try:
        # Check if already exists to prevent duplicates
        for w in webview.windows:
            if w.title == "Lumina Mini":
                w.show()
                return {"success": True}
        webview.create_window(
            "Lumina Mini", 
            "http://localhost:8000/miniplayer", 
            width=380, 
            height=100, 
            frameless=True, 
            on_top=True, 
            resizable=False,
            background_color="#09090b"
        )
        return {"success": True}
    except Exception as e:
        return {"success": False, "error": str(e)}

class TagWriteRequest(BaseModel):
    file_path: str
    title: Optional[str] = None
    artist: Optional[str] = None
    album: Optional[str] = None
    year: Optional[str] = None
    lyrics: Optional[str] = None
    cover_base64: Optional[str] = None

class FetchLyricsRequest(BaseModel):
    file_path: str
    title: str
    artist: Optional[str] = ""

@app.get("/api/tags/read")
def api_read_tags(file_path: str):
    from utils import safe_resolve, SafePathError
    try:
        safe = safe_resolve(file_path)
    except SafePathError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _tag_editor.read_tags(safe)

@app.post("/api/tags/save")
def api_write_tags(req: TagWriteRequest):
    from utils import safe_resolve, SafePathError
    try:
        req.file_path = safe_resolve(req.file_path)
    except SafePathError as e:
        raise HTTPException(status_code=400, detail=str(e))

    data = {k: v for k, v in req.dict().items() if v is not None and k != "file_path"}
    result = _tag_editor.write_tags(req.file_path, data)
    
    if result.get("success") and result.get("new_path"):
        new_path = result["new_path"]
        if new_path != req.file_path:
            # Update path in database
            conn = get_conn()
            cur = conn.cursor()
            cur.execute("UPDATE downloads SET file_path = ?, title = ? WHERE file_path = ?", 
                        (new_path, req.title or data.get("title", ""), req.file_path))
            conn.commit()
            conn.close()
            
    return result

@app.post("/api/tags/fetch_lyrics")
def api_fetch_lyrics_for_file(req: FetchLyricsRequest):
    """Busca a letra sem gravar — retorna o texto para o usuario confirmar."""
    try:
        import syncedlyrics
        from lyrics_fetcher import _build_search_query, _clean_title
        query = _build_search_query(req.title, req.artist)
        lyrics = None
        try:
            lyrics = syncedlyrics.search(query, providers=["Lrclib", "Musixmatch", "NetEase"])
        except Exception as e:
            print(f"Erro syncedlyrics Lrclib/Musixmatch: {e}")
        if not lyrics:
            try:
                lyrics = syncedlyrics.search(query, providers=["Lrclib", "Musixmatch"], plain_only=True)
            except Exception as e:
                print(f"Erro syncedlyrics plain: {e}")
        if not lyrics:
            # Fallback Genius
            from curl_cffi import requests as curl_req
            from bs4 import BeautifulSoup
            from config import CHROME_IMPERSONATE
            res = curl_req.get(f"https://genius.com/api/search/multi?per_page=1&q={query}", impersonate=CHROME_IMPERSONATE, timeout=10)
            data = res.json()
            hits = data.get("response", {}).get("sections", [])[0].get("hits", [])
            if hits:
                song_url = hits[0].get("result", {}).get("url")
                if song_url:
                    page_res = curl_req.get(song_url, impersonate=CHROME_IMPERSONATE, timeout=10)
                    soup = BeautifulSoup(page_res.text, "html.parser")
                    divs = soup.find_all("div", {"data-lyrics-container": "true"})
                    if divs:
                        lyrics = "\n".join(d.get_text(separator="\n") for d in divs)
        if lyrics:
            return {"success": True, "lyrics": lyrics}
        return {"success": False, "message": "Letra nao encontrada"}
    except Exception as e:
        return {"success": False, "message": str(e)}

@app.get("/presets")
def get_presets():
    custom_presets = []
    try:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT value FROM app_settings WHERE key = 'custom_presets'")
        row = cur.fetchone()
        conn.close()
        if row and row[0]:
            import json
            custom_presets = json.loads(row[0])
    except:
        pass
        
    return {
        "defaults": [
            {'name': 'Nightcore', 'pitch': 3, 'speed': 1.15},
            {'name': 'Slowed + Reverb', 'pitch': -2, 'speed': 0.85},
            {'name': 'Daycore', 'pitch': -1, 'speed': 0.9},
            {'name': 'Double Time', 'pitch': 0, 'speed': 1.5},
            {'name': 'Half Time', 'pitch': 0, 'speed': 0.75}
        ],
        "custom": custom_presets
    }

class PresetData(BaseModel):
    name: str
    pitch: float
    speed: float
    eq: str = 'normal'

@app.post("/presets")
def save_preset(preset: PresetData):
    custom_presets = []
    try:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT value FROM app_settings WHERE key = 'custom_presets'")
        row = cur.fetchone()
        if row and row[0]:
            import json
            custom_presets = json.loads(row[0])
            
        # Add new preset or update existing
        new_preset = {
            "name": preset.name,
            "pitch": preset.pitch,
            "speed": preset.speed,
            "eq": preset.eq
        }
        
        custom_presets = [p for p in custom_presets if p["name"] != preset.name]
        custom_presets.append(new_preset)
        
        import json
        cur.execute("""
            INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)
        """, ('custom_presets', json.dumps(custom_presets)))
        conn.commit()
        conn.close()
        return {"status": "ok"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


import functools

@functools.lru_cache(maxsize=32)
def parse_magic_url(url: str):
    from magic_parsers import extract_magic_url
    res = extract_magic_url(url)
    if res:
        pseudo_playlist, is_magic, magic_source, cover_url, new_url = res
        return new_url, pseudo_playlist, is_magic, magic_source, cover_url
    return url, None, False, None, None

def clean_url(url: str) -> str:
    import urllib.parse
    try:
        parsed = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qs(parsed.query)
        for param in ["si", "pp", "utm_source", "utm_medium", "utm_campaign", "gclid", "fbclid"]:
            qs.pop(param, None)
        new_query = urllib.parse.urlencode(qs, doseq=True)
        return urllib.parse.urlunparse(parsed._replace(query=new_query))
    except:
        return url







class RadioRequest(BaseModel):
    seed_title: str

@app.post("/api/radio/next")
def api_radio_next(req: RadioRequest):
    import yt_dlp
    import random
    
    # We use ytsearch5 to get a mix of results and pick a random one
    # to simulate "infinite radio" without playing the same track over and over
    opts = {
        'format': 'bestaudio/best',
        'quiet': True,
        'noplaylist': True,
        'extract_flat': False,
        'cookiefile': get_cookies_path()
    }
    
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            # We search "{seed} mix auto-generated" or "audio" to get similar songs
            info = ydl.extract_info(f"ytsearch5:{req.seed_title} audio", download=False)
            if 'entries' in info and len(info['entries']) > 0:
                # Pick a random entry
                entry = random.choice(info['entries'])
                return {
                    "status": "success",
                    "title": entry.get('title'),
                    "url": entry.get('url'),
                    "video_id": entry.get('id'),
                    "thumbnail": entry.get('thumbnail') or f"https://i.ytimg.com/vi/{entry.get('id')}/mqdefault.jpg"
                }
            return {"status": "error", "detail": "No similar tracks found"}
    except Exception as e:
        return {"status": "error", "detail": str(e)}

@app.get("/auth_status")
def get_auth_status():
    cookie_path = get_cookies_path()
    if not cookie_path or not os.path.exists(cookie_path) or os.path.getsize(cookie_path) == 0:
        return {"authenticated": False}
    
    # Valida o formato Netscape básico
    try:
        with open(cookie_path, 'r', encoding='utf-8') as f:
            content = f.read(1024)
            if "# Netscape HTTP Cookie File" in content or "# HTTP Cookie File" in content:
                return {"authenticated": True}
    except Exception:
        pass
        
    return {"authenticated": False}

@app.post("/upload_cookies")
async def upload_cookies(file: UploadFile = File(...)):
    try:
        # Lê o conteúdo em memória (limite de 2 MB) para validar antes de persistir.
        # Antes o arquivo era copiado direto via shutil.copyfileobj sem nenhuma checagem.
        MAX_COOKIE_SIZE = 2 * 1024 * 1024  # 2 MB
        content = await file.read(MAX_COOKIE_SIZE + 1)
        if len(content) > MAX_COOKIE_SIZE:
            raise HTTPException(status_code=413, detail="Arquivo de cookies muito grande (máx 2 MB).")
        if not content:
            raise HTTPException(status_code=400, detail="Arquivo de cookies vazio.")

        # Valida o header Netscape antes de gravar (o mesmo check que /auth_status faz).
        try:
            head = content[:1024].decode('utf-8', errors='ignore')
        except Exception:
            head = ""
        if "# Netscape HTTP Cookie File" not in head and "# HTTP Cookie File" not in head:
            raise HTTPException(status_code=400, detail="Formato inválido: esperado cabeçalho Netscape '# Netscape HTTP Cookie File'.")

        cookie_path = os.path.join(get_data_dir(), "cookies.txt")
        with open(cookie_path, "wb") as buffer:
            buffer.write(content)

        # Log sem expor conteúdo do cookie.
        print(f"[Upload] Cookies salvos em {cookie_path} ({len(content)} bytes)")
        return {"status": "success"}
    except HTTPException:
        raise
    except Exception as e:
        print(f"[Upload] Erro ao salvar cookies: {e}")
        raise HTTPException(status_code=500, detail=f"Erro no servidor: {str(e)}")

@app.get("/terms/status")
def get_terms_status():
    try:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT value FROM app_settings WHERE key = 'terms_accepted_v3'")
        row = cur.fetchone()
        conn.close()
        return {"accepted": row['value'] == 'true' if row else False}
    except: return {"accepted": False}

@app.post("/terms/accept")
def accept_terms():
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('terms_accepted_v3', 'true')")
    conn.commit()
    conn.close()
    return {"status": "ok"}

@app.get("/terms/content")
def get_terms_content():
    path = get_resource_path("TERMS.md")
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f: return {"content": f.read()}
    return {"content": "Termos de Uso Padrão"}









class OpenExternalRequest(BaseModel):
    file_path: str

class PlayExternalRequest(BaseModel):
    file_path: str


# =====================================================================
# Spectral Authenticity Analyzer
# =====================================================================

class SpectralAnalysisRequest(BaseModel):
    file_path: str

def _run_ffprobe(file_path: str, ffprobe_exe: str) -> dict:
    """Extract codec/format metadata via ffprobe."""
    import subprocess, json
    CREATE_NO_WINDOW = 0x08000000 if os.name == 'nt' else 0
    cmd = [
        ffprobe_exe, "-v", "quiet", "-print_format", "json",
        "-show_streams", "-show_format", file_path
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, creationflags=CREATE_NO_WINDOW, timeout=30)
    except subprocess.TimeoutExpired:
        return {}
    data = json.loads(result.stdout or "{}")
    audio_stream = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), {})
    fmt = data.get("format", {})
    return {
        "codec_name": audio_stream.get("codec_name", "unknown").upper(),
        "codec_long_name": audio_stream.get("codec_long_name", ""),
        "sample_rate": int(audio_stream.get("sample_rate", 44100)),
        "channels": int(audio_stream.get("channels", 2)),
        "bit_depth": int(audio_stream.get("bits_per_raw_sample") or audio_stream.get("bits_per_sample") or 0),
        "bitrate_kbps": round(int(fmt.get("bit_rate", 0)) / 1000),
        "duration_sec": float(fmt.get("duration", 0)),
        "container": fmt.get("format_name", "").split(",")[0].upper(),
        "size_bytes": int(fmt.get("size", 0)),
    }

def _analyze_spectrogram_image(img_path: str, sample_rate: int) -> dict:
    """
    Analyze the showspectrumpic PNG to calculate spectral cutoff.
    showspectrumpic maps frequency linearly from 0 Hz (bottom) to Nyquist (top).
    Color intensity = energy presence.
    """
    from PIL import Image
    import numpy as np

    nyquist_hz = sample_rate / 2.0

    img = Image.open(img_path).convert("RGB")
    width, height = img.size

    # Remove legend area (right ~15% of image is typically the legend bar)
    # and bottom label area (~3% of height)
    legend_cutoff = int(width * 0.88)
    label_rows_bottom = int(height * 0.04)

    arr = np.array(img)
    # Crop: remove legend column and label rows
    arr = arr[label_rows_bottom:, :legend_cutoff, :]

    effective_height = arr.shape[0]

    # Luminance per row (freq band): bright = energy present
    luminance = 0.2126 * arr[:, :, 0] + 0.7152 * arr[:, :, 1] + 0.0722 * arr[:, :, 2]
    
    # Mean luminance per row (each row = one frequency band)
    row_lum = luminance.mean(axis=1)

    # showspectrumpic: row 0 = highest freq, row H = 0 Hz (log scale layout)
    # Flip so index 0 = 0 Hz, index H = nyquist
    row_lum = row_lum[::-1]

    # Normalize 0-1
    row_lum = row_lum / (row_lum.max() + 1e-9)

    # Energy threshold: consider a freq "active" if luminance > 2%
    ENERGY_THRESH = 0.02
    active_mask = row_lum > ENERGY_THRESH

    # Spectral cutoff: highest frequency row where energy is sustained
    # Walk from top down; find last row where > 5% of a 20-row window is active
    cutoff_row = 0
    window = 20
    for i in range(effective_height - window, 0, -1):
        if active_mask[i:i+window].mean() > 0.05:
            cutoff_row = i + window
            break

    cutoff_hz = int((cutoff_row / effective_height) * nyquist_hz)

    # High-band energy (above 16kHz)
    high_band_start = int((16000 / nyquist_hz) * effective_height)
    high_band_lum = row_lum[high_band_start:].mean() if high_band_start < effective_height else 0.0

    # Brickwall detection: sharp drop in energy within 500Hz band
    brickwall = False
    if 0 < cutoff_row < effective_height - 5:
        below = row_lum[max(0, cutoff_row - 15):cutoff_row].mean()
        above = row_lum[cutoff_row:min(effective_height, cutoff_row + 15)].mean()
        if below > 0.05 and above < 0.005:
            brickwall = True

    return {
        "cutoff_hz": cutoff_hz,
        "high_band_energy_ratio": round(float(high_band_lum), 4),
        "brickwall_detected": brickwall,
    }

def _compute_risk(codec: str, cutoff_hz: int, brickwall: bool, nyquist: int) -> tuple[str, str]:
    """Return (quality_risk, confidence)."""
    # Lossy codec → always LOSSY
    lossy_codecs = {"MP3", "AAC", "OGG", "OPUS", "VORBIS", "WMA", "M4A"}
    if any(c in codec.upper() for c in lossy_codecs):
        return "LOSSY_SOURCE", "HIGH"

    # Unknown codec, no data
    if cutoff_hz == 0:
        return "UNKNOWN", "LOW"

    # Thresholds as % of nyquist (handles 44.1/48/96kHz masters)
    pct = cutoff_hz / nyquist if nyquist > 0 else 0

    if cutoff_hz < 15000:
        risk, conf = "LOSSY_SOURCE", "HIGH"
    elif cutoff_hz < 16500:
        risk, conf = "POSSIBLE_TRANSCODE", "HIGH"
    elif cutoff_hz < 18500:
        risk, conf = "POSSIBLE_TRANSCODE", "MEDIUM"
    elif cutoff_hz < 20000 or pct < 0.85:
        risk, conf = "POSSIBLE_TRANSCODE", "LOW"
    else:
        risk, conf = "LOSSLESS_LIKELY", "HIGH"

    # Brickwall escalates risk
    if brickwall and risk == "LOSSLESS_LIKELY":
        risk, conf = "POSSIBLE_TRANSCODE", "MEDIUM"
    elif brickwall and risk == "POSSIBLE_TRANSCODE" and conf == "LOW":
        conf = "MEDIUM"

    return risk, conf

@app.post("/api/spectral-analysis")
async def spectral_analysis(req: SpectralAnalysisRequest):
    """
    Generate a spectrogram and analyze spectral authenticity for the given audio file.
    Returns: spectrogram (base64 PNG), cutoff_hz, quality_risk, metadata.
    """
    import subprocess, base64, tempfile
    from utils import get_resource_path, safe_resolve, SafePathError

    # file_path confinado à biblioteca (downloads dir). Antes aceitava paths absolutos
    # arbitrários se existissem, permitindo analisar arquivos fora da biblioteca.
    try:
        file_path = safe_resolve(req.file_path)
    except SafePathError as e:
        raise HTTPException(status_code=400, detail=str(e))

    ffmpeg_exe = get_resource_path("ffmpeg.exe")
    ffprobe_exe = get_resource_path("ffprobe.exe")
    if not os.path.exists(ffmpeg_exe):
        ffmpeg_exe = "ffmpeg"
    if not os.path.exists(ffprobe_exe):
        ffprobe_exe = "ffprobe"

    CREATE_NO_WINDOW = 0x08000000 if os.name == 'nt' else 0

    try:
        # 1. Get file metadata
        metadata = _run_ffprobe(file_path, ffprobe_exe)

        # 2. Generate spectrogram image
        with tempfile.TemporaryDirectory() as tmpdir:
            spec_path = os.path.join(tmpdir, "spectrogram.png")

            cmd = [
                ffmpeg_exe, "-y", "-i", file_path,
                "-lavfi",
                "showspectrumpic=s=1024x512:scale=log:legend=1:color=intensity:gain=5",
                "-frames:v", "1",
                spec_path
            ]
            proc = subprocess.run(cmd, capture_output=True, creationflags=CREATE_NO_WINDOW, timeout=60)

            if proc.returncode != 0 or not os.path.exists(spec_path):
                err = proc.stderr.decode("utf-8", errors="ignore")
                raise HTTPException(status_code=500, detail=f"FFmpeg error: {err[:300]}")

            # 3. Analyze spectrogram image
            spectral = _analyze_spectrogram_image(spec_path, metadata["sample_rate"])

            # 4. Encode image to base64
            with open(spec_path, "rb") as f:
                img_b64 = base64.b64encode(f.read()).decode("ascii")

        # 5. Compute risk
        nyquist = metadata["sample_rate"] // 2
        risk, confidence = _compute_risk(
            metadata["codec_name"],
            spectral["cutoff_hz"],
            spectral["brickwall_detected"],
            nyquist
        )

        return {
            "type": "telemetry",
            "name": "SpectralAuthenticity",
            "container": metadata["container"],
            "codec": metadata["codec_name"],
            "sampleRate": metadata["sample_rate"],
            "nyquistHz": nyquist,
            "bitDepth": metadata["bit_depth"],
            "bitrateKbps": metadata["bitrate_kbps"],
            "channels": metadata["channels"],
            "durationSec": metadata["duration_sec"],
            "spectralCutoffHz": spectral["cutoff_hz"],
            "highBandEnergyRatio": spectral["high_band_energy_ratio"],
            "brickwallDetected": spectral["brickwall_detected"],
            "qualityRisk": risk,
            "confidence": confidence,
            "spectrogram_b64": img_b64,
        }

    except HTTPException:
        raise
    except Exception as e:
        print(f"[SpectralAnalysis] Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/open_external")
def open_external(request: OpenExternalRequest):
    try:
        from utils import safe_resolve, SafePathError
        try:
            abs_path = safe_resolve(request.file_path, allow_dirs=True)
        except SafePathError as e:
            raise HTTPException(status_code=400, detail=str(e))
        if os.name == 'nt':
            os.startfile(abs_path)
        elif sys.platform == 'darwin':
            subprocess.call(('open', abs_path))
        else:
            subprocess.call(('xdg-open', abs_path))
        return {"status": "ok"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/play_external")
async def play_external(request: PlayExternalRequest):
    import os
    abs_path = os.path.abspath(request.file_path)
    # Este endpoint é acionado por associação de arquivo do SO (abrir com Lumina), então
    # o arquivo pode estar em qualquer lugar escolhido pelo usuário — não confinamos a
    # downloads_dir. Mas validamos que é um arquivo real (não diretório nem path malformado).
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")

    # Broadcast to frontend to play immediately
    await manager.broadcast_json({"type": "PLAY_EXTERNAL", "file_path": abs_path})
    
    # Bring window to front
    try:
        import webview
        windows = webview.windows
        if windows:
            windows[0].show()
            windows[0].restore()
    except Exception:
        pass
    
    return {"status": "success"}

@app.post("/api/set_default_player")
async def set_default_player():
    import os
    import sys
    try:
        if os.name == 'nt':
            import register_windows
            register_windows.run_registration()
            return {"status": "success", "message": "Lumina registrado com sucesso no Windows!"}
        else:
            raise HTTPException(status_code=400, detail="Recurso apenas para Windows.")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class FixMetadataRequest(BaseModel):
    file_path: str

@app.post("/api/fix_metadata")
def fix_metadata(request: FixMetadataRequest):
    try:
        from utils import safe_resolve, SafePathError
        from shazam_fixer import fix_metadata_sync

        try:
            abs_path = safe_resolve(request.file_path)
        except SafePathError as e:
            raise HTTPException(status_code=400, detail=str(e))

        result = fix_metadata_sync(abs_path)
        if result.get("success"):
            return {"status": "success", "data": result}
        else:
            raise HTTPException(status_code=400, detail=result.get("error", "Erro desconhecido"))

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

import uuid
import re

studio_jobs = {}
studio_install_jobs = {}


def is_python_installed():
    import subprocess
    try:
        CREATE_NO_WINDOW = 0x08000000 if os.name == 'nt' else 0
        subprocess.run(["python", "--version"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=CREATE_NO_WINDOW, check=True)
        return True
    except Exception:
        return False
    











class ConvertRequest(BaseModel):
    input_path: str
    output_format: str

@app.post("/api/choose_file")
def api_choose_file():
    import tkinter as tk
    from tkinter import filedialog
    import threading

    result = {"file": ""}
    
    def open_dialog():
        root = tk.Tk()
        root.withdraw()
        root.attributes('-topmost', True)
        file_path = filedialog.askopenfilename(
            title="Selecione um arquivo de mídia",
            filetypes=[("Arquivos de Mídia", "*.mp4;*.mp3;*.wav;*.flac;*.m4a;*.ogg;*.aac;*.webm;*.mkv"), ("Todos os Arquivos", "*.*")]
        )
        result["file"] = file_path
        root.destroy()
        
    # Execute in a new thread to avoid blocking issues or main thread errors
    t = threading.Thread(target=open_dialog)
    t.start()
    t.join()
    
    if result["file"]:
        return {"status": "ok", "file": result["file"]}
    else:
        return {"status": "cancelled", "message": "Nenhum arquivo selecionado."}

@app.post("/api/choose_lrc_file")
def api_choose_lrc_file():
    import tkinter as tk
    from tkinter import filedialog
    import threading

    result = {"file": "", "content": ""}
    
    def open_dialog():
        root = tk.Tk()
        root.withdraw()
        root.attributes('-topmost', True)
        file_path = filedialog.askopenfilename(
            title="Selecione o arquivo de letra (.lrc / .txt)",
            filetypes=[("Arquivos de Letra", "*.lrc;*.txt;*.srt"), ("Todos os Arquivos", "*.*")]
        )
        if file_path:
            result["file"] = file_path
            try:
                import codecs
                with codecs.open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
                    result["content"] = f.read()
            except Exception:
                pass
        root.destroy()
        
    t = threading.Thread(target=open_dialog)
    t.start()
    t.join()
    
    return result

@app.post("/api/convert")
def api_convert(req: ConvertRequest):
    import subprocess
    import time
    from utils import get_downloads_dir, safe_resolve, SafePathError

    # input_path confinado à biblioteca. Antes aceitava qualquer path absoluto.
    try:
        input_path = safe_resolve(req.input_path)
    except SafePathError as e:
        raise HTTPException(status_code=400, detail=str(e))

    valid_formats = ['mp3', 'wav', 'flac', 'm4a', 'ogg']
    if req.output_format.lower() not in valid_formats:
        raise HTTPException(status_code=400, detail="Formato de saída inválido.")

    filename = os.path.basename(input_path)
    name_only = os.path.splitext(filename)[0]

    downloads_dir = get_downloads_dir()
    converted_dir = os.path.join(downloads_dir, "converted")
    os.makedirs(converted_dir, exist_ok=True)

    output_path = os.path.join(converted_dir, f"{name_only}_converted.{req.output_format.lower()}")
    
    # Se o arquivo já existir, adiciona timestamp
    if os.path.exists(output_path):
        output_path = os.path.join(converted_dir, f"{name_only}_converted_{int(time.time())}.{req.output_format.lower()}")
    # Build ffmpeg command
    cmd = [
        'ffmpeg',
        '-y', # overwrite
        '-i', input_path
    ]
    
    # Format specific options
    if req.output_format.lower() == 'mp3':
        cmd.extend(['-codec:a', 'libmp3lame', '-q:a', '2'])
    elif req.output_format.lower() == 'm4a':
        cmd.extend(['-codec:a', 'aac', '-b:a', '192k'])
    elif req.output_format.lower() == 'ogg':
        cmd.extend(['-codec:a', 'libvorbis', '-q:a', '4'])
        
    cmd.append(output_path)
    
    CREATE_NO_WINDOW = 0x08000000 if os.name == 'nt' else 0
    
    try:
        process = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=CREATE_NO_WINDOW,
            text=True,
            timeout=600
        )

        if process.returncode != 0:
            # Sanitiza stderr antes de logar (paths absolutos vazam usuário/estrutura).
            try:
                from utils import sanitize_paths
                err_log = sanitize_paths(process.stderr)
            except Exception:
                err_log = "FFmpeg conversion error"
            print(f"FFmpeg error: {err_log}")
            raise HTTPException(status_code=500, detail="Erro na conversão do arquivo pelo FFmpeg.")

    except FileNotFoundError:
        raise HTTPException(status_code=500, detail="FFmpeg não encontrado no sistema.")
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="Conversão excedeu o tempo limite (10 min).")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    # Não retorna o path absoluto completo; só o basename relativo à biblioteca.
    try:
        from utils import get_downloads_dir as _gdd
        rel_out = os.path.relpath(output_path, _gdd())
    except Exception:
        rel_out = os.path.basename(output_path)
    return {
        "status": "success",
        "output_path": rel_out
    }

@app.post("/api/upload_wallpaper")
async def upload_wallpaper(file: UploadFile = File(...)):
    from utils import get_data_dir
    import shutil
    
    data_dir = get_data_dir()
    os.makedirs(data_dir, exist_ok=True)
    
    ext = os.path.splitext(file.filename)[1].lower()
    save_name = f"custom_wallpaper{ext}"
    save_path = os.path.join(data_dir, save_name)
    
    with open(save_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)
        
    return {"status": "success", "url": f"/data/{save_name}?v={int(time.time())}"}

@app.get("/api/artist_info")
def get_artist_info(artist: str):
    import requests
    try:
        url = f"https://api.deezer.com/search/artist?q={requests.utils.quote(artist)}"
        response = requests.get(url, timeout=5).json()
        if 'data' in response and len(response['data']) > 0:
            artist_data = response['data'][0]
            return {
                "status": "success",
                "name": artist_data.get('name'),
                "picture": artist_data.get('picture_xl') or artist_data.get('picture_large'),
                "link": artist_data.get('link')
            }
        return {"status": "not_found"}
    except Exception as e:
        return {"status": "error", "detail": str(e)}

@app.post("/api/system/startup")
def toggle_startup(enable: bool):
    import os
    import sys
    try:
        startup_dir = os.path.join(os.getenv("APPDATA"), "Microsoft", "Windows", "Start Menu", "Programs", "Startup")
        shortcut_path = os.path.join(startup_dir, "Lumina.lnk")
        
        if not enable:
            if os.path.exists(shortcut_path):
                os.remove(shortcut_path)
            return {"status": "success", "message": "Removido da inicialização"}
            
        target = os.path.abspath(sys.argv[0])
        
        # Verifica no banco de dados se deve iniciar minimizado
        start_minimized = False
        try:
            import sqlite3
            from utils import get_data_dir
            db_path = os.path.join(get_data_dir(), "downloads.db")
            if os.path.exists(db_path):
                conn = sqlite3.connect(db_path)
                cur = conn.cursor()
                cur.execute("SELECT value FROM app_settings WHERE key = 'start_minimized'")
                row = cur.fetchone()
                conn.close()
                if row and row[0] == "true":
                    start_minimized = True
        except:
            pass

        # Executable logic (se for .py ou .exe)
        if target.endswith('.py'):
            python_exe = sys.executable
            args = f'"{target}"' + (" --minimized" if start_minimized else "")
            target_path = python_exe
        else:
            target_path = target
            args = "--minimized" if start_minimized else ""
            
        vbs_content = f"""
Set oWS = WScript.CreateObject("WScript.Shell")
sLinkFile = "{shortcut_path}"
Set oLink = oWS.CreateShortcut(sLinkFile)
oLink.TargetPath = "{target_path}"
oLink.Arguments = "{args}"
oLink.WorkingDirectory = "{os.path.dirname(target)}"
oLink.IconLocation = "{target_path}, 0"
oLink.Save
"""
        vbs_path = os.path.join(os.getenv("TEMP"), "create_shortcut.vbs")
        with open(vbs_path, "w", encoding="utf-8") as f:
            f.write(vbs_content)
            
        import subprocess
        subprocess.run(["cscript", "//nologo", vbs_path], creationflags=0x08000000)
        os.remove(vbs_path)
        
        return {"status": "success", "message": "Adicionado à inicialização"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/track_metadata")
def get_track_metadata(file_path: str):
    import base64
    from utils import safe_resolve, SafePathError
    try:
        abs_path = safe_resolve(file_path)
    except SafePathError as e:
        raise HTTPException(status_code=400, detail=str(e))
        
    ext = os.path.splitext(abs_path)[1].lower()
    lyrics = ""
    cover_b64 = ""
    mime_type = "image/jpeg"
    artist = ""
    album = ""
    title = ""
    year = ""
    genre = ""
    file_size = 0
    try:
        file_size = os.path.getsize(abs_path)
    except:
        pass
    
    try:
        if ext == '.mp3':
            from mutagen.mp3 import MP3
            from mutagen.id3 import ID3
            audio = MP3(abs_path)
            try:
                tags = ID3(abs_path)
                if 'TPE1' in tags: artist = tags['TPE1'].text[0]
                if 'TALB' in tags: album = tags['TALB'].text[0]
                if 'TIT2' in tags: title = tags['TIT2'].text[0]
                if 'TDRC' in tags: year = str(tags['TDRC'].text[0])
                elif 'TYER' in tags: year = str(tags['TYER'].text[0])
                if 'TCON' in tags: genre = tags['TCON'].text[0]
            except: pass
            
            if audio.tags:
                for key in audio.tags.keys():
                    if key.startswith('USLT'):
                        lyrics = audio.tags[key].text
                    if key.startswith('APIC'):
                        cover_b64 = base64.b64encode(audio.tags[key].data).decode('utf-8')
                        mime_type = audio.tags[key].mime
        elif ext == '.flac':
            from mutagen.flac import FLAC
            audio = FLAC(abs_path)
            if 'artist' in audio: artist = audio['artist'][0]
            if 'album' in audio: album = audio['album'][0]
            if 'title' in audio: title = audio['title'][0]
            if 'date' in audio: year = audio['date'][0]
            if 'genre' in audio: genre = audio['genre'][0]
            
            if 'LYRICS' in audio:
                lyrics = audio['LYRICS'][0]
            if audio.pictures:
                cover_b64 = base64.b64encode(audio.pictures[0].data).decode('utf-8')
                mime_type = audio.pictures[0].mime
        elif ext in ('.m4a', '.aac', '.mp4'):
            from mutagen.mp4 import MP4
            audio = MP4(abs_path)
            if '\xa9ART' in audio: artist = audio['\xa9ART'][0]
            if '\xa9alb' in audio: album = audio['\xa9alb'][0]
            if '\xa9nam' in audio: title = audio['\xa9nam'][0]
            if '\xa9day' in audio: year = str(audio['\xa9day'][0])
            if '\xa9gen' in audio: genre = audio['\xa9gen'][0]
            
            if '\xa9lyr' in audio:
                lyrics = audio['\xa9lyr'][0]
            if 'covr' in audio and len(audio['covr']) > 0:
                pic = audio['covr'][0]
                cover_b64 = base64.b64encode(pic).decode('utf-8')
                mime_type = "image/png" if getattr(pic, 'imageformat', None) == 2 else "image/jpeg"
    except Exception as e:
        print(f"Error reading metadata from {file_path}: {e}")
        
    return {
        "lyrics": lyrics, 
        "cover_b64": cover_b64, 
        "mime_type": mime_type,
        "artist": artist,
        "album": album,
        "title": title,
        "year": year,
        "genre": genre,
        "file_size": file_size
    }

import socket


# Mobile Sync Security
from utils import get_downloads_dir, get_data_dir
try:
    os.makedirs(get_downloads_dir(), exist_ok=True)
    app.mount("/downloads", StaticFiles(directory=get_downloads_dir()), name="downloads")
except Exception as e:
    print(f"Could not mount downloads dir: {e}")

try:
    os.makedirs(get_data_dir(), exist_ok=True)
    app.mount("/data", StaticFiles(directory=get_data_dir()), name="data")
except Exception as e:
    print(f"Could not mount data dir: {e}")

# --- VOICE ENGINE API ROUTES ---
@app.get("/api/voice/status")
def get_voice_status():
    return {"status": voice_engine.get_status()}

@app.post("/api/voice/toggle")
def toggle_voice():
    current_status = voice_engine.get_status()
    if current_status == "running" or current_status == "downloading":
        voice_engine.stop()
    else:
        voice_engine.start()
    return {"status": voice_engine.get_status()}
# -------------------------------

# --- SYSTEM: encerrar o aplicativo ---
@app.post("/shutdown")
def shutdown_app():
    """Encerra o Lumina. A resposta é enviada antes de o processo sair."""
    import threading

    # A saída é imediata (os._exit), então o evento shutdown do uvicorn nunca roda:
    # encerre aqui o servidor de tokens para não deixá-lo órfão em segundo plano.
    try:
        if bgutil_process:
            bgutil_process.terminate()
    except Exception:
        pass

    def _exit():
        time.sleep(0.6)
        os._exit(0)

    threading.Thread(target=_exit, daemon=True).start()
    return {"status": "shutting_down"}


# --- LAST.FM: registrar o que o usuário está ouvindo ---
class ScrobbleRequest(BaseModel):
    artist: str
    title: str
    album: Optional[str] = ""
    duration: Optional[float] = 0


@app.get("/api/lastfm/status")
def lastfm_status():
    import lastfm
    return lastfm.status()


@app.post("/api/lastfm/connect")
def lastfm_connect():
    import lastfm
    result = lastfm.connect()
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("detail"))
    return result


@app.post("/api/lastfm/poll")
def lastfm_poll():
    import lastfm
    return lastfm.poll()


@app.post("/api/lastfm/disconnect")
def lastfm_disconnect():
    import lastfm
    return lastfm.disconnect()


@app.post("/api/scrobble")
def scrobble_track(request: ScrobbleRequest):
    import lastfm
    artist = request.artist.strip()
    title = request.title.strip()
    if not artist or not title:
        raise HTTPException(status_code=400, detail="Artista e título são obrigatórios.")
    result = lastfm.scrobble(artist, title, request.album or "", request.duration or 0)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("detail"))
    return result


static_dir = get_resource_path("static")
if os.path.exists(static_dir):
    app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")

if __name__ == "__main__":
    import uvicorn
    # Start FastAPI server on port 8000, disabling access logs to prevent console spam
    uvicorn.run("main:app", host="127.0.0.1", port=8000, log_level="info", access_log=False, proxy_headers=False)
