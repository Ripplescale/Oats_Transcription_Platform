//! A source meter for each track in one durable recording.
use serde::Serialize;
use serde_json::Value;
use std::sync::Mutex;

const FRESH_SECONDS: f64 = 1.25;

#[derive(Clone, Copy, Debug, PartialEq, Serialize)]
pub struct TrackHealth {
    pub state: &'static str,
    pub level: f32,
}

impl TrackHealth {
    fn silent(state: &'static str) -> Self {
        Self { state, level: 0.0 }
    }
}

#[derive(Debug, Serialize)]
pub struct RecordingAudioHealth {
    pub capture_id: Option<String>,
    pub state: &'static str,
    pub microphone: TrackHealth,
    pub system: TrackHealth,
}

impl RecordingAudioHealth {
    pub fn inactive() -> Self {
        Self {
            capture_id: None,
            state: "inactive",
            microphone: TrackHealth::silent("unavailable"),
            system: TrackHealth::silent("unavailable"),
        }
    }
}

#[derive(Default)]
struct Meter {
    device: Option<String>,
    disconnected: bool,
    valid_from: f64,
    last_end: Option<f64>,
    level: f32,
}

impl Meter {
    fn reset(&mut self, at: f64) {
        self.valid_from = self.valid_from.max(at);
        self.last_end = None;
        self.level = 0.0;
    }

    fn snapshot(&self, assigned: bool, paused: bool, now: f64) -> TrackHealth {
        if !assigned {
            return TrackHealth::silent("unavailable");
        }
        if self.disconnected {
            return TrackHealth::silent("disconnected");
        }
        if paused || !self.last_end.is_some_and(|end| now - end <= FRESH_SECONDS) {
            return TrackHealth::silent("awaiting");
        }
        // A normalized -60..0 dBFS display, with activity starting at -50 dBFS.
        TrackHealth {
            state: if self.level >= 1.0 / 6.0 { "active" } else { "quiet" },
            level: self.level,
        }
    }
}

#[derive(Default)]
pub(crate) struct CaptureHealth {
    tracks: Mutex<[Meter; 2]>,
}

fn index(track: &str) -> Option<usize> {
    match track {
        "microphone" | "Microphone" => Some(0),
        "system" | "SystemAudio" => Some(1),
        _ => None,
    }
}

impl CaptureHealth {
    pub(crate) fn new(microphone: Option<String>, system: Option<String>) -> Self {
        Self {
            tracks: Mutex::new([microphone, system].map(|device| Meter {
                device,
                ..Meter::default()
            })),
        }
    }

    /// Called on accepted PCM by the durable writer, outside the device callback.
    pub(crate) fn observe(&self, track: &str, start: f64, rate: u32, samples: &[f32]) {
        let Some(i) = index(track) else { return };
        if samples.is_empty() || rate == 0 {
            return;
        }
        // Use a contiguous tail to avoid aliasing and cap the work per callback.
        let tail = &samples[samples.len().saturating_sub(2048)..];
        let power = tail.iter().map(|&sample| {
            let sample = if sample.is_finite() { sample.clamp(-1.0, 1.0) } else { 0.0 };
            sample * sample
        }).sum::<f32>() / tail.len() as f32;
        let level = ((power.max(1e-6).log10() * 10.0 + 60.0) / 60.0).clamp(0.0, 1.0);
        let end = start + samples.len() as f64 / f64::from(rate);
        // Never hold up durable audio for a concurrent meter read or reset.
        let Ok(mut tracks) = self.tracks.try_lock() else { return };
        let meter = &mut tracks[i];
        if meter.disconnected || start < meter.valid_from || meter.last_end.is_some_and(|last| end < last) {
            return;
        }
        // Hold brief peaks between UI polls and release over 200 ms of source audio.
        let release = meter.last_end.map_or(1.0, |last| ((end - last) / 0.2) as f32);
        meter.level = level.max(meter.level - release);
        meter.last_end = Some(end);
    }

    /// Lifecycle events take effect even when a stalled writer has older PCM queued.
    pub(crate) fn event(&self, event: &Value) {
        let Some(at) = event["at_seconds"].as_f64() else { return };
        let kind = event["kind"].as_str().unwrap_or("");
        if matches!(kind, "pause" | "resume") {
            for meter in self.tracks.lock().unwrap().iter_mut() {
                meter.reset(at);
            }
            return;
        }
        let details = &event["details"];
        let Some(i) = details["track"].as_str().or_else(|| details["device_type"].as_str()).and_then(index) else {
            return;
        };
        let mut tracks = self.tracks.lock().unwrap();
        let meter = &mut tracks[i];
        let name = details["device_name"].as_str();
        match kind {
            "device_disconnected" | "device_reconnected" if name.is_some() && name == meter.device.as_deref() => {
                meter.disconnected = kind == "device_disconnected";
                meter.reset(at);
            }
            "device_switched" if name.is_some() => {
                meter.device = name.map(str::to_owned);
                meter.disconnected = false;
                meter.reset(at);
            }
            _ => {}
        }
    }

