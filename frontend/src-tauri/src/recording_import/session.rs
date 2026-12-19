use anyhow::{bail, ensure, Result};
use serde_json::json;
use sha2::{Digest, Sha256};
use std::{
    fs::{self, File},
    io::{BufWriter, Read, Write},
    path::{Path, PathBuf},
};

const RATE: u64 = 16_000;

/// Keep incomplete imports outside recordings so recovery and retention never
/// see a partial call. The original path is never persisted or used for playback.
pub(super) fn stage(
    root: &Path,
    source: &Path,
    decode: impl FnOnce(&Path, &Path) -> Result<u64, String>,
) -> Result<PathBuf> {
    let recordings = root.join("recordings");
    fs::create_dir_all(&recordings)?;
    let staging = tempfile::Builder::new().prefix(".import-").tempdir_in(root)?;
    let dir = staging.path();
    let id = uuid::Uuid::new_v4().to_string();
    let destination = recordings.join(&id);
    let title: String = source.file_stem().and_then(|s| s.to_str()).unwrap_or("")
        .trim().chars().take(200).collect();
    let audio = dir.join("audio.wav");
    let count = decode(source, &audio).map_err(anyhow::Error::msg)?;
    ensure!(count > 0 && count <= RATE * 8 * 3600, "Choose a nonempty recording up to eight hours long.");
    let duration = count as f64 / RATE as f64;
    let created = chrono::Utc::now().to_rfc3339();
    let journal_hash = write_track(dir, &audio, count)?;
    let session = json!({
        "schema_version":1, "session_id":id, "meeting_name":title, "created_at":created,
        "source":"import", "format":"pcm_s16le_mono_wav", "chunk_target_seconds":1,
        "timeline_clock":"monotonic_capture_seconds", "devices":{"system":"Imported recording","microphone":null}
    });
    let metadata = json!({"status":"completed", "meeting_name":title, "duration_seconds":duration,
        "audio_file":"audio.wav", "completed_at":created, "sample_rate":RATE});
    // The decoded WAV already is the single aligned track and the playback mix.
    let verification = json!({
        "schema_version":1, "verified":true, "duration_seconds":duration,
        "tracks":{"system":destination.join("audio.wav")}, "audio_file":destination.join("audio.wav"),
        "source_chunks_retained":true, "source_journal_sha256":journal_hash,
        "gaps":[], "dropped_samples":0, "ignored_incomplete_journal_bytes":0
    });
    for (name, value) in [("session.json", session), ("metadata.json", metadata),
                          ("recovery-verified.json", verification)] {
        let file = File::create(dir.join(name))?;
        serde_json::to_writer(&file, &value)?;
        file.sync_all()?;
    }
    fs::rename(dir, &destination)?;
    Ok(destination)
}

/// Use the same one-second PCM chunks as durable_capture. Never send file
/// audio through its real-time queue, which can drop samples under load.
fn write_track(dir: &Path, audio: &Path, count: u64) -> Result<String> {
    let mut input = File::open(audio)?;
    ensure!(input.metadata()?.len() == 44 + 2 * count, "Incomplete decoded audio.");
    let mut wav = vec![0; 44 + 2 * RATE as usize];
    input.read_exact(&mut wav[..44])?;
    let path = dir.join("timeline.jsonl");
    let mut journal = BufWriter::new(File::create(&path)?);
    fs::create_dir_all(dir.join("tracks/system"))?;
    for sequence in 0..count.div_ceil(RATE) {
        let start = sequence * RATE;
        let samples = (count - start).min(RATE);
        let size = (samples * 2) as u32;
        wav.truncate(44 + size as usize);
        wav[4..8].copy_from_slice(&(36 + size).to_le_bytes());
        wav[40..44].copy_from_slice(&size.to_le_bytes());
        input.read_exact(&mut wav[44..])?;
        let relative = format!("tracks/system/{sequence:08}.wav");
        let target = dir.join(&relative);
        fs::write(&target, &wav)?;
        if fs::read(&target)? != wav {
            bail!("Could not verify saved audio.");
        }
        let row = json!({
            "kind":"audio_chunk", "track":"system", "file":relative, "sequence":sequence,
            "sample_rate":RATE, "sample_count":samples, "start_sample":start, "end_sample":start+samples,
            "start_seconds":sequence, "end_seconds":(start+samples) as f64 / RATE as f64,
            "sha256":format!("{:x}",Sha256::digest(&wav))
        });
        writeln!(journal, "{row}")?;
    }
    writeln!(journal, "{}", json!({"kind":"capture_stopped","at_seconds":count as f64 / RATE as f64}))?;
    writeln!(journal, "{}", json!({"kind":"capture_finalized","tracks":["system"],"dropped_samples":0,"dropped_events":0}))?;
    journal.flush()?;
    journal.get_ref().sync_all()?;
    Ok(format!("{:x}", Sha256::digest(fs::read(path)?)))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::Value;

    #[test]
    fn imported_audio_round_trips_through_recovery_including_partial_second() {
        let root = tempfile::tempdir().unwrap();
        let source = root.path().join("बातचीत 01.wav");
        let mut data = b"RIFF\0\0\0\0WAVEfmt \x10\0\0\0\x01\0\x01\0\x80\x3e\0\0\0\x7d\0\0\x02\0\x10\0data\0\0\0\0".to_vec();
        let samples = 20_000u32;
        data[4..8].copy_from_slice(&(36 + 2 * samples).to_le_bytes());
        data[40..44].copy_from_slice(&(2 * samples).to_le_bytes());
        for n in 0..samples {
            data.extend_from_slice(&(n as i16).to_le_bytes());
        }
        fs::write(&source, &data).unwrap();
        let dir = stage(root.path(), &source, crate::recording_decoder::decode_recording).unwrap();
        assert_eq!(fs::read(&source).unwrap(), data);
        let session: Value = serde_json::from_slice(&fs::read(dir.join("session.json")).unwrap()).unwrap();
        assert_eq!(session["meeting_name"], "बातचीत 01");
        assert_eq!(session["session_id"], dir.file_name().unwrap().to_str().unwrap());
        let before: Value = serde_json::from_slice(&fs::read(dir.join("recovery-verified.json")).unwrap()).unwrap();
        assert_eq!(before["duration_seconds"], 1.25);
        let recovered = crate::audio::durable_capture::recover_capture(&dir).unwrap();
        assert_eq!(before["source_journal_sha256"], recovered["source_journal_sha256"]);
        assert_eq!(recovered["duration_seconds"], 1.25);
        assert!(recovered["tracks"]["system"].is_string());
        assert!(recovered["tracks"]["microphone"].is_null());
        fs::write(dir.join("tracks/system/00000001.wav"), b"corrupt").unwrap();
        assert!(crate::audio::durable_capture::recover_capture(&dir).is_err());
    }

    #[test]
    fn failed_decode_or_incomplete_pcm_leaves_no_recording() {
        let root = tempfile::tempdir().unwrap();
        for result in [Err("unreadable".to_string()), Ok(0), Ok(32), Ok(RATE * 28800 + 1)] {
            assert!(stage(root.path(), Path::new("bad.wav"), |_, out| {
                fs::write(out, b"partial").unwrap();
                result
            }).is_err());
            assert_eq!(fs::read_dir(root.path()).unwrap().count(), 1);
            assert_eq!(fs::read_dir(root.path().join("recordings")).unwrap().count(), 0);
        }
    }
}
