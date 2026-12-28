use serde_json::{json, Value};
use std::{fs, io::{ErrorKind, Read, Write}, path::Path};

use std::io::{BufRead, BufReader, Seek, SeekFrom};

/// Track committed PCM rows only. A pause, partial line, or finalization marker
/// does not introduce fresh language evidence.
#[derive(Default)]
pub(super) struct AudioProgress {
    offset: u64,
    rows: u64,
    pub(super) end_seconds: f64,
}

impl AudioProgress {
    pub(super) fn refresh(&mut self, path: &Path) -> Result<u64, String> {
        let mut file = fs::File::open(path).map_err(|e| e.to_string())?;
        let len = file.metadata().map_err(|e| e.to_string())?.len();
        if len < self.offset { return Err("Recording timeline was truncated".into()); }
        if len == self.offset { return Ok(self.rows); }
        file.seek(SeekFrom::Start(self.offset)).map_err(|e| e.to_string())?;
        let mut reader = BufReader::new(file.take(len - self.offset));
        let mut line = Vec::new();
        loop {
            line.clear();
            reader.by_ref().take(65_537).read_until(b'\n', &mut line).map_err(|e| e.to_string())?;
            if line.len() > 65_536 { return Err("Invalid recording timeline entry".into()); }
            if line.last() != Some(&b'\n') { break; }
            let row: Value = serde_json::from_slice(&line).map_err(|e| e.to_string())?;
            if row["kind"] == "audio_chunk" {
                self.rows += 1;
                if let Some(end) = row["end_seconds"].as_f64() { self.end_seconds = self.end_seconds.max(end); }
            }
            self.offset += line.len() as u64;
        }
        Ok(self.rows)
    }
}

pub(super) fn unresolved(reason: &str) -> Value {
    json!({"state":"unresolved","reason":reason})
}

pub(super) fn check_result(raw: Value) -> Result<Value, String> {
    let invalid = || "Invalid local language detection result".to_owned();
    match raw["state"].as_str() {
        Some("detected") => {
            let language = raw["language"].as_str().filter(|s| (2..=12).contains(&s.len())
                && s.bytes().all(|ch| ch.is_ascii_lowercase() || ch == b'-')).ok_or_else(invalid)?;
            let probability = |key: &str| raw[key].as_f64().filter(|n| (0.0..=1.0).contains(n)).ok_or_else(invalid);
            let confidence = probability("confidence")?;
            let margin = probability("margin")?;
            let voiced = raw["voiced_seconds"].as_f64().filter(|n| n.is_finite() && *n > 0.0).ok_or_else(invalid)?;
            if confidence < 0.90 || margin < 0.10 { return Ok(unresolved("low_confidence")); }
            Ok(json!({"state":"detected","language":language,"confidence":confidence,"margin":margin,"voiced_seconds":voiced}))
        }
        Some("unresolved") => {
            let reason = raw["reason"].as_str().filter(|s| !s.is_empty() && s.len() <= 64
                && s.bytes().all(|ch| ch.is_ascii_lowercase() || ch == b'_')).ok_or_else(invalid)?;
            Ok(unresolved(reason))
        }
        _ => Err(invalid()),
    }
}

pub(super) fn needs_more_speech(result: &Value) -> bool {
    result["state"] == "unresolved" && matches!(result["reason"].as_str(),
        Some("insufficient_speech" | "low_confidence" | "conflicting_languages"))
}

pub(super) fn read_json(path: &Path) -> Result<Value, String> {
    let mut data = Vec::new();
    fs::File::open(path).and_then(|file| file.take(8193).read_to_end(&mut data)).map_err(|e| e.to_string())?;
    if data.len() > 8192 { return Err("Oversized language detection result".into()); }
    serde_json::from_slice(&data).map_err(|e| e.to_string())
}

pub(super) fn pinned(session: &Path, id: &str) -> Result<Option<Value>, String> {
    let path = session.join("language-detection.json");
    match fs::symlink_metadata(&path) {
        Ok(meta) if meta.is_file() && !meta.file_type().is_symlink() => (),
        Ok(_) => return Err("Invalid saved language decision".into()),
        Err(e) if e.kind() == ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(e.to_string()),
    }
    let record = read_json(&path)?;
    if record["version"] != 1 || record["session_id"] != id {
        return Err("Saved language decision belongs to a different capture or format".into());
    }
    let result = check_result(record["result"].clone())?;
    if result["state"] != "detected" { return Err("Saved language decision is incomplete".into()); }
    Ok(Some(result))
}

