// audio/recording_commands.rs
//
// Slim Tauri command layer for recording functionality.
// Delegates to transcription and recording modules for actual implementation.

use anyhow::Result;
use log::{debug, error, info, warn};
use serde::{Deserialize, Serialize};
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc, Mutex,
};
use tauri::{AppHandle, Emitter, Runtime};

use super::{
    recording_manager::RecordingStartError,
    parse_audio_device,
    default_input_device,   // Get default microphone
    default_output_device,  // Get default system audio
    RecordingManager,
};
use super::device_monitor::{DeviceEvent, DeviceMonitorType};

// Import transcription modules
use super::transcription::{
    reset_speech_detected_flag,
};

// Re-export TranscriptUpdate for backward compatibility
pub use super::transcription::TranscriptUpdate;
pub use super::recording_shutdown::StopOutcome;

// ============================================================================
// GLOBAL STATE
// ============================================================================

// Simple recording state tracking
static IS_RECORDING: AtomicBool = AtomicBool::new(false);
pub(crate) static CAPTURE_START_LOCK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

/// Owned teardown remains quarantined after a caller's deadline expires.
/// Callback capture can already be stopped while devices/writer still release.
static IS_RECORDING_STOPPING: AtomicBool = AtomicBool::new(false);
static STOP_TASK: Mutex<Option<tokio::sync::watch::Sender<super::recording_shutdown::Completion>>> = Mutex::new(None);
static LAST_RECORDING_ERROR: Mutex<Option<String>> = Mutex::new(None);
static LAST_CAPTURE: Mutex<Option<super::durable_capture::CaptureInfo>> = Mutex::new(None);
static LAST_DURATION: Mutex<Option<f64>> = Mutex::new(None);
static LAST_STOP_FAILED: AtomicBool = AtomicBool::new(false);
static STOP_DEADLINE_EXPIRED: AtomicBool = AtomicBool::new(false);
static CAPTURE_RECOVERY_RESTART: AtomicBool = AtomicBool::new(false);

pub(crate) fn recovery_restart_requested() -> bool { CAPTURE_RECOVERY_RESTART.load(Ordering::SeqCst) }

/// Called only by the explicit recovery action after the frontend saves notes
/// and confirms that the unfinished audio tail may be lost. Ordinary Quit and
/// timed-out Finish never force an exit.
#[tauri::command]
pub async fn restart_after_capture_failure<R: Runtime>(app:AppHandle<R>) -> Result<(),String> {
    let guard = CAPTURE_START_LOCK.lock().await;
    if !IS_RECORDING_STOPPING.load(Ordering::SeqCst) || !STOP_DEADLINE_EXPIRED.load(Ordering::SeqCst) {
        return Err("A recovery restart is available only after recording shutdown has exceeded its deadline.".into());
    }
    CAPTURE_RECOVERY_RESTART.store(true,Ordering::SeqCst);
    drop(guard);
    app.request_restart();
    Ok(())
}

/// Recording is live and not being torn down — the only state in which the
/// mic-disconnect fallback should run or report.
fn recording_live() -> bool {
    IS_RECORDING.load(Ordering::SeqCst) && !IS_RECORDING_STOPPING.load(Ordering::SeqCst)
}

/// Recording is live AND the global manager is still the session `s` belongs to.
/// Used by the mic-disconnect fallback to refuse acting on a *later* recording
/// after a Stop/Start swapped the manager out from under an in-flight task.
///
/// NOTE: this locks `RECORDING_MANAGER`. Never call it while already holding
/// that lock (e.g. inside a `RECORDING_MANAGER.lock()` scope) — the std Mutex
/// is non-reentrant and it would self-deadlock. All current callers invoke it
/// outside any held lock; keep it that way.
fn session_live(s: &Arc<super::RecordingState>) -> bool {
    recording_live()
        && RECORDING_MANAGER
            .lock()
            .unwrap()
            .as_ref()
            .map_or(false, |m| Arc::ptr_eq(m.get_state(), s))
}

/// Shared start-path finalize. Both start commands MUST call this so a new
/// start path can't silently ship with a per-session flag left unreset (e.g.
/// the mic-recovery budget already exhausted).
fn finalize_recording_start() {
    info!("🔍 Setting IS_RECORDING to true and resetting SPEECH_DETECTED_EMITTED");
    IS_RECORDING.store(true, Ordering::SeqCst);
    *LAST_RECORDING_ERROR.lock().unwrap() = None;
    let capture = RECORDING_MANAGER.lock().unwrap().as_ref().and_then(|m|m.capture_info());
    *LAST_CAPTURE.lock().unwrap() = capture;
    *LAST_DURATION.lock().unwrap() = None;
    LAST_STOP_FAILED.store(false, Ordering::SeqCst);
    STOP_DEADLINE_EXPIRED.store(false, Ordering::SeqCst);
    MIC_FALLBACK_FAILED_ATTEMPTS.store(0, Ordering::SeqCst); // fresh mic-recovery budget per session
    reset_speech_detected_flag(); // reset speech-detected emit latch for the new session
}

// Global recording manager and transcription task to keep them alive during recording
static RECORDING_MANAGER: Mutex<Option<RecordingManager>> = Mutex::new(None);

#[tauri::command]
pub fn get_active_capture() -> Result<Option<super::durable_capture::CaptureInfo>,String> {
    Ok(RECORDING_MANAGER.lock().map_err(|e|e.to_string())?.as_ref().and_then(|manager|manager.capture_info()))
}

/// Read a small in-memory snapshot of the active recording's accepted source PCM.
#[tauri::command]
pub async fn recording_audio_health() -> Result<super::durable_capture::health::RecordingAudioHealth, String> {
    use super::durable_capture::health::RecordingAudioHealth;
    let manager = RECORDING_MANAGER.lock().map_err(|error| error.to_string())?;
    if !recording_live() {
        return Ok(RecordingAudioHealth::inactive());
    }
    Ok(manager.as_ref().map_or_else(RecordingAudioHealth::inactive, RecordingManager::audio_health))
}

// Listener ID for proper cleanup - prevents microphone from staying active after recording stops
static TRANSCRIPT_LISTENER_ID: Mutex<Option<tauri::EventId>> = Mutex::new(None);

const TRANSCRIPTION_RUNTIME_START_ERROR_CODE: &str =
    "TRANSCRIPTION_RUNTIME_INITIALIZATION_FAILED";
const TRANSCRIPTION_RUNTIME_USER_MESSAGE: &str = "Speech recognition could not initialize. Restart oats. If the problem continues, repair or reinstall the app.";

// ============================================================================
// PUBLIC TYPES
// ============================================================================

#[derive(Debug, Deserialize)]
pub struct RecordingArgs {
    pub save_path: String,
}

#[derive(Debug, Serialize, Clone)]
pub struct TranscriptionStatus {
    pub chunks_in_queue: usize,
    pub is_processing: bool,
    pub last_activity_ms: u64,
}

fn map_recording_start_error<R: Runtime>(
    app: &AppHandle<R>,
    error: RecordingStartError,
) -> String {
    crate::tray::update_tray_menu(app);

    match error {
        RecordingStartError::TranscriptionRuntime(source) => {
            error!("Failed to initialize speech recognition: {source:#}");
            let error = RecordingStartError::TranscriptionRuntime(source);
            if let Err(emit_error) = app.emit("transcription-error", serde_json::json!({
                "error": error.to_string(),
                "userMessage": TRANSCRIPTION_RUNTIME_USER_MESSAGE,
                "actionable": false,
                "phase": "startup"
            })) {
                error!("Failed to emit transcription runtime startup error: {emit_error}");
            }
            TRANSCRIPTION_RUNTIME_START_ERROR_CODE.to_string()
        }
        RecordingStartError::Other(error) => format!("Failed to start recording: {error}"),
    }
}

// ============================================================================
// DEVICE RESOLUTION
// ============================================================================

