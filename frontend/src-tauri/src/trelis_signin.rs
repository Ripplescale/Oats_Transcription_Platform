//! The sign-in process owns the worker and its Windows job object for their
//! entire lifetime. A normal launch wakes that process before Tauri starts.
//! The events carry no paths, audio, commands, or process handles.
use sha2::{Digest, Sha256};
use std::{io, path::Path, ptr};
use windows_sys::Win32::{
    Foundation::{CloseHandle, GetLastError, ERROR_ALREADY_EXISTS, HANDLE, WAIT_OBJECT_0, WAIT_TIMEOUT},
    System::Threading::{CreateEventW, SetEvent, WaitForSingleObject},
};

pub(crate) const ARG: &str = "--warm-trelis";

#[path = "trelis_startup_preference.rs"]
pub(crate) mod preference;

const AFTER_QUIT: &str = "--after-quit";

pub(crate) fn enabled() -> bool {
    preference::preference(None).unwrap_or(false)
}

/// Only the explicit tray Quit path starts a replacement. Updates, system
/// logoff, crashes and recovery restarts never request a replacement.
pub(crate) fn after_quit() -> io::Result<()> {
    if enabled() {
        std::process::Command::new(std::env::current_exe()?)
            .args([ARG, AFTER_QUIT])
            .spawn()?;
    }
    Ok(())
}

struct Event(HANDLE);

impl Event {
    fn open(name: &str) -> io::Result<(Self, bool)> {
        let name: Vec<_> = name.encode_utf16().chain(Some(0)).collect();
        // Default user security descriptor, non-inheritable, manual-reset.
        let handle = unsafe { CreateEventW(ptr::null(), 1, 0, name.as_ptr()) };
        if handle.is_null() { return Err(io::Error::last_os_error()); }
        let existed = unsafe { GetLastError() } == ERROR_ALREADY_EXISTS;
        Ok((Self(handle), existed))
    }

    fn signal(&self) -> io::Result<()> {
        if unsafe { SetEvent(self.0) } == 0 { return Err(io::Error::last_os_error()); }
        Ok(())
    }

    fn wait(&self, millis: u32) -> io::Result<bool> {
        match unsafe { WaitForSingleObject(self.0, millis) } {
            WAIT_OBJECT_0 => Ok(true),
            WAIT_TIMEOUT => Ok(false),
            _ => Err(io::Error::last_os_error()),
        }
    }
}

impl Drop for Event {
    fn drop(&mut self) { unsafe { CloseHandle(self.0); } }
}

pub(crate) struct Foreground {
    // Keep the claim until the app exits, including when minimized to tray.
    _active: Event,
}

// Session-local and specific to this installed app, data root and release.
fn scope(exe: &Path, root: &Path) -> String {
    let mut key = Sha256::new();
    key.update(env!("CARGO_PKG_VERSION"));
    for path in [exe, root] {
        key.update([0]);
        key.update(path.as_os_str().as_encoded_bytes());
    }
    format!(r"Local\Oats-Trelis-{:x}", key.finalize())
}

pub(crate) fn enter(
    root: &Path,
    background: bool,
    start: impl FnOnce() -> std::thread::JoinHandle<()>,
    alive: impl Fn() -> bool,
) -> io::Result<Option<Foreground>> {
    let key = scope(&std::env::current_exe()?, root);
    if background {
        if std::env::args_os().nth(2).as_deref() == Some(std::ffi::OsStr::new(AFTER_QUIT)) {
            // The exiting UI still owns the event. Never start a second GPU
            // worker while that UI (or a quick manual relaunch) is alive.
            if !wait_for_exit(&key, 150)? { return Ok(None); }
        }
        if !enabled() { return Ok(None); }
    }
    coordinate(&key, background, start, alive)
}

fn wait_for_exit(key: &str, attempts: usize) -> io::Result<bool> {
    for _ in 0..attempts {
        let (claim, exists) = Event::open(&format!("{key}-active"))?;
        drop(claim);
        if !exists { return Ok(true); }
        std::thread::sleep(std::time::Duration::from_millis(100));
    }
    Ok(false)
}

