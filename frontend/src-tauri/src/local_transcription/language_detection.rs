//! Detect a single language for an ordinary job, or monitor committed audio
//! for confirmed changes throughout a live Auto recording.
use super::{capture_ready_for_final, capture_session, config_path, data_root, path_key, read,
    worker_policy, WorkerKind, WorkerProcess, CHILDREN, DELETING_SESSIONS, RETENTION_BUSY};
use once_cell::sync::Lazy;
use serde_json::Value;
use std::{collections::HashMap, fs, path::{Path, PathBuf}, process::{Command, Stdio},
    sync::{Arc, Condvar, Mutex, atomic::{AtomicBool, Ordering}}, time::{Duration, Instant}};

mod decision;
pub(super) mod background;
mod observation;
use decision::{check_result, needs_more_speech, pin, pinned, read_json, unresolved, AudioProgress};

type Outcome = Result<Value, String>;

#[derive(Default)]
struct Detection {
    cancelled: AtomicBool,
    result: Mutex<Option<Outcome>>,
    done: Condvar,
}

static ACTIVE: Lazy<Mutex<HashMap<String, Arc<Detection>>>> = Lazy::new(|| Mutex::new(HashMap::new()));

pub(super) fn shutdown() {
    let _ = background::configure(false);
    if let Ok(active) = ACTIVE.lock() {
        for job in active.values() { job.cancelled.store(true, Ordering::Release); }
    }
}

pub(super) fn busy() -> bool {
    background::busy() || ACTIVE.lock().map(|pending| !pending.is_empty()).unwrap_or(true)
}

// The caller holds its session-removal reservation, so no new detector can join.
pub(super) fn cancel_for_removal(keys: &[String]) -> Result<(), String> {
    background::cancel_for_removal(keys)?;
    let active = ACTIVE.lock().map_err(|e| e.to_string())?;
    let pending: Vec<_> = keys.iter().filter_map(|key| active.get(key).cloned()).collect();
    drop(active);
    for job in &pending { job.cancelled.store(true, Ordering::Release); }
    for job in pending {
        let result = job.result.lock().map_err(|e| e.to_string())?;
        let (_result, timed) = job.done.wait_timeout_while(result, Duration::from_secs(10), |value| value.is_none())
            .map_err(|e| e.to_string())?;
        if timed.timed_out() { return Err("Language detection is still stopping. Try removing the recording again.".into()); }
    }
    Ok(())
}

pub(super) fn detect(directory: &str) -> Outcome {
    let _update = crate::updates::start_lease()?;
    let (session, metadata) = capture_session(directory)?;
    let id = metadata["session_id"].as_str().ok_or("Capture session ID is missing")?;
    let key = path_key(directory);
    let (job, owner) = {
        // Serialize admission with source compaction and session removal, then release all
        // recorder/job locks before waiting for speech or running the detector.
        let _children = CHILDREN.lock().map_err(|e| e.to_string())?;
        let deleting = DELETING_SESSIONS.lock().map_err(|e| e.to_string())?;
        if deleting.contains(&key) || session.join("source-audio-deleted.json").exists() {
            return Ok(unresolved("cancelled"));
        }
        if let Some(value) = pinned(&session, id)? { return Ok(value); }
        let mut active = ACTIVE.lock().map_err(|e| e.to_string())?;
        if let Some(job) = active.get(&key) { (job.clone(), false) }
        else {
            let job = Arc::new(Detection::default());
            active.insert(key.clone(), job.clone());
            (job, true)
        }
    };
    if !owner {
        let current = job.result.lock().map_err(|e| e.to_string())?;
        let done = job.done.wait_while(current, |value| value.is_none()).map_err(|e| e.to_string())?;
        return done.as_ref().expect("condition variable result").clone();
    }
    super::prioritize_user_work();
    let result = std::panic::catch_unwind(|| resolve(&session, id, &job.cancelled))
        .unwrap_or_else(|_| Err("The local language detector stopped unexpectedly.".into()));
    *job.result.lock().map_err(|e| e.to_string())? = Some(result.clone());
    job.done.notify_all();
    ACTIVE.lock().map_err(|e| e.to_string())?.remove(&key);
    result
}

struct DetectorRuntime {
    directory: tempfile::TempDir,
    python: PathBuf,
    entry: PathBuf,
    config_path: PathBuf,
    worker_id: Value,
}

impl DetectorRuntime {
    fn snapshot(current: &Path, assets: Value) -> Result<Self, String> {
        let directory = tempfile::Builder::new().prefix("oats-language-").tempdir().map_err(|e| e.to_string())?;
        let snapshot = crate::bundled_asr_runtime::candidate_config(directory.path(), current)?;
        let mut config = read(&snapshot)?;
        config["language_detection"] = assets;
        let python = PathBuf::from(config["language_detection"]["python_executable"].as_str().ok_or("Missing detector Python")?);
        let entry = Path::new(config["worker_script"].as_str().ok_or("Missing bundled worker")?)
            .with_file_name("sttbench").join("recording_language.py");
        let config_path = directory.path().join("language-runtime.json");
        fs::write(&config_path, serde_json::to_vec(&config).map_err(|e| e.to_string())?).map_err(|e| e.to_string())?;
        Ok(Self { directory, python, entry, config_path, worker_id: config["worker_source_id"].clone() })
    }

