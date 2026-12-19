//! A separate test variant for machines already set up with Nemotron.
use super::{check_local, REVISION, ISOLATION};
use std::{env, fs, io::Write, os::windows::process::CommandExt,
          path::{Path, PathBuf}, process::Command};
use windows_sys::Win32::System::Threading::CREATE_NO_WINDOW;
pub(super) const DATA_NAME: &str = "OatsLivePreview";
pub(super) const PACK: &str = "This preview needs a complete local Oats installation with the Nemotron language pack. Extract the entire preview ZIP before opening the app.";

fn read_config(path: &Path) -> Result<serde_json::Value, String> {
    check_local(path)?;
    let data = fs::read_to_string(path).map_err(|_| PACK)?;
    serde_json::from_str(data.trim_start_matches('\u{feff}')).map_err(|_| PACK.into())
}

pub(super) fn bootstrap(local: &Path, root: &Path) -> Result<(), String> {
    let mut installed = local.join("STTApp");
    for pointer in [installed.join("data-location.json"), local.join("oats/sttapp-local-install.json")] {
        check_local(&pointer)?;
        if pointer.try_exists().map_err(|_| PACK)? {
            installed = PathBuf::from(read_config(&pointer)?["data_root"].as_str().ok_or(PACK)?);
            break;
        }
    }
    let runtime = installed.join("runtime.json");
    let config = read_config(&runtime)?;
    let python = PathBuf::from(config["models"]["nemotron"]["python_executable"].as_str().ok_or(PACK)?);
    check_local(&python)?;
    let package = python.ancestors().nth(3).ok_or(PACK)?;
    if package.parent() != Some(installed.join("packages").as_path())
        || python != package.join("sherpa-venv/Scripts/python.exe") || !python.is_file() {
        return Err(PACK.into());
    }
    let exe = env::current_exe().map_err(|_| PACK)?;
    let script = exe.parent().ok_or(PACK)?.join("runtime").join(&REVISION[..12])
        .join("stt_lab/tools/setup_windows_live.py");
    if !script.is_file() { return Err(PACK.into()); }
    let status = Command::new(&python).args(["-I", "-B"]).arg(&script)
        .arg("--installed-runtime").arg(&runtime).arg("--preview-root").arg(root)
        .creation_flags(CREATE_NO_WINDOW).status().map_err(|_| PACK)?;
    if !status.success() { return Err(PACK.into()); }
    fs::OpenOptions::new().write(true).create_new(true).open(root.join("preview-version"))
        .and_then(|mut f| f.write_all(REVISION.as_bytes())).map_err(|_| ISOLATION)?;
    Ok(())
}