/// Resolve the microphone to record with: requested device (if it actually
/// enumerates) → system default → none (system-audio-only recording).
///
/// The device picker has no "no microphone" option: choosing "Default
/// Microphone" sends `None`, so `None` here means "use the system default",
/// NOT "record without a mic". A specifically-requested mic that isn't in
/// cpal's current enumeration (a stale saved device, or a Continuity
/// "iPhone Microphone" that isn't available right now) is downgraded to the
/// system default — the same `default_input_device()` helper the
/// mid-recording disconnect path uses — so start never hard-fails with
/// "Device not found".
///
/// Emits at most one event per call:
/// - `mic-device-switched` — a specific mic was requested but unavailable,
///   and we fell back to the default (reuses the existing frontend listener).
/// - `mic-unavailable` — no usable mic at all; recording proceeds with
///   system audio only. If system audio is also unavailable, start_streams'
///   own guard reports it.
/// Resolving `None` to the default is the user's actual choice, so it's silent.
///
/// ponytail: sync pre-flight substitution (matches Pro), not catch-and-retry —
/// stream.rs keeps its hard-fail as the last line of defense. cpal calls
/// block briefly either way.
fn resolve_mic_or_default<R: Runtime>(
    app: &AppHandle<R>,
    requested_name: Option<&str>,
) -> Option<Arc<super::AudioDevice>> {
    use cpal::traits::{DeviceTrait, HostTrait};

    let requested_specific = requested_name.is_some();

    if let Some(name) = requested_name {
        match parse_audio_device(name) {
            Ok(device) => {
                let exists = cpal::default_host()
                    .input_devices()
                    .map(|mut it| it.any(|d| d.name().map(|n| n == device.name).unwrap_or(false)))
                    .unwrap_or(false);
                if exists {
                    info!("✅ Using requested microphone: '{}'", device.name);
                    return Some(Arc::new(device));
                }
                warn!(
                    "⚠️ Requested mic '{}' not enumerated — falling back to system default",
                    device.name
                );
            }
            Err(e) => {
                warn!(
                    "⚠️ Requested mic '{}' not available: {} — falling back to system default",
                    name, e
                );
            }
        }
    }

    match default_input_device() {
        Ok(device) => {
            info!("✅ Using default microphone: '{}'", device.name);
            if requested_specific {
                // Tell the user their selected mic wasn't available and which
                // mic is actually recording. Reuses the mic-device-switched
                // listener the disconnect path wires up.
                let _ = app.emit(
                    "mic-device-switched",
                    serde_json::json!({ "device_name": device.name }),
                );
            }
            Some(Arc::new(device))
        }
        Err(e) => {
            warn!("❌ No microphone available: {} — recording system audio only", e);
            let _ = app.emit("mic-unavailable", serde_json::json!({}));
            None
        }
    }
}

/// System-audio analog of `resolve_mic_or_default`: `Some(name)` -> parse it,
/// falling back to the default output if unparseable; `None` ("Default System
/// Audio" in the UI) -> default output. Returns `None` only when no output
/// device exists — system audio is optional, mic-only recording proceeds.
///
/// ponytail: no cpal enumeration check (unlike the mic helper) — Linux system
/// devices are Pulse/ALSA monitor *inputs* tagged Output, so output_devices()
/// would false-negative them. stream.rs still hard-fails on a missing device.
fn resolve_system_or_default(requested_name: Option<&str>) -> Option<Arc<super::AudioDevice>> {
    // Core Audio captures a global mix following the current output. Keep
    // the wake and disconnect monitor on that device even after a route change.
    #[cfg(target_os = "macos")]
    let _ = requested_name;
    #[cfg(not(target_os = "macos"))]
    if let Some(name) = requested_name {
        match parse_audio_device(name) {
            Ok(device) => {
                info!("✅ Using requested system audio: '{}'", device.name);
                return Some(Arc::new(device));
            }
            Err(e) => warn!(
                "⚠️ Requested system audio '{}' not available: {} — falling back to system default",
                name, e
            ),
        }
    }

    match default_output_device() {
        Ok(device) => {
            info!("✅ Using default system audio: '{}'", device.name);
            Some(Arc::new(device))
        }
        Err(e) => {
            warn!("⚠️ No system audio available: {} — recording will continue with microphone only", e);
            None
        }
    }
}

/// Wake idle audio hardware before checking microphone callbacks, and finish
/// validation before creating any recording resources.
#[cfg(target_os = "macos")]
async fn prepare_audio_for_recording<R: Runtime>(
    app: &AppHandle<R>,
    requested_mic: Option<&str>,
    system_device: Option<&super::AudioDevice>,
) -> Result<Option<Arc<super::AudioDevice>>, String> {
    use cpal::traits::{DeviceTrait, HostTrait};

    let wake_name = system_device
        .map(|s| s.name.clone())
        .or_else(|| {
            cpal::default_host()
                .default_output_device()
                .and_then(|d| d.name().ok())
        });
    if let Some(name) = wake_name {
        if let Err(e) = super::recording_manager::wake_audio_connection(&name).await {
            warn!("[AUDIO_WAKE] Wake failed: {} — proceeding anyway", e);
        }
    }

    let mic = resolve_mic_or_default(app, requested_mic);
    if let Some(input) = &mic {
        if let Err(e) = super::devices::verify_microphone_access(input.name.clone()).await {
            if system_device.is_none() {
                return Err(format!("Microphone unavailable: {e}"));
            }
            warn!("Microphone unavailable, trying system audio only: {e}");
            let _ = app.emit("mic-unavailable", serde_json::json!({
                "reason":"microphone_access_failed", "system_audio_only":true
            }));
            return Ok(None);
        }
    }
    Ok(mic)
}

// ============================================================================
// RECORDING COMMANDS
// ============================================================================

fn emit_capture_error<R: Runtime>(app: &AppHandle<R>, error: &super::AudioError) {
    #[cfg(target_os = "macos")]
    if error.is_recoverable() {
        let _ = app.emit("recording-warning", error.user_message());
        return;
    }
    let _ = app.emit("recording-error", error.user_message());
}

/// Start recording with default devices
pub async fn start_recording<R: Runtime>(app: AppHandle<R>) -> Result<(), String> {
    start_recording_with_meeting_name(app, None).await
}

/// Start recording with default devices and optional meeting name
pub async fn start_recording_with_meeting_name<R: Runtime>(
    app: AppHandle<R>,
    meeting_name: Option<String>,
) -> Result<(), String> {
    info!(
        "Starting recording with default devices, meeting: {:?}",
        meeting_name
    );

    crate::local_transcription::prioritize_user_work();
    let engine_lifecycle_guard = CAPTURE_START_LOCK.lock().await;
    if recovery_restart_requested() { return Err("oats is restarting to recover the recording. Wait for it to reopen.".into()); }
    if IS_RECORDING_STOPPING.load(Ordering::SeqCst) { return Err(super::recording_shutdown::STOP_PENDING.into()); }
    let _update_start = crate::updates::start_lease()?;
    if crate::dictation::is_busy() { return Err("Finish or cancel dictation before starting a meeting recording.".into()); }
    crate::dictation::release_idle_model();

    // Check if already recording
    let current_recording_state = IS_RECORDING.load(Ordering::SeqCst);
    info!("🔍 IS_RECORDING state check: {}", current_recording_state);
    if current_recording_state {
        return Err("Recording already in progress".to_string());
    }

    // Capture owns no ASR model. The local worker consumes committed source
    // chunks and can start/restart independently of recording.

    // Notify frontend that startup has begun (surfaces STARTING state)
    app.emit("recording-starting", serde_json::json!({
        "message": "Recording initialization started"
    })).map_err(|e| e.to_string())?;

    // Load recording preferences to get auto_save AND device preferences
    let (auto_save, preferred_mic_name, preferred_system_name) =
        match super::recording_preferences::load_recording_preferences(&app).await {
            Ok(prefs) => {
                info!("📋 Loaded recording preferences: auto_save={}, preferred_mic={:?}, preferred_system={:?}",
                      prefs.auto_save, prefs.preferred_mic_device, prefs.preferred_system_device);
                (prefs.auto_save, prefs.preferred_mic_device, prefs.preferred_system_device)
            }
            Err(e) => {
                warn!("Failed to load recording preferences, using defaults: {}", e);
                (true, None, None)
            }
        };

    #[cfg(not(target_os = "macos"))]
    let microphone_device = resolve_mic_or_default(&app, preferred_mic_name.as_deref());

    let system_device = resolve_system_or_default(preferred_system_name.as_deref());

    #[cfg(target_os = "macos")]
    let microphone_device = prepare_audio_for_recording(
        &app, preferred_mic_name.as_deref(), system_device.as_deref(),
    ).await?;

    // Async-first approach - no more blocking operations!
    info!("🚀 Starting async recording initialization");

    // Create new recording manager only after startup validation succeeds
    let mut manager = RecordingManager::new();

    // Always ensure a meeting name is set so incremental saver initializes
    let effective_meeting_name = meeting_name.clone().unwrap_or_else(|| {
        // Example: Meeting 2025-10-03_08-25-23
        let now = chrono::Local::now();
        format!(
            "Meeting {}",
            now.format("%Y-%m-%d_%H-%M-%S")
        )
    });
    manager.set_meeting_name(Some(effective_meeting_name));

    // Set up error callback
    let app_for_error = app.clone();
    manager.set_error_callback(move |error| {
        emit_capture_error(&app_for_error, error);
    });

    // Start recording with resolved devices (replaces start_recording_with_defaults_and_auto_save call)
    let microphone_open_expected = microphone_device.is_some();
    let transcription_receiver = manager
        .start_recording(microphone_device, system_device, auto_save)
        .await
        .map_err(|error| map_recording_start_error(&app, error))?;

    if microphone_open_expected && manager.get_state().get_microphone_device().is_none() {
        let _ = app.emit("mic-unavailable", serde_json::json!({"reason":"microphone_open_failed","system_audio_only":true}));
    }

    // Take the device event receiver BEFORE storing manager globally.
    // A background task will process device events (hot-swap) without frontend polling.
    let device_event_receiver = manager.take_device_event_receiver();
    let session = manager.get_state().clone();
    let capture_info = manager.capture_info();
    spawn_capture_health_monitor(app.clone(), session.clone());

    // Store the manager globally to keep it alive
    {
        let mut global_manager = RECORDING_MANAGER.lock().unwrap();
        *global_manager = Some(manager);
    }

    // Spawn background device event processor (mic-disconnect fallback).
    if let Some(receiver) = device_event_receiver {
        spawn_device_event_processor(app.clone(), receiver, session);
    }

    // Flip recording live + reset per-session flags (speech-detected latch,
    // mic-recovery budget). Shared with the other start path — see helper.
    finalize_recording_start();
    drop(engine_lifecycle_guard);

    // Isolated local workers are started explicitly from persisted audio.
    drop(transcription_receiver);

    // CRITICAL: Listen for transcript-update events and save to recording manager
    // This enables transcript history persistence for page reload sync
    // Store listener ID for cleanup during stop_recording to ensure microphone is released
    {
        use tauri::Listener;
        let listener_id = app.listen("transcript-update", move |event: tauri::Event| {
            // Parse the transcript update from the event payload
            if let Ok(update) = serde_json::from_str::<TranscriptUpdate>(event.payload()) {
                // Create structured transcript segment
                let segment = crate::audio::recording_saver::TranscriptSegment {
                    id: format!("seg_{}", update.sequence_id),
                    text: update.text.clone(),
                    audio_start_time: update.audio_start_time,
                    audio_end_time: update.audio_end_time,
                    duration: update.duration,
                    display_time: update.timestamp.clone(), // Use wall-clock timestamp for display
                    confidence: update.confidence,
                    sequence_id: update.sequence_id,
                };

                // Save to recording manager
                if let Ok(manager_guard) = RECORDING_MANAGER.lock() {
                    if let Some(manager) = manager_guard.as_ref() {
                        manager.add_transcript_segment(segment);
                    }
                }
            }
        });
        let mut global_listener = TRANSCRIPT_LISTENER_ID.lock().unwrap();
        *global_listener = Some(listener_id);
        info!("✅ Transcript-update event listener registered for history persistence");
    }

    // Emit success event
    app.emit("recording-started", serde_json::json!({
        "message": "Recording started successfully with parallel processing",
        "devices": ["Default Microphone", "Default System Audio"],
        "workers": 0,
        "capture": capture_info,
        "transcription_mode": "local_worker"
    })).map_err(|e| e.to_string())?;

    // Update tray menu to reflect recording state
    crate::tray::update_tray_menu(&app);

    info!("✅ Recording started successfully with async-first approach");

    Ok(())
}

