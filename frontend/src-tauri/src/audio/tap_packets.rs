//! Bounded transport for the Mac system tap. The real-time producer only
//! publishes samples, their rate and the time of the callback. The recorder
//! owns the reader so Pause and Stop can drain it before closing the writer.
use super::durable_capture::{CaptureSink, MAX_CAPTURE_SECONDS};
use ringbuf::{
    traits::{Consumer, Observer, Producer, Split},
    HeapCons, HeapProd, HeapRb,
};
use std::sync::{Arc, atomic::{AtomicBool, AtomicU64, Ordering}};
use std::time::Instant;

#[derive(Clone, Copy)]
struct Packet {
    end: Instant,
    rate: u32,
    count: usize,
}

struct Control {
    enabled: AtomicBool,
    lost: AtomicU64,
}

pub(crate) struct Writer {
    pcm: HeapProd<f32>,
    packets: HeapProd<Packet>,
    control: Arc<Control>,
}

pub(crate) struct Reader {
    pcm: HeapCons<f32>,
    packets: HeapCons<Packet>,
    control: Arc<Control>,
}

pub(crate) fn channel() -> (Writer, Reader) {
    // 512 KiB of samples plus space for 2,048 callback descriptions.
    let (pcm_tx, pcm_rx) = HeapRb::<f32>::new(128 * 1024).split();
    let (tx, rx) = HeapRb::<Packet>::new(2048).split();
    let control = Arc::new(Control { enabled: AtomicBool::new(true), lost: AtomicU64::new(0) });
    (Writer { pcm: pcm_tx, packets: tx, control: control.clone() },
     Reader { pcm: pcm_rx, packets: rx, control })
}

impl Writer {
    /// Single producer. Reserve both capacities before publishing anything.
    /// On overflow discard the whole callback and report the loss to the reader.
    pub(crate) fn push(&mut self, end: Instant, rate: u32, data: &[f32]) -> bool {
        if data.is_empty() || !self.control.enabled.load(Ordering::Acquire) {
            return false;
        }
        if self.packets.is_full() || self.pcm.vacant_len() < data.len() {
            self.control.lost.fetch_add(data.len() as u64, Ordering::Relaxed);
        } else {
            // Only the reader can change available space here, by freeing it.
            // The descriptor becomes visible only after the PCM is available.
            let count = self.pcm.push_slice(data);
            let _ = self.packets.try_push(Packet { end, rate, count });
        }
        true
    }
}

#[derive(Default)]
pub(crate) struct Session {
    reader: Option<Reader>,
    origin: Option<Instant>,
    active_since: Option<Instant>,
    rate: Option<u32>,
    pub(crate) received: bool,
    pub(crate) audible: bool,
}

impl Session {
    pub(crate) fn start(&mut self, at: Instant) {
        *self = Self { origin: Some(at), active_since: Some(at), ..Self::default() };
    }

    pub(crate) fn attach(&mut self, reader: Reader, sink: &CaptureSink) {
        if let Some(old) = &self.reader {
            old.control.enabled.store(false, Ordering::Release);
            self.drain(sink);
        }
        reader.control.enabled.store(self.active_since.is_some(), Ordering::Release);
        self.reader = Some(reader);
    }

    pub(crate) fn suspend(&mut self, sink: &CaptureSink, finish: bool) {
        if let Some(reader) = &self.reader {
            reader.control.enabled.store(false, Ordering::Release);
            self.drain(sink);
        }
        self.active_since = None;
        if finish {
            self.reader = None;
            self.origin = None;
        }
    }

    pub(crate) fn resume(&mut self, at: Instant) {
        if self.origin.is_none() { return; }
        self.active_since = Some(at);
        if let Some(reader) = &self.reader {
            reader.control.enabled.store(true, Ordering::Release);
        }
    }

