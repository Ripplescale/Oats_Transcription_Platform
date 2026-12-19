//! One idle Windows worker that loads Trelis and can become the first meeting job.
use super::{read, worker_command, WorkerKind, WorkerProcess};
use serde_json::{json, Value};
use std::{fs, path::{Path, PathBuf}, process::Stdio, sync::{atomic::{AtomicBool, Ordering}, Mutex}};

static IDLE: Mutex<Option<PrewarmedWorker>> = Mutex::new(None);
static CLOSING: AtomicBool = AtomicBool::new(false);

pub(super) struct Startup {
    pub(super) config: Value,
    config_path: PathBuf,
    directory: tempfile::TempDir,
}

struct PrewarmedWorker {
    started: std::time::Instant,
    child: WorkerProcess,
    config: Value,
    handoff_path: PathBuf,
}

fn supports(config: &Value) -> bool {
    let trelis = &config["models"]["trelis"];
    let Some(device) = trelis["device"].as_str() else { return false; };
    let device = device.to_ascii_uppercase();
    let gpu = device == "GPU" || device.strip_prefix("GPU.").is_some_and(|index|
        !index.is_empty() && index.bytes().all(|digit| digit.is_ascii_digit()));
    trelis["backend"] == "openvino" && gpu && matches!(trelis.get("reuse_model"), None | Some(Value::Bool(true)))
}

fn matches_runtime(startup: &Value, job: &Value) -> bool {
    // Each job owns a separate copy of the same release worker and registry.
    // The release ID authenticates the version independently of those paths.
    startup["worker_source_id"].as_str().is_some()
        && startup["worker_source_id"] == job["worker_source_id"]
        && startup["python_executable"] == job["python_executable"]
        && startup["models"]["trelis"] == job["models"]["trelis"]
}

impl Startup {
    pub(super) fn prepare(current_config: &Path) -> Result<Option<Self>, String> {
        if !current_config.is_file() || !supports(&read(current_config)?)
            || crate::live_transcription::streaming_speech_installed() {
            return Ok(None);
        }
        let parent = current_config.parent().ok_or("Missing local ASR directory")?;
        let directory = tempfile::Builder::new().prefix(".meeting-prewarm-")
            .tempdir_in(parent).map_err(|error| error.to_string())?;
        let config_path = crate::bundled_asr_runtime::candidate_config(directory.path(), current_config)?;
        let config = read(&config_path)?;
        if !supports(&config) { return Ok(None); }
        Ok(Some(Self { config, config_path, directory }))
    }

    pub(super) fn spawn(self) -> Result<(), String> {
        let mut idle = IDLE.lock().map_err(|error| error.to_string())?;
        if idle.is_some() || CLOSING.load(Ordering::Acquire) { return Ok(()); }
        let handoff_path = self.directory.path().join("handoff.json");
        let mut command = worker_command(WorkerKind::Transcription, &self.config, &self.config_path, Some("trelis"))?;
        command.arg("--prewarm-and-wait").arg(&handoff_path)
            .stdout(Stdio::null()).stderr(Stdio::null());
        let mut child = WorkerProcess::spawn(&mut command).map_err(|error| error.to_string())?;
        child.keep_startup_directory(self.directory);
        *idle = Some(PrewarmedWorker { child, config: self.config, handoff_path, started: std::time::Instant::now() });
        Ok(())
    }
}

pub(super) fn pending() -> bool {
    let Ok(mut idle) = IDLE.lock() else { return false; };
    if idle.as_mut().is_some_and(|worker| !matches!(worker.child.try_wait(), Ok(None))) {
        idle.take();
    }
    idle.is_some()
}

// The handoff takes this same slot. An adopted meeting can never be evicted.
pub(super) fn expire(limit: std::time::Duration) {
    if let Ok(mut idle) = IDLE.lock() {
        if idle.as_ref().is_some_and(|worker| worker.started.elapsed() >= limit) {
            idle.take();
        }
    }
}

