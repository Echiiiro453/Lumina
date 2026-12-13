import os
import subprocess
import sys
import shutil

def _dir_size_mb(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total / 2**20


def _prune_bloat(app_dir):
    """Remove peso morto do pacote (formato pasta).

    - torch: cabeçalhos C (include/), bibliotecas de linkagem (.lib) e os módulos
      _dynamo/_inductor/testing — nada disso roda na inferência do demucs.
    - DLLs do canvas (node) que o PyInstaller duplica na raiz do _internal: quem
      as carrega é o node.exe do bgutil_server, que já tem as próprias cópias em
      node_modules. Só remove quando a cópia do node_modules existe.

    O formato arquivo único não passa por aqui: o conteúdo já vai comprimido
    dentro do .exe e não dá para podar depois do build.
    """
    internal = os.path.join(app_dir, "_internal")
    if not os.path.isdir(internal):
        return
    before = _dir_size_mb(app_dir)

    for relative in ("torch/include", "torch/_dynamo", "torch/_inductor", "torch/testing"):
        target = os.path.join(internal, relative)
        if os.path.isdir(target):
            shutil.rmtree(target, ignore_errors=True)

    for root, _dirs, files in os.walk(internal):
        for name in files:
            if name.endswith(".lib"):
                try:
                    os.remove(os.path.join(root, name))
                except OSError:
                    pass

    node_modules = os.path.join(internal, "bgutil_server", "node_modules")
    bundled = set()
    if os.path.isdir(node_modules):
        for root, _dirs, files in os.walk(node_modules):
            bundled.update(name.lower() for name in files)
    canvas_dlls = [
        "librsvg-2-2.dll", "libcairo-2.dll", "libpixman-1-0.dll", "libpng16-16.dll",
        "libfreetype-6.dll", "libharfbuzz-0.dll", "libglib-2.0-0.dll", "libgio-2.0-0.dll",
        "libgobject-2.0-0.dll", "libgmodule-2.0-0.dll", "libgthread-2.0-0.dll",
        "libpango-1.0.dll", "libpangocairo-1.0.dll", "libpangoft2-1.0.dll",
    ]
    for name in canvas_dlls:
        path = os.path.join(internal, name)
        if os.path.exists(path) and name.lower() in bundled:
            try:
                os.remove(path)
            except OSError:
                pass

    saved = before - _dir_size_mb(app_dir)
    print(f"Poda do pacote: {saved:.0f} MB de peso morto removidos.")


def _zip_portable(app_dir):
    """Gera backend/dist/Lumina-portable.zip: um único arquivo para distribuir.

    Diferente do executável em arquivo único, este zip abre sem descompactar
    ~23 mil arquivos a cada uso: o usuário extrai uma vez e o app abre em
    segundos.
    """
    import zipfile

    zip_path = os.path.join(os.path.dirname(app_dir), "Lumina-portable.zip")
    print(f"Criando {zip_path}...")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as bundle:
        for root, _dirs, files in os.walk(app_dir):
            for name in files:
                file_path = os.path.join(root, name)
                bundle.write(file_path, os.path.join("Lumina", os.path.relpath(file_path, app_dir)))
    print(f"Arquivo pronto: {zip_path} ({os.path.getsize(zip_path) / 2**20:.0f} MB)")


def main():
    # --onedir: gera uma pasta em vez de um arquivo único. O arquivo único precisa
    # descompactar ~23.000 arquivos (866 MB) em toda abertura, o que deixava a
    # inicialização em ~39 s; a versão em pasta abre sem descompactar nada.
    onedir = "--onedir" in sys.argv[1:]
    print("Iniciando processo de compilação do Lumina...")
    print("Formato:", "pasta (onedir)" if onedir else "arquivo único (onefile)")
    
    # Certificar-se de que o PyInstaller está instalado
    try:
        import PyInstaller
    except ImportError:
        print("Instalando PyInstaller...")
        subprocess.check_call([sys.executable, "-m", "pip", "install", "pyinstaller"])
    
    base_dir = os.path.dirname(os.path.abspath(__file__))
    
    # Arquivos binários que serão embutidos
    binaries = [
        ("ffmpeg.exe", "."),
        ("ffprobe.exe", "."),
        ("aria2c.exe", "."),
        ("node.exe", ".")
    ]
    
    # Arquivos de dados (Estáticos do Frontend, Termos)
    # NOTA: o path do vosk é resolvido dinamicamente (antes era hardcoded para a máquina
    # do usuário 'andrey', o que quebrava o build em qualquer outra máquina).
    # --collect-all vosk (mais abaixo) já coleta o pacote; este --add-data garante os
    # dados extras (modelos nativos) caso existam no install local.
    vosk_data = []
    try:
        import vosk as _vosk
        vosk_data = [(os.path.dirname(_vosk.__file__), "vosk")]
    except ImportError:
        # vosk não instalado no ambiente de build; --collect-all cuidará do empacotamento
        vosk_data = []

    datas = [
        ("static", "static"),
        ("../TERMS.md", "."),
        ("lyrics_fetcher.py", "."),
        ("icon.ico", "."),
        *vosk_data,
        ("bgutil_server", "bgutil_server")
    ]
    
    # Imports ocultos (Essenciais para uvicorn e yt-dlp)
    hidden_imports = [
        "uvicorn.logging",
        "uvicorn.loops",
        "uvicorn.loops.auto",
        "uvicorn.protocols",
        "uvicorn.protocols.http",
        "uvicorn.protocols.http.auto",
        "uvicorn.protocols.websockets",
        "uvicorn.protocols.websockets.auto",
        "main",
        "utils",
        "downloader",
        "database",
        "magic_parsers",
        "config",
        "yt_dlp.extractor",
        "curl_cffi",
        "vosk",
        "sounddevice",
        "cffi",
        "voice_engine",
        "webview",
        "webview.platforms.edgechromium",
        "syncedlyrics",
        "mutagen",
        "mutagen.id3",
        "mutagen.mp3",
        "mutagen.flac",
        "mutagen.mp4",
        "beautifulsoup4",
        "bs4",
        "numpy.core.multiarray",
        "keyboard",
        "yt_dlp_plugins",
        "yt_dlp_ejs",
        "protobug"
    ]
    
    # Montar comando
    # Chamado pelo Python do proprio ambiente: o pyinstaller do PATH pode nao existir.
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--onedir" if onedir else "--onefile",
        "--windowed", # Esconder o console CMD
        "--name", "Lumina",
        "--icon", "icon.ico",
        "--version-file", "version_info.txt",
        "--collect-all", "demucs",
        "--collect-all", "shazamio",
        "--collect-all", "numpy",
        "--collect-all", "torch",
        "--collect-all", "vosk",
        "--collect-all", "sounddevice",
        "--collect-all", "yt_dlp_plugins",
        "--collect-all", "yt_dlp_ejs",
        "--collect-all", "protobug"
    ]
    
    # DEFENSIVO: aborta o build se houver um cookies.txt ao lado do source. Ele poderia
    # acabar empacotado no exe (datas/collect-all por engano) e vazar a sessão do usuário.
    stray_cookies = os.path.join(base_dir, "cookies.txt")
    if os.path.exists(stray_cookies):
        raise SystemExit(
            f"BUILD ABORTADO: encontrado {stray_cookies} ao lado do source. "
            "Cookies NUNCA devem ser empacotados no executável. Remova o arquivo antes de buildar."
        )

    for src, dst in binaries:
        if os.path.exists(os.path.join(base_dir, src)):
            cmd.extend(["--add-binary", f"{src};{dst}"])
        else:
            print(f"AVISO: {src} não encontrado! O executável pode não funcionar corretamente.")
            
    for src, dst in datas:
        if os.path.exists(os.path.join(base_dir, src)):
            cmd.extend(["--add-data", f"{src};{dst}"])
        else:
            print(f"AVISO: {src} não encontrado!")
            
    for imp in hidden_imports:
        cmd.extend(["--hidden-import", imp])
        
    cmd.append("backend_tray.py")

    if onedir:
        # Começa do zero: a pasta antiga pode ter arquivos de execuções anteriores.
        old_dir = os.path.join(base_dir, "dist", "Lumina")
        if os.path.isdir(old_dir):
            shutil.rmtree(old_dir)
    
    print("\nExecutando PyInstaller com o comando:")
    print(" ".join(cmd))
    
    # Executar pyinstaller
    subprocess.check_call(cmd, cwd=base_dir)

    if onedir:
        app_dir = os.path.join(base_dir, "dist", "Lumina")
        _prune_bloat(app_dir)
        _zip_portable(app_dir)
    
    print("\n=======================================================")
    print("Compilação Concluída!")
    if onedir:
        print("A pasta do programa está em: backend/dist/Lumina (distribua a pasta inteira)")
        print("Arquivo de distribuição: backend/dist/Lumina-portable.zip")
    else:
        print("O seu executável 100% portátil está na pasta: backend/dist/Lumina.exe")
    print("=======================================================")

if __name__ == "__main__":
    main()
