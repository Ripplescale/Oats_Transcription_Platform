//! Opt-in, low-priority AmberNet process. Only explicit live Auto polls enroll a capture.
use super::{decision::AudioProgress, observation::{self, Observation}, DetectorRuntime};
use crate::{audio::recording_commands as recorder, local_transcription::{
    config_path, capture_session, capture_ready_for_final, data_root, path_key, profiles::PROFILES,
    read, WorkerProcess, CHILDREN, DELETING_SESSIONS, RETENTION_BUSY}};
use once_cell::sync::Lazy;
use serde_json::{json, Value};
use std::{io::{BufRead, BufReader, Read, Write}, path::PathBuf, process::{ChildStdin, Stdio},
    sync::{Arc, Condvar, Mutex, atomic::{AtomicBool, Ordering}, mpsc::{self, Receiver, SyncSender}},
    thread, time::{Duration, Instant}};

struct Request { session: PathBuf, id: String }
struct Handle {
    cancel: Arc<AtomicBool>,
    phase: Arc<Mutex<&'static str>>,
    calls: SyncSender<Request>,
    thread: thread::JoinHandle<()>,
    started: Instant,
}
#[derive(Default)]
struct Control { enabled: bool, server: Option<Handle> }
static CONTROL: Lazy<Mutex<Control>> = Lazy::new(|| Mutex::new(Control::default()));
struct Inference { session: String, cancel: Arc<AtomicBool> }
static ACTIVE: Lazy<(Mutex<Option<Inference>>, Condvar)> = Lazy::new(|| (Mutex::new(None), Condvar::new()));

pub(in crate::local_transcription) fn configure(enabled: bool) -> Result<(), String> {
    let mut control = CONTROL.lock().map_err(|e| e.to_string())?;
    control.enabled = enabled;
    if enabled { ensure_running(&mut control)?; }
    else if let Some(server) = &control.server { server.cancel.store(true, Ordering::Release); }
    Ok(())
}

fn ensure_running(control: &mut Control) -> Result<(), String> {
    if let Some(server) = &control.server {
        if !server.thread.is_finished() && !server.cancel.load(Ordering::Acquire) { return Ok(()); }
        if !server.cancel.load(Ordering::Acquire) && server.started.elapsed() < Duration::from_secs(15) { return Ok(()); }
    }
    let previous = control.server.take();
    let (calls, requests) = mpsc::sync_channel(0);
    let phase = Arc::new(Mutex::new("warming"));
    let cancel = Arc::new(AtomicBool::new(false));
    let worker_phase = phase.clone();
    let worker_cancel = cancel.clone();
    let thread = thread::Builder::new().name("background-language".into()).spawn(move || {
        if let Some(old) = previous {
            drop(old.calls);
            let _ = old.thread.join();
        }
        if let Err(reason) = run(requests, &worker_phase, &worker_cancel) {
            log::debug!("Background language service ended: {reason}");
        }
        if let Ok(mut state) = worker_phase.lock() { *state = "unavailable"; }
    }).map_err(|e| e.to_string())?;
    control.server = Some(Handle { cancel, phase, calls, thread, started: Instant::now() });
    Ok(())
}

pub(super) fn busy() -> bool { ACTIVE.0.lock().map(|job| job.is_some()).unwrap_or(true) }

pub(super) fn cancel_for_removal(keys: &[String]) -> Result<(), String> {
    let active = ACTIVE.0.lock().map_err(|e| e.to_string())?;
    let matches = |job: &Option<Inference>| job.as_ref().is_some_and(|item| keys.contains(&item.session));
    if !matches(&active) { return Ok(()); }
    if let Some(job) = active.as_ref() { job.cancel.store(true, Ordering::Release); }
    let (remaining, _) = ACTIVE.1.wait_timeout_while(active, Duration::from_secs(8), |job| matches(job))
        .map_err(|e| e.to_string())?;
    if matches(&remaining) { return Err("The recording language check is still stopping.".into()); }
    Ok(())
}

