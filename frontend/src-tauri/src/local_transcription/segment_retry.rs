//! A manual retry owns an ordinary transcription slot and only writes private scratch.
use super::*;
use std::sync::{atomic::{AtomicBool, Ordering}, Arc, Condvar};

struct Active {
    session: String,
    cancel: Arc<AtomicBool>,
}
static ACTIVE: Mutex<Option<Active>> = Mutex::new(None);
static ENDED: Condvar = Condvar::new();

pub(super) fn busy() -> bool {
    ACTIVE.lock().map(|active| active.is_some()).unwrap_or(true)
}

pub(super) fn interrupt(sessions: Option<&[String]>) -> Result<(), String> {
    let active = ACTIVE.lock().map_err(|e| e.to_string())?;
    let matches = |slot: &Option<Active>| slot.as_ref().is_some_and(|a|
        sessions.is_none_or(|list| list.contains(&a.session)));
    if !matches(&active) { return Ok(()); }
    active.as_ref().unwrap().cancel.store(true, Ordering::Release);
    let (slot, _) = ENDED.wait_timeout_while(active, Duration::from_secs(5), |a| matches(a))
        .map_err(|e| e.to_string())?;
    if matches(&slot) { return Err("The saved-audio preview is still stopping. Try again shortly.".into()); }
    Ok(())
}

struct Reservation(Arc<AtomicBool>);
impl Reservation {
    fn acquire(session: &Path) -> Result<Self, String> {
        let mut children = CHILDREN.lock().map_err(|e| e.to_string())?;
        let key = path_key(&session.to_string_lossy());
        if crate::audio::recording_commands::capture_in_progress() ||
            crate::audio::recording_commands::recovery_restart_requested() ||
            crate::dictation::is_busy() || RETENTION_BUSY.load(Ordering::Acquire) ||
            !combined_worker_activity(&mut children).map_err(|e| e.to_string())?.admits(WorkerKind::Transcription) {
            return Err("Finish the current recording, transcription, or dictation before retrying this part.".into());
        }
        if DELETING_SESSIONS.lock().map_err(|e| e.to_string())?.contains(&key) ||
            session.join("source-audio-deleted.json").exists() {
            return Err("The original recording audio is unavailable.".into());
        }
        crate::dictation::release_idle_model();
        #[cfg(windows)]
        meeting_model_prewarm::release();
        let cancel = Arc::new(AtomicBool::new(false));
        *ACTIVE.lock().map_err(|e| e.to_string())? = Some(Active { session: key, cancel: cancel.clone() });
        Ok(Self(cancel))
    }
}
impl Drop for Reservation {
    fn drop(&mut self) {
        if let Ok(mut slot) = ACTIVE.lock() {
            *slot = None;
            ENDED.notify_all();
        }
    }
}

#[derive(Clone, Debug, PartialEq)]
struct SavedRow {
    job: String,
    folder: String,
    text: String,
    start: f64,
    end: f64,
}

