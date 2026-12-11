use std::{
    fs,
    path::{Path, PathBuf},
    sync::Mutex,
};

use rusqlite::{params, Connection};
use serde::Serialize;
use uuid::Uuid;

pub type StorageError = Box<dyn std::error::Error + Send + Sync>;

pub struct Library {
    db: Mutex<Connection>,
    pub downloads: PathBuf,
    work: PathBuf,
}

#[derive(Serialize)]
pub struct Track {
    video_id: String,
    title: String,
    file_path: String,
    playback_url: String,
    created_at: String,
    url: Option<String>,
    favorite: bool,
}

impl Library {
    pub fn open(data: &Path) -> Result<Self, StorageError> {
        let downloads = data.join("downloads");
        let work = data.join("work");
        fs::create_dir_all(&downloads)?;
        fs::create_dir_all(&work)?;
        let db = Connection::open(data.join("library.sqlite3"))?;
        db.execute_batch(
            "CREATE TABLE IF NOT EXISTS tracks (
                video_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                filename TEXT NOT NULL UNIQUE,
                url TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                favorite INTEGER NOT NULL DEFAULT 0
            );",
        )?;
        Ok(Self {
            db: Mutex::new(db),
            downloads,
            work,
        })
    }

    pub fn stage(&self) -> std::io::Result<tempfile::TempDir> {
        tempfile::tempdir_in(&self.work)
    }

    pub fn publish(
        &self,
        path: &Path,
        id: Uuid,
        extension: &str,
        title: &str,
        url: Option<&str>,
    ) -> Result<String, StorageError> {
        let metadata = fs::metadata(path)?;
        if !metadata.is_file() || metadata.len() == 0 {
            return Err("O arquivo de mídia está vazio ou inválido".into());
        }

        let filename = format!("{id}.{extension}");
        let target = self.downloads.join(&filename);
        fs::rename(path, &target)?;
        let result = self.db.lock().expect("SQLite mutex poisoned").execute(
            "INSERT INTO tracks (video_id, title, filename, url) VALUES (?1, ?2, ?3, ?4)",
            params![id.to_string(), title, filename, url],
        );
        if let Err(error) = result {
            let _ = fs::remove_file(target);
            return Err(error.into());
        }
        Ok(filename)
    }

    pub fn tracks(&self, favorites_only: bool) -> rusqlite::Result<Vec<Track>> {
        let db = self.db.lock().expect("SQLite mutex poisoned");
        let mut stmt = db.prepare(
            "SELECT video_id, title, filename, created_at, url, favorite FROM tracks
             WHERE NOT ?1 OR favorite = 1 ORDER BY created_at DESC, rowid DESC",
        )?;
        let tracks = stmt.query_map([favorites_only], |row| {
            let filename: String = row.get(2)?;
            Ok(Track {
                video_id: row.get(0)?,
                title: row.get(1)?,
                playback_url: format!("/downloads/{filename}"),
                file_path: filename,
                created_at: row.get(3)?,
                url: row.get(4)?,
                favorite: row.get(5)?,
            })
        })?;
        tracks.collect()
    }

    pub fn set_favorite(&self, id: Uuid, favorite: bool) -> rusqlite::Result<bool> {
        let changed = self.db.lock().expect("SQLite mutex poisoned").execute(
            "UPDATE tracks SET favorite = ?1 WHERE video_id = ?2",
            params![favorite, id.to_string()],
        )?;
        Ok(changed != 0)
    }
}