/// Start recording with specific devices
pub async fn start_recording_with_devices<R: Runtime>(
    app: AppHandle<R>,
    mic_device_name: Option<String>,
    system_device_name: Option<String>,
) -> Result<(), String> {
    start_recording_with_devices_and_meeting(app, mic_device_name, system_device_name, None).await
}

/// Start recording with specific devices and optional meeting name
pub async fn start_recording_with_devices_and_meeting<R: Runtime>(
    app: AppHandle<R>,
    mic_device_name: Option<String>,
    system_device_name: Option<String>,
    meeting_name: Option<String>,
) -> Result<(), String> {
    info!(
        "Starting recording with specific devices: mic={:?}, system={:?}, meeting={:?}",
        mic_device_name, system_device_name, meeting_name
    );

    crate::local_transcription::prioritize_user_work();
    let engine_lifecycle_guard = CAPTURE_START_LOCK.lock().await;
    if recovery_restart_requested() { return Err("oats is restarting to recover the recording. Wait for it to reopen.".into()); }
    if IS_RECORDING_STOPPING.load(Ordering::SeqCst) { return Err(super::recording_shutdown::STOP_PENDING.into()); }
    let _update_start = crate::updates::start_lease()?;
    if crate::dictation::is_busy() { return Err("Finish or cancel dictation before starting a meeting recording.".into()); }
    crate::dictation::release_idle_model();

    // Check if already recording
    let current_recording_state = IS_RECORDING.load(Ordering::SeqCst);
    info!("🔍 IS_RECORDING state check: {}", current_recording_state);
    if current_recording_state {
        return Err("Recording already in progress".to_string());
    }

    // Capture owns no ASR model. The local worker consumes committed source
    // chunks and can start/restart independently of recording.

    // Notify frontend that startup has begun (surfaces STARTING state)
    app.emit("recording-starting", serde_json::json!({
        "message": "Recording initialization started"
    })).map_err(|e| e.to_string())?;

    #[cfg(not(target_os = "macos"))]
    let mic_device = resolve_mic_or_default(&app, mic_device_name.as_deref());

    let system_device = resolve_system_or_default(system_device_name.as_deref());

    #[cfg(target_os = "macos")]
    let mic_device = prepare_audio_for_recording(
        &app, mic_device_name.as_deref(), system_device.as_deref(),
    ).await?;

    // Async-first approach for custom devices - no more blocking operations!
    info!("🚀 Starting async recording initialization with custom devices");

    // Create new recording manager
    let mut manager = RecordingManager::new();

    // Load recording preferences to check auto_save setting
    let auto_save = match super::recording_preferences::load_recording_preferences(&app).await {
        Ok(prefs) => {
            info!("📋 Loaded recording preferences: auto_save={}", prefs.auto_save);
            prefs.auto_save
        }
        Err(e) => {
            warn!("Failed to load recording preferences, defaulting to auto_save=true: {}", e);
            true // Default to saving if preferences can't be loaded
        }
    };

    // Always ensure a meeting name is set so incremental saver initializes
    let effective_meeting_name = meeting_name.clone().unwrap_or_else(|| {
        let now = chrono::Local::now();
        format!(
            "Meeting {}",
            now.format("%Y-%m-%d_%H-%M-%S")
        )
    });
    manager.set_meeting_name(Some(effective_meeting_name));

    // Set up error callback
    let app_for_error = app.clone();
    manager.set_error_callback(move |error| {
        emit_capture_error(&app_for_error, error);
    });

    // Start recording with specified devices and auto_save setting
    let microphone_open_expected = mic_device.is_some();
    let transcription_receiver = manager
        .start_recording(mic_device, system_device, auto_save)
        .await
        .map_err(|error| map_recording_start_error(&app, error))?;

    if microphone_open_expected && manager.get_state().get_microphone_device().is_none() {
        let _ = app.emit("mic-unavailable", serde_json::json!({"reason":"microphone_open_failed","system_audio_only":true}));
    }

    // Take the device event receiver BEFORE storing manager globally.
    // A background task will process device events (hot-swap) without frontend polling.
    let device_event_receiver = manager.take_device_event_receiver();
    let session = manager.get_state().clone();
    let capture_info = manager.capture_info();
    spawn_capture_health_monitor(app.clone(), session.clone());

    // Store the manager globally to keep it alive
    {
        let mut global_manager = RECORDING_MANAGER.lock().unwrap();
        *global_manager = Some(manager);
    }

    // Spawn background device event processor (mic-disconnect fallback).
    if let Some(receiver) = device_event_receiver {
        spawn_device_event_processor(app.clone(), receiver, session);
    }

    // Flip recording live + reset per-session flags (speech-detected latch,
    // mic-recovery budget). Shared with the other start path — see helper.
    finalize_recording_start();
    drop(engine_lifecycle_guard);

    // Isolated local workers are started explicitly from persisted audio.
    drop(transcription_receiver);

    // CRITICAL: Listen for transcript-update events and save to recording manager
    // This enables transcript history persistence for page reload sync
    // Store listener ID for cleanup during stop_recording to ensure microphone is released
    {
        use tauri::Listener;
        let listener_id = app.listen("transcript-update", move |event: tauri::Event| {
            // Parse the transcript update from the event payload
            if let Ok(update) = serde_json::from_str::<TranscriptUpdate>(event.payload()) {
                // Create structured transcript segment
                let segment = crate::audio::recording_saver::TranscriptSegment {
                    id: format!("seg_{}", update.sequence_id),
                    text: update.text.clone(),
                    audio_start_time: update.audio_start_time,
                    audio_end_time: update.audio_end_time,
                    duration: update.duration,
                    display_time: update.timestamp.clone(), // Use wall-clock timestamp for display
                    confidence: update.confidence,
                    sequence_id: update.sequence_id,
                };

                // Save to recording manager
                if let Ok(manager_guard) = RECORDING_MANAGER.lock() {
                    if let Some(manager) = manager_guard.as_ref() {
                        manager.add_transcript_segment(segment);
                    }
                }
            }
        });
        let mut global_listener = TRANSCRIPT_LISTENER_ID.lock().unwrap();
        *global_listener = Some(listener_id);
        info!("✅ Transcript-update event listener registered for history persistence");
    }

    // Emit success event
    app.emit("recording-started", serde_json::json!({
        "message": "Recording started with custom devices and parallel processing",
        "devices": [
            mic_device_name.unwrap_or_else(|| "Default Microphone".to_string()),
            system_device_name.unwrap_or_else(|| "Default System Audio".to_string())
        ],
        "workers": 0,
        "capture": capture_info,
        "transcription_mode": "local_worker"
    })).map_err(|e| e.to_string())?;

    // Update tray menu to reflect recording state
    crate::tray::update_tray_menu(&app);

    info!("✅ Recording started with custom devices using async-first approach");

    Ok(())
}

