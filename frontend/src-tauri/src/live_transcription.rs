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

#[tauri::command]
pub fn get_local_live_progress(job_id: String, stream_id: String) -> Result<Option<Value>, String> {
    valid_id(&job_id)?;
    let path = data_root()?.join("jobs").join(&job_id).join("live-progress.json");
    if !path.is_file() { return Ok(None); }
    let bytes = std::fs::read(path).map_err(|e| e.to_string())?;
    let progress: Value = serde_json::from_slice(&bytes).map_err(|e| e.to_string())?;
    let mut status = json!({"profile":"nemotron-20","job_id":job_id,"state":"running",
        "stream_id":stream_id,"segments_revision":progress["segments_revision"]});
    apply_live_progress(&mut status, &progress);
    let valid = status["live_partials"].is_array();
    Ok(valid.then_some(status))
}

/// Only the live view consumes provisional text. Never merge a previous
/// process's unfinished words into a restarted job or a durable workspace.
fn apply_live_progress(status: &mut Value, progress: &Value) {
    if status["profile"] != "nemotron-20" || status["stream_id"].as_str().is_none()
        || status["stream_id"] != progress["stream_id"] || status["job_id"] != progress["job_id"]
        || status["segments_revision"] != progress["segments_revision"]
        || status["checkpoint_state"].is_string() || status["state"] != "running" { return; }
    let Some(live) = progress["live_partials"].as_array() else { return; };
    if live.len() > 2 || live.iter().any(|line|
        line["provisional"] != true || !matches!(line["source_track"].as_str(), Some("microphone" | "system"))
        || !line["text"].is_string() || !line["id"].is_string()) { return; }
    status["live_partials"] = progress["live_partials"].clone();
    for key in ["processed_audio_seconds", "available_audio_seconds", "backlog_seconds"] {
        if progress[key].as_f64().is_some_and(|n| n >= 0.) { status[key] = progress[key].clone(); }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn partials_only_follow_their_running_job_generation_and_revision() {
        let mut status = json!({"profile":"nemotron-20","state":"running","stream_id":"run",
            "job_id":"job","segments_revision":3,"segments":[]});
        let progress = json!({"job_id":"job","stream_id":"run","segments_revision":3,
            "live_partials":[{"id":"job-system-0","provisional":true,"text":"draft","source_track":"system"}],
            "processed_audio_seconds":4, "backlog_seconds":1});
        for (key, bad) in [("stream_id",json!("other")), ("job_id",json!("other")),
                            ("segments_revision",json!(2)), ("state",json!("failed")),
                            ("checkpoint_state",json!("complete")), ("profile",json!("trelis-auto"))] {
            let mut copy = status.clone();
            copy[key] = bad;
            apply_live_progress(&mut copy, &progress);
            assert!(copy.get("live_partials").is_none());
        }
        apply_live_progress(&mut status, &progress);
        assert_eq!(status["live_partials"][0]["text"], "draft");
        assert_eq!(status["processed_audio_seconds"], 4);
        assert_eq!(status["segments"], json!([]));
    }
}
