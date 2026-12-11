mod downloads;
mod library;

#[cfg(test)]
mod tests;

use std::{
    env,
    net::{Ipv4Addr, SocketAddr},
    path::{Path, PathBuf},
    sync::Arc,
};

use axum::{
    extract::{DefaultBodyLimit, Multipart, Path as RoutePath, Request, State},
    http::{header, uri::Authority, HeaderValue, StatusCode},
    middleware::{self, Next},
    response::{Html, IntoResponse, Response},
    routing::{delete, get, post},
    Json, Router,
};
use serde::Deserialize;
use serde_json::{json, Value};
use tokio::{io::AsyncWriteExt, net::TcpListener};
use tower_http::services::ServeDir;
use uuid::Uuid;

use downloads::{CancelError, DownloadRequest, Downloads};
use library::Library;

const MAX_IMPORT: usize = 128 * 1024 * 1024;

#[derive(Clone)]
struct App {
    library: Arc<Library>,
    downloads: Arc<Downloads>,
}

impl App {
    fn open(data: &Path) -> Result<Self, library::StorageError> {
        let yt_dlp = env::var_os("LUMINA_RUST_YTDLP").unwrap_or_else(|| "yt-dlp".into());
        let ffmpeg = env::var_os("LUMINA_RUST_FFMPEG");
        Ok(Self {
            library: Arc::new(Library::open(data)?),
            downloads: Arc::new(Downloads::new(yt_dlp, ffmpeg)),
        })
    }

    fn router(self) -> Router {
        let serve_media =
            ServeDir::new(&self.library.downloads).append_index_html_on_directories(false);
        Router::new()
            .route(
                "/",
                get(|| async { Html(include_str!("../ui/index.html")) }),
            )
            .route(
                "/app.css",
                get(|| async {
                    (
                        [(header::CONTENT_TYPE, "text/css; charset=utf-8")],
                        include_str!("../ui/app.css"),
                    )
                }),
            )
            .route(
                "/app.js",
                get(|| async {
                    (
                        [(header::CONTENT_TYPE, "text/javascript; charset=utf-8")],
                        include_str!("../ui/app.js"),
                    )
                }),
            )
            .route(
                "/version",
                get(|| async {
                    Json(json!({ "version": env!("CARGO_PKG_VERSION"), "backend": "rust" }))
                }),
            )
            .route("/download", post(enqueue))
            .route("/download/enqueue", post(enqueue))
            .route("/download/jobs", get(jobs))
            .route("/download/status/{id}", get(job))
            .route("/download/cancel/{id}", post(cancel))
            .route("/api/library", get(library))
            .route(
                "/api/library/import",
                post(import).layer(DefaultBodyLimit::max(MAX_IMPORT + 65536)),
            )
            .route("/api/favorites", get(favorites))
            .route("/api/favorites/add", post(add_favorite))
            .route("/api/favorites/{id}", delete(remove_favorite))
            .nest_service("/downloads", serve_media)
            .layer(middleware::from_fn(local_requests))
            .with_state(self)
    }
}

