use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Instant;
use tokio::sync::mpsc;
use anyhow::Result;

use super::devices::AudioDevice;
use super::buffer_pool::AudioBufferPool;

/// Device type for audio chunks
#[derive(Debug, Clone, PartialEq)]
pub enum DeviceType {
    Microphone,
    System,
}

/// Audio chunk with metadata for processing
#[derive(Debug, Clone)]
pub struct AudioChunk {
    pub data: Vec<f32>,
    pub sample_rate: u32,
    pub timestamp: f64,
    pub chunk_id: u64,
    pub device_type: DeviceType,
}

/// Processed audio chunk (post-VAD) for recording
#[derive(Debug, Clone)]
pub struct ProcessedAudioChunk {
    pub data: Vec<f32>,
    pub sample_rate: u32,
    pub timestamp: f64,
    pub device_type: DeviceType,
}

/// Comprehensive error types for audio system
#[derive(Debug, Clone)]
pub enum AudioError {
    DeviceDisconnected,
    StreamFailed,
    ProcessingFailed,
    TranscriptionFailed,
    ChannelClosed,
    InitializationFailed,
    ConfigurationError,
    PermissionDenied,
    BufferOverflow,
    SampleRateUnsupported,
}

impl AudioError {
    /// Check if error is recoverable (can attempt reconnection)
    pub fn is_recoverable(&self) -> bool {
        match self {
            // Device disconnect is now recoverable - we can attempt reconnection
            AudioError::DeviceDisconnected => true,
            AudioError::StreamFailed => true,
            AudioError::ProcessingFailed => true,
            AudioError::TranscriptionFailed => true,
            AudioError::ChannelClosed => false,
            AudioError::InitializationFailed => false,
            AudioError::ConfigurationError => false,
            AudioError::PermissionDenied => false,
            AudioError::BufferOverflow => true,
            AudioError::SampleRateUnsupported => false,
        }
    }

    /// Get user-friendly error message
    pub fn user_message(&self) -> &'static str {
        match self {
            AudioError::DeviceDisconnected => "Audio device was disconnected",
            AudioError::StreamFailed => "Audio stream encountered an error",
            AudioError::ProcessingFailed => "Audio processing failed",
            AudioError::TranscriptionFailed => "Speech transcription failed",
            AudioError::ChannelClosed => "Audio channel was closed unexpectedly",
            AudioError::InitializationFailed => "Failed to initialize audio system",
            AudioError::ConfigurationError => "Audio configuration error",
            AudioError::PermissionDenied => "Microphone permission denied",
            AudioError::BufferOverflow => "Audio buffer overflow",
            AudioError::SampleRateUnsupported => "Audio sample rate not supported",
        }
    }
}

/// Recording statistics
#[derive(Debug, Default)]
pub struct RecordingStats {
    pub chunks_processed: u64,
    pub total_duration: f64,
    pub last_activity: Option<Instant>,
}

/// Unified state management for audio recording
pub struct RecordingState {
    // Core recording state
    is_recording: AtomicBool,
    is_paused: AtomicBool,

    // Audio devices
    microphone_device: Mutex<Option<Arc<AudioDevice>>>,
    system_device: Mutex<Option<Arc<AudioDevice>>>,

    // Audio pipeline
    audio_sender: Mutex<Option<mpsc::UnboundedSender<AudioChunk>>>,
    capture_sink: Mutex<Option<super::durable_capture::CaptureSink>>,
    #[cfg(any(target_os = "macos", test))]
    system_callbacks: AtomicBool,
    #[cfg(any(target_os = "macos", test))]
    system_tap: Mutex<super::tap_packets::Session>,

    // Memory optimization
    buffer_pool: AudioBufferPool,

    // Error handling
    error_count: AtomicU32,
    recoverable_error_count: AtomicU32,
    last_error: Mutex<Option<AudioError>>,
    error_callback: Mutex<Option<Box<dyn Fn(&AudioError) + Send + Sync>>>,

    // Statistics
    stats: Mutex<RecordingStats>,

