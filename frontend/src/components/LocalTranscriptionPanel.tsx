'use client';

import { useEffect, useState } from 'react';
import { invoke } from '@tauri-apps/api/core';
import { useRouter } from 'next/navigation';
import { Button } from '@/components/ui/button';
import { useLocalWorkflow } from '@/contexts/LocalWorkflowContext';
import { macBuild } from '@/components/MacSpeechSetup';
import { useRecordingState } from '@/contexts/RecordingStateContext';
import { CAPTURE_RECOVERY_INSTRUCTIONS, englishCallsOnly, isTerminalJob, isTrelisProfile, localProfileAvailable, pathKey, profileChunkSeconds, profileLabel,
  trelisProfile, trelisRunProfile, trelisWindowDescription, type LocalJob, type LocalPreferences, type TrelisProfileId } from '@/lib/local-transcription-workflow';
import { LOCAL_TRANSCRIPTION_LANGUAGES, localActiveProfile, localLanguageMode, localModelName, localProfileForLanguage,
  type LocalLanguageMode } from '@/lib/local-transcription-languages';

export function LocalTranscriptionPanel({ sessionDir, meetingId, projectId = null }: { sessionDir?: string; meetingId?: string; projectId?: string | null }) {
  const { state, workflow } = useLocalWorkflow();
  const { isRecording } = useRecordingState();
  const [previousJobs, setPreviousJobs] = useState<LocalJob[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [selectedJob, setSelectedJob] = useState<string>();
  const router = useRouter();
  const { preferences, profiles, profileError } = state;
  const englishOnly = englishCallsOnly(profiles);
  const [rerunTrelisProfile, setRerunTrelisProfile] = useState<TrelisProfileId>();
  const [rerunLanguage, setRerunLanguage] = useState<LocalLanguageMode>();
  const [autoReady, setAutoReady] = useState<boolean>();
  const [settingUpAuto, setSettingUpAuto] = useState(false);
  const [autoSetupError, setAutoSetupError] = useState(false);
  const matchingRuns = sessionDir ? state.runs.filter(item => pathKey(item.capture.session_dir) === pathKey(sessionDir)) : state.runs.filter(item => item.capture.session_id === state.currentSession);
  const run = (selectedJob ? matchingRuns.find(item => item.job?.job_id === selectedJob) : undefined) ?? matchingRuns.find(item => meetingId && item.transcriptMeetingId === meetingId) ?? matchingRuns.find(item => item.job && !isTerminalJob(item.job.state)) ?? matchingRuns.find(item => item.role === 'live-final' || item.role === 'final') ?? matchingRuns[0];
  const job = run?.job;
  const waitingForLanguage = run?.languageDetection?.state === 'detecting' || run?.languageDetection?.state === 'unresolved';
  const retryCheckpoint = run?.role === 'live-draft' && !run.recording && !!job;
  const primaryRun = matchingRuns.find(item => item.primary && (item.role === 'live-final' || item.role === 'final'));
  const recordingPreferences = (isRecording ? primaryRun?.preferences : undefined) ?? workflow.nextRecordingPreferences();
  const autoSelected = !meetingId && (isRecording && primaryRun ? !!primaryRun.languageDetection : !!preferences.detectLanguage);
  const liveAuto = autoSelected && (!macBuild || (autoReady && (isRecording && primaryRun
    ? primaryRun.languageDetection?.state === 'background' : workflow.supportsLiveAuto())));
  const recordingTiming = recordingPreferences.timing;
  const suggested = run?.languageDetection?.state === 'background' ? run.languageDetection.suggestedLanguage : undefined;
  const selectedLanguage = meetingId ? rerunLanguage ?? suggested ?? (run?.languageDetection || run?.importedFile ? run.preferences.languageMode : preferences.languageMode) : recordingPreferences.languageMode;
  const selectedChunk = rerunTrelisProfile ?? trelisProfile(preferences.trelisChunkProfile ?? preferences.profile);
  const selectedProfile = meetingId ? localProfileForLanguage(selectedLanguage, selectedChunk) : recordingPreferences.profile;
  const currentProfile = profiles?.find(profile => profile.id === selectedProfile);
  const fastEnglish = !meetingId && recordingPreferences.streaming && selectedLanguage === 'english'
    && currentProfile?.preview_english;
  const selectedModel = fastEnglish ? 'Zipformer' : localModelName(selectedProfile) ?? 'Local model';
  const windows = selectedModel === 'Trelis' ? trelisWindowDescription(trelisRunProfile(selectedProfile))
    : `${profileChunkSeconds(selectedProfile) || 20}-second windows`;
  const activeTranscription = state.runs.some(item => item.job && !isTerminalJob(item.job.state));
  const available = localProfileAvailable(currentProfile, selectedLanguage);
  const update = (patch: Partial<LocalPreferences>) => {
    if (meetingId) {
      if (isTrelisProfile(patch.profile)) setRerunTrelisProfile(patch.profile);
      if (patch.languageMode) setRerunLanguage(patch.languageMode);
    } else workflow.setPreferences({ ...preferences, ...patch });
  };
  const openTranscript = (id: string) => {
    const href = `/meeting-details?id=${encodeURIComponent(id)}`;
    if (window.dispatchEvent(new CustomEvent('xx-before-navigate', { cancelable: true, detail: { href } }))) router.push(href);
  };
  useEffect(() => { void workflow.prepareProfiles(true); }, [workflow]);
  useEffect(() => {
    if (meetingId || englishOnly) return;
    let alive = true;
    void invoke<boolean>('get_local_language_detection_ready')
      .then(ready => { if (alive) setAutoReady(ready); })
      .catch(() => { if (alive) setAutoReady(false); });
    return () => { alive = false; };
  }, [meetingId, englishOnly]);
  useEffect(() => {
    if (!sessionDir) return;
    let cancelled = false;
    invoke<LocalJob[]>('list_local_transcription_jobs', { sessionDir }).then(result => { if (!cancelled) setPreviousJobs(result); }).catch(reason => { if (!cancelled) setError(String(reason)); });
    return () => { cancelled = true; };
  }, [sessionDir, job?.state]);

  const rerun = async () => {
    if (!sessionDir || !meetingId) return;
    setBusy(true); setError(null);
    try {
      const profile = localProfileForLanguage(selectedLanguage, selectedChunk);
      setSelectedJob(await workflow.createTranscriptVersion(sessionDir, meetingId, selectedLanguage, profile, projectId));
    } catch (reason) { setError(String(reason)); }
    finally { setBusy(false); }
  };
  const action = async (operation: () => Promise<void>) => {
    setBusy(true); setError(null);
    try { await operation(); } catch (reason) { setError(String(reason)); } finally { setBusy(false); }
  };

  const setupAuto = async () => {
    setSettingUpAuto(true);
    setAutoSetupError(false);
    try {
      await invoke('prepare_local_language_detection');
      setAutoReady(true);
      workflow.languageDetectorInstalled();
    } catch {
      setAutoSetupError(true);
    } finally {
      setSettingUpAuto(false);
    }
  };

  return <section className={`${meetingId ? '' : 'xx-paper rounded-2xl p-5'} space-y-3 text-[var(--xx-ink)]`} aria-label="Local transcription">
    <div className="flex flex-wrap items-center justify-between gap-2"><h2 className="text-sm font-medium">{englishOnly ? 'Call transcription' : meetingId ? waitingForLanguage ? 'Recording language' : 'For another version' : 'Every recording, taken care of'}</h2><span className="text-[11px] text-[var(--xx-muted)]">On this device</span></div>
    {meetingId && waitingForLanguage ? <p className="text-xs text-[var(--xx-muted)]">{run?.needsRecovery
      ? CAPTURE_RECOVERY_INSTRUCTIONS
      : run?.languageDetection?.state === 'detecting' ? 'Detecting the recording language…' : 'Open Transcript to choose the language for this recording.'}</p> : <>
    {englishOnly ? <div className="space-y-2 text-sm leading-6">
      <p className="font-medium">English live transcription</p>
      <p className="text-xs leading-5 text-[var(--xx-muted)]">{meetingId
        ? 'This setup saves one transcript for each English call.'
        : 'Oats transcribes your microphone and computer audio as you speak. Live words may change until you pause.'}</p>
      {macBuild && <p className="text-xs leading-5 text-[var(--xx-muted)]">For more languages and additional transcript versions, open Settings → Transcription and download full speech setup.</p>}
      {!meetingId && (autoSelected || selectedLanguage !== 'english') && <div>
        <p role="status">Your previous language choice needs another speech pack.</p>
        <Button size="sm" disabled={isRecording || busy} onClick={() => update({ languageMode: 'english', detectLanguage: false })}>Use English</Button>
      </div>}
    </div> : <>
    <p className="text-sm leading-6">{meetingId ? profileLabel(selectedProfile) : autoSelected ? liveAuto ? 'Auto · Hinglish preferred' : 'Automatic language detection' : `${selectedModel} ${recordingTiming === 'after-recording' ? 'after recording' : 'live transcript'}`}</p>
    <div className="flex flex-wrap gap-3">
      {!autoSelected && isTrelisProfile(selectedProfile) && <label className="min-w-0 flex-[1_1_130px] text-xs text-[var(--xx-muted)] space-y-1.5"><span className="block">Trelis chunk length</span><select aria-label="Trelis chunk length" aria-describedby={meetingId ? 'rerun-chunk-help' : 'recording-chunk-help'} className="w-full rounded-lg border border-[var(--xx-border)] bg-[var(--xx-paper)] p-2 text-sm text-[var(--xx-ink)] focus:outline-[var(--xx-accent)]" disabled={isRecording || busy} value={selectedProfile} onChange={event => update({ profile: event.target.value as TrelisProfileId })}><option value="trelis-5">5 seconds</option><option value="trelis-10">10 seconds (default)</option><option value="trelis-20">20 seconds</option></select></label>}
      <label className="flex-[1_1_100px] text-xs text-[var(--xx-muted)] space-y-1.5">
        <span className="block">Language</span>
        <select aria-label="Recording language" className="w-full rounded-lg border border-[var(--xx-border)] bg-[var(--xx-paper)] p-2 text-sm text-[var(--xx-ink)] focus:outline-[var(--xx-accent)]" disabled={isRecording || busy} value={autoSelected ? 'auto' : selectedLanguage} onChange={event => {
          const value = event.currentTarget.value;
          if (value === 'auto') update({ detectLanguage: true });
          else update({ languageMode: localLanguageMode(value), detectLanguage: false });
        }}>
          {!meetingId && <option value="auto" disabled={!autoReady && !autoSelected}>Auto</option>}
          {Object.entries(LOCAL_TRANSCRIPTION_LANGUAGES).map(([code, name]) => <option key={code} value={code}>{name}</option>)}
        </select>
      </label>
    </div>
    {!meetingId && !autoReady && <div className="space-y-1 text-xs text-[var(--xx-muted)]">
      {autoReady === undefined
        ? <p role="status">Checking automatic language detection setup…</p>
        : <><p>Auto needs a one-time 117 MB model download. Language detection runs on this device.</p>
          <Button size="sm" variant="outline" disabled={settingUpAuto || isRecording} onClick={() => void setupAuto()}>
            {settingUpAuto ? 'Downloading Auto model…' : autoSetupError ? 'Retry Auto setup' : 'Set up Auto'}
          </Button></>}
      {autoSetupError && <p role="alert">The Auto model could not be downloaded. Check your connection and try again.</p>}
    </div>}
    {!autoSelected && isTrelisProfile(selectedProfile) && <p id={meetingId ? 'rerun-chunk-help' : 'recording-chunk-help'} className="text-xs leading-5 text-[var(--xx-muted)]">Shorter chunks give the model less context and require more processing calls. Repetitive chunks longer than 5 seconds are retried in 5-second windows.</p>}
    {!meetingId && <p className="text-xs leading-5 text-[var(--xx-muted)]">{autoSelected
      ? liveAuto
        ? 'Auto starts with Hinglish on Trelis. During live transcription, two strong language checks switch the model and update the draft from the first match. Saved edits stay in place.'
        : 'Oats listens to the first clear speech and picks one language and local model for the recording. Select Hinglish for mixed Hindi and English.'
      : recordingPreferences.streaming
        ? selectedLanguage === 'hinglish'
          ? 'Live Hinglish may write English words in Devanagari. Choose English for faster calls in English.'
          : 'Live words may change as you speak. Oats saves each phrase when you pause.'
        : <>{selectedModel} uses {windows}, plus processing time. {recordingTiming === 'after-recording' ? 'Transcription starts after you finish recording.' : 'After you stop recording, the model finishes the remaining audio.'}</>}</p>}
    {!autoSelected && (profileError || (profiles && !available)) && <div className="text-xs text-amber-800">
      <p>{profileError || (!currentProfile?.available && currentProfile?.reason) || 'Model setup is needed for this language. You can still save the audio.'}</p>
      <button type="button" className="underline mt-1" onClick={() => void workflow.prepareProfiles(true)}>Check model setup again</button>
    </div>}
    </>}
    {error && <p role="alert" className="text-xs text-red-700">{error}</p>}
    {run?.error && <p role="alert" className="text-xs text-amber-800">{run.error}</p>}
    {job?.phase === 'loading_model' && !isTerminalJob(job.state) && <p role="status" className="text-xs leading-5 text-[var(--xx-muted)]">{englishOnly || fastEnglish ? 'Starting English transcription. Your audio is being saved.' : <>Loading {localModelName(job.profile) ?? 'the model'}. Your audio is being saved while the model gets ready. The first transcript can take about a minute.</>}</p>}
    {run && !job && !waitingForLanguage && <p className="text-xs text-gray-600" role="status">{run.pausedByUser ? 'Transcription paused. Your saved audio is retained.' : run.recording && run.preferences.timing === 'after-recording' ? 'Recording audio. Transcription starts when you stop.' : run.error ? 'Transcription needs attention.' : activeTranscription ? 'Audio is saved. Waiting for another transcription to finish.' : 'Audio is saved. Preparing transcription.'}</p>}
    {job && <div className="space-y-2 text-xs"><p role="status">{run?.role === 'fallback' ? 'Apex fallback' : run?.role === 'live-final' ? job.state === 'complete' ? 'Final transcript' : !run.recording && !isTerminalJob(job.state) ? 'Finishing transcript' : 'Live transcript' : job.profile}: {job.state.replaceAll('_', ' ')} · {Math.round(job.processed_audio_seconds ?? 0)}s processed · {Math.round(job.backlog_seconds ?? 0)}s waiting</p>{job.error && <p className="text-red-700">{job.error}</p>}<div className="flex flex-wrap gap-2">{!isTerminalJob(job.state) && <Button size="sm" variant="outline" disabled={busy} onClick={() => void action(() => workflow.stopWorker(run!))}>Pause transcription</Button>}{run?.transcriptMeetingId && run.transcriptMeetingId !== meetingId && <Button size="sm" variant="outline" onClick={() => openTranscript(run.transcriptMeetingId!)}>Open transcript</Button>}</div></div>}
    {run && (retryCheckpoint || localActiveProfile(run.preferences.profile)) && !run.needsRecovery && !waitingForLanguage && (run.error || run.pausedByUser || (job && ['failed', 'stopped'].includes(job.state))) && <Button size="sm" variant="outline" disabled={busy || (activeTranscription && isTerminalJob(job?.state ?? 'stopped'))} onClick={() => void action(() => workflow.retry(run))}>{retryCheckpoint ? 'Retry saved checkpoint' : 'Retry transcription'}</Button>}
    {!englishOnly && meetingId && sessionDir && <details className="text-xs"><summary className="cursor-pointer">Another transcript version</summary><p className="mt-2 text-gray-600">Run the selected model against the same recording. Each version keeps its own corrections.</p><Button size="sm" variant="outline" className="mt-2" disabled={activeTranscription || busy || !available || isRecording} onClick={() => void rerun()}>Create another version</Button></details>}
    {previousJobs.length > 0 && <details className="text-xs"><summary className="cursor-pointer">Saved runs ({previousJobs.length})</summary><div className="mt-2 flex flex-wrap gap-2">{previousJobs.map(previous => <button type="button" key={previous.job_id} disabled={busy} className="rounded border px-2 py-1" onClick={() => void action(async () => { setSelectedJob(previous.job_id); if (meetingId) await workflow.adopt(previous, meetingId); })}>{profileLabel(previous.profile) ?? previous.profile} · {previous.state}</button>)}</div></details>}
    </>}
  </section>;
}