    pub(crate) fn snapshot(&self, id: &str, paused: bool, now: f64, assigned: [bool; 2]) -> RecordingAudioHealth {
        let tracks = self.tracks.lock().unwrap();
        RecordingAudioHealth {
            capture_id: Some(id.to_owned()),
            state: if paused { "paused" } else { "recording" },
            microphone: tracks[0].snapshot(assigned[0], paused, now),
            system: tracks[1].snapshot(assigned[1], paused, now),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn configured() -> CaptureHealth {
        CaptureHealth::new(Some("Headset".into()), Some("Output".into()))
    }

    #[test]
    fn separate_tracks_report_fresh_signal_quiet_missing_and_stale() {
        let health = configured();
        assert_eq!(health.snapshot("a", false, 0.0, [true; 2]).system.state, "awaiting");
        health.observe("microphone", 0.0, 16000, &[0.25; 1600]);
        health.observe("system", 0.0, 16000, &[0.0; 1600]);
        let live = health.snapshot("a", false, 0.11, [true; 2]);
        assert_eq!(live.state, "recording");
        assert_eq!(live.capture_id.as_deref(), Some("a"));
        assert_eq!(live.microphone.state, "active");
        assert!((0.79..0.81).contains(&live.microphone.level));
        assert_eq!(live.system, TrackHealth::silent("quiet"));
        assert_eq!(health.snapshot("a", false, 0.12, [false, true]).microphone.state, "unavailable");
        assert_eq!(health.snapshot("a", false, 2.0, [true; 2]).microphone, TrackHealth::silent("awaiting"));
        // Even a writer consuming a long backlog uses each buffer's original capture clock.
        health.observe("microphone", 0.1, 16000, &[0.5; 1600]);
        assert_eq!(health.snapshot("a", false, 2.0, [true; 2]).microphone.state, "awaiting");
    }

    #[test]
    fn only_confirmed_current_device_disconnects_and_swaps_reset_the_track() {
        let health = configured();
        let event = |kind: &str, name: &str, at: f64| json!({
            "kind":kind, "at_seconds":at, "details":{"device_type":"Microphone","device_name":name}
        });
        health.observe("microphone", 0.0, 16000, &[0.5; 1600]);
        health.event(&event("device_disconnected", "Headset", 0.2));
        health.observe("microphone", 0.21, 16000, &[0.5; 1600]);
        assert_eq!(health.snapshot("a", false, 0.31, [true; 2]).microphone, TrackHealth::silent("disconnected"));
        health.event(&event("device_reconnected", "Headset", 0.4));
        assert_eq!(health.snapshot("a", false, 0.4, [true; 2]).microphone.state, "awaiting");
        health.event(&json!({"kind":"device_switched","at_seconds":0.5,"details":{"track":"microphone","device_name":"Default"}}));
        health.observe("microphone", 0.51, 16000, &[0.3; 1600]);
        health.event(&event("device_disconnected", "Headset", 0.62));
        assert_eq!(health.snapshot("a", false, 0.62, [true; 2]).microphone.state, "active");
        assert_eq!(health.snapshot("a", false, 0.62, [true; 2]).system.state, "awaiting");
    }

    #[test]
    fn pause_resume_stop_and_new_capture_do_not_replay_old_levels() {
        let health = configured();
        health.observe("system", 0.0, 16000, &[1.0; 1600]);
        health.event(&json!({"kind":"pause","at_seconds":0.1}));
        let paused = health.snapshot("a", true, 0.11, [true; 2]);
        assert_eq!(paused.state, "paused");
        assert_eq!(paused.system.level, 0.0);
        health.event(&json!({"kind":"resume","at_seconds":0.3}));
        health.observe("system", 0.05, 16000, &[1.0; 1600]);
        assert_eq!(health.snapshot("a", false, 0.31, [true; 2]).system.state, "awaiting");
        health.observe("system", 0.31, 16000, &[0.2; 1600]);
        assert_eq!(health.snapshot("a", false, 0.42, [true; 2]).system.state, "active");
        let stopped = RecordingAudioHealth::inactive();
        assert_eq!(stopped.capture_id, None);
        assert_eq!(stopped.state, "inactive");
        let next = configured().snapshot("b", false, 0.01, [true; 2]);
        assert_eq!(next.capture_id.as_deref(), Some("b"));
        assert_eq!(next.system, TrackHealth::silent("awaiting"));
    }

    #[test]
    fn existing_durable_writer_publishes_both_tracks_without_devices() {
        use super::super::DurableRecorder;
        let root = tempfile::tempdir().unwrap();
        let mut recorder = DurableRecorder::start(root.path(), None, Some("Mic".into()), Some("Output".into())).unwrap();
        recorder.sink.audio("microphone", 16000, 0.0, &[0.0; 1600]);
        recorder.sink.audio("system", 16000, 0.0, &[0.25; 1600]);
        let session = recorder.finish(0.1).unwrap();
        let view = recorder.sink.health.snapshot(&session.session_id, false, 0.1, [true; 2]);
        assert_eq!(view.capture_id.as_deref(), Some(session.session_id.as_str()));
        assert_eq!(view.microphone, TrackHealth::silent("quiet"));
        assert_eq!(view.system.state, "active");
    }
}