    // Recording start time for accurate timestamps
    recording_start: Mutex<Option<Instant>>,
    recording_end_seconds: Mutex<Option<f64>>,
    // Pause time tracking
    pause_start: Mutex<Option<Instant>>,
    total_pause_duration: Mutex<std::time::Duration>,
}

impl RecordingState {
    pub fn new() -> Arc<Self> {
        Arc::new(Self {
            is_recording: AtomicBool::new(false),
            is_paused: AtomicBool::new(false),
            microphone_device: Mutex::new(None),
            system_device: Mutex::new(None),
            audio_sender: Mutex::new(None),
            capture_sink: Mutex::new(None),
            #[cfg(any(target_os = "macos", test))]
            system_callbacks: AtomicBool::new(false),
            #[cfg(any(target_os = "macos", test))]
            system_tap: Mutex::new(super::tap_packets::Session::default()),
            buffer_pool: AudioBufferPool::new(16, 48000), // Pool of 16 buffers with 48kHz samples capacity
            error_count: AtomicU32::new(0),
            recoverable_error_count: AtomicU32::new(0),
            last_error: Mutex::new(None),
            error_callback: Mutex::new(None),
            stats: Mutex::new(RecordingStats::default()),
            recording_start: Mutex::new(None),
            recording_end_seconds: Mutex::new(None),
            pause_start: Mutex::new(None),
            total_pause_duration: Mutex::new(std::time::Duration::ZERO),
        })
    }

    // Recording control
    pub fn start_recording(&self) -> Result<()> {
        #[cfg(any(target_os = "macos", test))]
        self.system_callbacks.store(false, Ordering::Relaxed);
        let start = Instant::now();
        *self.recording_start.lock().unwrap() = Some(start);
        *self.recording_end_seconds.lock().unwrap() = None;
        #[cfg(any(target_os = "macos", test))]
        self.system_tap.lock().unwrap().start(start);
        self.is_recording.store(true, Ordering::SeqCst);
        self.error_count.store(0, Ordering::SeqCst);
        self.recoverable_error_count.store(0, Ordering::SeqCst);
        *self.last_error.lock().unwrap() = None;
        Ok(())
    }

    pub fn stop_recording(&self) {
        if self.is_recording.swap(false, Ordering::SeqCst) {
            *self.recording_end_seconds.lock().unwrap() = self.recording_start.lock().unwrap().map(|start| start.elapsed().as_secs_f64().min(super::durable_capture::MAX_CAPTURE_SECONDS));
        }
        // The tap queues timed packets outside the CPAL callback path.
        // Drain the accepted input before closing the writer on Stop.
        #[cfg(any(target_os = "macos", test))]
        self.with_system_tap(|tap, sink| tap.suspend(sink, true));
        // Barrier: any callback that saw is_active=true has now enqueued its
        // source data before the writer's producer can be closed.
        let _capture_barrier = self.capture_sink.lock().unwrap();
        self.is_paused.store(false, Ordering::SeqCst);
        // Clear pause tracking when stopping
        *self.pause_start.lock().unwrap() = None;
        // CRITICAL: Clear audio sender to close the pipeline channel
        // This ensures the pipeline loop exits properly after processing all chunks
        *self.audio_sender.lock().unwrap() = None;
        // CRITICAL: Clear device references to release microphone/speaker
        // Without this, Arc<AudioDevice> references persist and keep the mic active
        *self.microphone_device.lock().unwrap() = None;
        *self.system_device.lock().unwrap() = None;
        log::info!("Recording stopped, device references cleared");
    }

    pub fn pause_recording(&self) -> Result<()> {
        if !self.is_recording() {
            return Err(anyhow::anyhow!("Cannot pause when not recording"));
        }
        if self.is_paused() {
            return Err(anyhow::anyhow!("Recording is already paused"));
        }

        self.is_paused.store(true, Ordering::SeqCst);
        #[cfg(any(target_os = "macos", test))]
        self.with_system_tap(|tap, sink| tap.suspend(sink, false));
        self.capture_event("pause", serde_json::json!({}));
        *self.pause_start.lock().unwrap() = Some(Instant::now());
        log::info!("Recording paused");
        Ok(())
    }