pub(in crate::local_transcription) fn status(directory: &str) -> Result<Value, String> {
    let (session, metadata) = capture_session(directory)?;
    let id = metadata["session_id"].as_str().ok_or("Missing recording identity")?;
    let live = recorder::get_active_capture()?.is_some_and(|capture| capture.session_id == id);
    let deleting = DELETING_SESSIONS.lock().map_err(|e| e.to_string())?;
    if deleting.contains(&path_key(directory)) || session.join("source-audio-deleted.json").exists() {
        return Ok(json!({"state":"stopped"}));
    }
    let mut control = CONTROL.lock().map_err(|e| e.to_string())?;
    let record = observation::load(&session, id)?;
    if record.as_ref().is_some_and(|state| state.complete) { return Ok(record.unwrap().status("stopped")); }
    if !control.enabled {
        return Ok(if live {json!({"state":"unavailable","reason":"disabled"})}
            else {record.unwrap_or_default().status("stopped")});
    }
    let record = match record {
        Some(state) => state,
        None if live => {
            let state = Observation::default();
            observation::save(&session, id, &state)?;
            state
        }
        None => return Ok(json!({"state":"stopped"})),
    };
    ensure_running(&mut control)?;
    let server = control.server.as_ref().ok_or("Missing background service")?;
    let phase = *server.phase.lock().map_err(|e| e.to_string())?;
    if phase == "monitoring" { let _ = server.calls.try_send(Request { id: id.to_owned(), session }); }
    let mut status = record.status(phase);
    if phase == "unavailable" { status["reason"] = json!("runtime_unavailable"); }
    Ok(status)
}

struct Reservation;
impl Drop for Reservation {
    fn drop(&mut self) {
        if let Ok(mut active) = ACTIVE.0.lock() { *active=None; ACTIVE.1.notify_all(); }
    }
}

struct Cursor { session: PathBuf, progress: AudioProgress, previous: Option<(u64, bool)> }

fn run(calls: Receiver<Request>, phase: &Mutex<&'static str>, cancelled: &AtomicBool) -> Result<(), String> {
    let current = config_path()?;
    let assets = crate::language_id_assets::config(&data_root()?, &read(&current)?)?;
    let runtime = DetectorRuntime::snapshot(&current, assets)?;
    if cancelled.load(Ordering::Acquire) { return Ok(()); }
    let mut worker = ServiceProcess::start(&runtime)?;
    let ready = worker.response(cancelled, None)?;
    if ready["state"] != "ready" { return Err("Language models could not warm up".into()); }
    *phase.lock().map_err(|e| e.to_string())? = "monitoring";
    let mut cursor = Cursor { session:PathBuf::new(), progress:AudioProgress::default(), previous:None };
    while !cancelled.load(Ordering::Acquire) {
        let request = match calls.recv_timeout(Duration::from_millis(200)) {
            Ok(request) => request,
            Err(mpsc::RecvTimeoutError::Disconnected) => break,
            Err(mpsc::RecvTimeoutError::Timeout) => {
                if worker.child.try_wait().map_err(|e| e.to_string())?.is_some() { return Err("Language service exited".into()); }
                continue;
            }
        };
        let key=path_key(&request.session.to_string_lossy());
        let probe_cancel=Arc::new(AtomicBool::new(false));
        let _lease=crate::updates::start_lease()?;
        let _reservation = {
            let _children=CHILDREN.lock().map_err(|e| e.to_string())?;
            let deleting=DELETING_SESSIONS.lock().map_err(|e| e.to_string())?;
            if deleting.contains(&key) || RETENTION_BUSY.load(Ordering::Acquire)
                || request.session.join("source-audio-deleted.json").exists() { continue; }
            *ACTIVE.0.lock().map_err(|e| e.to_string())?=Some(Inference {session:key, cancel:probe_cancel.clone()});
            Reservation
        };
        if cursor.session != request.session {
            cursor = Cursor { session:request.session.clone(),progress:AudioProgress::default(),previous:None };
        }
        let Some(mut evidence)=observation::load(&request.session, &request.id)? else {continue};
        if evidence.complete {continue;}
        let live=recorder::get_active_capture()?.map_or_else(recorder::capture_in_progress, |capture| capture.session_id == request.id);
        let finalized = !live && capture_ready_for_final(&request.session)?;
        if !live && !finalized { continue; }
        let timeline=request.session.join("timeline.jsonl");
        let rows=cursor.progress.refresh(&timeline)?;
        let available=cursor.progress.end_seconds;
        if finalized { evidence.limit_final_backlog(available); }
        let remaining = available - evidence.cursor_seconds;
        if finalized && (remaining < 2.0 || request.session.join(crate::audio::source_archive::ARCHIVE_NAME).is_file()) {
            evidence.complete=true;
            observation::save(&request.session,&request.id,&evidence)?;
            continue;
        }
        // Polls do not turn the same retained tail into independent evidence. A
        // large backlog may be consumed in disjoint worker windows across polls.
        if cursor.previous==Some((rows,finalized)) {continue;}
        let early = !finalized && remaining < 4.0;
        let tail = if early && remaining >= 2.0 { evidence.confirmation_tail() } else { None };
        let target = if early && tail.is_none() {
            if remaining < 3.0 { continue; }
            let Some(language) = evidence.early_target() else { continue; };
            Some(language)
        } else { None };
        let id=uuid::Uuid::new_v4().to_string();
        let message=json!({"id":id,"session":request.session,"cursor_seconds":evidence.cursor_seconds,
                           "early_confirmation":target,"confirmation_tail":tail,
                           "return_floor":evidence.return_floor()});
        worker.send(&message)?;
        let raw=worker.response(cancelled,Some(&probe_cancel))?;
        if raw["id"]!=id {return Err("Mismatched background language response".into());}
        if let Some(reason)=raw["reason"].as_str() {
            if !matches!(reason,"insufficient_speech"|"low_confidence"|"conflicting_languages") {
                return Err(format!("Background language probe returned {reason}"));
            }
        }
        let previous=evidence.cursor_seconds;
        cursor.progress.refresh(&timeline)?; // More audio can commit during inference.
        let conflict = early && raw["reason"] == "conflicting_languages"
            && raw["next_cursor_seconds"].as_f64() == Some(previous);
        if conflict {
            // Break the pair immediately, but do not create a vote from a
            // short contradictory preview or count its audio a second time.
            evidence.reject_early_conflict();
        } else {
            evidence.observe_live(&raw,cursor.progress.end_seconds,|code|
                PROFILES.iter().filter(|p| p.model!="trelis").any(|p|p.languages.contains(&code)))?;
        }
        let advanced=evidence.cursor_seconds>previous;
        cursor.previous=if advanced {None} else {Some((rows,finalized))};
        if finalized && (!advanced || cursor.progress.end_seconds-evidence.cursor_seconds<2.0) {evidence.complete=true;}
        if cancelled.load(Ordering::Acquire) || probe_cancel.load(Ordering::Acquire) {return Ok(());}
        if advanced || conflict || evidence.complete {observation::save(&request.session,&request.id,&evidence)?;}
    }
    Ok(())
}

