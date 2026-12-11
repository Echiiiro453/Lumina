use std::{
    collections::HashMap,
    ffi::OsString,
    path::Path,
    process::Stdio,
    sync::{Arc, Mutex},
    time::{Duration, SystemTime, UNIX_EPOCH},
};

use serde::{Deserialize, Serialize};
use tokio::{
    process::Command,
    sync::{watch, Semaphore},
};
use url::Url;
use uuid::Uuid;

use crate::library::Library;

const MAX_ACTIVE: usize = 16;
const MAX_JOBS: usize = 128;

#[derive(Clone, Copy, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
enum Format {
    Mp3,
    M4a,
    Mp4,
}

impl Format {
    fn extension(self) -> &'static str {
        match self {
            Self::Mp3 => "mp3",
            Self::M4a => "m4a",
            Self::Mp4 => "mp4",
        }
    }
}

#[derive(Clone, Copy, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
enum Mode {
    Audio,
    Video,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DownloadRequest {
    url: String,
    format: Option<Format>,
    mode: Option<Mode>,
    title: Option<String>,
    quality: Option<String>,
    #[serde(default)]
    playlist: bool,
}

pub struct Download {
    url: Url,
    format: Format,
    title: Option<String>,
}

impl DownloadRequest {
    pub fn validate(self) -> Result<Download, &'static str> {
        let url =
            Url::parse(self.url.trim()).map_err(|_| "Informe um endereço HTTP ou HTTPS válido.")?;
        if !matches!(url.scheme(), "http" | "https")
            || url.host().is_none()
            || !url.username().is_empty()
            || url.password().is_some()
        {
            return Err("Informe um endereço HTTP ou HTTPS sem credenciais.");
        }
        let format = self.format.unwrap_or(match self.mode {
            Some(Mode::Video) => Format::Mp4,
            _ => Format::Mp3,
        });
        if let Some(mode) = self.mode {
            if (mode == Mode::Video) != (format == Format::Mp4) {
                return Err("O formato selecionado não corresponde ao modo do download.");
            }
        }
        if self.playlist
            || self
                .quality
                .as_deref()
                .is_some_and(|quality| quality != "best")
        {
            return Err(
                "Esta versão aceita apenas itens individuais na melhor qualidade disponível.",
            );
        }
        let title = self
            .title
            .map(|title| title.trim().chars().take(160).collect::<String>())
            .filter(|title| !title.is_empty());
        Ok(Download { url, format, title })
    }
}

#[derive(Clone, Copy, Serialize, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum Status {
    Queued,
    Running,
    Done,
    Error,
    Cancelled,
}

impl Status {
    fn active(self) -> bool {
        matches!(self, Self::Queued | Self::Running)
    }
}

#[derive(Clone, Serialize)]
pub struct Job {
    id: Uuid,
    pub status: Status,
    progress: u8,
    title: String,
    filename: Option<String>,
    error: Option<String>,
    created_at: f64,
}

struct Entry {
    job: Job,
    cancelled: watch::Sender<bool>,
}

#[derive(Debug)]
pub enum CancelError {
    Missing,
    Finished,
}

pub struct Downloads {
    entries: Mutex<HashMap<Uuid, Entry>>,
    slot: Semaphore,
    yt_dlp: OsString,
    ffmpeg: Option<OsString>,
}

impl Downloads {
    pub fn new(yt_dlp: OsString, ffmpeg: Option<OsString>) -> Self {
        Self {
            entries: Mutex::new(HashMap::new()),
            slot: Semaphore::new(1),
            yt_dlp,
            ffmpeg,
        }
    }

    pub fn jobs(&self) -> HashMap<Uuid, Job> {
        self.entries
            .lock()
            .expect("downloads mutex poisoned")
            .iter()
            .map(|(id, entry)| (*id, entry.job.clone()))
            .collect()
    }

    pub fn job(&self, id: Uuid) -> Option<Job> {
        self.entries
            .lock()
            .expect("downloads mutex poisoned")
            .get(&id)
            .map(|entry| entry.job.clone())
    }

    pub fn cancel(&self, id: Uuid) -> Result<(), CancelError> {
        let mut entries = self.entries.lock().expect("downloads mutex poisoned");
        let entry = entries.get_mut(&id).ok_or(CancelError::Missing)?;
        if entry.job.status == Status::Cancelled {
            return Ok(());
        }
        if !entry.job.status.active() {
            return Err(CancelError::Finished);
        }
        entry.job.status = Status::Cancelled;
        entry.cancelled.send_replace(true);
        Ok(())
    }