    pub fn resume_recording(&self) -> Result<()> {
        if !self.is_recording() {
            return Err(anyhow::anyhow!("Cannot resume when not recording"));
        }
        if !self.is_paused() {
            return Err(anyhow::anyhow!("Recording is not paused"));
        }

        // Calculate pause duration and add to total
        if let Some(pause_start) = self.pause_start.lock().unwrap().take() {
            let pause_duration = pause_start.elapsed();
            *self.total_pause_duration.lock().unwrap() += pause_duration;
            log::info!("Recording resumed after pause of {:.2}s", pause_duration.as_secs_f64());
        }

        self.capture_event("resume", serde_json::json!({}));
        #[cfg(any(target_os = "macos", test))]
        self.system_tap.lock().unwrap().resume(Instant::now());
        self.is_paused.store(false, Ordering::SeqCst);
        Ok(())
    }

    pub fn is_recording(&self) -> bool {
        self.is_recording.load(Ordering::SeqCst)
    }

    pub fn is_paused(&self) -> bool {
        self.is_paused.load(Ordering::SeqCst)
    }

    pub fn is_active(&self) -> bool {
        self.is_recording() && !self.is_paused()
    }

    // Device management
    pub fn set_microphone_device(&self, device: Arc<AudioDevice>) {
        *self.microphone_device.lock().unwrap() = Some(device);
    }

    pub fn set_system_device(&self, device: Arc<AudioDevice>) {
        *self.system_device.lock().unwrap() = Some(device);
    }

    pub fn get_microphone_device(&self) -> Option<Arc<AudioDevice>> {
        self.microphone_device.lock().unwrap().clone()
    }

    pub fn get_system_device(&self) -> Option<Arc<AudioDevice>> {
        self.system_device.lock().unwrap().clone()
    }

    // Audio pipeline management
    pub fn set_capture_sink(&self, sink: super::durable_capture::CaptureSink) {
        *self.capture_sink.lock().unwrap() = Some(sink);
    }

    pub fn has_capture_sink(&self) -> bool {
        self.capture_sink.lock().unwrap().is_some()
    }

    #[cfg(any(target_os = "macos", test))]
    pub fn has_system_callbacks(&self) -> bool {
        self.system_callbacks.load(Ordering::Relaxed) || self.system_tap.lock().unwrap().received
    }

    #[cfg(any(target_os = "macos", test))]
    pub(crate) fn has_system_sound(&self) -> bool {
        self.system_tap.lock().unwrap().audible
    }

    // The callback never acquires these locks. The receiver, device swap,
    // Pause and Stop serialize on the same reader before acquiring the sink.
    #[cfg(any(target_os = "macos", test))]
    fn with_system_tap(&self, apply: impl FnOnce(&mut super::tap_packets::Session, &super::durable_capture::CaptureSink)) {
        let mut tap = self.system_tap.lock().unwrap();
        if let Some(sink) = self.capture_sink.lock().unwrap().as_ref() {
            apply(&mut tap, sink);
        }
    }

    #[cfg(any(target_os = "macos", test))]
    pub(crate) fn attach_system_tap(&self, reader: super::tap_packets::Reader) {
        self.with_system_tap(|tap, sink| {
            if self.is_recording() { tap.attach(reader, sink); }
        });
    }

    #[cfg(any(target_os = "macos", test))]
    pub(crate) fn drain_system_tap(&self) {
        self.with_system_tap(|tap, sink| tap.drain(sink));
    }

    pub fn capture_source(&self, track: &str, rate: u32, timestamp: f64, samples: &[f32]) -> bool {
        let reached_limit = rate > 0 && timestamp + samples.len() as f64 / rate as f64 >= super::durable_capture::MAX_CAPTURE_SECONDS;
        let captured = if let Some(sink) = self.capture_sink.lock().unwrap().as_ref() {
            if self.is_active() {
                let permitted = if rate > 0 { ((super::durable_capture::MAX_CAPTURE_SECONDS - timestamp).max(0.0) * rate as f64).floor() as usize } else { 0 };
                let count = samples.len().min(permitted);
                // A quiet system can deliver digital silence. Only missing
                // callbacks indicate that the capture device may be stalled.
                #[cfg(any(target_os = "macos", test))]
                if count > 0 && track == "system" {
                    self.system_callbacks.store(true, Ordering::Relaxed);
                }
                if count > 0 { sink.audio(track, rate, timestamp, &samples[..count]); }
            }
            // The isolated worker reads durable chunks. Do not feed the legacy
            // VAD/provider path when a source recorder owns this session.
            true
        } else { false };
        // Stop outside the callback barrier mutex. The health monitor schedules
        // normal finalization and an explicit limit notification.
        if captured && reached_limit { self.stop_recording(); }
        captured
    }

