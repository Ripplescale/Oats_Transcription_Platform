//! The login agent owns one MLX process. The desktop leases it for one job.
//! No socket message accepts a command, path, transcript or audio payload.
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    fs::{self, File},
    io::{self, Read, Write},
    os::unix::{
        fs::{DirBuilderExt, FileTypeExt, MetadataExt},
        io::AsRawFd,
        net::{UnixListener, UnixStream},
        process::ExitStatusExt,
    },
    path::{Path, PathBuf},
    process::{Child, Command, ExitStatus, Stdio},
    sync::{Mutex, MutexGuard},
    time::{Duration, Instant},
};

static STARTUP: Mutex<()> = Mutex::new(());
// Like the Windows foreground launch, keep at most one worker for the
// first meeting. This one belongs to the open app, never to Login Items.
static APP_IDLE: Mutex<Option<Warm>> = Mutex::new(None);
const TIMEOUT: Duration = Duration::from_millis(500);
const MAX_LOAD: Duration = Duration::from_secs(240);
const RETRY: Duration = Duration::from_secs(60);

pub(crate) fn startup_change() -> Result<MutexGuard<'static, ()>, String> {
    STARTUP
        .try_lock()
        .map_err(|_| "Speech startup is busy. Try again in a moment.".into())
}

pub(super) fn job_start() -> Result<MutexGuard<'static, ()>, String> {
    // An immediate recording can wait for the short spawn, never for MLX.
    STARTUP.lock().map_err(|e| e.to_string())
}

fn read(path: &Path) -> Option<Value> {
    let meta = fs::symlink_metadata(path).ok()?;
    if !meta.is_file() || meta.len() > 8 * 1024 * 1024 {
        return None;
    }
    serde_json::from_slice(&fs::read(path).ok()?).ok()
}

fn compatible(config: &Value) -> bool {
    let model = &config["models"]["trelis"];
    model["backend"] == "mlx"
        && model["device"] == "gpu"
        && model["mac_live_ready"] == true
        && model["reuse_model"] != false
        && config["python_executable"]
            .as_str()
            .is_some_and(|p| Path::new(p).is_absolute() && Path::new(p).is_file())
        && model["artifact_path"]
            .as_str()
            .is_some_and(|p| Path::new(p).is_absolute() && Path::new(p).is_dir())
}

pub(crate) fn supported(root: &Path) -> bool {
    read(&root.join("runtime.json")).is_some_and(|config| compatible(&config))
}

// Darwin limits a Unix socket path to 103 bytes. A private, owner-checked
// subdirectory of the sticky system temp directory also works for long homes.
extern "C" {
    fn geteuid() -> u32;
    fn getpeereid(fd: i32, uid: *mut u32, gid: *mut u32) -> i32;
    fn flock(fd: i32, operation: i32) -> i32;
}

fn endpoint(root: &Path, create: bool) -> io::Result<PathBuf> {
    let uid = unsafe { geteuid() };
    let root = root.canonicalize()?;
    let key = format!("{:x}", Sha256::digest(root.as_os_str().as_encoded_bytes()));
    let dir = PathBuf::from("/private/tmp").join(format!("oats-{uid}-{}", &key[..24]));
    if create {
        if let Err(e) = fs::DirBuilder::new().mode(0o700).create(&dir) {
            if e.kind() != io::ErrorKind::AlreadyExists {
                return Err(e);
            }
        }
    }
    let meta = fs::symlink_metadata(&dir)?;
    if !meta.is_dir() || meta.uid() != uid || meta.mode() & 0o077 != 0 {
        return Err(io::Error::other("Unsafe Trelis socket directory"));
    }
    Ok(dir.join("v1"))
}

fn trusted(stream: &UnixStream) -> io::Result<()> {
    let (mut uid, mut gid) = (0, 0);
    // Use the kernel's peer credentials on both ends, never a supplied PID.
    if unsafe { getpeereid(stream.as_raw_fd(), &mut uid, &mut gid) != 0 || uid != geteuid() } {
        return Err(io::Error::other("Unexpected Trelis peer"));
    }
    stream.set_nonblocking(false)?;
    stream.set_read_timeout(Some(TIMEOUT))?;
    stream.set_write_timeout(Some(TIMEOUT))
}

fn connect(root: &Path, request: u8) -> Option<UnixStream> {
    let mut stream = UnixStream::connect(endpoint(root, false).ok()?).ok()?;
    trusted(&stream).ok()?;
    stream.write_all(&[request]).ok()?;
    Some(stream)
}