/// Return the terminal result when no recording is active, including a failure
/// that completed between a state snapshot and a Check finish request.
pub(crate) fn last_stop_outcome() -> Result<StopOutcome, String> {
    if LAST_STOP_FAILED.load(Ordering::SeqCst) {
        Err(LAST_RECORDING_ERROR.lock().unwrap().clone().unwrap_or_else(|| "Source audio needs recovery.".into()))
    } else {
        Ok(StopOutcome::Finished)
    }
}

/// Stop recording with optimized graceful shutdown ensuring NO transcript chunks are lost
pub async fn stop_recording<R: Runtime>(app: AppHandle<R>, _args: RecordingArgs) -> Result<StopOutcome, String> {
    let capture_guard = CAPTURE_START_LOCK.lock().await;
    let pending = STOP_TASK.lock().unwrap().as_ref().map(|sender|sender.subscribe());
    let receiver = if let Some(receiver) = pending {
        receiver
    } else {
        let manager = RECORDING_MANAGER.lock().unwrap().take();
        let Some(manager) = manager else {
            IS_RECORDING.store(false, Ordering::SeqCst);
            IS_RECORDING_STOPPING.store(false, Ordering::SeqCst);
            drop(capture_guard);
            emit_recording_state(&app).await;
            return last_stop_outcome();
        };
        IS_RECORDING_STOPPING.store(true, Ordering::SeqCst);
        // Freeze duration and reject new callbacks before teardown is scheduled.
        manager.get_state().stop_recording();
        *LAST_DURATION.lock().unwrap() = manager.get_state().get_recording_duration();
        IS_RECORDING.store(false, Ordering::SeqCst);
        *LAST_CAPTURE.lock().unwrap() = manager.capture_info();
        let (sender, receiver) = tokio::sync::watch::channel(None);
        *STOP_TASK.lock().unwrap() = Some(sender.clone());
        let task_app = app.clone();
        let task_capture = manager.capture_info();
        tokio::spawn(async move {
            // A supervisor observes panics too. The owned worker outlives every
            // timed-out caller, keeping unsafe concurrent capture quarantined.
            let result = tokio::spawn(finish_recording(task_app.clone(), manager)).await
                .map_err(|error|format!("Recording finalization failed: {error}. Source chunks are retained for recovery."))
                .and_then(|result|result);
            let result_for_waiters = result.as_ref().map(|_|()).map_err(Clone::clone);
            {
                let _guard = CAPTURE_START_LOCK.lock().await;
                LAST_STOP_FAILED.store(result_for_waiters.is_err(), Ordering::SeqCst);
                if let Err(error) = &result_for_waiters { *LAST_RECORDING_ERROR.lock().unwrap() = Some(error.clone()); }
                IS_RECORDING_STOPPING.store(false, Ordering::SeqCst);
                STOP_DEADLINE_EXPIRED.store(false, Ordering::SeqCst);
                *STOP_TASK.lock().unwrap() = None;
                // Publish this session's terminal events before a fresh Start
                // can acquire the lifecycle lease and publish newer events.
                match result {
                    Ok(payload) => {
                        let _ = task_app.emit("capture-finalized", &payload["capture"]);
                        let _ = task_app.emit("transcription-complete", serde_json::json!({"capture_only":true,"pending_local_transcription":true}));
                        let _ = task_app.emit("recording-stopped", payload);
                    }
                    Err(error) => {
                        let _ = task_app.emit("recording-interrupted", serde_json::json!({"capture":task_capture,"error":error}));
                        let _ = task_app.emit("recording-error", &error);
                    }
                }
                let _ = sender.send(Some(result_for_waiters));
            }
            emit_recording_state(&task_app).await;
            crate::tray::update_tray_menu(&task_app);
        });
        receiver
    };
    let observed_capture = LAST_CAPTURE.lock().unwrap().as_ref().map(|capture|capture.session_id.clone());
    drop(capture_guard);
    emit_recording_state(&app).await;
    let result = super::recording_shutdown::wait(receiver, super::recording_shutdown::STOP_WAIT).await;
    if matches!(&result, Ok(StopOutcome::Finishing))
        && IS_RECORDING_STOPPING.load(Ordering::SeqCst) {
        let guard = CAPTURE_START_LOCK.lock().await;
        if IS_RECORDING_STOPPING.load(Ordering::SeqCst)
            && LAST_CAPTURE.lock().unwrap().as_ref().map(|capture|capture.session_id.clone()) == observed_capture {
            STOP_DEADLINE_EXPIRED.store(true, Ordering::SeqCst);
        }
        drop(guard);
        emit_recording_state(&app).await;
    }
    result
}

async fn finish_recording<R: Runtime>(app: AppHandle<R>, mut manager: RecordingManager) -> Result<serde_json::Value, String> {
    let _ = app.emit("recording-shutdown-progress", serde_json::json!({"stage":"stopping_audio","message":"Saving source audio...","progress":20}));
    let result = manager.stop_streams_and_force_flush().await;
    // A hot-swap temporarily owns streams outside the manager. Its guard must
    // release too before a new recording can own audio devices safely.
    while device_recovery_in_progress() {
        tokio::time::sleep(std::time::Duration::from_millis(50)).await;
    }
    {
        use tauri::Listener;
        if let Some(listener_id) = TRANSCRIPT_LISTENER_ID.lock().unwrap().take() { app.unlisten(listener_id); }
    }
    if let Err(error) = result {
        let message = format!("Source audio needs recovery: {error:#}");
        return Err(message);
    }
    manager.save_recording_only(&app).await.map_err(|e| e.to_string())?;
    let capture = manager.capture_info();
    Ok(serde_json::json!({
        "message":"Source audio saved", "folder_path":manager.get_meeting_folder(),
        "meeting_name":manager.get_meeting_name(), "capture":capture,
        "pending_local_transcription":true
    }))
}

fn device_recovery_in_progress() -> bool {
    #[cfg(any(target_os = "windows", target_os = "macos"))]
    let system = SYSTEM_SWAP_IN_PROGRESS.load(Ordering::SeqCst);
    #[cfg(not(any(target_os = "windows", target_os = "macos")))]
    let system = false;
    MIC_SWAP_IN_PROGRESS.load(Ordering::SeqCst) || system
}

async fn emit_recording_state<R: Runtime>(app: &AppHandle<R>) {
    let _ = app.emit("recording-state-changed", get_recording_state().await);
}

fn spawn_capture_health_monitor<R: Runtime>(app: AppHandle<R>, session: Arc<super::RecordingState>) {
    tokio::spawn(async move {
        // Start publishes the manager and flags while holding this lease.
        let started = CAPTURE_START_LOCK.lock().await;
        drop(started);
        let mut warned_about_drops = false;
        #[cfg(target_os = "macos")]
        let mut checked_system_audio = false;
        loop {
            if !session_live(&session) { return; }
            #[cfg(target_os = "macos")]
            if !checked_system_audio && session.is_active() {
                if session.get_system_device().is_none() {
                    let _ = app.emit("recording-warning", "Only the microphone is recording. Check the output device and allow Oats in System Settings > Privacy & Security > Screen & System Audio Recording.");
                    checked_system_audio = true;
                } else if session.get_active_recording_duration().unwrap_or(0.0) >= 15.0 {
                    checked_system_audio = true;
                    if !session.has_system_callbacks() {
                        let _ = app.emit("recording-warning", "No system audio has arrived. If another app is playing sound, check Oats in System Settings > Privacy & Security > Screen & System Audio Recording.");
                    } else if !session.has_system_sound() {
                        let _ = app.emit("recording-warning", "Computer audio has been silent so far. If another app is playing sound, check Oats in System Settings > Privacy & Security > Screen & System Audio Recording. Recording continues.");
                    }
                }
            }
            if let Some(message) = super::recording_shutdown::stop_reason(session.is_recording(), session.get_recording_duration().unwrap_or(0.0), session.capture_error()) {
                *LAST_RECORDING_ERROR.lock().unwrap() = Some(message.clone());
                let _ = app.emit("recording-error", &message);
                let _ = stop_recording(app.clone(), RecordingArgs { save_path:String::new() }).await;
                return;
            }
            if !warned_about_drops && session.dropped_capture_samples() > 0 {
                warned_about_drops = true;
                let _ = app.emit("recording-warning", "Recording continues, but some audio was lost while saving fell behind. You can keep recording or stop to review the saved audio.");
            }
            tokio::time::sleep(std::time::Duration::from_secs(1)).await;
        }
    });
}

