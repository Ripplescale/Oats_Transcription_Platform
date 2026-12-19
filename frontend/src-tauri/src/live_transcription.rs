//! Fast read-only view of unfinished words. The durable transcript, imports
//! and separate saved versions keep using the existing checkpoint format.
use serde_json::{json, Value};
use crate::local_workspace::{data_root, valid_id};

pub(crate) fn streaming_speech_installed() -> bool {
    crate::local_transcription::get_local_stt_profiles().is_ok_and(|profiles| {
        profiles.iter().any(|p| p["id"] == "nemotron-20" && p["streaming_language_modes"]
            .as_array().is_some_and(|langs| langs.iter().any(|lang| lang == "english")))
    })
}

fn read_progress(job_id: &str) -> Result<Option<Value>, String> {
    valid_id(job_id)?;
    let path = data_root()?.join("jobs").join(job_id).join("live-progress.json");
    if !path.is_file() { return Ok(None); }
    let bytes = std::fs::read(path).map_err(|e| e.to_string())?;
    let progress: Value = serde_json::from_slice(&bytes).map_err(|e| e.to_string())?;
    Ok(Some(progress))
}

#[tauri::command]
pub fn get_local_live_progress(job_id: String, stream_id: String) -> Result<Option<Value>, String> {
    let Some(progress) = read_progress(&job_id)? else { return Ok(None); };
    let mut status = json!({"profile":"nemotron-20","job_id":job_id,"state":"running",
        "stream_id":stream_id,"segments_revision":progress["segments_revision"]});
    crate::live_projection::apply_live_progress(&mut status, &progress);
    let valid = status["live_partials"].is_array();
    Ok(valid.then_some(status))
}

#[tauri::command]
pub async fn get_local_live_status(job_id: String, known_stream: Option<String>,
                                   known_revision: Option<u64>) -> Result<Value, String> {
    tokio::task::spawn_blocking(move || {
        let mut status = crate::local_transcription::get_local_transcription_status(job_id.clone())?;
        if status["state"] == "running" {
            // When one person finishes, keep the other person's unfinished
            // words on screen through the durable checkpoint refresh.
            if let Ok(Some(progress)) = read_progress(&job_id) {
                crate::live_projection::apply_live_progress(&mut status, &progress);
            }
        }
        Ok(crate::live_projection::for_display(status, known_stream.as_deref(), known_revision))
    }).await.map_err(|error| error.to_string())?
}