struct ServiceProcess {
    child: WorkerProcess,
    stdin: ChildStdin,
    lines: Receiver<Result<Value,String>>,
}
impl ServiceProcess {
    fn start(runtime: &DetectorRuntime) -> Result<Self,String> {
        let mut command=runtime.command()?;
        command.arg("--serve").stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::null());
        let mut child=WorkerProcess::spawn(&mut command).map_err(|e|e.to_string())?;
        let (stdin,stdout)=child.take_pipes().map_err(|e|e.to_string())?;
        let (send,lines)=mpsc::sync_channel(2);
        thread::Builder::new().name("language-service-output".into()).spawn(move || {
            let mut reader=BufReader::new(stdout);
            loop {
                let mut bytes=Vec::new();
                let read=reader.by_ref().take(8193).read_until(b'\n',&mut bytes);
                if !matches!(read,Ok(1..=8192)) || bytes.last()!=Some(&b'\n') {break;}
                let parsed=serde_json::from_slice(&bytes).map_err(|e|e.to_string());
                if send.send(parsed).is_err() {break;}
            }
        }).map_err(|e|e.to_string())?;
        Ok(Self {child,stdin,lines})
    }
    fn send(&mut self, request:&Value) -> Result<(),String> {
        writeln!(self.stdin,"{request}").and_then(|_|self.stdin.flush()).map_err(|e|e.to_string())
    }
    fn response(&mut self, stop:&AtomicBool, cancel:Option<&AtomicBool>) -> Result<Value,String> {
        let deadline=Instant::now()+Duration::from_secs(60);
        loop {
            if stop.load(Ordering::Acquire) || cancel.is_some_and(|flag| flag.load(Ordering::Acquire)) {
                // Removal waits for the active reservation. Reap this exact reader
                // before releasing it, including its descendant processes on Windows.
                self.terminate()?;
                return Err("Language service cancelled".into());
            }
            if Instant::now() >= deadline {
                self.terminate()?;
                return Err("Language service timed out".into());
            }
            match self.lines.recv_timeout(Duration::from_millis(100)) {
                Ok(value)=>return value,
                Err(mpsc::RecvTimeoutError::Disconnected)=>return Err("Language service closed its output".into()),
                Err(mpsc::RecvTimeoutError::Timeout)=>(),
            }
        }
    }
    fn terminate(&mut self) -> Result<(), String> {
        if self.child.try_wait().map_err(|e| e.to_string())?.is_none() {
            self.child.kill().map_err(|e| e.to_string())?;
            let deadline = Instant::now() + Duration::from_secs(4);
            while self.child.try_wait().map_err(|e| e.to_string())?.is_none() {
                if Instant::now() >= deadline { return Err("Language service is still exiting".into()); }
                thread::sleep(Duration::from_millis(40));
            }
        }
        Ok(())
    }
}
impl Drop for ServiceProcess {
    fn drop(&mut self) {
        let _ = self.terminate();
    }
}