pub(super) fn pin(session: &Path, id: &str, result: &Value, worker: &Value) -> Result<Value, String> {
    let result = check_result(result.clone())?;
    if result["state"] != "detected" { return Err("Only a detected language can be saved".into()); }
    let record = json!({"version":1,"session_id":id,"detector":"ambernet","worker_source_id":worker,"result":result});
    let mut temp = tempfile::NamedTempFile::new_in(session).map_err(|e| e.to_string())?;
    temp.write_all(&serde_json::to_vec(&record).map_err(|e| e.to_string())?).map_err(|e| e.to_string())?;
    temp.as_file().sync_all().map_err(|e| e.to_string())?;
    match temp.persist_noclobber(session.join("language-detection.json")) {
        Ok(_) => Ok(result),
        Err(e) if e.error.kind() == ErrorKind::AlreadyExists => pinned(session, id)?.ok_or("Missing saved language decision".into()),
        Err(e) => Err(e.error.to_string()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn result(lang: &str) -> Value {
        json!({"state":"detected","language":lang,"confidence":0.94,"margin":0.68,"voiced_seconds":4.4})
    }
    #[test]
    fn weak_or_malformed_evidence_cannot_be_pinned() {
        let dir = tempfile::tempdir().unwrap();
        for key in ["margin","confidence","voiced_seconds"] {
            let mut r = result("es"); r[key] = json!(0);
            assert!(pin(dir.path(), "capture", &r, &Value::Null).is_err());
        }
        assert!(pinned(dir.path(), "capture").unwrap().is_none());
        assert!(check_result(result("../bad")).is_err());
        assert!(needs_more_speech(&unresolved("insufficient_speech")));
        assert!(!needs_more_speech(&unresolved("runtime_unavailable")));
    }
    #[test]
    fn finalized_metadata_and_torn_rows_do_not_trigger_duplicate_inference() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("timeline.jsonl");
        let mut progress = AudioProgress::default();
        fs::write(&path, b"{\"kind\":\"audio_chunk\"}\n{\"kind\":").unwrap();
        assert_eq!(progress.refresh(&path).unwrap(), 1);
        let mut journal = fs::OpenOptions::new().append(true).open(&path).unwrap();
        journal.write_all(b"\"audio_chunk\"}\n").unwrap();
        assert_eq!(progress.refresh(&path).unwrap(), 2);
        journal.write_all(b"{\"kind\":\"capture_finalized\"}\n").unwrap();
        assert_eq!(progress.refresh(&path).unwrap(), 2);
    }
    #[test]
    fn simultaneous_publishers_return_the_same_language() {
        let dir = tempfile::tempdir().unwrap();
        let gate = std::sync::Barrier::new(2);
        std::thread::scope(|scope| {
            let attempts: Vec<_> = ["de", "ta"].into_iter().map(|lang| {
                let gate = &gate;
                let path = dir.path();
                scope.spawn(move || {
                    gate.wait();
                    pin(path, "capture", &result(lang), &json!("v1")).unwrap()
                })
            }).collect();
            let results: Vec<_> = attempts.into_iter().map(|thread| thread.join().unwrap()).collect();
            assert_eq!(results[0], results[1]);
            assert_eq!(pinned(dir.path(), "capture").unwrap().unwrap(), results[0]);
        });
    }
    #[test]
    fn duplicate_decisions_preserve_the_first_complete_result() {
        let dir = tempfile::tempdir().unwrap();
        let first = pin(dir.path(), "capture", &result("es"), &json!("v1")).unwrap();
        assert_eq!(pin(dir.path(), "capture", &result("ta"), &json!("v2")).unwrap(), first);
        assert_eq!(pinned(dir.path(), "capture").unwrap(), Some(first));
        assert!(pinned(dir.path(), "other").is_err());
    }
}
