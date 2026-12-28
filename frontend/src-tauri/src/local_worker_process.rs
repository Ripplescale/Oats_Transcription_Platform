//! A worker handle owns only the process tree launched for one immutable job.
use std::{io, process::{Child, Command, ExitStatus}};

enum Owned {
    Process(Child),
    #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
    Preloaded(super::mac_trelis::Lease),
}

pub(super) struct WorkerProcess {
    child: Owned,
    #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
    pause: Option<super::mac_trelis::Pause>,
    pub(super) generation: uuid::Uuid,
    #[cfg(windows)]
    job: Option<ProcessJob>,
    #[cfg(windows)]
    startup_directory: Option<tempfile::TempDir>,
}
impl WorkerProcess {
    pub(super) fn spawn(command: &mut Command) -> io::Result<Self> {
        let mut child = command.spawn()?;
        #[cfg(windows)]
        let job = match ProcessJob::assign(&child) {
            Ok(job) => Some(job),
            Err(error) => { let _ = child.kill(); let _ = child.wait(); return Err(error); }
        };
        Ok(Self {
            child: Owned::Process(child),
            #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
            pause: None,
            generation: uuid::Uuid::new_v4(),
            #[cfg(windows)] job,
            #[cfg(windows)] startup_directory: None,
        })
    }
    #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
    pub(super) fn from_preloaded(lease: super::mac_trelis::Lease) -> Self {
        Self { child: Owned::Preloaded(lease), pause: None, generation: uuid::Uuid::new_v4() }
    }
    #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
    pub(super) fn hold_preload(&mut self, pause: Option<super::mac_trelis::Pause>) {
        self.pause = pause;
    }
    #[cfg(windows)]
    pub(super) fn keep_startup_directory(&mut self, directory: tempfile::TempDir) {
        self.startup_directory = Some(directory);
    }
    pub(super) fn take_pipes(&mut self) -> io::Result<(std::process::ChildStdin, std::process::ChildStdout)> {
        let child = match &mut self.child {
            Owned::Process(child) => child,
            #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
            Owned::Preloaded(_) => return Err(io::Error::other("Preloaded meeting worker has no pipes")),
        };
        child.stdin.take().zip(child.stdout.take()).ok_or_else(|| io::Error::other("Worker pipes unavailable"))
    }
    pub(super) fn try_wait(&mut self) -> io::Result<Option<ExitStatus>> {
        let result = match &mut self.child {
            Owned::Process(child) => child.try_wait()?,
            #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
            Owned::Preloaded(lease) => lease.try_wait()?,
        };
        #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
        if result.is_some() { self.pause.take(); }
        // A CLI descendant must not keep running after the owned Python exits.
        #[cfg(windows)]
        if result.is_some() {
            self.job.take();
            self.startup_directory.take();
        }
        Ok(result)
    }
    pub(super) fn kill(&mut self) -> io::Result<()> {
        #[cfg(windows)]
        if let Some(job) = &self.job { return job.terminate(); }
        match &mut self.child {
            Owned::Process(child) => child.kill(),
            #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
            Owned::Preloaded(lease) => lease.kill(),
        }
    }
}

#[cfg(windows)]
struct ProcessJob(windows_sys::Win32::Foundation::HANDLE);
// The kernel handle has no thread affinity; CHILDREN serializes its ownership.
#[cfg(windows)]
unsafe impl Send for ProcessJob {}
#[cfg(windows)]
impl ProcessJob {
    fn assign(child: &Child) -> io::Result<Self> {
        use std::os::windows::io::AsRawHandle;
        use windows_sys::Win32::System::JobObjects::*;
        unsafe {
            let handle = CreateJobObjectW(std::ptr::null(), std::ptr::null());
            if handle.is_null() { return Err(io::Error::last_os_error()); }
            let job = Self(handle);
            let mut limits: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
            limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            if SetInformationJobObject(handle, JobObjectExtendedLimitInformation, (&limits as *const JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast(), std::mem::size_of_val(&limits) as u32) == 0
                || AssignProcessToJobObject(handle, child.as_raw_handle().cast()) == 0 {
                return Err(io::Error::last_os_error());
            }
            Ok(job)
        }
    }
    fn terminate(&self) -> io::Result<()> {
        if unsafe { windows_sys::Win32::System::JobObjects::TerminateJobObject(self.0, 1) } == 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }
}
#[cfg(windows)]
impl Drop for ProcessJob {
    fn drop(&mut self) { unsafe { windows_sys::Win32::Foundation::CloseHandle(self.0); } }
}

#[cfg(all(test, windows))]
mod tests {
    use super::*;
    #[test]
    fn scoped_termination_reaps_only_the_owned_process() {
        use std::{os::windows::process::CommandExt, time::{Duration, Instant}};
        fn sleeper() -> Command { let mut cmd=Command::new("powershell.exe"); cmd.args(["-NoProfile","-NonInteractive","-Command","Start-Sleep -Seconds 30"]); cmd.creation_flags(0x08000000); cmd }
        let mut first=WorkerProcess::spawn(&mut sleeper()).unwrap();
        let mut second=WorkerProcess::spawn(&mut sleeper()).unwrap();
        assert_ne!(first.generation,second.generation);
        first.kill().unwrap();
        let deadline=Instant::now()+Duration::from_secs(5);
        while first.try_wait().unwrap().is_none() { assert!(Instant::now()<deadline); std::thread::sleep(Duration::from_millis(10)); }
        assert!(second.try_wait().unwrap().is_none());
        second.kill().unwrap();
    }
}