#[tokio::main]
async fn main() -> Result<(), library::StorageError> {
    let data = env::var_os("LUMINA_RUST_DATA_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("data"));
    let port = env::var("LUMINA_RUST_PORT")
        .ok()
        .map(|value| value.parse::<u16>())
        .transpose()?
        .unwrap_or(8010);
    let listener = TcpListener::bind(SocketAddr::from((Ipv4Addr::LOCALHOST, port))).await?;
    let app = App::open(&data)?.router();
    println!("Lumina Rust em http://{}", listener.local_addr()?);
    println!("Dados: {}", data.display());
    axum::serve(listener, app)
        .with_graceful_shutdown(async {
            if let Err(error) = tokio::signal::ctrl_c().await {
                eprintln!("Falha ao registrar o sinal de encerramento: {error}");
                std::future::pending::<()>().await;
            }
        })
        .await?;
    Ok(())
}

struct ApiError(StatusCode, String);

impl ApiError {
    fn new(status: StatusCode, detail: impl Into<String>) -> Self {
        Self(status, detail.into())
    }

    fn bad_request(detail: impl Into<String>) -> Self {
        Self::new(StatusCode::BAD_REQUEST, detail)
    }

    fn storage(error: impl std::fmt::Display) -> Self {
        eprintln!("Erro de armazenamento: {error}");
        Self::new(
            StatusCode::INTERNAL_SERVER_ERROR,
            "Não foi possível acessar a biblioteca.",
        )
    }
}

impl IntoResponse for ApiError {
    fn into_response(self) -> Response {
        (self.0, Json(json!({ "detail": self.1 }))).into_response()
    }
}

type ApiResult = Result<Json<Value>, ApiError>;

async fn local_requests(request: Request, next: Next) -> Response {
    let host = request
        .headers()
        .get(header::HOST)
        .and_then(|host| host.to_str().ok());
    let local = host
        .and_then(|host| host.parse::<Authority>().ok())
        .is_some_and(|authority| matches!(authority.host(), "localhost" | "127.0.0.1"));
    if !local {
        return ApiError::new(StatusCode::FORBIDDEN, "Acesso reservado a este computador.")
            .into_response();
    }
    if let Some(origin) = request.headers().get(header::ORIGIN) {
        let own_origin = format!("http://{}", host.expect("local host already validated"));
        if origin.as_bytes() != own_origin.as_bytes() {
            return ApiError::new(StatusCode::FORBIDDEN, "Origem não autorizada.").into_response();
        }
    }
    let mut response = next.run(request).await;
    response.headers_mut().insert(
        header::CONTENT_SECURITY_POLICY,
        HeaderValue::from_static(
            "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'",
        ),
    );
    response.headers_mut().insert(
        header::X_CONTENT_TYPE_OPTIONS,
        HeaderValue::from_static("nosniff"),
    );
    response
}

async fn enqueue(State(app): State<App>, Json(request): Json<DownloadRequest>) -> ApiResult {
    let download = request.validate().map_err(ApiError::bad_request)?;
    let id = app
        .downloads
        .enqueue(app.library, download)
        .ok_or_else(|| {
            ApiError::new(
                StatusCode::TOO_MANY_REQUESTS,
                "A fila de downloads está cheia.",
            )
        })?;
    Ok(Json(json!({ "job_id": id })))
}

async fn jobs(State(app): State<App>) -> Json<impl serde::Serialize> {
    Json(app.downloads.jobs())
}

async fn job(
    State(app): State<App>,
    RoutePath(id): RoutePath<Uuid>,
) -> Result<Json<downloads::Job>, ApiError> {
    app.downloads
        .job(id)
        .map(Json)
        .ok_or_else(|| ApiError::new(StatusCode::NOT_FOUND, "Download não encontrado."))
}

async fn cancel(State(app): State<App>, RoutePath(id): RoutePath<Uuid>) -> ApiResult {
    app.downloads.cancel(id).map_err(|error| match error {
        CancelError::Missing => ApiError::new(StatusCode::NOT_FOUND, "Download não encontrado."),
        CancelError::Finished => {
            ApiError::new(StatusCode::CONFLICT, "O download já foi finalizado.")
        }
    })?;
    Ok(Json(json!({ "job_id": id, "status": "cancelled" })))
}

async fn library(State(app): State<App>) -> ApiResult {
    let tracks = app.library.tracks(false).map_err(ApiError::storage)?;
    Ok(Json(json!({ "library": tracks })))
}

async fn favorites(State(app): State<App>) -> ApiResult {
    let tracks = app.library.tracks(true).map_err(ApiError::storage)?;
    Ok(Json(json!({ "favorites": tracks })))
}

#[derive(Deserialize)]
struct Favorite {
    video_id: Uuid,
}

async fn add_favorite(State(app): State<App>, Json(request): Json<Favorite>) -> ApiResult {
    update_favorite(&app, request.video_id, true)
}

async fn remove_favorite(State(app): State<App>, RoutePath(id): RoutePath<Uuid>) -> ApiResult {
    update_favorite(&app, id, false)
}

fn update_favorite(app: &App, id: Uuid, favorite: bool) -> ApiResult {
    if !app
        .library
        .set_favorite(id, favorite)
        .map_err(ApiError::storage)?
    {
        return Err(ApiError::new(
            StatusCode::NOT_FOUND,
            "Faixa não encontrada.",
        ));
    }
    Ok(Json(json!({ "success": true })))
}

async fn import(State(app): State<App>, mut payload: Multipart) -> ApiResult {
    let mut field = payload
        .next_field()
        .await
        .map_err(multipart_error)?
        .filter(|field| field.name() == Some("file"))
        .ok_or_else(|| ApiError::bad_request("Selecione um arquivo de mídia."))?;
    let filename = Path::new(field.file_name().unwrap_or_default());
    let extension = filename
        .extension()
        .and_then(|extension| extension.to_str())
        .map(str::to_ascii_lowercase)
        .filter(|extension| {
            matches!(
                extension.as_str(),
                "mp3" | "m4a" | "wav" | "flac" | "ogg" | "opus" | "mp4" | "webm"
            )
        })
        .ok_or_else(|| ApiError::bad_request("Formato de arquivo não suportado."))?;
    let title = filename
        .file_stem()
        .and_then(|stem| stem.to_str())
        .unwrap_or("Faixa importada")
        .chars()
        .take(160)
        .collect::<String>();
    let stage = app.library.stage().map_err(ApiError::storage)?;
    let path = stage.path().join("upload");
    let mut file = tokio::fs::File::create(&path)
        .await
        .map_err(ApiError::storage)?;
    let mut written = 0;
    while let Some(chunk) = field.chunk().await.map_err(multipart_error)? {
        written += chunk.len();
        if written > MAX_IMPORT {
            return Err(ApiError::new(
                StatusCode::PAYLOAD_TOO_LARGE,
                "O limite por arquivo é de 128 MiB.",
            ));
        }
        file.write_all(&chunk).await.map_err(ApiError::storage)?;
    }
    if written == 0 {
        return Err(ApiError::bad_request("O arquivo está vazio."));
    }
    file.flush().await.map_err(ApiError::storage)?;
    drop(file);
    let id = Uuid::new_v4();
    let filename = app
        .library
        .publish(&path, id, &extension, &title, None)
        .map_err(ApiError::storage)?;
    Ok(Json(
        json!({ "video_id": id, "file_path": filename, "title": title }),
    ))
}

fn multipart_error(error: axum::extract::multipart::MultipartError) -> ApiError {
    let detail = if error.status() == StatusCode::PAYLOAD_TOO_LARGE {
        "O limite por arquivo é de 128 MiB."
    } else {
        "Não foi possível ler o arquivo enviado."
    };
    ApiError::new(error.status(), detail)
}
