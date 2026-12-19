//! Compiled only in the standalone Windows preview. No installer, system
//! Python, old Oats setup or data-location pointers are consulted.
use super::{check_local, ISOLATION, REVISION};
pub(super) const DATA_NAME: &str = "OatsEnglishPreview";
const PACK: &str = "This English preview needs its matching english-runtime.zip. Please extract the entire download to a local folder and try again.";
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{
    env, fs,
    io::{self, BufReader, Read, Seek},
    path::{Component, Path},
};

fn install_contents(stage: &Path, root: &Path) -> Result<(), String> {
    let executable = env::current_exe().map_err(|_| PACK)?;
    let archive = executable.parent().ok_or(PACK)?.join("english-runtime.zip");
    check_local(&archive)?;
    let mut file = BufReader::new(fs::File::open(archive).map_err(|_| PACK)?);
    let mut hash = Sha256::new();
    let mut block = vec![0_u8; 128 * 1024];
    loop {
        let n = file.read(&mut block).map_err(|_| PACK)?;
        if n == 0 {
            break;
        }
        hash.update(&block[..n]);
    }
    if format!("{:x}", hash.finalize()) != env!("OATS_PORTABLE_DIGEST") {
        return Err(PACK.into());
    }
    file.rewind().map_err(|_| PACK)?;
    let mut archive = zip::ZipArchive::new(file).map_err(|_| PACK)?;
    let mut remaining = 1024 * 1024 * 1024_u64;
    for i in 0..archive.len() {
        let mut entry = archive.by_index(i).map_err(|_| PACK)?;
        let path = entry.enclosed_name().ok_or(PACK)?;
        if entry.name().contains([':', '\\']) || !entry.is_file()
            || path.components().any(|c| !matches!(c, Component::Normal(_)))
        {
            return Err(PACK.into());
        }
        remaining = remaining.checked_sub(entry.size()).ok_or(PACK)?;
        let target = stage.join(path);
        fs::create_dir_all(target.parent().ok_or(PACK)?).map_err(|_| ISOLATION)?;
        let mut dest = fs::OpenOptions::new().write(true).create_new(true)
            .open(target).map_err(|_| ISOLATION)?;
        let expected = entry.size();
        if io::copy(&mut entry, &mut dest).map_err(|_| ISOLATION)? != expected {
            return Err(PACK.into());
        }
    }

    // Resolve only validated, relative template fields against the final
    // directory, never the temporary folder or a developer's machine.
    let mut config: Value = serde_json::from_slice(
        &fs::read(stage.join("english-template.json")).map_err(|_| PACK)?,
    ).map_err(|_| PACK)?;
    for field in ["/python_executable", "/worker_script", "/registry_path",
                  "/preview_english_path", "/speech_gate/model_path"] {
        let value = config.pointer_mut(field).ok_or(PACK)?;
        let relative = Path::new(value.as_str().ok_or(PACK)?);
        if relative.as_os_str().is_empty()
            || relative.components().any(|c| !matches!(c, Component::Normal(_)))
            || if field == "/preview_english_path" {
                !stage.join(relative).is_dir()
            } else {
                !stage.join(relative).is_file()
            }
        {
            return Err(PACK.into());
        }
        *value = Value::String(root.join(relative).to_str().ok_or(ISOLATION)?.to_owned());
    }
    let python = config["python_executable"].clone();
    config["models"]["nemotron"]["python_executable"] = python;
    if config["network_inference"] != false || config["summaries_enabled"] != false {
        return Err(PACK.into());
    }
    let bytes = serde_json::to_vec_pretty(&config).map_err(|_| PACK)?;
    fs::write(stage.join("runtime.json"), bytes).map_err(|_| ISOLATION)?;
    // A new empty database prevents the legacy import on first launch.
    if !stage.join("meeting_minutes.sqlite").is_file() {
        return Err(PACK.into());
    }
    fs::write(stage.join("preview-version"), REVISION).map_err(|_| ISOLATION)?;
    Ok(())
}

pub(super) fn bootstrap(_local: &Path, root: &Path) -> Result<(), String> {
    let parent = root.parent().ok_or(ISOLATION)?;
    fs::create_dir_all(parent).map_err(|_| ISOLATION)?;
    check_local(parent)?;
    let stage = tempfile::Builder::new().prefix("setup-").tempdir_in(parent)
        .map_err(|_| ISOLATION)?;
    install_contents(stage.path(), root)?;
    // Publish the whole tree at once. Windows refuses to replace an
    // existing directory. A failed first launch can be retried unchanged.
    fs::rename(stage.path(), root).map_err(|_| ISOLATION.to_owned())
}
