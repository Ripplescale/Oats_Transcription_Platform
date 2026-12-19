//! Common preflight for the two Windows test variants. The workflow
//! compiles exactly one startup module and stamps the branch revision.
use std::{env, fs, os::windows::fs::MetadataExt, path::{Component, Path}};
use windows_sys::Win32::UI::WindowsAndMessaging::{MessageBoxW, MB_ICONERROR, MB_OK};
mod install;
use self::install::{bootstrap, DATA_NAME};

const REVISION: &str = env!("OATS_PREVIEW_REVISION");
const ISOLATION: &str = "Oats could not open a separate preview folder safely. Your original Oats workspace has been left alone.";

fn check_local(path: &Path) -> Result<(), String> {
    if !path.is_absolute() || path.to_string_lossy().starts_with(r"\\")
        || path.components().any(|c| matches!(c, Component::ParentDir)) {
        return Err(ISOLATION.into());
    }
    for part in path.ancestors().collect::<Vec<_>>().into_iter().rev() {
        match fs::symlink_metadata(part) {
            Ok(m) if m.file_attributes() & 0x400 == 0 => (),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => break,
            _ => return Err(ISOLATION.into()),
        }
    }
    Ok(())
}

pub fn prepare() -> Result<(), String> {
    let local = dirs::data_local_dir().ok_or(ISOLATION)?;
    let root = local.join(DATA_NAME).join(&REVISION[..12]);
    check_local(&root)?;
    for name in ["OATS_DICTATION_RUNTIME", "PYTHONPATH", "PYTHONHOME"] { env::remove_var(name); }
    for name in ["OATS_LOW_MEMORY", "PYTHONNOUSERSITE", "PYTHONDONTWRITEBYTECODE",
                 "HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE"] { env::set_var(name, "1"); }
    env::set_var("STTAPP_DATA_DIR", &root);
    if !root.try_exists().map_err(|_| ISOLATION)? { bootstrap(&local, &root)?; }
    for name in ["preview-version", "runtime.json", "meeting_minutes.sqlite"] {
        let file = root.join(name);
        check_local(&file)?;
        if !file.is_file() { return Err(ISOLATION.into()); }
    }
    if fs::read_to_string(root.join("preview-version")).map_err(|_| ISOLATION)? != REVISION {
        return Err(ISOLATION.into());
    }
    Ok(())
}

pub fn explain(reason: &str) {
    let wide = |s: &str| s.encode_utf16().chain(Some(0)).collect::<Vec<u16>>();
    let (message, title) = (wide(reason), wide("Oats Live Preview"));
    unsafe { MessageBoxW(std::ptr::null_mut(), message.as_ptr(), title.as_ptr(), MB_OK | MB_ICONERROR); }
}