    pub(crate) fn drain(&mut self, sink: &CaptureSink) {
        let (Some(reader), Some(origin)) = (&mut self.reader, self.origin) else { return; };
        // Snapshot the ready count so a continuous producer can't hold the
        // recorder lock. A subsequent callback also posts a wakeup.
        let mut samples = [0.0; 1024];
        for _ in 0..reader.packets.occupied_len() {
            let Some(packet) = reader.packets.try_pop() else { break; };
            let rate = f64::from(packet.rate);
            let end = packet.end.saturating_duration_since(origin).as_secs_f64();
            let start = end - packet.count as f64 / rate;
            // Ignore an in-flight callback from a previous interval and trim
            // any input straddling Resume. Paused samples must stay private.
            let valid = self.active_since.map_or(0, |since| {
                (packet.end.saturating_duration_since(since).as_secs_f64() * rate + 1e-6).floor() as usize
            });
            let first = packet.count.saturating_sub(valid);
            let last = (((MAX_CAPTURE_SECONDS - start).max(0.) * rate).floor() as usize).min(packet.count);
            let mut offset = 0;
            while offset < packet.count {
                let n = (packet.count - offset).min(samples.len());
                let count = reader.pcm.pop_slice(&mut samples[..n]);
                if count == 0 { return; } // No blocking on the audio thread.
                let left = first.max(offset);
                let right = last.min(offset + count);
                if left < right {
                    let timestamp = (start + left as f64 / rate).max(0.);
                    let part = &samples[left - offset..right - offset];
                    if let Some(before) = self.rate {
                        if before != packet.rate {
                            sink.event(serde_json::json!({"kind":"sample_rate_changed", "at_seconds":timestamp,
                                "details":{"track":"system", "from":before, "to":packet.rate}}));
                        }
                    }
                    self.rate = Some(packet.rate);
                    self.received = true;
                    self.audible |= part.iter().any(|v| v.abs() >= 1. / 32768.);
                    sink.audio("system", packet.rate, timestamp, part);
                }
                offset += count;
            }
        }
        let lost = reader.control.lost.swap(0, Ordering::Relaxed);
        if lost != 0 {
            sink.tap_overflow(origin.elapsed().as_secs_f64(), lost);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use super::super::durable_capture::DurableRecorder;
    use std::fs;
    use std::time::Duration;

    fn events(path: &std::path::Path) -> Vec<serde_json::Value> {
        fs::read_to_string(path).unwrap().lines().map(|s| serde_json::from_str(s).unwrap()).collect()
    }

    #[test]
    fn queued_system_packets_keep_callback_time_rate_and_last_samples() {
        let home = tempfile::tempdir().unwrap();
        let mut recorder = DurableRecorder::start(home.path(), None, None, None).unwrap();
        let (mut tx, rx) = channel();
        let zero = Instant::now();
        let mut session = Session::default();
        session.start(zero);
        session.attach(rx, &recorder.sink);
        // The consumer wakes only after 600 ms. The next 400 ms arrive
        // at 44.1 kHz. Stop before the consumer can wake again.
        for i in 1..=30 {
            assert!(tx.push(zero + Duration::from_millis(i * 20), 48000, &[0.; 960]));
        }
        session.drain(&recorder.sink);
        assert!(session.received && !session.audible);
        for i in 1..=4 {
            assert!(tx.push(zero + Duration::from_millis(600 + i * 100), 44100, &[0.2; 4410]));
        }
        session.suspend(&recorder.sink, true);
        assert!(session.audible);
        assert!(!tx.push(zero + Duration::from_secs(2), 44100, &[0.9; 8]));
        let info = recorder.finish(1.).unwrap();
        let rows = events(&info.timeline_path);
        assert!(!rows.iter().any(|r| r["kind"] == "gap" || r["kind"] == "clock_overlap"));
        assert_eq!(rows.iter().filter(|r| r["kind"] == "sample_rate_changed").count(), 1);
        let chunks: Vec<_> = rows.iter().filter(|r| r["kind"] == "audio_chunk").collect();
        assert_eq!(chunks.len(), 2);
        assert_eq!(chunks[0]["sample_count"], 28_800);
        assert_eq!(chunks[0]["sample_rate"], 48_000);
        assert_eq!(chunks[1]["sample_count"], 17_640);
        assert_eq!(chunks[1]["sample_rate"], 44_100);
        assert!(chunks[0]["start_seconds"].as_f64().unwrap().abs() < 1e-7);
        assert!((chunks[1]["end_seconds"].as_f64().unwrap() - 1.).abs() < 1e-7);
    }

    #[test]
    fn resume_discards_delayed_private_samples_and_trims_straddling_input() {
        let home = tempfile::tempdir().unwrap();
        let mut recorder = DurableRecorder::start(home.path(), None, None, None).unwrap();
        let (mut tx, rx) = channel();
        let zero = Instant::now();
        let mut session = Session::default();
        session.start(zero);
        session.attach(rx, &recorder.sink);
        tx.push(zero + Duration::from_millis(10), 16000, &[0.25; 160]);
        session.suspend(&recorder.sink, false);
        assert!(!tx.push(zero + Duration::from_millis(60), 16000, &[1.; 160]));
        session.resume(zero + Duration::from_secs(1));
        // An old callback finishes publishing after resume. A second
        // callback straddles the boundary and contains ten valid ms.
        tx.push(zero + Duration::from_millis(900), 16000, &[1.; 160]);
        let mut split = [1.; 320];
        split[160..].fill(0.25);
        tx.push(zero + Duration::from_millis(1010), 16000, &split);
        session.suspend(&recorder.sink, true);
        let info = recorder.finish(1.01).unwrap();
        let mut count = 0;
        for row in events(&info.timeline_path).iter().filter(|r| r["kind"] == "audio_chunk") {
            let data = fs::read(info.session_dir.join(row["file"].as_str().unwrap())).unwrap();
            for pair in data[44..].chunks_exact(2) {
                let sample = i16::from_le_bytes([pair[0], pair[1]]);
                assert!((8191..=8193).contains(&sample));
                count += 1;
            }
        }
        assert_eq!(count, 320);
    }

    #[test]
    fn overflow_counts_whole_callbacks_and_the_next_packet_recovers() {
        let root = tempfile::tempdir().unwrap();
        let mut recorder = DurableRecorder::start(root.path(), None, None, None).unwrap();
        let (mut tx, rx) = channel();
        let zero = Instant::now();
        let mut session = Session::default();
        session.start(zero);
        session.attach(rx, &recorder.sink);
        tx.push(zero, 48000, &vec![0.7; 128 * 1024 + 1]);
        tx.push(zero + Duration::from_millis(20), 48000, &[0.1; 960]);
        session.drain(&recorder.sink);
        session.drain(&recorder.sink);
        assert_eq!(recorder.sink.dropped_samples(), 131073);
        let info = recorder.finish(0.02).unwrap();
        let rows = events(&info.timeline_path);
        assert_eq!(rows.iter().filter(|r| r["kind"] == "tap_overflow").count(), 1);
        assert_eq!(rows.iter().find(|r| r["kind"] == "audio_chunk").unwrap()["sample_count"], 960);
        let report: serde_json::Value = serde_json::from_slice(
            &fs::read(info.session_dir.join("recovery-verified.json")).unwrap()).unwrap();
        assert_eq!(report["dropped_samples"], 131073);
    }
}
