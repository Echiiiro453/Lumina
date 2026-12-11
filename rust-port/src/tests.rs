use axum::{
    body::{to_bytes, Body},
    http,
    response::Response,
};
use tower::ServiceExt;

use super::*;

fn request(method: &str, path: &str) -> http::request::Builder {
    Request::builder()
        .method(method)
        .uri(path)
        .header(header::HOST, "127.0.0.1:8010")
}

async fn json_body(response: Response) -> Value {
    let bytes = to_bytes(response.into_body(), 65536).await.unwrap();
    serde_json::from_slice(&bytes).unwrap()
}

#[tokio::test]
async fn imported_media_and_favorites_survive_restart() {
    let dir = tempfile::tempdir().unwrap();
    let app = App::open(dir.path()).unwrap().router();
    let body = concat!(
        "--lumina\r\n",
        "Content-Disposition: form-data; name=\"file\"; filename=\"Track.wav\"\r\n",
        "Content-Type: audio/wav\r\n\r\n",
        "audio-bytes\r\n",
        "--lumina--\r\n",
    );
    let imported = app
        .clone()
        .oneshot(
            request("POST", "/api/library/import")
                .header(header::CONTENT_TYPE, "multipart/form-data; boundary=lumina")
                .body(Body::from(body))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(imported.status(), StatusCode::OK);
    let track = json_body(imported).await;
    let favorite = app
        .oneshot(
            request("POST", "/api/favorites/add")
                .header(header::CONTENT_TYPE, "application/json")
                .body(Body::from(
                    json!({"video_id": track["video_id"]}).to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(favorite.status(), StatusCode::OK);

    let reopened = App::open(dir.path()).unwrap().router();
    let favorites = reopened
        .clone()
        .oneshot(
            request("GET", "/api/favorites")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    let saved = json_body(favorites).await;
    let track = &saved["favorites"][0];
    assert_eq!(track["title"], "Track");
    assert_eq!(track["favorite"], true);

    let range = reopened
        .oneshot(
            request("GET", track["playback_url"].as_str().unwrap())
                .header(header::RANGE, "bytes=0-4")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(range.status(), StatusCode::PARTIAL_CONTENT);
    let media = to_bytes(range.into_body(), 65536).await.unwrap();
    assert_eq!(&media[..], b"audio");
}

#[tokio::test]
async fn only_local_origins_and_http_media_urls_are_accepted() {
    let dir = tempfile::tempdir().unwrap();
    let app = App::open(dir.path()).unwrap().router();
    let nonlocal = app
        .clone()
        .oneshot(
            Request::builder()
                .uri("/version")
                .header(header::HOST, "untrusted.test")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(nonlocal.status(), StatusCode::FORBIDDEN);
    let cross_origin = app
        .clone()
        .oneshot(
            request("POST", "/download")
                .header(header::ORIGIN, "https://untrusted.test")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(cross_origin.status(), StatusCode::FORBIDDEN);
    let invalid = app
        .clone()
        .oneshot(
            request("POST", "/download")
                .header(header::CONTENT_TYPE, "application/json")
                .body(Body::from(r#"{"url":"file:///track.mp3"}"#))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(invalid.status(), StatusCode::BAD_REQUEST);
    let jobs = app
        .oneshot(
            request("GET", "/download/jobs")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(json_body(jobs).await, json!({}));
}
