//! Compact the web view's copy only. Database imports always read the full checkpoint.
use serde_json::Value;

pub fn for_display(mut status: Value, known_stream: Option<&str>, known_revision: Option<u64>) -> Value {
    if status["profile"] != "nemotron-20" || status["stream_id"].as_str().is_none() {
        return status;
    }
    let same = status["stream_id"].as_str() == known_stream && known_revision.is_some()
        && status["segments_revision"].as_u64() == known_revision;
    if let Some(fields) = status.as_object_mut() {
        fields.remove("identity");
        fields.remove("superseded_segments");
        if same {
            // A full poll can refresh job state without retransmitting every
            // minute of a long conversation to JavaScript.
            fields.remove("segments");
        } else if let Some(rows) = fields.get_mut("segments").and_then(Value::as_array_mut) {
            for row in rows.iter_mut().filter_map(Value::as_object_mut) {
                row.remove("recognition");
                if let Some(original) = row.get_mut("recognition_original").and_then(Value::as_object_mut) {
                    original.retain(|name, _| name == "text");
                }
                if let Some(audio) = row.get_mut("audio_provenance").and_then(Value::as_object_mut) {
                    audio.remove("source_chunks");
                }
            }
        }
    }
    status
}

/// Only the live view consumes provisional text. Never merge a previous
/// process's unfinished words into a restarted job or a durable workspace.
pub fn apply_live_progress(status: &mut Value, progress: &Value) {
    if status["profile"] != "nemotron-20" || status["stream_id"].as_str().is_none()
        || status["stream_id"] != progress["stream_id"] || status["job_id"] != progress["job_id"]
        || !status["job_id"].is_string() || !status["segments_revision"].is_u64()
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
    use serde_json::json;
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

    #[test]
    fn only_the_view_skips_unchanged_segments() {
        let status = json!({"profile":"nemotron-20", "stream_id":"call1", "segments_revision":3,
            "identity":{"runtime":"private"}, "superseded_segments":[{}],
            "segments":[{"text":"one", "recognition":{"large":true},
                "recognition_original":{"text":"one", "timing":{}},
                "audio_provenance":{"source_chunks":[1,2], "volume_gate":{"decision":"omit"}}}]});
        assert!(for_display(status.clone(), Some("call1"), Some(3)).get("segments").is_none());
        for (stream,rev) in [(None,None), (Some("new"),Some(3)), (Some("call1"),Some(2))] {
            let thin = for_display(status.clone(), stream, rev);
            assert_eq!(thin["segments"][0]["text"], "one");
            assert_eq!(thin["segments"][0]["recognition_original"],json!({"text":"one"}));
            assert_eq!(thin["segments"][0]["audio_provenance"],json!({"volume_gate":{"decision":"omit"}}));
            assert!(thin["segments"][0].get("recognition").is_none());
            assert!(thin.get("identity").is_none());
        }
        assert_eq!(status["segments"][0]["audio_provenance"]["source_chunks"], json!([1,2]));
    }
}