pub(super) fn release() {
    if let Ok(mut idle) = IDLE.lock() { idle.take(); }
}

pub(super) fn shutdown() {
    CLOSING.store(true, Ordering::Release);
    release();
}

pub(super) fn take_for_job(model: Option<&str>, config: &Value, config_path: &Path, request_path: &Path) -> Option<WorkerProcess> {
    let mut worker = IDLE.lock().ok()?.take()?;
    if model != Some("trelis") || !matches_runtime(&worker.config, config)
        || !matches!(worker.child.try_wait(), Ok(None)) {
        return None;
    }
    let temporary = worker.handoff_path.with_extension("tmp");
    let handoff = json!({"config": config_path, "request": request_path});
    let result = fs::write(&temporary, handoff.to_string())
        .and_then(|()| fs::rename(&temporary, &worker.handoff_path));
    if let Err(error) = result {
        log::debug!("Could not hand off the preloaded meeting model: {error}");
        return None;
    }
    Some(worker.child)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn requires_a_reusable_openvino_gpu_model() {
        let openvino_gpu = json!({"models": {"trelis": {"backend": "openvino", "device": "GPU.0"}}});
        assert!(supports(&openvino_gpu));
        for (key, value) in [("device", json!("CPU")), ("backend", json!("transformers")), ("reuse_model", json!(false))] {
            let mut unsupported = openvino_gpu.clone();
            unsupported["models"]["trelis"][key] = value;
            assert!(!supports(&unsupported));
        }
    }

    #[test]
    fn handoff_requires_the_same_release_python_and_trelis_runtime() {
        let startup = json!({"worker_source_id": "release-a", "python_executable": "python-a",
            "worker_script": "startup-worker", "registry_path": "startup-registry",
            "models": {"trelis": {"device": "GPU"}}});
        let mut job = startup.clone();
        job["worker_script"] = json!("job-worker");
        job["registry_path"] = json!("job-registry");
        assert!(matches_runtime(&startup, &job));
        for (key, value) in [("worker_source_id", json!("old-release")), ("python_executable", json!("python-b")), ("models", json!({}))] {
            let mut changed = job.clone();
            changed[key] = value;
            assert!(!matches_runtime(&startup, &changed));
        }
    }

    #[test]
    fn handoff_transfers_the_original_process_and_leaves_mismatches_for_cold_launch() {
        use std::{os::windows::process::CommandExt, process::Command};

        let directory = tempfile::tempdir().unwrap();
        let config_path = directory.path().join("runtime-snapshot.json");
        let request_path = directory.path().join("meeting request.json");
        let handoff_path = directory.path().join("handoff.json");
        let config = json!({"worker_source_id": "current-release", "python_executable": "python",
            "models": {"trelis": {"backend": "openvino", "device": "GPU"}}});

        let register = || {
            let mut command = Command::new("powershell.exe");
            command.args(["-NoProfile", "-NonInteractive", "-Command", "Start-Sleep -Seconds 30"])
                .creation_flags(super::super::worker_policy::windows_creation_flags(WorkerKind::Transcription));
            let child = WorkerProcess::spawn(&mut command).unwrap();
            let generation = child.generation;
            *IDLE.lock().unwrap() = Some(PrewarmedWorker {
                started: std::time::Instant::now(),
                child,
                config: config.clone(),
                handoff_path: handoff_path.clone(),
            });
            generation
        };

        register();
        assert!(take_for_job(Some("apex"), &config, &config_path, &request_path).is_none());
        assert!(!handoff_path.exists());

        let generation = register();
        let mut adopted = take_for_job(Some("trelis"), &config, &config_path, &request_path).unwrap();
        assert_eq!(adopted.generation, generation);
        assert_eq!(read(&handoff_path).unwrap(), json!({"config": config_path, "request": request_path}));
        assert!(!pending());
        adopted.kill().unwrap();
    }
}