/// Check if recording is active
pub async fn is_recording() -> bool {
    capture_in_progress()
}

pub(crate) fn capture_in_progress() -> bool {
    IS_RECORDING.load(Ordering::SeqCst) || IS_RECORDING_STOPPING.load(Ordering::SeqCst) || recovery_restart_requested()
}

/// Get recording statistics
pub async fn get_transcription_status() -> TranscriptionStatus {
    TranscriptionStatus {
        chunks_in_queue: 0,
        is_processing: IS_RECORDING.load(Ordering::SeqCst),
        last_activity_ms: 0,
    }
}

/// Pause the current recording
#[tauri::command]
pub async fn pause_recording<R: Runtime>(app: AppHandle<R>) -> Result<(), String> {
    info!("Pausing recording");

    // Check if currently recording
    if !IS_RECORDING.load(Ordering::SeqCst) {
        return Err("No recording is currently active".to_string());
    }

    // Access the recording manager and pause it
    let manager_guard = RECORDING_MANAGER.lock().unwrap();
    if let Some(manager) = manager_guard.as_ref() {
        manager.pause_recording().map_err(|e| e.to_string())?;

        // Emit pause event to frontend
        app.emit(
            "recording-paused",
            serde_json::json!({
                "message": "Recording paused"
            }),
        )
        .map_err(|e| e.to_string())?;

        // Update tray menu to reflect paused state
        crate::tray::update_tray_menu(&app);

        info!("Recording paused successfully");
        Ok(())
    } else {
        Err("No recording manager found".to_string())
    }
}

/// Resume the current recording
#[tauri::command]
pub async fn resume_recording<R: Runtime>(app: AppHandle<R>) -> Result<(), String> {
    info!("Resuming recording");

    // Check if currently recording
    if !IS_RECORDING.load(Ordering::SeqCst) {
        return Err("No recording is currently active".to_string());
    }

    // Access the recording manager and resume it
    let manager_guard = RECORDING_MANAGER.lock().unwrap();
    if let Some(manager) = manager_guard.as_ref() {
        manager.resume_recording().map_err(|e| e.to_string())?;

        // Emit resume event to frontend
        app.emit(
            "recording-resumed",
            serde_json::json!({
                "message": "Recording resumed"
            }),
        )
        .map_err(|e| e.to_string())?;

        // Update tray menu to reflect resumed state
        crate::tray::update_tray_menu(&app);

        info!("Recording resumed successfully");
        Ok(())
    } else {
        Err("No recording manager found".to_string())
    }
}

/// Check if recording is currently paused
#[tauri::command]
pub async fn is_recording_paused() -> bool {
    let manager_guard = RECORDING_MANAGER.lock().unwrap();
    if let Some(manager) = manager_guard.as_ref() {
        manager.is_paused()
    } else {
        false
    }
}

/// Get detailed recording state
#[tauri::command]
pub async fn get_recording_state() -> serde_json::Value {
    let is_recording = IS_RECORDING.load(Ordering::SeqCst);
    let is_stopping = IS_RECORDING_STOPPING.load(Ordering::SeqCst) || recovery_restart_requested();
    let can_restart = is_stopping && STOP_DEADLINE_EXPIRED.load(Ordering::SeqCst);
    let last_error = LAST_RECORDING_ERROR.lock().unwrap().clone();
    let capture = LAST_CAPTURE.lock().unwrap().clone();
    let manager_guard = RECORDING_MANAGER.lock().unwrap();

    if let Some(manager) = manager_guard.as_ref() {
        serde_json::json!({
            "is_recording": is_recording,
            "is_stopping": is_stopping, "last_error":last_error, "capture":capture,
            "can_restart_after_capture_failure":can_restart,
            "max_duration_seconds":super::durable_capture::MAX_CAPTURE_SECONDS,
            "is_paused": manager.is_paused(),
            "is_active": manager.is_active(),
            "recording_duration": manager.get_recording_duration(),
            "active_duration": manager.get_active_recording_duration(),
            "total_pause_duration": manager.get_total_pause_duration(),
            "current_pause_duration": manager.get_current_pause_duration()
        })
    } else {
        serde_json::json!({
            "is_recording": is_recording,
            "is_stopping": is_stopping, "last_error":last_error, "capture":capture,
            "can_restart_after_capture_failure":can_restart,
            "max_duration_seconds":super::durable_capture::MAX_CAPTURE_SECONDS,
            "is_paused": false,
            "is_active": false,
            "recording_duration": *LAST_DURATION.lock().unwrap(),
            "active_duration": null,
            "total_pause_duration": 0.0,
            "current_pause_duration": null
        })
    }
}

/// Get the meeting folder path for the current recording
/// Returns the path if a meeting name was set and folder structure initialized
#[tauri::command]
pub async fn get_meeting_folder_path() -> Result<Option<String>, String> {
    let manager_guard = RECORDING_MANAGER.lock().unwrap();
    if let Some(manager) = manager_guard.as_ref() {
        Ok(manager.get_meeting_folder().map(|p| p.to_string_lossy().to_string()))
    } else {
        Ok(None)
    }
}

/// Get accumulated transcript segments from current recording session
/// Used for syncing frontend state after page reload during active recording
#[tauri::command]
pub async fn get_transcript_history() -> Result<Vec<crate::audio::recording_saver::TranscriptSegment>, String> {
    let manager_guard = RECORDING_MANAGER.lock().unwrap();

    if let Some(manager) = manager_guard.as_ref() {
        Ok(manager.get_transcript_segments())
    } else {
        Ok(Vec::new()) // No recording active, return empty
    }
}

/// Get meeting name from current recording session
/// Used for syncing frontend state after page reload during active recording
#[tauri::command]
pub async fn get_recording_meeting_name() -> Result<Option<String>, String> {
    let manager_guard = RECORDING_MANAGER.lock().unwrap();

    if let Some(manager) = manager_guard.as_ref() {
        Ok(manager.get_meeting_name())
    } else {
        Ok(None)
    }
}

// ============================================================================
// DEVICE MONITORING COMMANDS (AirPods/Bluetooth disconnect/reconnect support)
// ============================================================================

/// Get information about the active audio output device
/// Used to warn users about Bluetooth playback issues
#[tauri::command]
pub async fn get_active_audio_output() -> Result<super::playback_monitor::AudioOutputInfo, String> {
    super::playback_monitor::get_active_audio_output()
        .await
        .map_err(|e| format!("Failed to get audio output info: {}", e))
}


// ============================================================================
// MIC HOT-SWAP (disconnect recovery)
// ============================================================================

// Guard against concurrent mic hot-swap tasks. Only used by the disconnect
// fallback path (trigger_mic_fallback_to_default) — the "chase the new
// default" auto-swap has been removed.
static MIC_SWAP_IN_PROGRESS: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);

// Bounded retry budget for the disconnect fallback (P1 #2). Counts COMPLETED
// failed attempts; MIC_SWAP_IN_PROGRESS still prevents overlapping swaps.
static MIC_FALLBACK_FAILED_ATTEMPTS: std::sync::atomic::AtomicU32 = std::sync::atomic::AtomicU32::new(0);
const MAX_MIC_FALLBACK_ATTEMPTS: u32 = 3;

/// Perform mic hot-swap using phased locking — never holds RECORDING_MANAGER during I/O
/// except the brief mic-stream stop in Phase 1.
/// If CPAL hangs during stream creation, only this task blocks; stop flow stays unblocked.
async fn perform_mic_hot_swap_task<R: Runtime>(
    new_device_name: String,
    session: &Arc<super::RecordingState>,
    app: AppHandle<R>,
) -> Result<(), String> {
    info!("[HOT_SWAP] Starting mic hot-swap to '{}'", new_device_name);

    match do_mic_swap(&new_device_name, session).await {
        Ok(()) => {
            info!("[HOT_SWAP] Mic switched to '{}'", new_device_name);
            let _ = app.emit("mic-device-switched", serde_json::json!({
                "device_name": new_device_name
            }));
            Ok(())
        }
        Err(e) => {
            if !session_live(session) {
                return Err(e);
            }
            warn!("[HOT_SWAP] First attempt failed: {} — retrying in 500ms", e);
            tokio::time::sleep(tokio::time::Duration::from_millis(500)).await;

            match do_mic_swap(&new_device_name, session).await {
                Ok(()) => {
                    info!("[HOT_SWAP] Mic switched to '{}' on retry", new_device_name);
                    let _ = app.emit("mic-device-switched", serde_json::json!({
                        "device_name": new_device_name
                    }));
                    Ok(())
                }
                Err(e) => {
                    error!("[HOT_SWAP] Mic swap failed after retry: {}", e);
                    if session_live(session) {
                        let _ = app.emit("mic-swap-failed", serde_json::json!({
                            "error": e,
                            "device_name": new_device_name
                        }));
                    }
                    Err(e)
                }
            }
        }
    }
}

