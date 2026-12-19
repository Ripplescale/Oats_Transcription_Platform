//! Feed only generated audio through the application recorder on disposable CI hosts.
//! Built as a capture-core-tests example by the recording verification workflow.
use anyhow::{ensure, Result};
use serde_json::{json, Value};
use std::{env, fs, io::{self, Write}, path::Path, thread, time::{Duration, Instant}};
use stt_capture_core_tests::durable_capture::DurableRecorder;

#[path = "../../src/live_projection.rs"]
mod live_projection;

const RATE: usize = 48_000;

fn audio(path: &Path) -> Result<Vec<f32>> {
    let pcm = fs::read(path)?;
    ensure!(pcm.len() == 20 * RATE, "Use ten seconds of mono 48 kHz test PCM");
    Ok(pcm.chunks_exact(2)
        .map(|p| i16::from_le_bytes([p[0], p[1]]) as f32 / 32768.)
        .collect())
}

fn load(path: &Path) -> Option<Value> {
    serde_json::from_slice(&fs::read(path).ok()?).ok()
}

fn observe(job: &Path) -> Option<Value> {
    let mut status = load(&job.join("status.json"))?;
    if status["state"] == "running" {
        let progress = load(&job.join("live-progress.json"))?;
        live_projection::apply_live_progress(&mut status, &progress);
        status["live_partials"].as_array()?;
    }
    Some(live_projection::for_display(status, None, None))
}

// The production recorder and transcript reader run independently. Keep the
// 20 ms callback clock separate from the file reader, including after stop.
fn sample_views(job: &Path, start: Instant, duration: f64) -> Result<Vec<Value>> {
    let mut previous: Vec<Value> = Vec::new();
    let mut views = Vec::new();
    let mut last = 0.;
    let mut next_tick = 0.;
    while start.elapsed().as_secs_f64() < duration + 30. {
        let interval = if next_tick >= duration { 0.05 } else { 0.4 };
        next_tick += interval;
        thread::sleep(Duration::from_secs_f64(next_tick).saturating_sub(start.elapsed()));
        let Some(mut status) = observe(job) else { continue };
        let at = start.elapsed().as_secs_f64();
        ensure!(status["state"] != "failed", "Worker reported a failure");
        let done = status["state"] == "complete";
        let seconds = status["processed_audio_seconds"].as_f64().unwrap_or(0.);
        if !done && (status["state"] != "running" || seconds <= last) { continue; }
        // Save the changed suffix of each frame, including updates to old speaker
        // estimates. Copying a full hour of history every second grows quadratically.
        let Value::Array(rows) = status["segments"].take() else {
            anyhow::bail!("Expected the full segment list from the display projection")
        };
        let from = rows.iter().zip(&previous).take_while(|(a, b)| a == b).count();
        status["segments"] = Value::Array(rows[from..].to_vec());
        previous = rows;
        views.push(json!({"at":at, "from":from, "status":status}));
        last = seconds;
        if done { return Ok(views); }
    }
    anyhow::bail!("The recording did not produce a final view within 30 seconds")
}

fn main() -> Result<()> {
    ensure!(env::var("RUNNER_ENVIRONMENT").as_deref() == Ok("github-hosted"));
    let samples: usize = env::args().nth(1).ok_or_else(|| anyhow::anyhow!("missing length"))?.parse()?;
    ensure!([45, 120, 3600].into_iter().any(|s| samples == s * RATE + RATE * 3 / 8));
    let root = env::current_dir()?;
    let job = root.join("synthetic job");
    let input = [audio(&root.join("mic.raw"))?, audio(&root.join("far.raw"))?];
    let mut recorder = DurableRecorder::start(&root.join("synthetic recordings"),
        Some("generated voices".into()), Some("generated microphone".into()), Some("generated remote".into()))?;
    println!("{}", recorder.info.session_id);
    io::stdout().flush()?;
    let mut signal = String::new();
    io::stdin().read_line(&mut signal)?;
    ensure!(signal.trim() == "begin");
    let start = Instant::now();
    let duration = samples as f64 / RATE as f64;
    let viewer = thread::spawn(move || sample_views(&job, start, duration));
    let mut current = 0;
    while current < samples {
        let end = (current + RATE / 50).min(samples);
        let target = Duration::from_secs_f64(end as f64 / RATE as f64);
        thread::sleep(target.saturating_sub(start.elapsed()));
        let offset = current % (RATE * 10);
        for (label, phrase) in ["microphone", "system"].iter().zip(input.iter()) {
            recorder.sink.audio(label, RATE as u32, current as f64 / RATE as f64,
                                &phrase[offset..offset + end - current]);
        }
        current = end;
    }
    let samples_lost = recorder.sink.dropped_samples();
    recorder.finish(samples as f64 / RATE as f64)?;
    ensure!(samples_lost == 0 && recorder.sink.dropped_samples() == 0);
    let finish_s = start.elapsed().as_secs_f64() - samples as f64 / RATE as f64;
    let views = viewer.join().map_err(|_| anyhow::anyhow!("View reader stopped"))??;
    fs::write(root.join("generated-views.json"), serde_json::to_vec(&views)?)?;
    println!("Recorded {} samples per channel with {} lost. WAV verification took {:.3} s",
             samples, samples_lost, finish_s);
    Ok(())
}
