import os
import subprocess
import sys
import shutil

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
        "SpotipyFree",
        "spotapi",
        "tls_client",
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
        "--collect-all", "tls_client",
        "--collect-all", "spotapi",
        "--collect-all", "SpotipyFree",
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
    
    print("\nExecutando PyInstaller com o comando:")
    print(" ".join(cmd))
    
    # Executar pyinstaller
    subprocess.check_call(cmd, cwd=base_dir)
    
    print("\n=======================================================")
    print("Compilação Concluída!")
    if onedir:
        print("A pasta do programa está em: backend/dist/Lumina (distribua a pasta inteira)")
    else:
        print("O seu executável 100% portátil está na pasta: backend/dist/Lumina.exe")
    print("=======================================================")

if __name__ == "__main__":
    main()