    pub fn capture_event(&self, kind: &str, details: serde_json::Value) {
        if let Some(sink) = self.capture_sink.lock().unwrap().as_ref() {
            sink.event(serde_json::json!({"kind":kind, "at_seconds":self.get_recording_duration().unwrap_or(0.0), "details":details}));
        }
    }

    pub fn capture_error(&self) -> Option<String> {
        self.capture_sink.lock().unwrap().as_ref().and_then(|sink| sink.error())
    }

    pub fn dropped_capture_samples(&self) -> u64 {
        self.capture_sink.lock().unwrap().as_ref().map_or(0, |sink| sink.dropped_samples())
    }

    pub fn set_audio_sender(&self, sender: mpsc::UnboundedSender<AudioChunk>) {
        *self.audio_sender.lock().unwrap() = Some(sender);
    }

    pub fn send_audio_chunk(&self, chunk: AudioChunk) -> Result<()> {
        // Don't send audio chunks when paused
        if self.is_paused() {
            return Ok(()); // Silently discard chunks while paused
        }

        if let Some(sender) = self.audio_sender.lock().unwrap().as_ref() {
            sender.send(chunk).map_err(|_| anyhow::anyhow!("Failed to send audio chunk"))?;

            // Update statistics
            let mut stats = self.stats.lock().unwrap();
            stats.chunks_processed += 1;
            stats.last_activity = Some(Instant::now());
            Ok(())
        } else {
            // Return an error when no sender is available (pipeline not ready)
            Err(anyhow::anyhow!("Audio pipeline not ready - no sender available"))
        }
    }

    // Error handling
    pub fn set_error_callback<F>(&self, callback: F)
    where
        F: Fn(&AudioError) + Send + Sync + 'static,
    {
        *self.error_callback.lock().unwrap() = Some(Box::new(callback));
    }

    pub fn report_error(&self, error: AudioError) {
        let count = self.error_count.fetch_add(1, Ordering::SeqCst) + 1;

        // Track recoverable vs non-recoverable errors separately
        if error.is_recoverable() {
            let recoverable_count = self.recoverable_error_count.fetch_add(1, Ordering::SeqCst) + 1;
            log::warn!("Recoverable audio error ({}): {:?}", recoverable_count, error);

            // Allow more recoverable errors before stopping
            self.capture_event("stream_error", serde_json::json!({"error":format!("{:?}", error)}));
            if recoverable_count >= 10 && self.capture_sink.lock().unwrap().is_none() {
                log::error!("Too many recoverable errors ({}), stopping recording", recoverable_count);
                self.stop_recording();
            }
        } else {
            log::error!("Non-recoverable audio error: {:?}", error);
            // Stop immediately for non-recoverable errors
            self.stop_recording();
        }

        *self.last_error.lock().unwrap() = Some(error.clone());

        // Call error callback if set
        if let Some(callback) = self.error_callback.lock().unwrap().as_ref() {
            callback(&error);
        }

        // Fallback: stop recording after too many total errors
        if count >= 15 && self.capture_sink.lock().unwrap().is_none() {
            log::error!("Too many total audio errors ({}), stopping recording", count);
            self.stop_recording();
        }
    }

    pub fn get_error_count(&self) -> u32 {
        self.error_count.load(Ordering::SeqCst)
    }

    pub fn get_recoverable_error_count(&self) -> u32 {
        self.recoverable_error_count.load(Ordering::SeqCst)
    }

    pub fn get_last_error(&self) -> Option<AudioError> {
        self.last_error.lock().unwrap().clone()
    }