fn byte(stream: &mut UnixStream) -> Option<u8> {
    let mut value = [0];
    stream.read_exact(&mut value).ok()?;
    Some(value[0])
}

pub(crate) fn activity(root: &Path) -> Option<&'static str> {
    match byte(&mut connect(root, b'?')?)? {
        b'R' => Some("ready"),
        b'B' => Some("busy"),
        b'L' => Some("loading"),
        b'I' => Some("idle"),
        _ => None,
    }
}

pub(super) fn prepare_in_app(root: &Path, build: BuildCommand) -> Result<(), String> {
    let mut idle = APP_IDLE.lock().map_err(|e| e.to_string())?;
    if idle.is_none() && activity(root).is_none() && supported(root) {
        *idle = Some(Warm::spawn(root, build)?);
    }
    Ok(())
}

pub(crate) fn in_app_activity() -> Option<&'static str> {
    let mut idle = APP_IDLE.lock().ok()?;
    let worker = idle.as_mut()?;
    if !worker.healthy() {
        idle.take();
        return None;
    }
    Some(if worker.ready { "ready" } else { "loading" })
}

pub(crate) fn release_in_app() {
    if let Ok(mut idle) = APP_IDLE.lock() {
        idle.take();
    }
}

// A separate, locally spawned job may use a different backend or an older
// snapshot. Keep MLX out of memory until its owner drops the socket.
pub(crate) struct Pause {
    _stream: UnixStream,
}

pub(crate) fn pause(root: &Path) -> Option<Pause> {
    release_in_app();
    let mut stream = connect(root, b'P')?;
    (byte(&mut stream)? == b'P').then_some(Pause { _stream: stream })
}

pub(super) enum Lease {
    InApp(Box<Warm>),
    Agent(AgentLease),
}

pub(super) struct AgentLease {
    stream: UnixStream,
    exited: Option<ExitStatus>,
}

impl Lease {
    pub(super) fn try_wait(&mut self) -> io::Result<Option<ExitStatus>> {
        match self {
            Self::InApp(worker) => worker.child.try_wait(),
            Self::Agent(agent) => agent.try_wait(),
        }
    }

    pub(super) fn kill(&mut self) -> io::Result<()> {
        match self {
            Self::InApp(worker) => worker.child.kill(),
            Self::Agent(agent) => agent.stream.shutdown(std::net::Shutdown::Write),
        }
    }
}

impl AgentLease {
    fn try_wait(&mut self) -> io::Result<Option<ExitStatus>> {
        if self.exited.is_none() {
            let mut response = [0];
            let code = match self.stream.read(&mut response) {
                Ok(1) => response[0],
                Err(e)
                    if matches!(
                        e.kind(),
                        io::ErrorKind::Interrupted | io::ErrorKind::WouldBlock
                    ) =>
                {
                    return Ok(None)
                }
                // The agent exited or lost the channel. Do not keep an orphaned
                // worker slot blocking the app or claim a successful transcript.
                _ => 1,
            };
            self.exited = Some(ExitStatus::from_raw(i32::from(code) << 8));
        }
        Ok(self.exited)
    }
}

fn valid_id(id: &str) -> bool {
    uuid::Uuid::parse_str(id).is_ok_and(|uuid| uuid.to_string() == id)
}

pub(super) fn lease(root: &Path, id: &str) -> Option<Lease> {
    if !valid_id(id) {
        return None;
    }
    let local = APP_IDLE.lock().ok()?.take();
    if let Some(mut worker) = local {
        let handoff = worker.offer(root, id)?;
        worker.commit(handoff).ok()?;
        return Some(Lease::InApp(Box::new(worker)));
    }
    let mut stream = connect(root, b'J')?;
    stream.write_all(id.as_bytes()).ok()?;
    if byte(&mut stream)? != b'Y' {
        return None;
    }
    stream.set_nonblocking(true).ok()?;
    // A successful commit byte transfers responsibility. Never launch a second
    // process for this job if the agent then dies or a status read times out.
    stream.write_all(b"C").ok()?;
    Some(Lease::Agent(AgentLease {
        stream,
        exited: None,
    }))
}

pub(super) struct Warm {
    child: Child,
    config: Value,
    installed: Value,
    dir: tempfile::TempDir,
    started: Instant,
    ready: bool,
}

