//! The main window requests installation explicitly. Only the bundled installer
//! and fixed setup options can run. Captures and job snapshots are never inputs.
use tauri::Manager;

#[derive(Clone, serde::Serialize)]
pub(crate) struct Status {
    running: bool,
    ready: bool,
    english_ready: bool,
    can_install_english: bool,
    can_upgrade_trelis: bool,
    multilingual: bool,
    error: Option<String>,
}

static INSTALL: std::sync::Mutex<(bool, Option<String>)> = std::sync::Mutex::new((false, None));

fn check_window(window: &tauri::WebviewWindow) -> Result<(), String> {
    if !cfg!(target_os = "macos") || window.label() != "main" {
        return Err("Open Mac setup from the main Oats window.".into());
    }
    Ok(())
}

#[tauri::command]
pub(crate) fn mac_setup_status(window: tauri::WebviewWindow) -> Result<Option<Status>, String> {
    if !cfg!(target_os = "macos") { return Ok(None); }
    check_window(&window)?;
    let state = INSTALL.lock().map_err(|e| e.to_string())?.clone();
    let profiles = crate::local_transcription::get_local_stt_profiles()?;
    let available = |model: &str| profiles.iter().any(|p| p["model"] == model && p["available"] == true);
    let native_live = profiles.iter().any(|p| p["id"] == "trelis-auto" && p["available"] == true
        && p["backend"] == "mlx" && p["live_replay_supported"] == true
        && p["available_language_modes"].as_array().is_some_and(|langs|
            ["english", "hindi", "hinglish"].iter().all(|lang| langs.iter().any(|item| item == *lang))));
    let english = profiles.iter().any(|p| p["id"] == "nemotron-20" && p["preview_english"] == true
        && p["streaming_language_modes"].as_array().is_some_and(|langs| langs.iter().any(|lang| lang == "english")));
    let can_install_english = !crate::local_workspace::data_root()?.join("runtime.json").exists()
        && window.app_handle().path().resource_dir().is_ok_and(|p| {
            p.join("mac-setup/stt_lab/live-english/tokens.txt").is_file()
        });
    Ok(Some(Status {
        running: state.0,
        english_ready: english,
        can_install_english,
        // The previous CPU installation may already have every language but
        // still needs the Apple silicon runtime for live Trelis and sign-in.
        can_upgrade_trelis: cfg!(target_arch = "aarch64") && available("trelis") && !native_live,
        ready: native_live || (available("trelis") && profiles.iter().any(|p| p["id"] == "nemotron-20"
            && (option_env!("NEXT_PUBLIC_OATS_LIVE_PREVIEW") != Some("1") || p["preview_english"] == true)
            && p["streaming_language_modes"].as_array().is_some_and(|langs| langs.iter().any(|lang| lang == "english")))),
        multilingual: available("nemotron") && available("indicconformer"),
        error: state.1,
    }))
}

#[tauri::command]
pub(crate) async fn install_mac_speech(window: tauri::WebviewWindow, multilingual: bool,
                                      english_only: Option<bool>) -> Result<(), String> {
    check_window(&window)?;
    let update_lease = crate::updates::start_lease()?;
    let payload = window.app_handle().path().resource_dir().map_err(|e| e.to_string())?.join("mac-setup");
    let root = crate::local_workspace::data_root()?;
    let english_only = english_only.unwrap_or(false);
    if english_only && (multilingual || root.join("runtime.json").exists()) {
        return Err("Choose full setup to add languages or update an existing speech installation.".into());
    }
    if crate::audio::recording_commands::capture_in_progress() || crate::dictation::is_busy()
        || crate::local_transcription::update_work_active()? {
        return Err("Finish recording and speech processing before starting setup.".into());
    }
    {
        let mut state = INSTALL.lock().map_err(|e| e.to_string())?;
        if state.0 { return Err("Speech setup is already running.".into()); }
        *state = (true, None);
    }
    let result = tauri::async_runtime::spawn_blocking(move || {
        // Setup reads resources inside oats.app until its last step.
        let _lease = update_lease;
        install(&payload, &root, multilingual, english_only)
    })
        .await.map_err(|e| e.to_string()).and_then(|result| result);
    *INSTALL.lock().map_err(|e| e.to_string())? = (false, result.clone().err());
    result
}

fn install(payload: &std::path::Path, root: &std::path::Path, multilingual: bool, english_only: bool) -> Result<(), String> {
    use std::{fs, process::{Command, Stdio}};
    // Setup runs its own offline model checks, then atomically selects a runtime.
    // Re-read that runtime before the next background load, including on failure.
    #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
    let _pause = crate::local_transcription::mac_trelis::pause(root);
    let script = payload.join("stt_lab/tools/setup_macos.py");
    let archive = payload.join("python.tar.gz");
    if !script.is_file() || !archive.is_file() {
        return Err("The Mac setup files are missing. Reinstall Oats from the disk image.".into());
    }
    // Keep the base interpreter stable for existing virtual environments and
    // snapshots even if the application bundle is moved or upgraded.
    let parent = root.join("packages");
    fs::create_dir_all(&parent).map_err(|e| e.to_string())?;
    let base = parent.join(format!("python-3.12.16-20261215-{}", std::env::consts::ARCH));
    let python = base.join("bin/python3");
    if !python.is_file() {
        let unpack = tempfile::tempdir_in(&parent).map_err(|e| e.to_string())?;
        let status = Command::new("/usr/bin/tar").arg("-xzf").arg(&archive).arg("-C").arg(unpack.path())
            .status().map_err(|e| e.to_string())?;
        if !status.success() || !unpack.path().join("python/bin/python3").is_file() {
            return Err("Could not unpack Python. Check free disk space and retry.".into());
        }
        fs::rename(unpack.path().join("python"), &base).map_err(|e| e.to_string())?;
    }
    let log = fs::File::create(root.join("mac-setup.log")).map_err(|e| e.to_string())?;
    let mut setup = Command::new(python);
    setup.args(["-I", "-B"]).arg(script).arg("--data-root").arg(root)
        .env("HF_HUB_DISABLE_TELEMETRY", "1").env("PIP_DISABLE_PIP_VERSION_CHECK", "1")
        .stdin(Stdio::null()).stdout(log.try_clone().map_err(|e| e.to_string())?).stderr(log);
    if multilingual { setup.arg("--multilingual"); }
    if english_only { setup.arg("--english-only"); }
    let status = setup.status().map_err(|e| e.to_string())?;
    if !status.success() {
        return Err(format!("Speech setup failed. Check your connection and disk space, then retry. Details are in {}.",
            root.join("mac-setup.log").display()));
    }
    Ok(())
}