    fn command(&self) -> Result<Command, String> {
        let mut command = Command::new(&self.python);
        command.arg("-B").arg(&self.entry).arg("--config").arg(&self.config_path)
            .current_dir(self.entry.parent().ok_or("Missing detector directory")?)
            .env("HF_HUB_OFFLINE", "1").env("TRANSFORMERS_OFFLINE", "1").env("HF_HUB_DISABLE_TELEMETRY", "1");
        #[cfg(windows)] {
            use std::os::windows::process::CommandExt;
            command.creation_flags(worker_policy::windows_creation_flags(WorkerKind::Speaker));
        }
        Ok(command)
    }
}

fn resolve(session: &Path, id: &str, cancelled: &AtomicBool) -> Outcome {
    let root = data_root()?;
    let current = config_path()?;
    let config = match read(&current) { Ok(value) => value, Err(_) => return Ok(unresolved("runtime_unavailable")) };
    let assets = match crate::language_id_assets::config(&root, &config) {
        Ok(value) => value,
        Err(detail) => {
            log::debug!("Local language detection setup is unavailable: {detail}");
            return Ok(unresolved("assets_missing"));
        }
    };
    while RETENTION_BUSY.load(Ordering::Acquire) {
        if cancelled.load(Ordering::Acquire) { return Ok(unresolved("cancelled")); }
        std::thread::sleep(Duration::from_millis(150));
    }
    if cancelled.load(Ordering::Acquire) { return Ok(unresolved("cancelled")); }
    if session.join(crate::audio::source_archive::ARCHIVE_NAME).is_file() {
        crate::audio::source_archive::restore(session).map_err(|e| e.to_string())?;
    }
    let runtime = DetectorRuntime::snapshot(&current, assets)?;
    let output = runtime.directory.path().join("result.json");
    let timeline = session.join("timeline.jsonl");
    let mut progress = AudioProgress::default();
    let mut previous: Option<(u64, Value)> = None;
    let mut backoff = Duration::from_secs(3);
    let mut next_probe = Instant::now();
    loop {
        if cancelled.load(Ordering::Acquire) { return Ok(unresolved("cancelled")); }
        let active = crate::audio::recording_commands::get_active_capture()?;
        // stop_recording moves the manager out while the durable writer finishes.
        let live = active.as_ref().map_or_else(crate::audio::recording_commands::capture_in_progress,
            |capture| capture.session_id == id);
        let finalized = !live && capture_ready_for_final(session)?;
        if !live && !finalized { return Ok(unresolved("capture_needs_recovery")); }
        let rows = progress.refresh(&timeline)?;
        let new_audio = previous.as_ref().map_or(true, |(last, _)| *last != rows);
        if finalized && !new_audio {
            if let Some((_, response)) = previous { return Ok(response); }
        }
        if finalized || (rows > 0 && new_audio && Instant::now() >= next_probe) {
            let response = probe(&runtime, session, &output, cancelled)?;
            if cancelled.load(Ordering::Acquire) { return Ok(unresolved("cancelled")); }
            if response["state"] == "detected" { return pin(session, id, &response, &runtime.worker_id); }
            if finalized || !needs_more_speech(&response) { return Ok(response); }
            previous = Some((rows, response));
            next_probe = Instant::now() + backoff;
            backoff = (backoff * 2).min(Duration::from_secs(12));
        }
        std::thread::sleep(Duration::from_millis(300));
    }
}

fn probe(runtime: &DetectorRuntime, session: &Path, output: &Path, cancelled: &AtomicBool) -> Outcome {
    let mut command = runtime.command()?;
    command.arg("--session").arg(session).stdin(Stdio::null())
        .stdout(fs::File::create(output).map_err(|e| e.to_string())?).stderr(Stdio::null());
    let mut child = WorkerProcess::spawn(&mut command).map_err(|e| format!("Could not start the local language detector: {e}"))?;
    let started = Instant::now();
    loop {
        if let Some(status) = child.try_wait().map_err(|e| e.to_string())? {
            if status.success() { return check_result(read_json(output)?); }
            return Ok(unresolved("runtime_unavailable"));
        }
        if cancelled.load(Ordering::Acquire) || started.elapsed() >= Duration::from_secs(60) {
            child.kill().map_err(|e| e.to_string())?;
            let deadline = Instant::now() + Duration::from_secs(5);
            while child.try_wait().map_err(|e| e.to_string())?.is_none() {
                if Instant::now() >= deadline { return Err("The local language detector is still exiting.".into()); }
                std::thread::sleep(Duration::from_millis(50));
            }
            return Ok(unresolved(if cancelled.load(Ordering::Acquire) { "cancelled" } else { "timeout" }));
        }
        std::thread::sleep(Duration::from_millis(100));
    }
}