impl Drop for Warm {
    fn drop(&mut self) {
        // Only reap the child owned by this instance. Never signal by PID.
        if !matches!(self.child.try_wait(), Ok(Some(_))) {
            let _ = self.child.kill();
            let _ = self.child.wait();
        }
    }
}

type BuildCommand = fn(&Value, &Path) -> Result<Command, String>;

impl Warm {
    fn spawn(root: &Path, build: BuildCommand) -> Result<Self, String> {
        let current = root.join("runtime.json");
        let installed = read(&current)
            .filter(compatible)
            .ok_or("MLX speech setup is not ready")?;
        let dir = tempfile::Builder::new()
            .prefix(".trelis-start-")
            .tempdir_in(root)
            .map_err(|e| e.to_string())?;
        let path = crate::bundled_asr_runtime::candidate_config(dir.path(), &current)?;
        let config = read(&path)
            .filter(compatible)
            .ok_or("Incompatible Trelis configuration")?;
        let child = build(&config, &path)?
            .arg("--prewarm-and-wait")
            .arg(dir.path().join("handoff.json"))
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|e| e.to_string())?;
        Ok(Self {
            child,
            config,
            installed,
            dir,
            started: Instant::now(),
            ready: false,
        })
    }

    fn healthy(&mut self) -> bool {
        if !matches!(self.child.try_wait(), Ok(None)) {
            return false;
        }
        if !self.ready {
            if self.dir.path().join("handoff.failed.json").is_file() {
                return false;
            }
            self.ready = read(&self.dir.path().join("handoff.ready.json"))
                .is_some_and(|m| m["backend"] == "mlx" && m["pid"] == self.child.id());
        }
        self.ready || self.started.elapsed() < MAX_LOAD
    }

    fn offer(&mut self, root: &Path, id: &str) -> Option<Value> {
        if !valid_id(id) || !self.healthy() {
            return None;
        }
        let jobs = root.join("jobs");
        let dir = jobs.join(id);
        if !fs::symlink_metadata(&jobs).ok()?.is_dir() || !fs::symlink_metadata(&dir).ok()?.is_dir()
        {
            return None;
        }
        let config = dir.join("runtime-snapshot.json");
        let request = dir.join("request.json");
        let job = read(&config)?;
        let req = read(&request)?;
        if req["job_id"] != id
            || !matches!(
                req["profile"].as_str()?,
                "trelis-auto" | "trelis-5" | "trelis-10" | "trelis-20"
            )
            || !compatible(&job)
            || self.config["worker_source_id"].as_str().is_none()
            || self.config["worker_source_id"] != job["worker_source_id"]
            || self.config["python_executable"] != job["python_executable"]
            || self.config["models"]["trelis"] != job["models"]["trelis"]
            || read(&root.join("runtime.json")).as_ref() != Some(&self.installed)
        {
            return None;
        }
        Some(json!({"config": config, "request": request}))
    }

    fn commit(&self, handoff: Value) -> io::Result<()> {
        let tmp = self.dir.path().join("handoff.tmp");
        fs::write(&tmp, handoff.to_string())?;
        fs::rename(tmp, self.dir.path().join("handoff.json"))
    }
}

fn connected(stream: &mut UnixStream) -> bool {
    matches!(stream.read(&mut [0]), Err(e) if matches!(e.kind(), io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted))
}

#[derive(Default)]
struct Pool {
    worker: Option<Warm>,
    owner: Option<UnixStream>,
    pauses: Vec<UnixStream>,
}

impl Pool {
    fn handle(&mut self, root: &Path, mut stream: UnixStream) -> io::Result<()> {
        trusted(&stream)?;
        match byte(&mut stream) {
            Some(b'?') => {
                let state = if self.owner.is_some() || !self.pauses.is_empty() {
                    b'B'
                } else if self.worker.as_ref().is_some_and(|w| w.ready) {
                    b'R'
                } else if self.worker.is_some() {
                    b'L'
                } else {
                    b'I'
                };
                stream.write_all(&[state])?;
            }
            Some(b'P') if self.pauses.len() < 16 => {
                if self.owner.is_none() {
                    self.worker.take();
                }
                stream.write_all(b"P")?;
                stream.set_nonblocking(true)?;
                self.pauses.push(stream);
            }
            Some(b'J') if self.owner.is_none() && self.pauses.is_empty() => {
                let mut bytes = [0; 36];
                stream.read_exact(&mut bytes)?;
                let id = std::str::from_utf8(&bytes).unwrap_or_default();
                let Some(worker) = self.worker.as_mut() else {
                    return Ok(());
                };
                let Some(handoff) = worker.offer(root, id) else {
                    return Ok(());
                };
                stream.write_all(b"Y")?;
                if byte(&mut stream) != Some(b'C') {
                    return Ok(());
                }
                stream.set_nonblocking(true)?;
                if worker.commit(handoff).is_err() {
                    self.worker.take();
                    return stream.write_all(&[1]);
                }
                self.owner = Some(stream);
            }
            _ => (),
        }
        Ok(())
    }