/// Phased mic swap — lock is never held during async I/O.
async fn do_mic_swap(device_name: &str, session: &Arc<super::RecordingState>) -> Result<(), String> {
    // Phase 1: Lock briefly — verify identity, take old stream OUT (no teardown under lock)
    let old_mic = {
        let mut guard = RECORDING_MANAGER.lock().unwrap();
        let manager = guard.as_mut().ok_or_else(|| "Recording manager not available".to_string())?;
        if !manager.is_recording() {
            return Err("Recording stopped — aborting mic hot-swap".to_string());
        }
        if !Arc::ptr_eq(manager.get_state(), session) {
            return Err("Session changed before hot-swap — aborting".to_string());
        }
        manager.take_mic_stream_for_swap()
    }; // lock released

    // Tear down the dead mic OUTSIDE the lock — cpal stop()/drop on a
    // disconnected BT device can stall on the CoreAudio HAL lock; doing it
    // under RECORDING_MANAGER would freeze stop_recording (deep-review #2).
    // Non-fatal: the replacement stream is created next regardless, so a
    // teardown error/stall on the already-dead device must not abort the swap.
    if let Some(s) = old_mic {
        if let Err(e) = tokio::task::spawn_blocking(move || s.stop()).await.map_err(|e|e.to_string())? {
            warn!("[HOT_SWAP] Failed to stop old mic stream (proceeding): {}", e);
        }
    }

    // Phase 2: Async I/O WITHOUT lock — may be slow, that's OK
    tokio::time::sleep(tokio::time::Duration::from_millis(50)).await;

    // Build the AudioDevice directly from the name — the caller
    // (trigger_mic_fallback_to_default) already resolved it via
    // default_input_device(). Skipping list_audio_devices() here avoids a
    // full cpal enumeration on the exact BT-transition hot path where it's
    // known to hang 100+ s (see H2 in PR-175 review). The real device
    // validation happens inside AudioStream::create → get_device_and_config
    // which does a targeted host.input_devices() lookup by name.
    let device_arc = std::sync::Arc::new(super::AudioDevice::new(
        device_name.to_string(),
        super::DeviceType::Input,
    ));

    info!("[HOT_SWAP] Creating new mic stream for '{}' (lock released)", device_name);
    let new_stream = super::stream::AudioStream::create(
        device_arc.clone(),
        session.clone(),
        super::recording_state::DeviceType::Microphone,
        None,
    ).await.map_err(|e| format!("Failed to create mic stream: {}", e))?;

    // Resolve the current default output OUTSIDE the lock — a CoreAudio stall here
    // must not block stop_recording (which needs RECORDING_MANAGER). (P1 #1)
    let system_name = default_output_device().ok().map(|d| d.name);

    // Phase 3: Lock briefly — install ONLY if still the same session
    {
        let mut guard = RECORDING_MANAGER.lock().unwrap();
        match guard.as_mut() {
            Some(manager) if Arc::ptr_eq(manager.get_state(), session) => {
                manager.set_mic_stream_after_swap(new_stream, device_arc, system_name);
                session.capture_event("device_switched", serde_json::json!({"track":"microphone","device_name":device_name}));
                info!("[HOT_SWAP] Mic hot-swap to '{}' completed", device_name);
            }
            Some(_) => {
                return Err("Session changed during hot-swap — discarding stale mic stream".to_string());
            }
            None => {
                return Err("Recording manager gone during hot-swap".to_string());
            }
        }
    } // lock released

    Ok(())
}

/// Background processor for device monitor events during a recording session.
///
/// The ONLY mid-recording mic switch that is allowed is the fallback from a
/// dead device to the system default, triggered by the device monitor's
/// DeviceDisconnected event. Any other device event is explicitly ignored —
/// recording stays on whatever device was picked at start time until the
/// meeting ends.
///
/// Rationale: auto-swapping to a freshly-connected BT device during recording
/// triggers a reliable hang inside cpal's stream creation on macOS. Locking
/// the device at start eliminates that hang and also makes the recording
/// session predictable.
///
/// The task stops automatically when the receiver is dropped (recording
/// ends / monitor stops).
fn spawn_device_event_processor<R: Runtime>(
    app: AppHandle<R>,
    mut receiver: tokio::sync::mpsc::UnboundedReceiver<DeviceEvent>,
    session: Arc<super::RecordingState>,
) {
    tokio::spawn(async move {
        info!("[DEVICE_EVENTS] Background event processor started");

        while let Some(event) = receiver.recv().await {
            // Skip if recording has stopped
            if !recording_live() {
                info!("[DEVICE_EVENTS] Recording stopped — ignoring event: {:?}", event);
                continue;
            }

            match event {
                DeviceEvent::DeviceDisconnected { ref device_name, ref device_type } => {
                    session.capture_event("device_disconnected", serde_json::json!({"device_name":device_name,"device_type":format!("{:?}",device_type)}));
                    info!("[DEVICE_EVENTS] Device disconnected: '{}' ({:?})", device_name, device_type);
                    // The only automatic mid-recording mic change allowed:
                    // when the active microphone dies, fall back to the
                    // system default input. Triggered after the device
                    // monitor's polling threshold fires.
                    #[cfg(any(target_os = "windows", target_os = "macos"))]
                    if matches!(device_type, DeviceMonitorType::SystemAudio) {
                        let app = app.clone(); let session = session.clone(); let name = device_name.clone();
                        tokio::spawn(async move { recover_system_device(app, session, name).await; });
                    }
                    if matches!(device_type, DeviceMonitorType::Microphone) {
                        let name = device_name.clone();
                        let app_clone = app.clone();
                        let session = session.clone();
                        tokio::spawn(async move {
                            trigger_mic_fallback_to_default(app_clone, name, session).await;
                        });
                    }
                }
                DeviceEvent::DeviceReconnected { ref device_name, ref device_type } => {
                    session.capture_event("device_reconnected", serde_json::json!({"device_name":device_name,"device_type":format!("{:?}",device_type)}));
                    // Per product decision: once we have fallen back to the
                    // built-in mic we stay there for the rest of the meeting.
                    // This is intentional — just log and do nothing.
                    info!("[DEVICE_EVENTS] Device reconnected: '{}' ({:?}) — staying on current mic (fallback is sticky)", device_name, device_type);
                }
                DeviceEvent::DeviceListChanged => {
                    debug!("[DEVICE_EVENTS] Device list changed");
                }
            }
        }
        info!("[DEVICE_EVENTS] Background event processor stopped (channel closed)");
    });
}