fn coordinate(
    key: &str,
    background: bool,
    start: impl FnOnce() -> std::thread::JoinHandle<()>,
    alive: impl Fn() -> bool,
) -> io::Result<Option<Foreground>> {
    // Create the request event first. Once another process sees the active
    // claim, it can safely request a wake-up even while Python is spawning.
    let (wake, _) = Event::open(&format!("{key}-wake"))?;
    let (active, exists) = Event::open(&format!("{key}-active"))?;
    if background {
        if exists { return Ok(None); }
        let startup = start();
        while !wake.wait(2_000)? {
            if startup.is_finished() && !alive() { return Ok(None); }
        }
    } else if exists && !active.wait(0)? {
        wake.signal()?;
        // A crashed or unresponsive helper must never block a normal launch.
        if active.wait(1_500)? { return Ok(None); }
    }
    // Already-open UI instances still go through Tauri's usual focus logic.
    active.signal()?;
    Ok(Some(Foreground { _active: active }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{sync::mpsc, thread, time::Duration};

    fn key() -> String { format!(r"Local\Oats-test-{}", uuid::Uuid::new_v4()) }

    #[test]
    fn interactive_launch_wakes_owner_once_even_during_model_load() {
        let key = key();
        let other = key.clone();
        let (tx, rx) = mpsc::channel();
        let (finish, hold) = mpsc::channel();
        let owner = thread::spawn(move || {
            let guard = coordinate(&other, true, || {
                tx.send(()).unwrap();
                thread::spawn(move || { let _ = hold.recv_timeout(Duration::from_secs(5)); })
            }, || true).unwrap();
            assert!(guard.is_some());
        });
        rx.recv_timeout(Duration::from_secs(5)).unwrap();
        assert!(coordinate(&key, true, || panic!("duplicate"), || false).unwrap().is_none());
        assert!(coordinate(&key, false, || panic!(), || false).unwrap().is_none());
        finish.send(()).unwrap();
        owner.join().unwrap();
    }

    #[test]
    fn manual_first_never_starts_a_second_model_or_swallows_focus() {
        let key = key();
        let owner = coordinate(&key, false, || panic!(), || false).unwrap().unwrap();
        assert!(coordinate(&key, true, || panic!(), || false).unwrap().is_none());
        assert!(coordinate(&key, false, || panic!(), || false).unwrap().is_some());
        drop(owner);
    }

    #[test]
    fn separate_launcher_can_wake_the_original_process() {
        const CHILD: &str = "OATS_TEST_SIGNIN_EVENT";
        if let Ok(key) = std::env::var(CHILD) {
            assert!(coordinate(&key, false, || panic!(), || false).unwrap().is_none());
            return;
        }
        let key = key();
        let worker_key = key.clone();
        let (tx, rx) = mpsc::channel();
        let worker = thread::spawn(move || {
            let deadline = std::time::Instant::now() + Duration::from_secs(30);
            coordinate(&worker_key, true, || {
                tx.send(()).unwrap();
                thread::spawn(|| {})
            }, || std::time::Instant::now() < deadline).unwrap().is_some()
        });
        rx.recv_timeout(Duration::from_secs(5)).unwrap();
        let status = std::process::Command::new(std::env::current_exe().unwrap())
            .env(CHILD, &key)
            .args(["--exact", "trelis_signin::tests::separate_launcher_can_wake_the_original_process"])
            .status().unwrap();
        assert!(status.success());
        assert!(worker.join().unwrap());
    }

    #[test]
    fn after_quit_waits_for_the_previous_ui_to_release_ownership() {
        let key = key();
        let active = coordinate(&key, false, || panic!(), || false).unwrap();
        assert!(!wait_for_exit(&key, 1).unwrap());
        drop(active);
        assert!(wait_for_exit(&key, 1).unwrap());
    }

    #[test]
    fn failed_start_releases_claim_and_does_not_show_a_window() {
        let key = key();
        assert!(coordinate(&key, true, || thread::spawn(|| {}), || false).unwrap().is_none());
        assert!(coordinate(&key, false, || panic!(), || false).unwrap().is_some());
        assert_ne!(scope(Path::new("oats"),Path::new("a")),scope(Path::new("oats"),Path::new("b")));
    }
}
