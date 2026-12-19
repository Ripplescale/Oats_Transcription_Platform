//! Import into the normal saved-audio workflow, without opening either capture device.
use crate::{local_workspace::data_root, recording_decoder::{decode_recording, EXTENSIONS}, state::AppState};
use serde_json::{json, Value};
use std::path::Path;
use tauri_plugin_dialog::DialogExt;

mod session;

#[tauri::command]
pub async fn choose_recording_file(window: tauri::Window) -> Result<Option<String>, String> {
    if window.label() != "main" {
        return Err("Open Home to import a recording.".into());
    }
    tokio::task::spawn_blocking(move || {
        window.dialog().file().add_filter("Recording", EXTENSIONS)
            .blocking_pick_file().map(|path| path.to_string())
    }).await.map_err(|e| e.to_string())
}

#[tauri::command]
pub async fn import_recording_file(
    window: tauri::Window,
    state: tauri::State<'_, AppState>,
    path: String,
) -> Result<Value, String> {
    if window.label() != "main" || crate::audio::recording_commands::capture_in_progress() {
        return Err("Finish recording and open Home to import a file.".into());
    }
    let _lease = crate::updates::start_lease()?;
    let root = data_root()?;
    let directory = tokio::task::spawn_blocking(move || {
        let source = Path::new(&path);
        if !source.is_absolute() {
            return Err("Choose a recording saved on this computer.".to_string());
        }
        session::stage(&root, source, decode_recording).map_err(|e| format!("Could not import the recording. {e:#}"))
    }).await.map_err(|e| e.to_string())??;
    let session_dir = directory.to_string_lossy().into_owned();
    let meeting = crate::local_transcription::ensure_capture_meeting(state, session_dir.clone())
        .await.map_err(|e| format!("Audio saved. Open Saved audio recovery on Home to finish linking the note. {e}"))?;
    Ok(json!({
        "capture": { "session_id": directory.file_name().and_then(|s| s.to_str()), "session_dir": session_dir },
        "meeting_id": meeting["meeting_id"], "title": meeting["title"]
    }))
}