/// Disconnect fallback: swap the active mic to the system default input
/// device. Triggered from the background device event processor after the
/// device monitor's polling threshold (3 × 2s) fires `DeviceDisconnected`
/// for the active microphone.
///
/// `disconnected_name` is the device that just died. We keep it to detect
/// the edge case where macOS hasn't yet updated the system default input
/// away from the dead device — we wait and retry in that case rather than
/// swapping back to the same broken device.
///
/// This function takes the MIC_SWAP_IN_PROGRESS guard itself; the caller
/// must NOT already hold it. If a swap is somehow already running this
/// returns immediately.
async fn trigger_mic_fallback_to_default<R: Runtime>(
    app: AppHandle<R>,
    disconnected_name: String,
    session: Arc<super::RecordingState>,
) {
    if !session_live(&session) {
        info!(
            "[MIC_FALLBACK] Not recording — skipping fallback for '{}'",
            disconnected_name
        );
        return;
    }

    if MIC_FALLBACK_FAILED_ATTEMPTS.load(Ordering::SeqCst) >= MAX_MIC_FALLBACK_ATTEMPTS {
        warn!(
            "[MIC_FALLBACK] {} failed attempts reached — giving up on '{}' (terminal event already announced)",
            MAX_MIC_FALLBACK_ATTEMPTS, disconnected_name
        );
        return;
    }

    if MIC_SWAP_IN_PROGRESS
        .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
        .is_err()
    {
        info!(
            "[MIC_FALLBACK] Swap already in progress — skipping fallback for '{}'",
            disconnected_name
        );
        return;
    }

    // Guard that clears MIC_SWAP_IN_PROGRESS on any return path below so a
    // panic or early return can't leave the flag stuck.
    struct SwapGuard;
    impl Drop for SwapGuard {
        fn drop(&mut self) {
            MIC_SWAP_IN_PROGRESS.store(false, Ordering::SeqCst);
        }
    }
    let _guard = SwapGuard;

    info!(
        "[MIC_FALLBACK] Starting fallback from disconnected device '{}'",
        disconnected_name
    );

    // Let macOS finish swapping the system default input away from the dead
    // device. 150ms is enough in practice for the built-in mic to become the
    // default when an explicitly-selected BT device disconnects.
    tokio::time::sleep(tokio::time::Duration::from_millis(150)).await;

    // A Stop-A/Start-B during the sleep swapped our session out. Bail silently —
    // emitting or spending the recovery budget here would fire against B with
    // A's device. Covers the default_input_device() error branch below.
    if !session_live(&session) {
        info!("[MIC_FALLBACK] Session no longer live after wait — aborting fallback for '{}'", disconnected_name);
        return;
    }

    // Query the current system default input. If it still reports the
    // disconnected device, back off once more and re-query — this handles
    // the edge case where the OS hasn't propagated the change yet.
    let fallback_name = match default_input_device() {
        Ok(dev) => dev.name,
        Err(e) => {
            error!("[MIC_FALLBACK] Failed to query default input device: {}", e);
            let _ = app.emit(
                "mic-swap-failed",
                serde_json::json!({
                    "error": format!("Failed to query default input: {}", e),
                    "device_name": disconnected_name,
                }),
            );
            let n = MIC_FALLBACK_FAILED_ATTEMPTS.fetch_add(1, Ordering::SeqCst) + 1;
            if n == MAX_MIC_FALLBACK_ATTEMPTS {
                let _ = app.emit(
                    "mic-recovery-exhausted",
                    serde_json::json!({ "device_name": disconnected_name }),
                );
            }
            return;
        }
    };

    let fallback_name = if fallback_name == disconnected_name {
        warn!(
            "[MIC_FALLBACK] Default input still reports disconnected device '{}' — retrying after 300ms",
            disconnected_name
        );
        tokio::time::sleep(tokio::time::Duration::from_millis(300)).await;
        if !session_live(&session) {
            info!("[MIC_FALLBACK] Session no longer live after retry wait — aborting fallback for '{}'", disconnected_name);
            return;
        }
        match default_input_device() {
            Ok(dev) if dev.name != disconnected_name => dev.name,
            Ok(dev) => {
                error!(
                    "[MIC_FALLBACK] Default input still '{}' after retry — aborting fallback",
                    dev.name
                );
                let _ = app.emit(
                    "mic-swap-failed",
                    serde_json::json!({
                        "error": "System default input still reports disconnected device after retry",
                        "device_name": disconnected_name,
                    }),
                );
                let n = MIC_FALLBACK_FAILED_ATTEMPTS.fetch_add(1, Ordering::SeqCst) + 1;
                if n == MAX_MIC_FALLBACK_ATTEMPTS {
                    let _ = app.emit(
                        "mic-recovery-exhausted",
                        serde_json::json!({ "device_name": disconnected_name }),
                    );
                }
                return;
            }
            Err(e) => {
                error!("[MIC_FALLBACK] Failed to re-query default input device: {}", e);
                let _ = app.emit(
                    "mic-swap-failed",
                    serde_json::json!({
                        "error": format!("Failed to re-query default input: {}", e),
                        "device_name": disconnected_name,
                    }),
                );
                let n = MIC_FALLBACK_FAILED_ATTEMPTS.fetch_add(1, Ordering::SeqCst) + 1;
                if n == MAX_MIC_FALLBACK_ATTEMPTS {
                    let _ = app.emit(
                        "mic-recovery-exhausted",
                        serde_json::json!({ "device_name": disconnected_name }),
                    );
                }
                return;
            }
        }
    } else {
        fallback_name
    };

    info!(
        "[MIC_FALLBACK] Falling back '{}' → '{}'",
        disconnected_name, fallback_name
    );

    // macOS Core Audio pre-wake for the hot-swap path — before we call the
    // rebuild path (which internally calls `AudioDeviceStart` on the new
    // mic), play 150ms of digital silence through the current system
    // output device to force the Core Audio hardware unit out of its idle
    // power state. Without this, `AudioDeviceStart` can return `noErr` but
    // the IO proc will not fire for 10-30 seconds until some other audio
    // nudges the hardware awake — the "backend idle until you play YouTube"
    // symptom from earlier testing.
    //
    // `wake_audio_connection_for_swap` has a built-in fallback: if the
    // current system device name doesn't enumerate (e.g. the BT output just
    // disappeared), it plays through `default_output_device()` instead,
    // which on macOS will now be the built-in speakers — exactly the
    // hardware unit we want to wake for the fallback mic.
    //
    // Non-fatal: on error we log and proceed to the swap anyway. A failed
    // wake is strictly better than no wake.
    #[cfg(target_os = "macos")]
    {
        // Read from the captured session directly (no manager lock) — this
        // stays correct even if the global manager has since been swapped by
        // a Stop/Start of a different session.
        let sys_device_name = session.get_system_device().map(|d| d.name.clone());
        if let Some(name) = sys_device_name {
            match super::recording_manager::wake_audio_connection_for_swap(&name).await {
                Ok(()) => info!("[MIC_FALLBACK] Pre-swap audio wake completed"),
                Err(e) => warn!(
                    "[MIC_FALLBACK] Pre-swap audio wake failed: {} — proceeding anyway",
                    e
                ),
            }
        } else {
            log::debug!("[MIC_FALLBACK] No system device recorded — skipping pre-swap wake");
        }
    }

    // Stop may have started during the sleeps above — bail before touching
    // the (possibly already taken) manager.
    if !session_live(&session) {
        info!("[MIC_FALLBACK] Recording stopping — aborting fallback for '{}'", disconnected_name);
        return;
    }

    // perform_mic_hot_swap_task performs its own retry-once logic on failure
    // and emits the mic-device-switched / mic-swap-failed events, so we can
    // just delegate here. It does NOT touch MIC_SWAP_IN_PROGRESS internally.
    match perform_mic_hot_swap_task(fallback_name.clone(), &session, app.clone()).await {
        Ok(()) => {
            info!(
                "[MIC_FALLBACK] Fallback complete: now recording via '{}'",
                fallback_name
            );
            MIC_FALLBACK_FAILED_ATTEMPTS.store(0, Ordering::SeqCst);
        }
        Err(e) => {
            error!("[MIC_FALLBACK] Fallback swap failed: {}", e);
            if !session_live(&session) {
                return;
            }
            let n = MIC_FALLBACK_FAILED_ATTEMPTS.fetch_add(1, Ordering::SeqCst) + 1;
            if n == MAX_MIC_FALLBACK_ATTEMPTS {
                let _ = app.emit(
                    "mic-recovery-exhausted",
                    serde_json::json!({ "device_name": disconnected_name }),
                );
            }
        }
    }
}

// Loopback recovery mirrors microphone recovery, with a separate bounded guard.
#[cfg(any(target_os = "windows", target_os = "macos"))]
static SYSTEM_SWAP_IN_PROGRESS: AtomicBool = AtomicBool::new(false);

#[cfg(any(target_os = "windows", target_os = "macos"))]
async fn recover_system_device<R: Runtime>(app: AppHandle<R>, session: Arc<super::RecordingState>, disconnected: String) {
    if SYSTEM_SWAP_IN_PROGRESS.compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst).is_err() { return; }
    struct Guard;
    impl Drop for Guard { fn drop(&mut self) { SYSTEM_SWAP_IN_PROGRESS.store(false, Ordering::SeqCst); } }
    let _guard = Guard;
    let mut last_error = String::new();
    for _ in 0..3 {
        if !session_live(&session) { return; }
        let result = swap_system_to_default(&session).await;
        match result {
            Ok(name) => {
                session.capture_event("device_switched", serde_json::json!({"track":"system","device_name":name}));
                let _ = app.emit("system-device-switched", serde_json::json!({"device_name":name}));
                return;
            }
            Err(error) => last_error = error,
        }
        tokio::time::sleep(std::time::Duration::from_millis(500)).await;
    }
    if session_live(&session) {
        session.capture_event("device_recovery_failed", serde_json::json!({"track":"system","device_name":disconnected,"error":last_error}));
        let _ = app.emit("recording-warning", format!("System audio unavailable; microphone continues. {last_error}"));
    }
}

#[cfg(any(target_os = "windows", target_os = "macos"))]
async fn swap_system_to_default(session: &Arc<super::RecordingState>) -> Result<String, String> {
    let old = {
        let mut guard = RECORDING_MANAGER.lock().unwrap();
        let manager = guard.as_mut().ok_or("Recording manager missing")?;
        if !manager.is_recording() || !Arc::ptr_eq(manager.get_state(), session) { return Err("Session changed".into()); }
        manager.take_system_stream_for_swap()
    };
    if let Some(stream) = old {
        let _ = tokio::task::spawn_blocking(move || stream.stop()).await.map_err(|e|e.to_string())?;
    }
    let device = Arc::new(default_output_device().map_err(|e|e.to_string())?);
    let stream = super::stream::AudioStream::create(device.clone(), session.clone(), super::recording_state::DeviceType::System, None).await.map_err(|e|e.to_string())?;
    let name = device.name.clone();
    let mut guard = RECORDING_MANAGER.lock().unwrap();
    let manager = guard.as_mut().ok_or("Recording ended during loopback recovery")?;
    if !manager.is_recording() || !Arc::ptr_eq(manager.get_state(), session) { return Err("Session changed".into()); }
    manager.set_system_stream_after_swap(stream, device);
    Ok(name)
}

