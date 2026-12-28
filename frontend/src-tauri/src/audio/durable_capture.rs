//! Source recordings, independent of VAD and transcription workers.
//!
//! A chunk becomes readable only after its WAV is synced and renamed and its
//! newline-terminated journal record is synced. Uncommitted `.part` files are
//! never consumed. A process crash can lose at most the current sub-second
//! buffer plus queued callbacks; committed chunks are retained for recovery.
use anyhow::{bail, Context, Result};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::fs::{self, File, OpenOptions};
use std::io::{Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::{mpsc, Arc, Mutex};
use std::thread::JoinHandle;

#[path = "recording_health.rs"]
pub mod health;

/// Classic PCM WAV and the journal verifier share this enforced session limit.
/// Capture stops automatically; callers may start a fresh recording afterward.
pub const MAX_CAPTURE_SECONDS: f64 = 8.0 * 3600.0;
// Small WASAPI callbacks can fill a message-count-only queue in seconds.
// Allow a longer disk stall, but cap queued PCM at 32 MiB at every sample rate.
const CAPTURE_QUEUE_MESSAGES: usize = 8192;
const CAPTURE_QUEUE_SAMPLES: usize = 32 * 1024 * 1024 / std::mem::size_of::<f32>();

#[derive(Clone)]
struct CaptureGap {
    start: f64,
    end: f64,
    samples: u64,
    duration: f64,
}

impl CaptureGap {
    fn record(&self, track: &str) -> Value {
        json!({"kind":"gap", "track":track, "start_seconds":self.start,
            "end_seconds":self.end, "dropped_samples":self.samples, "reason":"capture_queue_overflow"})
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CaptureInfo {
    pub session_id: String,
    pub session_dir: PathBuf,
    pub timeline_path: PathBuf,
}

enum Message {
    Audio { track: String, rate: u32, start: f64, samples: Vec<f32>, gap: Option<CaptureGap> },
    Event(Value),
}

#[derive(Clone)]
pub struct CaptureSink {
    pub(crate) health: Arc<health::CaptureHealth>,
    sender: Arc<Mutex<Option<mpsc::SyncSender<Message>>>>,
    failure: Arc<Mutex<Option<String>>>,
    dropped: Arc<AtomicU64>,
    queued_samples: Arc<AtomicUsize>,
    pending_gaps: Arc<Mutex<BTreeMap<String, CaptureGap>>>,
    dropped_events: Arc<AtomicU64>,
}

impl CaptureSink {
    /// Never wait on disk or a full queue in an audio callback.
    pub fn audio(&self, track: &str, rate: u32, start: f64, samples: &[f32]) {
        if samples.is_empty() || rate == 0 { return; }
        if !["microphone", "system"].contains(&track) || !start.is_finite() || !(8000..=384000).contains(&rate) {
            *self.failure.lock().unwrap() = Some("Invalid source audio metadata".into());
            return;
        }
        let start = start.clamp(0.0, MAX_CAPTURE_SECONDS);
        if let Some(sender) = self.sender.lock().unwrap().as_ref() {
            let mut gaps = self.pending_gaps.lock().unwrap();
            let reserved = self.queued_samples.fetch_update(Ordering::Relaxed, Ordering::Relaxed,
                |count| count.checked_add(samples.len()).filter(|next| *next <= CAPTURE_QUEUE_SAMPLES)).is_ok();
            let result = if reserved {
                sender.try_send(Message::Audio { track: track.into(), rate, start, samples: samples.to_vec(), gap: gaps.get(track).cloned() })
            } else {
                self.note_drop(&mut gaps, track, rate, start, samples.len());
                return;
            };
            match result {
                Ok(()) => { gaps.remove(track); }
                Err(error) => {
                    self.queued_samples.fetch_sub(samples.len(), Ordering::Relaxed);
                    self.note_drop(&mut gaps, track, rate, start, samples.len());
                    if matches!(error, mpsc::TrySendError::Disconnected(_)) {
                        self.failure.lock().unwrap().get_or_insert_with(|| "Source audio writer is unavailable; saved chunks are retained".into());
                    }
                }
            }
        }
    }

    fn note_drop(&self, gaps: &mut BTreeMap<String, CaptureGap>, track: &str, rate: u32, start: f64, count: usize) {
        self.dropped.fetch_add(count as u64, Ordering::Relaxed);
        let end = (start + count as f64 / rate as f64).min(MAX_CAPTURE_SECONDS);
        let gap = gaps.entry(track.into()).or_insert(CaptureGap { start, end, samples: 0, duration: 0.0 });
        gap.end = gap.end.max(end);
        gap.samples += count as u64;
        gap.duration += count as f64 / rate as f64;
    }

    /// Audio lost before reaching the writer still belongs in the final
    /// dropped-sample total, including when Stop follows an overflow.
    #[cfg(any(target_os = "macos", test))]
    pub(crate) fn tap_overflow(&self, at: f64, count: u64) {
        self.dropped.fetch_add(count, Ordering::Relaxed);
        self.event(json!({"kind":"tap_overflow", "at_seconds":at,
            "details":{"track":"system", "dropped_samples":count}}));
    }

    pub fn event(&self, event: Value) {
        self.health.event(&event);
        if let Some(sender) = self.sender.lock().unwrap().as_ref() {
            match sender.try_send(Message::Event(event)) {
                Ok(()) => {}
                Err(mpsc::TrySendError::Full(_)) => { self.dropped_events.fetch_add(1, Ordering::Relaxed); }
                Err(mpsc::TrySendError::Disconnected(_)) => {
                    self.failure.lock().unwrap().get_or_insert_with(|| "Source audio writer is unavailable; saved chunks are retained".into());
                }
            }
        }
    }

    pub fn error(&self) -> Option<String> { self.failure.lock().unwrap().clone() }

    pub fn dropped_samples(&self) -> u64 { self.dropped.load(Ordering::Relaxed) }
}

pub struct DurableRecorder {
    pub info: CaptureInfo,
    pub sink: CaptureSink,
    writer: Option<JoinHandle<Result<()>>>,
}

impl DurableRecorder {
    pub fn start(root: &Path, name: Option<String>, microphone: Option<String>, system: Option<String>) -> Result<Self> {
        let health = Arc::new(health::CaptureHealth::new(microphone.clone(), system.clone()));
        let session_id = uuid::Uuid::new_v4().to_string();
        let directory = root.join(&session_id);
        fs::create_dir_all(directory.join("tracks/microphone"))?;
        fs::create_dir_all(directory.join("tracks/system"))?;
        let info = CaptureInfo { session_id, session_dir: directory.clone(), timeline_path: directory.join("timeline.jsonl") };
        let mut metadata = File::create(directory.join("session.json"))?;
        serde_json::to_writer_pretty(&mut metadata, &json!({
            "schema_version": 1, "session_id": info.session_id, "meeting_name": name,
            "created_at": chrono::Utc::now().to_rfc3339(),
            "devices": {"microphone": microphone, "system": system},
            "format": "pcm_s16le_mono_wav", "chunk_target_seconds": 1,
            "timeline_clock": "monotonic_capture_seconds", "timestamp_precision": "approximate_callback_latency_and_sample_clock", "gap_threshold_seconds": 0.1, "transcription_required": false,
            "recovery": "Read committed newline-terminated timeline records; retain source chunks"
        }))?;
        metadata.sync_all()?;
        let journal = OpenOptions::new().create_new(true).write(true).open(&info.timeline_path)?;
        let (sender, receiver) = mpsc::sync_channel(CAPTURE_QUEUE_MESSAGES);
        let failure = Arc::new(Mutex::new(None));
        let dropped = Arc::new(AtomicU64::new(0));
        let queued_samples = Arc::new(AtomicUsize::new(0));
        let dropped_events = Arc::new(AtomicU64::new(0));
        let sink = CaptureSink { health: health.clone(), sender: Arc::new(Mutex::new(Some(sender))), failure: failure.clone(), dropped: dropped.clone(),
            queued_samples: queued_samples.clone(), pending_gaps: Arc::new(Mutex::new(BTreeMap::new())), dropped_events: dropped_events.clone() };
        let writer = std::thread::Builder::new().name("durable-source-audio".into()).spawn(move || {
            let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(||
                write_loop(directory, journal, receiver, dropped, queued_samples, dropped_events, &health)))
                .map_err(|_| anyhow::anyhow!("Source writer panicked"))
                .and_then(|result| result);
            if let Err(error) = &result { *failure.lock().unwrap() = Some(format!("Source recording failed: {error:#}")); }
            result
        })?;
        Ok(Self { info, sink, writer: Some(writer) })
    }

    /// Drop the shared producer, drain every accepted callback, then acknowledge.
    pub fn finish(&mut self, duration: f64) -> Result<CaptureInfo> {
        if self.writer.is_some() {
            // Control messages may wait here: streams have already stopped.
            if let Some(sender) = self.sink.sender.lock().unwrap().take() {
                for (track, gap) in std::mem::take(&mut *self.sink.pending_gaps.lock().unwrap()) {
                    sender.send(Message::Event(gap.record(&track)))
                        .map_err(|_| anyhow::anyhow!("Source writer stopped before gap acknowledgement"))?;
                }
                sender.send(Message::Event(json!({"kind":"capture_stopped", "at_seconds":duration})))
                    .map_err(|_| anyhow::anyhow!("Source writer stopped before acknowledgement"))?;
                drop(sender);
            }
            self.writer.take().unwrap().join().map_err(|_| anyhow::anyhow!("Source writer panicked"))??;
        }
        // Verification failure leaves every source chunk and journal intact.
        recover_capture(&self.info.session_dir)?;
        if let Some(error) = self.sink.error() { bail!(error); }
        Ok(self.info.clone())
    }
}

impl Drop for DurableRecorder {
    fn drop(&mut self) {
        // Closing the channel still lets the detached writer drain on orderly
        // manager cleanup. Normal stop explicitly joins it above.
        self.sink.sender.lock().unwrap().take();
    }
}

#[derive(Default)]
struct Track {
    rate: u32,
    sequence: u64,
    sample_counter: u64,
    start: f64,
    next: f64,
    buffer: Vec<f32>,
    limit_marked: bool,
}

fn journal_line(journal: &mut File, value: &Value) -> Result<()> {
    serde_json::to_writer(&mut *journal, value)?;
    journal.write_all(b"\n")?;
    journal.sync_data()?;
    Ok(())
}

fn commit(directory: &Path, journal: &mut File, name: &str, track: &mut Track, count: usize) -> Result<()> {
    if count == 0 { return Ok(()); }
    let requested = count;
    // The sample and callback clocks can differ by fractional samples. Bind the
    // persisted chunk itself to the limit as well as checking callback intake.
    let count = count.min(((MAX_CAPTURE_SECONDS - track.start).max(0.0) * track.rate as f64).floor() as usize);
    if count == 0 { track.buffer.clear(); return Ok(()); }
    let samples: Vec<f32> = track.buffer.drain(..count).collect();
    if count < requested { track.buffer.clear(); }
    let relative = format!("tracks/{name}/{:08}.wav", track.sequence);
    let bytes = wav_bytes(track.rate, &samples);
    let hash = format!("{:x}", Sha256::digest(&bytes));
    let target = directory.join(&relative);
    let temporary = target.with_extension("part");
    let mut file = OpenOptions::new().create_new(true).write(true).open(&temporary)?;
    file.write_all(&bytes)?;
    file.sync_all()?;
    drop(file);
    fs::rename(&temporary, &target)?;
    let end = track.start + count as f64 / track.rate as f64;
    journal_line(journal, &json!({
        "kind":"audio_chunk", "track":name, "file":relative,
        "sequence":track.sequence, "sample_rate":track.rate, "sample_count":count,
        "start_sample":track.sample_counter, "end_sample":track.sample_counter + count as u64,
        "start_seconds":track.start, "end_seconds":end, "sha256":hash
    }))?;
    track.sequence += 1;
    track.sample_counter += count as u64;
    track.start = end;
    Ok(())
}

fn write_loop(directory: PathBuf, mut journal: File, receiver: mpsc::Receiver<Message>, dropped: Arc<AtomicU64>, queued_samples: Arc<AtomicUsize>, dropped_events: Arc<AtomicU64>, health: &health::CaptureHealth) -> Result<()> {
    let mut tracks = BTreeMap::<String, Track>::new();
    journal_line(&mut journal, &json!({"kind":"capture_started", "at_seconds":0.0}))?;
    for message in receiver {
        match message {
            Message::Event(event) => journal_line(&mut journal, &event)?,
            Message::Audio {track: name, rate, start, mut samples, gap} => {
                queued_samples.fetch_sub(samples.len(), Ordering::Relaxed);
                if !["microphone", "system"].contains(&name.as_str()) || !start.is_finite() || !(8000..=384000).contains(&rate) {
                    bail!("Invalid source audio metadata");
                }
                let start = start.min(MAX_CAPTURE_SECONDS);
                let track = tracks.entry(name.clone()).or_default();
                if let Some(mut gap) = gap {
                    let buffered = track.buffer.len();
                    commit(&directory, &mut journal, &name, track, buffered)?;
                    // A sample clock may already lead callback timestamps. Keep
                    // the missing duration even in that case instead of closing
                    // up the gap when the writer catches up.
                    gap.start = gap.start.max(track.next);
                    gap.end = gap.end.max(gap.start + gap.duration).min(MAX_CAPTURE_SECONDS);
                    journal_line(&mut journal, &gap.record(&name))?;
                    // Even a sub-100ms overflow must leave a real timeline gap.
                    track.start = start.max(track.next).max(gap.end);
                    track.next = track.start;
                    track.rate = rate;
                }
                // Sample counting absorbs ordinary callback jitter. A >100ms
                // discontinuity starts a new run and records the missing range.
                // Late/batched callbacks can temporarily be behind the sample
                // clock. Retain their samples without repeatedly fragmenting
                // files; only a forward gap or format change starts a new run.
                let discontinuity = track.rate != rate || start - track.next > 0.1;
                if discontinuity {
                    let buffered = track.buffer.len();
                    commit(&directory, &mut journal, &name, track, buffered)?;
                    if start > track.next + 0.1 {
                        journal_line(&mut journal, &json!({"kind":"gap", "track":name, "start_seconds":track.next, "end_seconds":start, "reason":"capture_unavailable"}))?;
                    } else if track.rate != 0 && start < track.next - 0.1 {
                        journal_line(&mut journal, &json!({"kind":"clock_overlap", "track":name, "observed_start_seconds":start, "retained_start_seconds":track.next}))?;
                    }
                    track.rate = rate;
                    track.start = start.max(track.next);
                    track.next = track.start;
                }
                // Sample clocks can drift ahead of the wall clock. Never write
                // chunks that our own recovery format cannot subsequently read.
                let permitted = ((MAX_CAPTURE_SECONDS - track.next).max(0.0) * rate as f64).floor() as usize;
                if samples.len() > permitted {
                    samples.truncate(permitted);
                    if !track.limit_marked {
                        journal_line(&mut journal, &json!({"kind":"recording_limit_reached","track":name,"at_seconds":MAX_CAPTURE_SECONDS}))?;
                        track.limit_marked = true;
                    }
                }
                health.observe(&name, start, rate, &samples);
                track.next += samples.len() as f64 / rate as f64;
                track.buffer.extend(samples);
                while track.buffer.len() >= rate as usize { commit(&directory, &mut journal, &name, track, rate as usize)?; }
            }
        }
    }
    for (name, track) in &mut tracks {
        let count = track.buffer.len();
        commit(&directory, &mut journal, name, track, count)?;
    }
    journal_line(&mut journal, &json!({"kind":"capture_finalized", "dropped_samples":dropped.load(Ordering::Relaxed), "dropped_events":dropped_events.load(Ordering::Relaxed), "tracks":tracks.keys().collect::<Vec<_>>()}))?;
    Ok(())
}

const PLAYBACK_RATE: u32 = 48_000;

fn wav_header(rate: u32, count: u32) -> [u8; 44] {
    let size = count * 2;
    let mut header = [0u8; 44];
    header[..4].copy_from_slice(b"RIFF");
    header[4..8].copy_from_slice(&(36 + size).to_le_bytes());
    header[8..16].copy_from_slice(b"WAVEfmt ");
    header[16..20].copy_from_slice(&16u32.to_le_bytes());
    header[20..22].copy_from_slice(&1u16.to_le_bytes()); // PCM
    header[22..24].copy_from_slice(&1u16.to_le_bytes()); // mono
    header[24..28].copy_from_slice(&rate.to_le_bytes());
    header[28..32].copy_from_slice(&(rate * 2).to_le_bytes());
    header[32..34].copy_from_slice(&2u16.to_le_bytes());
    header[34..36].copy_from_slice(&16u16.to_le_bytes());
    header[36..40].copy_from_slice(b"data");
    header[40..].copy_from_slice(&size.to_le_bytes());
    header
}

fn wav_bytes(rate: u32, samples: &[f32]) -> Vec<u8> {
    let mut bytes = Vec::with_capacity(44 + samples.len() * 2);
    bytes.extend(wav_header(rate, samples.len() as u32));
    for sample in samples {
        let finite = if sample.is_finite() { sample.clamp(-1.0, 1.0) } else { 0.0 };
        // Cast after clamping, keeping the original mono waveform as PCM16.
        bytes.extend(((finite * i16::MAX as f32).round() as i16).to_le_bytes());
    }
    bytes
}

// Keep only the next sequence and time for each track. Stage the exact bytes
// already checked against the journal. A corrupt tail must never replace an
// earlier playback file or an original recording.
struct PlaybackTrack {
    file: tempfile::NamedTempFile,
    next_sequence: u64,
    last_end: f64,
    next_frame: u64,
}

fn stage_wav(directory: &Path) -> Result<tempfile::NamedTempFile> {
    Ok(tempfile::Builder::new().prefix(".oats-").suffix(".wav.part").tempfile_in(directory)?)
}

impl PlaybackTrack {
    fn start(directory: &Path) -> Result<Self> {
        let mut file = stage_wav(directory)?;
        file.write_all(&wav_header(PLAYBACK_RATE, 0))?;
        Ok(Self { file, next_sequence: 0, last_end: 0., next_frame: 0 })
    }

    fn append(&mut self, pcm: &[u8], rate: u32, start: f64, end: f64, sequence: u64) -> Result<()> {
        if sequence != self.next_sequence || self.last_end > start + 0.0001 {
            bail!("Non-contiguous sequence or overlapping capture chunks");
        }
        let frame = (start * PLAYBACK_RATE as f64).round() as u64;
        if self.next_frame != frame {
            self.file.seek(SeekFrom::Start(44 + 2 * frame))?;
        }
        let count = pcm.len() / 2;
        if rate == PLAYBACK_RATE {
            // PCM16 is already in the final format. Avoid converting all
            // samples to floats, interpolating at integer offsets and rounding.
            self.file.write_all(pcm)?;
            self.next_frame = frame + count as u64;
        } else {
            // Preserve the previous interpolation exactly for other devices.
            let sample = |index: usize| {
                let offset = 2 * index.min(count - 1);
                i16::from_le_bytes([pcm[offset], pcm[offset + 1]]) as f64
            };
            let frames = (count as f64 * PLAYBACK_RATE as f64 / rate as f64).round() as usize;
            let mut output = Vec::with_capacity(frames * 2);
            for i in 0..frames {
                let position = i as f64 * rate as f64 / PLAYBACK_RATE as f64;
                let left = position.floor() as usize;
                let fraction = position - left as f64;
                let a = sample(left);
                let b = sample(left + 1);
                output.extend(((a + (b - a) * fraction).round() as i16).to_le_bytes());
            }
            self.file.write_all(&output)?;
            self.next_frame = frame + frames as u64;
        }
        self.next_sequence += 1;
        self.last_end = end;
        Ok(())
    }

    fn prepare(&mut self, length: u64) -> Result<()> {
        // Seeks past the end and the final extension supply silence for gaps.
        let file = self.file.as_file_mut();
        let bytes = 44 + length * 2;
        if file.metadata()?.len() < bytes { file.set_len(bytes)?; }
        file.rewind()?;
        file.write_all(&wav_header(PLAYBACK_RATE, length as u32))?;
        file.sync_all()?; // ready to read at the first sample
        Ok(())
    }
}

fn mix_staged(
    directory: &Path, tracks: &mut BTreeMap<String, PlaybackTrack>, length: u64,
) -> Result<tempfile::NamedTempFile> {
    let mut mixed = stage_wav(directory)?;
    mixed.write_all(&wav_header(PLAYBACK_RATE, length as u32))?;
    // There are at most two sources. For mono, copy the block directly.
    let mut sources = tracks.values_mut().map(|track| track.file.as_file_mut());
    let first = sources.next().context("Missing playback track")?;
    let mut second = sources.next();
    let mut block = vec![0u8; 64 * 1024];
    let mut other = vec![0u8; block.len()];
    let mut remaining = length * 2;
    while remaining > 0 {
        let n = remaining.min(block.len() as u64) as usize;
        first.read_exact(&mut block[..n])?;
        if let Some(input) = second.as_mut() {
            input.read_exact(&mut other[..n])?;
            for (dst, src) in block[..n].chunks_exact_mut(2).zip(other[..n].chunks_exact(2)) {
                let a = i16::from_le_bytes([dst[0], dst[1]]);
                let b = i16::from_le_bytes([src[0], src[1]]);
                dst.copy_from_slice(&a.saturating_add(b).to_le_bytes());
            }
        }
        mixed.write_all(&block[..n])?;
        remaining -= n as u64;
    }
    mixed.as_file().sync_all()?;
    Ok(mixed)
}

/// Verify only committed chunks and derive aligned playback files. No source
/// files are deleted, even after success. Incomplete trailing journal data is
/// ignored; a malformed complete record or missing/hash-mismatched WAV fails.
pub fn recover_capture(directory: &Path) -> Result<Value> {
    if directory.join("source-audio-deleted.json").exists() {
        bail!("Source audio was explicitly removed or its removal is pending. Saved text is retained; audio recovery is unavailable.");
    }
    // Archived originals are restored byte-for-byte before the existing
    // verifier/recovery path runs; playback derivatives are never substitutes.
    super::source_archive::restore(directory)?;
    let bytes = fs::read(directory.join("timeline.jsonl"))?;
    let last_newline = bytes.iter().rposition(|b| *b == b'\n').map(|i| i + 1).unwrap_or(0);
    let root = fs::canonicalize(directory)?;
    let mut tracks = BTreeMap::<String, PlaybackTrack>::new();
    let mut audio = Vec::<u8>::new();
    let mut duration = 0.0f64;
    let mut gaps = Vec::new();
    let mut dropped_samples = 0u64;
    for line in bytes[..last_newline].split(|b| *b == b'\n').filter(|line| !line.is_empty()) {
        let record: Value = serde_json::from_slice(line).context("Invalid committed capture journal record")?;
        if record["kind"] == "gap" { gaps.push(record.clone()); }
        if record["kind"] == "capture_finalized" { dropped_samples = record["dropped_samples"].as_u64().unwrap_or(0); }
        if record["kind"] == "capture_stopped" {
            let stopped = record["at_seconds"].as_f64().context("Invalid stop time")?;
            if !stopped.is_finite() || !(0.0..=MAX_CAPTURE_SECONDS).contains(&stopped) { bail!("Invalid stop time"); }
            duration = duration.max(stopped);
        }
        if record["kind"] != "audio_chunk" { continue; }
        let track = record["track"].as_str().unwrap_or("");
        let sequence = record["sequence"].as_u64().context("Missing chunk sequence")?;
        if !["microphone", "system"].contains(&track) { bail!("Invalid capture track"); }
        let expected = format!("tracks/{track}/{sequence:08}.wav");
        if record["file"].as_str() != Some(expected.as_str()) { bail!("Invalid capture chunk path"); }
        let path = directory.join(&expected);
        // Canonical containment also rejects symlinks/reparse-point escapes.
        if !fs::canonicalize(&path)?.starts_with(&root) { bail!("Capture chunk escaped session directory"); }
        let count = record["sample_count"].as_u64().context("Missing sample count")?;
        let rate = record["sample_rate"].as_u64().context("Missing sample rate")?;
        if count == 0 || count > rate { bail!("Invalid committed chunk size"); }
        let start = record["start_seconds"].as_f64().context("Missing timestamp")?;
        let end = record["end_seconds"].as_f64().context("Missing timestamp")?;
        if !(8000..=384000).contains(&rate) || !start.is_finite() || !end.is_finite() || start < 0.0 || end < start || end > MAX_CAPTURE_SECONDS { bail!("Invalid capture timeline"); }
        if (end - start - count as f64 / rate as f64).abs() > 0.0001 { bail!("Chunk duration does not match sample count"); }
        // At most one second of input plus one byte to detect an oversized file.
        let expected_len = 44 + count as usize * 2;
        audio.clear();
        audio.reserve(expected_len + 1);
        File::open(&path)?.take((expected_len + 1) as u64).read_to_end(&mut audio)?;
        if audio.len() != expected_len || audio[..44] != wav_header(rate as u32, count as u32) {
            bail!("Invalid WAV header or length: {expected}");
        }
        if record["sha256"].as_str() != Some(format!("{:x}", Sha256::digest(&audio)).as_str()) { bail!("Capture hash mismatch: {expected}"); }
        let staged = match tracks.entry(track.to_owned()) {
            std::collections::btree_map::Entry::Occupied(entry) => entry.into_mut(),
            std::collections::btree_map::Entry::Vacant(entry) => entry.insert(PlaybackTrack::start(directory)?),
        };
        staged.append(&audio[44..], rate as u32, start, end, sequence)?;
        duration = duration.max(end);
    }
    if tracks.is_empty() { bail!("No committed source audio found; session retained for inspection"); }
    let length = (duration * PLAYBACK_RATE as f64).ceil() as u64;
    for track in tracks.values_mut() { track.prepare(length)?; }
    let mixed = mix_staged(directory, &mut tracks, length)?;

    // Only publish once every committed source, the journal and all playback
    // writes have succeeded. Each rename replaces a complete file.
    let mut outputs = serde_json::Map::new();
    for (name, track) in tracks {
        let target = directory.join(format!("{name}.wav"));
        track.file.persist(&target)?;
        outputs.insert(name, json!(target));
    }
    let mixed_path = directory.join("audio.wav");
    mixed.persist(&mixed_path)?;
    let report = json!({"schema_version":1, "verified":true, "duration_seconds":duration, "tracks":outputs, "audio_file":mixed_path, "source_chunks_retained":true, "source_journal_sha256":format!("{:x}", Sha256::digest(&bytes)), "gaps":gaps,"dropped_samples":dropped_samples,"ignored_incomplete_journal_bytes":bytes.len()-last_newline});
    let mut verification = File::create(directory.join("recovery-verified.json"))?;
    serde_json::to_writer_pretty(&mut verification, &report)?; verification.sync_all()?;
    Ok(report)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn source_writer_enforces_recoverable_limit_without_allocating_long_playback() {
        let root = tempfile::tempdir().unwrap();
        fs::create_dir_all(root.path().join("tracks/system")).unwrap();
        let journal = File::create(root.path().join("timeline.jsonl")).unwrap();
        let (sender, receiver) = mpsc::sync_channel(4);
        sender.send(Message::Audio { track:"system".into(), rate:16000, start:MAX_CAPTURE_SECONDS - 0.25, samples:vec![0.25;16000], gap:None }).unwrap();
        sender.send(Message::Audio { track:"system".into(), rate:16000, start:MAX_CAPTURE_SECONDS + 1.0, samples:vec![0.25;16000], gap:None }).unwrap();
        drop(sender);
        write_loop(root.path().into(), journal, receiver, Arc::new(AtomicU64::new(0)), Arc::new(AtomicUsize::new(32000)), Arc::new(AtomicU64::new(0)), &health::CaptureHealth::default()).unwrap();
        let rows:Vec<Value> = fs::read_to_string(root.path().join("timeline.jsonl")).unwrap().lines().map(|line|serde_json::from_str(line).unwrap()).collect();
        let chunks:Vec<_> = rows.iter().filter(|row|row["kind"] == "audio_chunk").collect();
        assert_eq!(chunks.len(), 1);
        assert_eq!(chunks[0]["sample_count"], 4000);
        assert_eq!(chunks[0]["end_seconds"], MAX_CAPTURE_SECONDS);
        assert!(rows.iter().any(|row|row["kind"] == "recording_limit_reached"));
        assert_eq!(fs::read(root.path().join("tracks/system/00000000.wav")).unwrap().len(), 44 + 8000);
    }

    #[test]
    fn drains_pending_audio_and_preserves_independent_tracks_and_gaps() {
        let root = tempfile::tempdir().unwrap();
        let mut recorder = DurableRecorder::start(root.path(), None, Some("synthetic".into()), None).unwrap();
        recorder.sink.audio("microphone", 16000, 0.0, &vec![0.25; 8000]);
        recorder.sink.audio("system", 48000, 0.0, &vec![-0.25; 48000]);
        recorder.sink.audio("microphone", 16000, 1.5, &vec![0.5; 8000]);
        let info = recorder.finish(2.5).unwrap();
        let journal = fs::read_to_string(info.timeline_path).unwrap();
        assert!(journal.contains("\"kind\":\"gap\""));
        let microphone = fs::read(info.session_dir.join("microphone.wav")).unwrap();
        let system = fs::read(info.session_dir.join("system.wav")).unwrap();
        assert_eq!(microphone.len(), 44 + 2500 * 48 * 2);
        assert_eq!(system.len(), microphone.len());
        assert_eq!(&microphone[44 + 48000 * 2..44 + 48000 * 2 + 2], &[0, 0]);
        assert_ne!(&microphone[44..46], &system[44..46]);
    }

    #[test]
    fn exact_pcm_and_saturating_mix_across_blocks_and_partial_tail() {
        let root = tempfile::tempdir().unwrap();
        let mut recorder = DurableRecorder::start(root.path(), None, None, None).unwrap();
        let count = 48000 + 18000;
        let wave: Vec<_> = (0..count).map(|i| [1., -1., 0.25, -0.1][i % 4]).collect();
        for track in ["microphone", "system"] {
            recorder.sink.audio(track, PLAYBACK_RATE, 0., &wave);
        }
        let info = recorder.finish(1.375).unwrap();
        let path = &info.session_dir;
        let left = fs::read(path.join("microphone.wav")).unwrap();
        let right = fs::read(path.join("system.wav")).unwrap();
        assert_eq!(left, right);
        assert_eq!(left, wav_bytes(PLAYBACK_RATE, &wave));
        let mix = fs::read(path.join("audio.wav")).unwrap();
        assert_eq!(mix.len(), 44 + 2 * count);
        assert_eq!(&mix[..44], &left[..44]);
        for (a, b) in left[44..].chunks_exact(2).zip(mix[44..].chunks_exact(2)) {
            let sample = i16::from_le_bytes([a[0], a[1]]) as i32;
            let doubled = (sample * 2).clamp(i16::MIN as i32, i16::MAX as i32) as i16;
            assert_eq!(b, &doubled.to_le_bytes());
        }
        recover_capture(path).unwrap();
        assert_eq!(fs::read(path.join("audio.wav")).unwrap(), mix);
    }

    #[test]
    fn late_invalid_chunk_cannot_publish_a_partial_playback_or_leave_staged_files() {
        let root = tempfile::tempdir().unwrap();
        let mut recorder = DurableRecorder::start(root.path(), None, None, None).unwrap();
        recorder.sink.audio("microphone", 44100, 0., &vec![0.25; 44100]);
        recorder.sink.audio("microphone", 44100, 1., &vec![-0.25; 22050]);
        let info = recorder.finish(2.).unwrap();
        let path = &info.session_dir;
        let channel = fs::read(path.join("microphone.wav")).unwrap();
        assert_eq!(channel.len(), 44 + 2 * 96000);
        assert_eq!(channel, fs::read(path.join("audio.wav")).unwrap());
        assert_eq!(&channel[44..46], &8192i16.to_le_bytes());
        assert_eq!(&channel[96044..96046], &(-8192i16).to_le_bytes());
        assert!(channel[144044..].iter().all(|v| *v == 0));
        let prior = fs::read(path.join("recovery-verified.json")).unwrap();
        let chunk = path.join("tracks/microphone/00000001.wav");
        OpenOptions::new().append(true).open(&chunk).unwrap().write_all(&[1]).unwrap();
        assert!(recover_capture(path).is_err());
        assert!(chunk.is_file());
        assert_eq!(channel, fs::read(path.join("microphone.wav")).unwrap());
        assert_eq!(channel, fs::read(path.join("audio.wav")).unwrap());
        assert_eq!(prior, fs::read(path.join("recovery-verified.json")).unwrap());
        for entry in fs::read_dir(path).unwrap() {
            assert!(!entry.unwrap().file_name().to_string_lossy().ends_with(".wav.part"));
        }
    }

    #[test]
    fn audio_only_recovery_ignores_torn_tail_but_rejects_modified_audio() {
        let root = tempfile::tempdir().unwrap();
        let mut recorder = DurableRecorder::start(root.path(), None, None, None).unwrap();
        recorder.sink.audio("system", 16000, 0.0, &vec![0.0; 16000]);
        let info = recorder.finish(1.0).unwrap();
        OpenOptions::new().append(true).open(&info.timeline_path).unwrap().write_all(b"{torn").unwrap();
        assert_eq!(recover_capture(&info.session_dir).unwrap()["ignored_incomplete_journal_bytes"], 5);
        let chunk = info.session_dir.join("tracks/system/00000000.wav");
        let mut file = OpenOptions::new().write(true).open(&chunk).unwrap();
        file.seek(SeekFrom::Start(44)).unwrap(); file.write_all(&[1, 0]).unwrap(); drop(file);
        assert!(recover_capture(&info.session_dir).is_err());
        assert!(chunk.exists());
    }

    fn stalled_recorder(root: &Path, capacity: usize) -> (DurableRecorder, mpsc::Receiver<Message>) {
        let mut recorder = DurableRecorder::start(root, None, None, None).unwrap();
        // Close and join the initial writer, then delay the replacement reader
        // deterministically. No timing-dependent sleep or real device is used.
        recorder.sink.sender.lock().unwrap().take();
        recorder.writer.take().unwrap().join().unwrap().unwrap();
        let (sender, receiver) = mpsc::sync_channel(capacity);
        recorder.sink = CaptureSink {
            health: recorder.sink.health.clone(),
            sender: Arc::new(Mutex::new(Some(sender))),
            failure: Arc::new(Mutex::new(None)), dropped: Arc::new(AtomicU64::new(0)),
            queued_samples: Arc::new(AtomicUsize::new(0)), pending_gaps: Arc::new(Mutex::new(BTreeMap::new())),
            dropped_events: Arc::new(AtomicU64::new(0)),
        };
        (recorder, receiver)
    }

    fn restart_writer(recorder: &mut DurableRecorder, receiver: mpsc::Receiver<Message>) {
        let directory = recorder.info.session_dir.clone();
        let journal = File::create(&recorder.info.timeline_path).unwrap();
        let sink = recorder.sink.clone();
        recorder.writer = Some(std::thread::spawn(move || write_loop(directory, journal, receiver,
            sink.dropped.clone(), sink.queued_samples.clone(), sink.dropped_events.clone(), &sink.health)));
    }

    #[test]
    fn callback_backlog_larger_than_the_old_queue_is_retained_without_loss() {
        let root = tempfile::tempdir().unwrap();
        let (mut recorder, receiver) = stalled_recorder(root.path(), CAPTURE_QUEUE_MESSAGES);
        for index in 0..1500 {
            recorder.sink.audio("microphone", 16000, index as f64 / 1000.0, &[0.5; 16]);
        }
        assert_eq!(recorder.sink.dropped_samples(), 0);
        assert_eq!(recorder.sink.queued_samples.load(Ordering::Relaxed), 24000);
        restart_writer(&mut recorder, receiver);
        let info = recorder.finish(1.5).unwrap();
        let report = recover_capture(&info.session_dir).unwrap();
        assert_eq!(report["dropped_samples"], 0);
        assert_eq!(fs::metadata(info.session_dir.join("tracks/microphone/00000000.wav")).unwrap().len(), 44 + 32000);
        assert_eq!(fs::metadata(info.session_dir.join("tracks/microphone/00000001.wav")).unwrap().len(), 44 + 16000);
    }

    #[test]
    fn real_source_write_failure_still_fails_finalization_and_retains_the_session() {
        let root = tempfile::tempdir().unwrap();
        let mut recorder = DurableRecorder::start(root.path(), None, None, None).unwrap();
        fs::remove_dir(recorder.info.session_dir.join("tracks/system")).unwrap();
        recorder.sink.audio("system", 16000, 0.0, &[0.5; 16000]);
        assert!(recorder.finish(1.0).is_err());
        assert!(recorder.info.session_dir.join("session.json").exists());
        assert!(recorder.info.timeline_path.exists());
    }

    #[test]
    fn queue_overflow_continues_and_finalizes_with_explicit_short_gap() {
        let root = tempfile::tempdir().unwrap();
        let (mut recorder, receiver) = stalled_recorder(root.path(), 1);
        recorder.sink.audio("microphone", 16000, 0.0, &[0.5; 160]);
        recorder.sink.audio("microphone", 16000, 0.01, &[0.5; 160]);
        recorder.sink.event(json!({"kind":"synthetic_event"}));
        assert!(recorder.sink.error().is_none());
        assert_eq!(recorder.sink.dropped_samples(), 160);
        assert_eq!(recorder.sink.queued_samples.load(Ordering::Relaxed), 160);
        // Drain one accepted callback, then capture again after the stall.
        let first = receiver.recv().unwrap();
        recorder.sink.queued_samples.fetch_sub(160, Ordering::Relaxed);
        recorder.sink.audio("microphone", 16000, 0.02, &[0.25; 160]);
        let second = receiver.recv().unwrap();
        let (sender, replay) = mpsc::sync_channel(4);
        sender.send(first).unwrap(); sender.send(second).unwrap();
        *recorder.sink.sender.lock().unwrap() = Some(sender);
        recorder.sink.queued_samples.store(320, Ordering::Relaxed);
        restart_writer(&mut recorder, replay);
        let info = recorder.finish(0.03).unwrap();
        let report: Value = serde_json::from_slice(&fs::read(info.session_dir.join("recovery-verified.json")).unwrap()).unwrap();
        assert_eq!(report["dropped_samples"], 160);
        assert!(report["gaps"].as_array().unwrap().iter().any(|gap| gap["reason"] == "capture_queue_overflow" && gap["start_seconds"] == 0.01 && gap["end_seconds"] == 0.02));
        let wav = fs::read(info.session_dir.join("microphone.wav")).unwrap();
        assert_ne!(&wav[44..46], &[0, 0]);
        assert!(wav[44 + 480 * 2..44 + 960 * 2].iter().all(|byte| *byte == 0));
        assert_ne!(&wav[44 + 960 * 2..46 + 960 * 2], &[0, 0]);
        assert_eq!(recorder.sink.queued_samples.load(Ordering::Relaxed), 0);
    }

    #[test]
    fn trailing_overflow_is_retained_even_without_another_callback() {
        let root = tempfile::tempdir().unwrap();
        let (mut recorder, receiver) = stalled_recorder(root.path(), 1);
        recorder.sink.audio("system", 16000, 0.0, &[0.5; 160]);
        recorder.sink.audio("system", 16000, 0.01, &[0.5; 160]);
        restart_writer(&mut recorder, receiver);
        let info = recorder.finish(0.02).unwrap();
        let report = recover_capture(&info.session_dir).unwrap();
        assert_eq!(report["dropped_samples"], 160);
        assert!(report["gaps"].as_array().unwrap().iter().any(|gap| gap["reason"] == "capture_queue_overflow"));
    }

    #[test]
    fn queued_pcm_has_a_memory_limit_and_a_dead_writer_is_still_fatal() {
        let root = tempfile::tempdir().unwrap();
        let (recorder, receiver) = stalled_recorder(root.path(), 8);
        recorder.sink.queued_samples.store(CAPTURE_QUEUE_SAMPLES, Ordering::Relaxed);
        recorder.sink.audio("system", 16000, 0.0, &[0.5; 160]);
        assert_eq!(recorder.sink.dropped_samples(), 160);
        assert!(recorder.sink.error().is_none());
        assert!(matches!(receiver.try_recv(), Err(mpsc::TryRecvError::Empty)));
        recorder.sink.queued_samples.store(0, Ordering::Relaxed);
        drop(receiver);
        recorder.sink.audio("system", 16000, 0.01, &[0.5; 160]);
        assert!(recorder.sink.error().unwrap().contains("writer is unavailable"));
        assert_eq!(recorder.sink.queued_samples.load(Ordering::Relaxed), 0);
    }
}