async fn saved_row(pool: &sqlx::SqlitePool, meeting: &str, segment: &str) -> Result<SavedRow, String> {
    const MISSING: &str = "This segment has no current saved local transcription source.";
    if !has_bindings_pool(pool).await? { return Err(MISSING.into()); }
    let row: Option<(String, Option<String>, String, Option<f64>, Option<f64>)> = sqlx::query_as(
        "SELECT b.job_id,m.folder_path,t.transcript,t.audio_start_time,t.audio_end_time
         FROM transcripts t JOIN meetings m ON m.id=t.meeting_id
         JOIN local_transcription_bindings b ON b.meeting_id=t.meeting_id
         WHERE t.meeting_id=? AND t.id=?")
        .bind(meeting).bind(segment).fetch_optional(pool).await.map_err(|e| e.to_string())?;
    let Some((job, Some(folder), text, Some(start), Some(end))) = row else { return Err(MISSING.into()); };
    Ok(SavedRow { job, folder, text, start, end })
}

fn selected_window(row: &SavedRow, id: &str, status: &Value) -> Result<CanonicalWindow, String> {
    if status["job_id"] != row.job ||
        !matches!(status["state"].as_str(), Some("complete" | "stopped" | "failed")) {
        return Err("Wait until this saved transcription has finished.".into());
    }
    let windows = status["segments"].as_array().ok_or("The saved segment list is unavailable.")?;
    let mut matches = windows.iter().filter(|window| window["id"] == id);
    let selected = owned_window(&row.job, matches.next().ok_or("This saved segment changed. Reload the transcript.")?)?;
    if matches.next().is_some() || selected.text != row.text || selected.start != row.start || selected.end != row.end {
        return Err("This saved segment changed. Reload the transcript.".into());
    }
    if selected.end - selected.start > 30.0 || (selected.end*16000.0).round() <= (selected.start*16000.0).round() {
        return Err("Choose a saved segment up to 30 seconds long.".into());
    }
    Ok(selected)
}

fn recognize(row: &SavedRow, id: &str) -> Result<Value, String> {
    let _lease = crate::updates::start_lease()?;
    let (session, metadata) = capture_session(&row.folder)?;
    let guard = Reservation::acquire(&session)?;
    let job = job_dir(&row.job)?;
    let request = read(&job.join("request.json"))?;
    let status = read(&job.join("status.json"))?;
    let window = selected_window(row, id, &status)?;
    if request["job_id"] != row.job ||
        ![&request, &status].iter().all(|value| value["session_dir"].as_str()
            .is_some_and(|path| path_key(path) == path_key(&row.folder))) ||
        request["capture_session_id"].as_str().is_some_and(|id| metadata["session_id"] != id) {
        return Err("The recording no longer matches the saved transcript.".into());
    }
    // A switched window belongs to the same job but has its own decoding route.
    let route = if request["live_auto"] == true { &window.snapshot } else { &request };
    let profile = route["profile"].as_str().ok_or("Missing original model profile.")?;
    let language = route["language_mode"].as_str().ok_or("Missing original language.")?;
    if request["live_auto"] == true && request["live_routes"][language] != profile {
        return Err("Segment model differs from the recording's installed routes.".into());
    }
    let selected = profile_for(profile)?;
    selected.validate_language(language)?;
    if !capture_ready_for_final(&session)? { return Err("Finalize or recover the saved recording first.".into()); }
    let scratch = tempfile::Builder::new().prefix(".segment-preview-").tempdir_in(data_root()?).map_err(|e| e.to_string())?;
    // Use this release's reviewed preview code with the original job's model,
    // language, Python and decoding options. The original snapshot is read-only.
    let original = job.join("runtime-snapshot.json");
    if !original.is_file() { return Err("The original transcription model configuration is unavailable.".into()); }
    let candidate = crate::bundled_asr_runtime::candidate_config(scratch.path(), &original)?;
    let config = read(&candidate)?;
    if !selected.language_available(&config, language) { return Err("The original local model is unavailable.".into()); }
    prepare_model_working_directory(&config, selected.model)?;
    let request_file = scratch.path().join("part.json");
    let part = json!({"profile":profile,"language_mode":language,"session_dir":session,
        "source_track":window.track,"start_seconds":window.start,"end_seconds":window.end});
    fs::write(&request_file, serde_json::to_vec(&part).map_err(|e| e.to_string())?).map_err(|e| e.to_string())?;
    if guard.0.load(Ordering::Acquire) { return Err("The saved-audio preview was interrupted.".into()); }
    let mut command = worker_command(WorkerKind::Transcription, &config, &candidate, Some(selected.model))?;
    #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
    let _pause = mac_trelis::pause(&data_root()?);
    command.arg("--preview-segment").arg(&request_file).stdout(Stdio::null()).stderr(Stdio::null());
    let mut child = WorkerProcess::spawn(&mut command).map_err(|_| "The local preview worker could not start.")?;
    // Model cold start alone can exceed a minute on integrated graphics.
    // This covers the full retry, including up to four short decodes.
    let deadline = Instant::now() + Duration::from_secs(240);
    loop {
        if let Some(exit) = child.try_wait().map_err(|e| e.to_string())? {
            if !exit.success() {
                let reason = read(&scratch.path().join("preview-error.json")).unwrap_or(Value::Null);
                return Err(match reason["reason"].as_str() {
                    Some("source_unavailable") => "The recorded audio for this part is unavailable or changed.",
                    _ => "The local speech model could not produce a preview for this part.",
                }.into());
            }
            break;
        }
        let cancelled = guard.0.load(Ordering::Acquire) || crate::audio::recording_commands::capture_in_progress();
        if cancelled || Instant::now() >= deadline {
            child.kill().map_err(|e| e.to_string())?;
            // Hold the source lease until the exact worker has actually exited.
            let stop_deadline = Instant::now() + Duration::from_secs(4);
            while child.try_wait().map_err(|e| e.to_string())?.is_none() {
                if Instant::now() >= stop_deadline {
                    return Err("The local preview worker took too long to exit.".into());
                }
                std::thread::sleep(Duration::from_millis(25));
            }
            return Err(if cancelled { "The saved-audio preview was interrupted." } else { "The local model timed out while retrying this part." }.into());
        }
        std::thread::sleep(Duration::from_millis(75));
    }
    let result = read(&scratch.path().join("preview.json"))?;
    let text = result["text"].as_str().filter(|s| s.len() <= 100_000).ok_or("Invalid local preview result.")?.trim();
    let same = text.split_whitespace().eq(row.text.split_whitespace());
    let state = if text.is_empty() { "no_speech" } else if same { "unchanged" } else { "preview" };
    Ok(json!({"state":state,"job_id":row.job,"segment_id":id,"original_text":row.text,"preview_text":text,
        "source_track":window.track,"start_seconds":window.start,"end_seconds":window.end}))
}

pub(super) async fn preview(pool: &sqlx::SqlitePool, meeting: String, segment: String) -> Result<Value, String> {
    valid_id(&meeting)?;
    valid_id(&segment)?;
    let row = saved_row(pool, &meeting, &segment).await?;
    let expected = row.clone();
    let id = segment.clone();
    let mut response = tokio::task::spawn_blocking(move || recognize(&row, &id)).await.map_err(|e| e.to_string())??;
    if saved_row(pool, &meeting, &segment).await? != expected {
        return Err("This saved segment changed. Reload the transcript.".into());
    }
    response["meeting_id"] = meeting.into();
    Ok(response)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_the_current_owned_track_and_range_can_be_retried() {
        let row = SavedRow { job:"job".into(), folder:"unused".into(), text:"raw".into(), start:2., end:7. };
        let id = "job-system-0";
        let mut status = json!({"job_id":"job","state":"complete","segments":[{"id":id,"text":"raw",
            "source_track":"system","start_seconds":2,"end_seconds":7}]});
        assert_eq!(selected_window(&row,id,&status).unwrap().track, "system");
        for (key, val) in [("text",json!("changed")),("source_track",json!("microphone")),("start_seconds",json!(1)),
            ("end_seconds",json!(8)),("id",json!("foreign-system-0"))] {
            let mut different = status.clone();
            different["segments"][0][key] = val;
            assert!(selected_window(&row,id,&different).is_err());
        }
        let mut long = row.clone();
        long.end = 33.;
        status["segments"][0]["end_seconds"] = 33.into();
        assert!(selected_window(&long,id,&status).is_err());
        status["state"] = "running".into();
        assert!(selected_window(&row,id,&status).is_err());
    }
}