    fn poll(&mut self) -> bool {
        let was_paused = !self.pauses.is_empty();
        self.pauses.retain_mut(connected);
        if let Some(stream) = self.owner.as_mut() {
            let exit = self.worker.as_mut().map(|w| w.child.try_wait());
            let code = match exit {
                Some(Ok(Some(status))) => status
                    .code()
                    .and_then(|n| u8::try_from(n).ok())
                    .unwrap_or(1),
                Some(Ok(None)) if connected(stream) => return false,
                _ => 1,
            };
            self.worker.take();
            let _ = stream.write_all(&[code]);
            self.owner.take();
            return true;
        }
        was_paused && self.pauses.is_empty()
    }
}

pub(super) fn serve(
    root: &Path,
    build: BuildCommand,
    mut allowed: impl FnMut() -> bool,
    running: impl Fn() -> bool,
) -> io::Result<()> {
    let path = endpoint(root, true)?;
    let _lock = File::open(path.parent().unwrap())?;
    // Darwin LOCK_EX | LOCK_NB. The kernel drops the lock on process death.
    if unsafe { flock(_lock.as_raw_fd(), 2 | 4) } != 0 {
        return Err(io::Error::last_os_error());
    }
    if let Ok(meta) = fs::symlink_metadata(&path) {
        if !meta.file_type().is_socket() {
            return Err(io::Error::other("Unexpected Trelis socket path"));
        }
        fs::remove_file(&path)?;
    }
    let listener = UnixListener::bind(&path)?;
    listener.set_nonblocking(true)?;
    let mut pool = Pool::default();
    let mut next_check = Instant::now();
    let mut retry = Instant::now();
    while running() {
        if pool.poll() {
            next_check = Instant::now();
        }
        if pool.owner.is_none() && pool.pauses.is_empty() {
            if Instant::now() >= next_check {
                next_check = Instant::now() + Duration::from_secs(5);
                if !allowed() {
                    // Releasing the idle weights can itself make memory look
                    // plentiful again. Avoid a tight load/evict loop.
                    if pool.worker.take().is_some() {
                        retry = Instant::now() + RETRY;
                    }
                } else {
                    if pool.worker.as_ref().is_some_and(|w| {
                        read(&root.join("runtime.json")).as_ref() != Some(&w.installed)
                    }) {
                        pool.worker.take();
                    }
                    if pool.worker.is_none() && Instant::now() >= retry {
                        match Warm::spawn(root, build) {
                            Ok(warm) => pool.worker = Some(warm),
                            Err(_) => retry = Instant::now() + RETRY,
                        }
                    }
                }
            }
            if pool.worker.as_mut().is_some_and(|w| !w.healthy()) {
                pool.worker.take();
                retry = Instant::now() + RETRY;
            }
        }
        match listener.accept() {
            Ok((stream, _)) => {
                let _ = pool.handle(root, stream);
            }
            Err(e) if e.kind() == io::ErrorKind::WouldBlock => {
                std::thread::sleep(Duration::from_millis(60))
            }
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(e),
        }
    }
    let _ = fs::remove_file(path);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    };

    #[test]
    fn ml_package_and_job_identity_are_required() {
        let dir = tempfile::tempdir().unwrap();
        let model = json!({"backend":"mlx","device":"gpu","artifact_path":dir.path(),"mac_live_ready":true});
        let config = json!({"python_executable":std::env::current_exe().unwrap(), "models":{"trelis":model}});
        assert!(compatible(&config));
        for (key, value) in [
            ("reuse_model", json!(false)),
            ("backend", json!("openvino")),
            ("mac_live_ready", json!(false)),
            ("device", json!("cpu")),
        ] {
            let mut wrong = config.clone();
            wrong["models"]["trelis"][key] = value;
            assert!(!compatible(&wrong));
        }
        assert!(!valid_id("../jobs/other"));
        assert!(!valid_id("00000000000000000000000000000000"));
        assert!(valid_id(&uuid::Uuid::new_v4().to_string()));
    }

    fn until(mut check: impl FnMut() -> bool) {
        let deadline = Instant::now() + Duration::from_secs(15);
        while !check() {
            assert!(
                Instant::now() < deadline,
                "Mac preloader failed to change state"
            );
            std::thread::sleep(Duration::from_millis(50));
        }
    }

    fn stub(_: &Value, _: &Path) -> Result<Command, String> {
        let mut command = Command::new("/usr/bin/python3");
        command.args([
            "-B",
            "-c",
            r#"
import json, os, sys, time
from pathlib import Path
path = Path(sys.argv[-1])
path.with_suffix('.ready.json').write_text(json.dumps(dict(pid=os.getpid(), backend='mlx')))
while not path.exists():
    time.sleep(.02)
request = json.loads(Path(json.loads(path.read_bytes())['request']).read_bytes())
if request.get('wait'):
    time.sleep(60)
sys.exit(7)
"#,
        ]);
        Ok(command)
    }

    #[test]
    fn same_user_agent_rejects_stale_jobs_and_releases_each_lease() {
        let root = tempfile::tempdir().unwrap();
        let id = uuid::Uuid::new_v4().to_string();
        let dir = root.path().join("jobs").join(&id);
        fs::create_dir_all(&dir).unwrap();
        let current = root.path().join("runtime.json");
        let model = json!({"backend":"mlx","device":"gpu","artifact_path":root.path(),"mac_live_ready":true});
        fs::write(
            &current,
            json!({"python_executable":std::env::current_exe().unwrap(),
            "models":{"trelis":model}})
            .to_string(),
        )
        .unwrap();
        let source = crate::bundled_asr_runtime::candidate_config(&dir, &current).unwrap();
        let snapshot = dir.join("runtime-snapshot.json");
        let mut stale = read(&source).unwrap();
        stale["worker_source_id"] = json!("older-version");
        fs::write(&snapshot, stale.to_string()).unwrap();
        let request = dir.join("request.json");
        let mut payload = json!({"job_id":id,"profile":"trelis-auto","wait":true});
        fs::write(&request, payload.to_string()).unwrap();
        let running = Arc::new(AtomicBool::new(true));
        let flag = running.clone();
        let home = root.path().to_owned();
        let server = std::thread::spawn(move || {
            serve(&home, stub, || true, || flag.load(Ordering::Acquire))
        });
        let root = root.path();
        until(|| activity(root) == Some("ready"));
        assert!(serve(root, stub, || true, || false).is_err());
        prepare_in_app(root, stub).unwrap();
        assert_eq!(in_app_activity(), None, "do not duplicate the agent");
        assert!(lease(root, &id).is_none());
        fs::copy(&source, &snapshot).unwrap();
        // A stalled or declined offer must not start a job.
        let mut declined = connect(root, b'J').unwrap();
        declined.write_all(id.as_bytes()).unwrap();
        assert_eq!(byte(&mut declined), Some(b'Y'));
        drop(declined);
        let mut active = lease(root, &id).unwrap();
        assert!(lease(root, &id).is_none());
        assert_eq!(activity(root), Some("busy"));
        assert!(active.try_wait().unwrap().is_none());
        active.kill().unwrap();
        until(|| active.try_wait().unwrap().is_some());
        assert!(!active.try_wait().unwrap().unwrap().success());
        until(|| activity(root) == Some("ready"));
        let hold = pause(root).unwrap();
        assert_eq!(activity(root), Some("busy"));
        assert!(lease(root, &id).is_none());
        drop(hold);
        until(|| activity(root) == Some("ready"));
        payload["wait"] = json!(false);
        fs::write(&request, payload.to_string()).unwrap();
        let mut active = lease(root, &id).unwrap();
        until(|| active.try_wait().unwrap().is_some());
        assert_eq!(active.try_wait().unwrap().unwrap().code(), Some(7));
        until(|| activity(root) == Some("ready"));
        running.store(false, Ordering::Release);
        server.join().unwrap().unwrap();
        assert!(activity(root).is_none());

        // An ordinary foreground launch may prepare one meeting without
        // registering a login item or leaving an idle child after a pause.
        prepare_in_app(root, stub).unwrap();
        until(|| in_app_activity() == Some("ready"));
        assert!(pause(root).is_none());
        assert!(in_app_activity().is_none());
        prepare_in_app(root, stub).unwrap();
        until(|| in_app_activity() == Some("ready"));
        let mut active = lease(root, &id).unwrap();
        assert!(in_app_activity().is_none());
        assert!(lease(root, &id).is_none());
        until(|| active.try_wait().unwrap().is_some());
        assert_eq!(active.try_wait().unwrap().unwrap().code(), Some(7));
        assert!(in_app_activity().is_none());
    }

    // The lightweight socket test above uses a stand-in process. This second
    // check exercises the desktop's embedded source, snapshot and real Metal
    // interpreter after the packaged installer finishes on the disposable Mac.
    #[test]
    #[ignore = "requires the verified Mac CI install and public fixture"]
    fn prepared_release_worker_accepts_installed_runtime() {
        assert_eq!(std::env::var("GITHUB_ACTIONS").unwrap(), "true");
        for agent in [true, false] {
            verify_installed_handoff(agent);
        }
    }

    fn verify_installed_handoff(agent: bool) {
        use super::super::{worker_command, WorkerKind};
        let fixture = PathBuf::from(std::env::var_os("OATS_VERIFIED_FIXTURE").unwrap());
        let root = tempfile::tempdir().unwrap();
        let current = root.path().join("runtime.json");
        fs::copy(fixture.join("runtime.json"), &current).unwrap();
        let build: BuildCommand =
            |config, path| worker_command(WorkerKind::Transcription, config, path, Some("trelis"));
        let running = Arc::new(AtomicBool::new(true));
        let flag = running.clone();
        let home = root.path().to_owned();
        let started = Instant::now();
        // Exercise the production agent socket and the ordinary app-only path.
        // Only the OS login permission is simulated on the hosted machine.
        let server = if agent {
            Some(std::thread::spawn(move || {
                serve(&home, build, || true, || flag.load(Ordering::Acquire))
            }))
        } else {
            prepare_in_app(&home, build).unwrap();
            None
        };
        loop {
            let state = if agent {
                activity(root.path())
            } else {
                in_app_activity()
            };
            if state == Some("ready") {
                break;
            }
            assert!(
                started.elapsed() < MAX_LOAD,
                "The release worker could not prepare the installed model"
            );
            std::thread::sleep(Duration::from_millis(100));
        }
        let prepared = started.elapsed();
        let id = uuid::Uuid::new_v4().to_string();
        let job = root.path().join("jobs").join(&id);
        fs::create_dir_all(&job).unwrap();
        let candidate = crate::bundled_asr_runtime::candidate_config(&job, &current).unwrap();
        fs::copy(candidate, job.join("runtime-snapshot.json")).unwrap();
        let request = json!({"job_id": id, "profile":"trelis-auto", "language_mode":"hinglish",
            "workflow_role":"live-final", "session_dir":fixture.join("sample")});
        fs::write(job.join("request.json"), request.to_string()).unwrap();
        let assigned = Instant::now();
        let mut worker = lease(root.path(), &id).expect("Expected the installed MLX configuration");
        let handoff = assigned.elapsed();
        let deadline = Instant::now() + Duration::from_secs(90);
        loop {
            if let Some(exit) = worker.try_wait().unwrap() {
                assert!(
                    exit.success(),
                    "Installed release worker failed: {:?}",
                    read(&job.join("status.json")).map(|s| s["error"].clone())
                );
                break;
            }
            assert!(
                Instant::now() < deadline,
                "Installed worker did not complete"
            );
            std::thread::sleep(Duration::from_millis(100));
        }
        running.store(false, Ordering::Release);
        if let Some(server) = server {
            server.join().unwrap().unwrap();
        }
        println!("Trelis agent={agent} preparation={prepared:?} handoff={handoff:?}");
        let status = read(&job.join("status.json")).unwrap();
        assert_eq!(status["state"], "complete");
        assert_eq!(status["model_startup"]["provenance"]["model_reused"], true);
        for track in ["system", "microphone"] {
            assert_eq!(status["cursors"][track].as_f64(), Some(5.0));
            assert!(status["segments"]
                .as_array()
                .unwrap()
                .iter()
                .any(|seg| seg["source_track"] == track
                    && seg["text"].as_str().is_some_and(|s| !s.trim().is_empty())));
        }
    }
}