    pub fn enqueue(self: &Arc<Self>, library: Arc<Library>, download: Download) -> Option<Uuid> {
        let id = Uuid::new_v4();
        let (cancelled, receiver) = watch::channel(false);
        let mut entries = self.entries.lock().expect("downloads mutex poisoned");
        if entries
            .values()
            .filter(|entry| entry.job.status.active())
            .count()
            >= MAX_ACTIVE
        {
            return None;
        }
        if entries.len() >= MAX_JOBS {
            let oldest = entries
                .iter()
                .filter(|(_, entry)| !entry.job.status.active())
                .min_by(|(_, left), (_, right)| {
                    left.job.created_at.total_cmp(&right.job.created_at)
                })
                .map(|(id, _)| *id)?;
            entries.remove(&oldest);
        }
        let title = download
            .title
            .clone()
            .unwrap_or_else(|| download.url.host_str().unwrap_or("Download").to_owned());
        entries.insert(
            id,
            Entry {
                job: Job {
                    id,
                    status: Status::Queued,
                    progress: 0,
                    title,
                    filename: None,
                    error: None,
                    created_at: SystemTime::now()
                        .duration_since(UNIX_EPOCH)
                        .unwrap_or_default()
                        .as_secs_f64(),
                },
                cancelled,
            },
        );
        drop(entries);

        let downloads = Arc::clone(self);
        tokio::spawn(async move { downloads.run(library, id, download, receiver).await });
        Some(id)
    }

    async fn run(
        &self,
        library: Arc<Library>,
        id: Uuid,
        download: Download,
        mut cancelled: watch::Receiver<bool>,
    ) {
        let _slot = tokio::select! {
            biased;
            _ = cancelled.wait_for(|value| *value) => return,
            slot = self.slot.acquire() => slot.expect("download slot closed"),
        };
        {
            let mut entries = self.entries.lock().expect("downloads mutex poisoned");
            let Some(entry) = entries.get_mut(&id) else {
                return;
            };
            if entry.job.status != Status::Queued {
                return;
            }
            entry.job.status = Status::Running;
        }

        let result = tokio::select! {
            biased;
            _ = cancelled.wait_for(|value| *value) => return,
            result = self.fetch(&library, &download) => result,
        };
        let mut entries = self.entries.lock().expect("downloads mutex poisoned");
        let Some(entry) = entries.get_mut(&id) else {
            return;
        };
        if entry.job.status != Status::Running {
            return;
        }

        let published = result.and_then(|(stage, title)| {
            let extension = download.format.extension();
            let path = stage.path().join(format!("asset.{extension}"));
            let filename = library
                .publish(&path, id, extension, &title, Some(download.url.as_str()))
                .map_err(|error| format!("Falha ao salvar na biblioteca: {error}"))?;
            Ok((filename, title))
        });
        match published {
            Ok((filename, title)) => {
                entry.job.status = Status::Done;
                entry.job.progress = 100;
                entry.job.filename = Some(filename);
                entry.job.title = title;
            }
            Err(error) => {
                entry.job.status = Status::Error;
                entry.job.error = Some(error);
            }
        }
    }

    async fn fetch(
        &self,
        library: &Library,
        download: &Download,
    ) -> Result<(tempfile::TempDir, String), String> {
        let stage = library.stage().map_err(|error| error.to_string())?;
        let mut command = self.command(download, stage.path());
        let output = tokio::time::timeout(Duration::from_secs(20 * 60), command.output())
            .await
            .map_err(|_| "O download excedeu 20 minutos.".to_owned())?
            .map_err(|error| format!("Não foi possível executar o yt-dlp: {error}"))?;
        if !output.status.success() {
            let stderr = String::from_utf8_lossy(&output.stderr);
            let message = stderr
                .lines()
                .rev()
                .find(|line| !line.trim().is_empty())
                .unwrap_or("O yt-dlp encerrou sem concluir o download.");
            return Err(message.chars().take(500).collect());
        }
        let title = download
            .title
            .clone()
            .or_else(|| {
                String::from_utf8_lossy(&output.stdout)
                    .lines()
                    .rev()
                    .find_map(|line| serde_json::from_str::<String>(line).ok())
            })
            .map(|title| title.chars().take(160).collect())
            .unwrap_or_else(|| "Download".to_owned());
        Ok((stage, title))
    }

    fn command(&self, download: &Download, stage: &Path) -> Command {
        let mut command = Command::new(&self.yt_dlp);
        command
            .kill_on_drop(true)
            .stdin(Stdio::null())
            .args([
                "--ignore-config",
                "--no-playlist",
                "--playlist-items",
                "1",
                "--no-progress",
                "--no-simulate",
                "--print",
                "after_move:%(title)j",
                "--output",
            ])
            .arg(stage.join("asset.%(ext)s"));
        if let Some(ffmpeg) = &self.ffmpeg {
            command.arg("--ffmpeg-location").arg(ffmpeg);
        }
        match download.format {
            Format::Mp3 | Format::M4a => {
                command.args([
                    "--extract-audio",
                    "--audio-format",
                    download.format.extension(),
                    "--audio-quality",
                    "0",
                ]);
            }
            Format::Mp4 => {
                command.args([
                    "--format",
                    "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]",
                    "--merge-output-format",
                    "mp4",
                ]);
            }
        }
        command.arg("--").arg(download.url.as_str());
        command
    }
}