    pub fn has_fatal_error(&self) -> bool {
        if let Some(error) = &*self.last_error.lock().unwrap() {
            !error.is_recoverable() && self.error_count.load(Ordering::SeqCst) > 0
        } else {
            false
        }
    }

    // Statistics
    pub fn get_stats(&self) -> RecordingStats {
        self.stats.lock().unwrap().clone()
    }

    pub fn get_recording_duration(&self) -> Option<f64> {
        if let Some(duration) = *self.recording_end_seconds.lock().unwrap() { return Some(duration); }
        self.recording_start
            .lock()
            .unwrap()
            .map(|start| start.elapsed().as_secs_f64())
    }

    pub fn get_active_recording_duration(&self) -> Option<f64> {
        self.recording_start.lock().unwrap().map(|start| {
            let total_duration = start.elapsed().as_secs_f64();
            let pause_duration = self.get_total_pause_duration();
            let current_pause = if self.is_paused() {
                self.pause_start
                    .lock()
                    .unwrap()
                    .map(|p| p.elapsed().as_secs_f64())
                    .unwrap_or(0.0)
            } else {
                0.0
            };
            total_duration - pause_duration - current_pause
        })
    }

    pub fn get_total_pause_duration(&self) -> f64 {
        self.total_pause_duration.lock().unwrap().as_secs_f64()
    }

    pub fn get_current_pause_duration(&self) -> Option<f64> {
        if self.is_paused() {
            self.pause_start
                .lock()
                .unwrap()
                .map(|start| start.elapsed().as_secs_f64())
        } else {
            None
        }
    }

    // Memory management
    pub fn get_buffer_pool(&self) -> AudioBufferPool {
        self.buffer_pool.clone()
    }

    // Cleanup
    pub fn cleanup(&self) {
        self.stop_recording();
        *self.microphone_device.lock().unwrap() = None;
        *self.system_device.lock().unwrap() = None;
        *self.audio_sender.lock().unwrap() = None;
        *self.last_error.lock().unwrap() = None;
        *self.error_callback.lock().unwrap() = None;
        *self.stats.lock().unwrap() = RecordingStats::default();
        *self.recording_start.lock().unwrap() = None;
        *self.recording_end_seconds.lock().unwrap() = None;
        *self.pause_start.lock().unwrap() = None;
        *self.total_pause_duration.lock().unwrap() = std::time::Duration::ZERO;
        self.error_count.store(0, Ordering::SeqCst);
        self.recoverable_error_count.store(0, Ordering::SeqCst);

        // Clear buffer pool to free memory
        self.buffer_pool.clear();
    }
}

impl Default for RecordingState {
    fn default() -> Self {
        Self {
            is_recording: AtomicBool::new(false),
            is_paused: AtomicBool::new(false),
            microphone_device: Mutex::new(None),
            system_device: Mutex::new(None),
            audio_sender: Mutex::new(None),
            capture_sink: Mutex::new(None),
            #[cfg(any(target_os = "macos", test))]
            system_callbacks: AtomicBool::new(false),
            #[cfg(any(target_os = "macos", test))]
            system_tap: Mutex::new(super::tap_packets::Session::default()),
            buffer_pool: AudioBufferPool::new(16, 48000), // Pool of 16 buffers with 48kHz samples capacity
            error_count: AtomicU32::new(0),
            recoverable_error_count: AtomicU32::new(0),
            last_error: Mutex::new(None),
            error_callback: Mutex::new(None),
            stats: Mutex::new(RecordingStats::default()),
            recording_start: Mutex::new(None),
            recording_end_seconds: Mutex::new(None),
            pause_start: Mutex::new(None),
            total_pause_duration: Mutex::new(std::time::Duration::ZERO),
        }
    }
}

// Thread-safe cloning for RecordingStats
impl Clone for RecordingStats {
    fn clone(&self) -> Self {
        Self {
            chunks_processed: self.chunks_processed,
            total_duration: self.total_duration,
            last_activity: self.last_activity,
        }
    }
}

#[cfg(test)]
mod limit_tests {
    use super::*;

