# Lumina Rust

Primeiro recorte do porte do Lumina. Este app serve uma interface local, processa
downloads individuais de áudio e vídeo, importa arquivos e guarda a biblioteca e
os favoritos em SQLite. O player usa os controles de mídia do navegador.

## Rodar no Windows

Para compilar, instale Rust e as ferramentas C da toolchain Windows escolhida.
Na raiz do repositório, execute:

```powershell
cd rust-port
cargo run --locked
```

Se já compilou com `cargo build --release --locked`, execute
`.\target\release\lumina-rust.exe` a partir de `rust-port/`.

Abra [http://127.0.0.1:8010](http://127.0.0.1:8010). Importar e reproduzir mídia
local funciona sem ferramentas externas, respeitando os codecs do navegador.
Para baixar links, deixe `yt-dlp` e `ffmpeg` no PATH. Se preferir usar o
yt-dlp do ambiente Python já configurado neste repositório:

```powershell
$env:LUMINA_RUST_YTDLP = (Resolve-Path ..\backend\.venv\Scripts\yt-dlp.exe).Path
cargo run --locked
```

`LUMINA_RUST_FFMPEG` aceita um caminho para o FFmpeg ou sua pasta.
`LUMINA_RUST_PORT` muda a porta, que continua restrita a `127.0.0.1`.
`LUMINA_RUST_DATA_DIR` muda a pasta de dados. Por padrão, o app cria
`data/` no diretório de execução e nunca usa o banco do backend em Python.

## O que foi portado

- Fila com um download por vez, consulta de estado e cancelamento. O catálogo
  guarda os arquivos concluídos. A fila em andamento é mantida durante a sessão.
- Download de links HTTP(S) em MP3, M4A e MP4 usando yt-dlp e FFmpeg. O modo
  MP4 seleciona fontes MP4 e M4A quando disponíveis.
- Importação local de até 128 MiB por arquivo, favoritos e reprodução com
  suporte a requisições de intervalo de bytes.
- A API mantém os caminhos principais de download, biblioteca e favoritos do
  app original. O contrato cobre as opções descritas aqui.

Busca, playlists completas, WebSocket, DSP, reconhecimento de voz, Studio AI,
Mobile Sync e a janela desktop ficam para etapas seguintes. Este recorte traz
sua própria interface e não substitui o backend do frontend React.

## Verificar

```powershell
cargo test --locked
cargo fmt --check
cargo clippy --locked --all-targets -- -D warnings
```
