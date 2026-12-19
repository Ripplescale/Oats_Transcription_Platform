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

fn main() -> Result<()> {
    ensure!(env::var("RUNNER_ENVIRONMENT").as_deref() == Ok("github-hosted"));
    let samples: usize = env::args().nth(1).ok_or_else(|| anyhow::anyhow!("missing length"))?.parse()?;
    ensure!(samples == 45 * RATE + RATE * 3 / 8 || samples == 120 * RATE + RATE * 3 / 8);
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
    let mut views = Vec::new();
    let mut current = 0;
    let mut last = 0.;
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
        if current % (RATE * 2 / 5) == 0 {
            if let Some(status) = observe(&job) {
                let seconds = status["processed_audio_seconds"].as_f64().unwrap_or(0.);
                if status["state"] == "running" && seconds > last {
                    views.push(json!({"at":start.elapsed().as_secs_f64(), "status":status}));
                    last = seconds;
                }
            }
        }
    }
    let samples_lost = recorder.sink.dropped_samples();
    recorder.finish(samples as f64 / RATE as f64)?;
    ensure!(samples_lost == 0 && recorder.sink.dropped_samples() == 0);
    let finish_s = start.elapsed().as_secs_f64() - samples as f64 / RATE as f64;
    while start.elapsed().as_secs_f64() < samples as f64 / RATE as f64 + 15. {
        if let Some(status) = observe(&job) {
            if status["state"] == "complete" {
                views.push(json!({"at":start.elapsed().as_secs_f64(), "status":status}));
                break;
            }
            ensure!(status["state"] != "failed", "Worker reported a failure");
        }
        thread::sleep(Duration::from_millis(50));
    }
    ensure!(views.last().is_some_and(|v| v["status"]["state"] == "complete"));
    fs::write(root.join("generated-views.json"), serde_json::to_vec(&views)?)?;
    println!("Recorded {} samples per channel with {} lost. WAV verification took {:.3} s",
             samples, samples_lost, finish_s);
    Ok(())
}