    #[test]
    fn pause_and_stop_flush_the_system_tap_even_without_a_reader_task() {
        let root = tempfile::tempdir().unwrap();
        let mut recorder = super::super::durable_capture::DurableRecorder::start(root.path(), None, None, None).unwrap();
        let state = RecordingState::new();
        state.set_capture_sink(recorder.sink.clone());
        state.start_recording().unwrap();
        let (mut writer, reader) = super::super::tap_packets::channel();
        state.attach_system_tap(reader);
        let end = || Instant::now() + std::time::Duration::from_millis(10);
        assert!(writer.push(end(), 16000, &[0.; 160]));
        state.pause_recording().unwrap();
        assert!(state.has_system_callbacks() && !state.has_system_sound());
        assert!(!writer.push(end(), 16000, &[0.9; 160]));
        state.resume_recording().unwrap();
        assert!(writer.push(end(), 16000, &[0.2; 160]));
        state.stop_recording();
        state.drain_system_tap();
        state.stop_recording();
        assert!(state.has_system_sound());
        assert!(!writer.push(end(), 16000, &[0.9; 160]));
        let info = recorder.finish(0.1).unwrap();
        let samples: u64 = std::fs::read_to_string(info.timeline_path).unwrap().lines()
            .filter_map(|row| serde_json::from_str::<serde_json::Value>(row).unwrap()["sample_count"].as_u64())
            .sum();
        assert_eq!(samples, 320);
    }

    #[test]
    fn a_paused_or_missing_system_track_is_distinct_from_digital_silence() {
        let root = tempfile::tempdir().unwrap();
        let mut recorder = super::super::durable_capture::DurableRecorder::start(root.path(), None, None, None).unwrap();
        let state = RecordingState::new();
        state.set_capture_sink(recorder.sink.clone());
        state.start_recording().unwrap();
        assert!(state.capture_source("microphone", 16000, 0.0, &[0.5; 160]));
        assert!(!state.has_system_callbacks());
        state.pause_recording().unwrap();
        assert!(state.capture_source("system", 16000, 0.0, &[0.5; 160]));
        assert!(!state.has_system_callbacks());
        state.resume_recording().unwrap();
        assert!(state.capture_source("system", 16000, 0.0, &[0.0; 160]));
        assert!(state.has_system_callbacks());
        state.stop_recording();
        recorder.finish(0.01).unwrap();
    }

    #[test]
    fn recoverable_device_errors_do_not_stop_a_durable_recording() {
        let root = tempfile::tempdir().unwrap();
        let mut recorder = super::super::durable_capture::DurableRecorder::start(root.path(), None, None, None).unwrap();
        let state = RecordingState::new();
        assert!(!state.has_capture_sink());
        state.set_capture_sink(recorder.sink.clone());
        assert!(state.has_capture_sink());
        state.start_recording().unwrap();
        for _ in 0..20 { state.report_error(AudioError::DeviceDisconnected); }
        assert!(state.is_recording());
        assert!(state.capture_source("microphone", 16000, 0.0, &[0.5; 160]));
        // A true permission failure still stops capture immediately.
        state.report_error(AudioError::PermissionDenied);
        assert!(!state.is_recording());
        recorder.finish(0.01).unwrap();
    }

    #[test]
    fn legacy_recording_keeps_its_recoverable_error_limit() {
        let state = RecordingState::new();
        state.start_recording().unwrap();
        for _ in 0..10 { state.report_error(AudioError::StreamFailed); }
        assert!(!state.is_recording());
    }
    #[test]
    fn reaching_duration_limit_stops_outside_callback_barrier_without_fabricating_audio() {
        let root = tempfile::tempdir().unwrap();
        let mut recorder = super::super::durable_capture::DurableRecorder::start(root.path(), None, None, None).unwrap();
        let state = RecordingState::new();
        state.set_capture_sink(recorder.sink.clone());
        state.start_recording().unwrap();
        assert!(state.capture_source("system", 16000, super::super::durable_capture::MAX_CAPTURE_SECONDS, &[]));
        assert!(!state.is_recording());
        assert!(state.get_recording_duration().unwrap() <= super::super::durable_capture::MAX_CAPTURE_SECONDS);
        assert!(recorder.finish(0.0).unwrap_err().to_string().contains("No committed source audio"));
    }
}