/// Source-session recovery is independent of transcript presence and legacy
/// 30-second mixed-audio checkpoints. Existing recordings are never migrated.
#[tauri::command]
pub async fn list_recoverable_captures(state: tauri::State<'_, crate::state::AppState>) -> Result<Vec<serde_json::Value>, String> {
    let root = super::recording_preferences::get_default_recordings_folder();
    if !root.exists() { return Ok(Vec::new()); }
    let linked: Vec<String> = sqlx::query_scalar("SELECT folder_path FROM meetings WHERE folder_path IS NOT NULL")
        .fetch_all(state.db_manager.pool()).await.map_err(|e|e.to_string())?;
    let linked: std::collections::HashSet<String> = linked.into_iter().map(|path| capture_path_key(std::path::Path::new(&path))).collect();
    let active = RECORDING_MANAGER.lock().unwrap().as_ref().and_then(|m| m.capture_info()).map(|i| i.session_id);
    let mut captures = Vec::new();
    for entry in std::fs::read_dir(&root).map_err(|e|e.to_string())? {
        let entry = entry.map_err(|e|e.to_string())?;
        let directory = entry.path();
        if !directory.join("session.json").is_file() || !directory.join("timeline.jsonl").is_file() { continue; }
        let directory = match checked_capture_directory(&directory) { Ok(path) => path, Err(_) => continue };
        if super::capture_removal::removed(&directory) { continue; }
        // A meeting is created at capture START. Linking alone cannot prove
        // that a crashed recorder reached finalization or recovery.
        let journal=std::fs::read_to_string(directory.join("timeline.jsonl")).unwrap_or_default();
        let finalized=journal.split_inclusive('\n').filter(|line|line.ends_with('\n'))
            .filter_map(|line|serde_json::from_str::<serde_json::Value>(line).ok())
            .any(|row|row["kind"]=="capture_finalized");
        let recovered=std::fs::read(directory.join("metadata.json")).ok()
            .and_then(|bytes|serde_json::from_slice::<serde_json::Value>(&bytes).ok())
            .map(|metadata|metadata["status"]=="recovered").unwrap_or(false);
        let verified=std::fs::read(directory.join("recovery-verified.json")).ok()
            .and_then(|bytes|serde_json::from_slice::<serde_json::Value>(&bytes).ok())
            .map(|report|report["verified"]==true).unwrap_or(false);
        if linked.contains(&capture_path_key(&directory)) && (finalized || recovered) && verified && directory.join("audio.wav").is_file() { continue; }
        let session: serde_json::Value = serde_json::from_slice(&std::fs::read(directory.join("session.json")).map_err(|e|e.to_string())?).map_err(|e|e.to_string())?;
        if session["session_id"].as_str() == active.as_deref() { continue; }
        // Completed or recovered audio without a meeting row must remain
        // discoverable after an interrupted frontend database save.
        captures.push(serde_json::json!({
            "session_id":session["session_id"], "session_dir":directory,
            "meeting_name":session["meeting_name"], "created_at":session["created_at"],
            "audio_only_supported":true
            ,"audio_removal_pending":directory.join(super::capture_removal::TOMBSTONE).exists()
        }));
    }
    Ok(captures)
}

/// Explicitly delete the selected recovery entry's audio, retaining all saved
/// text and identity metadata. Regular verified linked meetings are excluded.
#[tauri::command]
pub async fn delete_recoverable_capture(session_dir:String, state:tauri::State<'_,crate::state::AppState>) -> Result<serde_json::Value,String> {
    let capture_guard = CAPTURE_START_LOCK.lock().await;
    if capture_in_progress() { return Err("Finish the active recording before removing saved source audio.".into()); }
    let directory = checked_capture_directory(std::path::Path::new(&session_dir))?;
    if super::capture_removal::removed(&directory) { return Ok(serde_json::json!({"audio_removed":true,"already_removed":true})); }
    let eligible = list_recoverable_captures(state).await?;
    if !eligible.iter().any(|capture|capture["session_dir"].as_str().map(std::path::Path::new) == Some(directory.as_path())) {
        return Err("This source is no longer a Saved Audio Recovery entry. Delete completed meetings from their meeting page.".into());
    }
    let workers = crate::local_transcription::prepare_capture_removal(&directory).await?;
    tokio::task::spawn_blocking(move || {
        // Ownership outlives a closed/reloaded webview and its cancelled invoke.
        let _capture_guard = capture_guard;
        let _workers = workers;
        super::capture_removal::remove_audio(&directory).map_err(|error|error.to_string())
    })
        .await.map_err(|error|error.to_string())?
}

fn capture_path_key(path: &std::path::Path) -> String {
    let path = std::fs::canonicalize(path).unwrap_or_else(|_| path.to_path_buf());
    let text = path.to_string_lossy().replace('/', "\\");
    #[cfg(target_os = "windows")]
    { text.trim_start_matches("\\\\?\\").trim_end_matches('\\').to_lowercase() }
    #[cfg(not(target_os = "windows"))]
    { text }
}

fn checked_capture_directory(directory: &std::path::Path) -> Result<std::path::PathBuf, String> {
    let root = std::fs::canonicalize(super::recording_preferences::get_default_recordings_folder()).map_err(|e|e.to_string())?;
    let directory = std::fs::canonicalize(directory).map_err(|e|e.to_string())?;
    if directory.parent() != Some(root.as_path()) { return Err("Recovery requires a direct local STTApp source session".into()); }
    let session: serde_json::Value = serde_json::from_slice(&std::fs::read(directory.join("session.json")).map_err(|e|e.to_string())?).map_err(|e|e.to_string())?;
    let id = session["session_id"].as_str().ok_or("Missing capture session identity")?;
    uuid::Uuid::parse_str(id).map_err(|e|e.to_string())?;
    if directory.file_name().and_then(|name|name.to_str()) != Some(id) { return Err("Capture directory/session identity mismatch".into()); }
    Ok(directory)
}

#[tauri::command]
pub async fn recover_local_capture(session_dir: String) -> Result<serde_json::Value, String> {
    crate::local_transcription::prioritize_user_work();
    let _capture_guard = CAPTURE_START_LOCK.lock().await;
    if recovery_restart_requested() { return Err("Wait for oats to reopen before recovering saved audio.".into()); }
    if IS_RECORDING_STOPPING.load(Ordering::SeqCst) { return Err(super::recording_shutdown::STOP_PENDING.into()); }
    let directory = checked_capture_directory(std::path::Path::new(&session_dir))?;
    let active = RECORDING_MANAGER.lock().unwrap().as_ref().and_then(|m|m.capture_info());
    if active.as_ref().map(|info|std::fs::canonicalize(&info.session_dir).ok()) == Some(Some(directory.clone())) {
        return Err("Stop the active recording before recovery".into());
    }
    tokio::task::spawn_blocking(move || -> Result<serde_json::Value, String> {
        let report = super::durable_capture::recover_capture(&directory).map_err(|e|e.to_string())?;
        let session: serde_json::Value = serde_json::from_slice(&std::fs::read(directory.join("session.json")).map_err(|e|e.to_string())?).map_err(|e|e.to_string())?;
        let mut metadata: serde_json::Value = std::fs::read(directory.join("metadata.json")).ok().and_then(|data|serde_json::from_slice(&data).ok()).unwrap_or_else(||serde_json::json!({}));
        if !metadata.is_object() { return Err("Capture metadata is not an object; source chunks retained".into()); }
        metadata["version"] = serde_json::json!("2.0");
        metadata["meeting_id"] = session["session_id"].clone();
        metadata["meeting_name"] = session["meeting_name"].clone();
        metadata["created_at"] = session["created_at"].clone();
        metadata["status"] = serde_json::json!("recovered");
        metadata["completed_at"] = serde_json::json!(chrono::Utc::now().to_rfc3339());
        metadata["duration_seconds"] = report["duration_seconds"].clone();
        metadata["audio_file"] = serde_json::json!("audio.wav");
        metadata["transcript_file"] = serde_json::json!("transcripts.json");
        metadata["sample_rate"] = serde_json::json!(48000);
        let temporary = directory.join("metadata.recovery.part");
        let mut file = std::fs::File::create(&temporary).map_err(|e|e.to_string())?;
        serde_json::to_writer_pretty(&mut file, &metadata).map_err(|e|e.to_string())?;
        file.sync_all().map_err(|e|e.to_string())?; drop(file);
        std::fs::rename(temporary, directory.join("metadata.json")).map_err(|e|e.to_string())?;
        Ok(serde_json::json!({"capture": {"session_id":session["session_id"],"session_dir":directory,"timeline_path":directory.join("timeline.jsonl")},"verification":report,"meeting_name":session["meeting_name"]}))
    }).await.map_err(|e|e.to_string())?
}
