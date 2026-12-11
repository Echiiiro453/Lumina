import time
import threading
from pypresence import Presence

CLIENT_ID = "1316441416954257418"  # Replace with actual Discord Client ID
_rpc = None
_connected = False
_start_time = None
_lock = threading.Lock()

# Com o Discord fechado, nao tenta reconectar a cada atualizacao de faixa.
RECONNECT_INTERVAL_SECONDS = 60.0
_next_connect_attempt = 0.0
_connect_failure_reported = False

def connect_rpc():
    global _rpc, _connected, _connect_failure_reported
    try:
        if _connected:
            return
        _rpc = Presence(CLIENT_ID)
        _rpc.connect()
        _connected = True
        _connect_failure_reported = False
        print("Discord RPC Conectado!")
    except Exception as e:
        # Discord fechado e o caso mais comum: registra uma unica vez ate reconectar.
        if not _connect_failure_reported:
            print(f"Não foi possível conectar ao Discord RPC (Pode estar fechado): {e}")
            _connect_failure_reported = True
        _connected = False

def update_presence(title, artist, is_playing, cover_url=None):
    global _rpc, _connected, _start_time, _next_connect_attempt
    
    with _lock:
        if not _connected:
            # Try to reconnect silently, but at most once per interval while Discord is closed.
            now = time.monotonic()
            if now < _next_connect_attempt:
                return
            _next_connect_attempt = now + RECONNECT_INTERVAL_SECONDS
            try:
                connect_rpc()
            except:
                pass
            
        if not _connected:
            return

        try:
            if not is_playing:
                _start_time = None
                _rpc.update(
                    state="Pausado",
                    details=title,
                    large_image=cover_url or "lumina_logo",
                    large_text=artist,
                    small_image="pause",
                    small_text="Pausado"
                )
            else:
                if _start_time is None:
                    _start_time = int(time.time())
                
                _rpc.update(
                    state=f"por {artist}",
                    details=title,
                    start=_start_time,
                    large_image=cover_url or "lumina_logo",
                    large_text=title,
                    small_image="play",
                    small_text="Ouvindo"
                )
        except Exception as e:
            print(f"Erro ao atualizar Discord RPC: {e}")
            _connected = False

def disconnect_rpc():
    global _rpc, _connected
    with _lock:
        if _connected and _rpc:
            try:
                _rpc.close()
            except:
                pass
        _connected = False
