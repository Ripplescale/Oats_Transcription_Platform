'use client';
import { useLayoutEffect, useRef } from 'react';
import { AudioLines, Check, Mic, NotebookPen } from 'lucide-react';
import { useLocalWorkflow } from '@/contexts/LocalWorkflowContext';
import { useRecordingState } from '@/contexts/RecordingStateContext';
import { omitQuietMicrophoneText, recordingTime, romanizeTranscriptFillers } from '@/lib/transcript-workspace';
import { isTerminalJob, profileChunkSeconds, trelisRunProfile, trelisWindowDescription } from '@/lib/local-transcription-workflow';
import { localModelName } from '@/lib/local-transcription-languages';
import { usePermissionCheck } from '@/hooks/usePermissionCheck';
import { PermissionWarning } from '@/components/PermissionWarning';
import { TranscriptProcessingChecks } from '@/components/TranscriptProcessingChecks';
import { WindowSpeakers } from '@/components/WindowSpeakers';
import { RecordingLanguageStatus } from '@/components/RecordingLanguageStatus';
import { useDisplayMode, useDisplayModeScroll } from '@/contexts/DisplayModeContext';

export function LiveTranscriptPanel() {
  const { isDev } = useDisplayMode();
  const scroll = useDisplayModeScroll<HTMLElement>();
  const { state } = useLocalWorkflow();
  const { isRecording, isPaused } = useRecordingState();
  const permissions = usePermissionCheck();
  const runs = state.runs.filter(item => item.capture.session_id === state.currentSession);
  const primary = runs.find(item => item.primary && (item.role === 'live-final' || item.role === 'final'));
  const run = (primary?.fallbackRequested ? runs.find(item => item.role === 'fallback') : primary)
    ?? runs.find(item => item.role === 'live-draft') ?? runs[0];
  const live = run?.preferences.timing === 'during-recording';
  const waitingForLanguage = run?.languageDetection?.state === 'detecting' || run?.languageDetection?.state === 'unresolved';
  const waitingForTranscription = run && !waitingForLanguage && (!run.recording || live) && !run.job && !run.error && !run.pausedByUser
    && state.runs.some(item => item.job && !isTerminalJob(item.job.state));
  const isFallback = run?.role === 'fallback';
  const isLegacyDraft = run?.role === 'live-draft';
  const profile = run?.preferences.profile ?? state.preferences.profile;
  const model = run?.job?.live_engine === 'zipformer' ? 'Zipformer'
    : localModelName(profile) ?? 'The local model';
  const windows = (run?.preferences.streaming || run?.job?.stream_id) ? 'one-second updates' : model === 'Trelis' ? trelisWindowDescription(trelisRunProfile(profile))
    : `${profileChunkSeconds(profile) || 20}-second windows`;
  const caption = isFallback ? 'Apex fallback · separate version · Roman Hinglish' : isLegacyDraft ? 'Apex live draft · Trelis final after the call' : `${model} · ${windows} plus processing`;
  const failureMessage = `Transcription needs attention. ${isRecording ? 'Your recording continues independently.' : 'Your saved audio is kept.'} Open Recording options to retry.`;
  const partials = run?.job?.state === 'running' ? (run.job.live_partials ?? []) : [];
  const allSegments = [...(run?.job?.segments ?? []), ...partials].filter(segment => segment.text.trim());
  const omitted = allSegments.filter(segment => omitQuietMicrophoneText(segment));
  const segments = allSegments.filter(segment => !omitQuietMicrophoneText(segment)).sort((a, b) => (a.start_seconds ?? 0) - (b.start_seconds ?? 0) || (a.source_track ?? '').localeCompare(b.source_track ?? ''));
  const follow = useRef(true);
  useLayoutEffect(() => { follow.current = true; }, [state.currentSession]);
  useLayoutEffect(() => {
    if (isRecording && follow.current && scroll.current) scroll.current.scrollTop = scroll.current.scrollHeight;
  }, [isRecording, run?.job?.segments_revision, run?.job?.processed_audio_seconds, scroll]);
  return <section ref={scroll} onScroll={event => {
    const panel = event.currentTarget;
    follow.current = panel.scrollHeight - panel.scrollTop - panel.clientHeight < 72;
  }} className="xx-live-panel custom-scrollbar" aria-label="Live transcript">
    {!segments.length ? <div className="xx-live-empty">
      <div className="mb-6 flex h-12 w-12 items-center justify-center rounded-2xl bg-[var(--xx-canvas)] text-[var(--xx-accent)]">{isRecording ? <AudioLines size={23} /> : <NotebookPen size={23} />}</div>
      <p className="xx-eyebrow mb-3">{isRecording ? isPaused ? 'Take your time' : 'Listening, locally' : 'Less typing. More listening.'}</p>
      <h2 className="xx-heading text-[clamp(30px,3vw,44px)] leading-[1.12]">{!isRecording && omitted.length ? 'Quiet audio omitted.' : isRecording ? isPaused ? 'A little pause.' : 'You talk. I’m all ears.' : <>Be here for the<br />conversation.</>}</h2>
      <p className="mt-5 max-w-[460px] text-[15px] leading-7 text-[var(--xx-muted)]">{isRecording ? isPaused ? 'Resume whenever you’re ready. Everything captured so far is saved.' : waitingForLanguage ? 'Audio is being saved.' : live ? isDev ? `Audio is being saved. ${model} uses ${windows} plus processing time.` : 'Your audio is being saved. The transcript will appear here as you talk.' : 'Audio is being saved. Your transcript will be prepared when you stop recording.' : 'A quiet place for your calls, transcripts and notes. Record a conversation and keep your own notes alongside it.'}</p>
      {run?.languageDetection && <div className="mt-4 max-w-[460px] text-xs leading-5 text-[var(--xx-muted)]"><RecordingLanguageStatus key={run.capture.session_id} run={run} /></div>}
      {(run?.error || run?.job?.error) && <p role="alert" className="mt-4 max-w-[460px] text-xs leading-5 text-amber-800">{failureMessage}</p>}
      {waitingForTranscription && <p role="status" className="mt-4 max-w-[460px] text-xs leading-5 text-[var(--xx-muted)]">Your audio is saved. Waiting for another transcription to finish.</p>}
      {!isRecording && <div className="mt-7 flex flex-wrap gap-x-5 gap-y-2 text-xs text-[var(--xx-muted)]"><span className="flex items-center gap-1.5"><Mic size={13} />Record on your laptop</span><span className="flex items-center gap-1.5"><Check size={13} />Review at your pace</span></div>}
      {!isRecording && !permissions.isChecking && <div className="mt-5"><PermissionWarning hasMicrophone={permissions.hasMicrophone} hasSystemAudio={permissions.hasSystemAudio} onRecheck={permissions.checkPermissions} isRechecking={permissions.isChecking} /></div>}
    </div> : <div className="mx-auto max-w-3xl">
      <header className="mb-5"><p className="xx-eyebrow">{isPaused ? 'Paused' : isFallback && isDev ? 'Apex fallback' : run?.job?.state === 'complete' ? 'Final transcript' : isRecording ? 'Live transcript' : 'Finishing transcript'}</p><h2 className="xx-heading text-3xl mt-2">The conversation so far</h2>{isDev && <><p className="mt-2 text-xs text-[var(--xx-muted)]">{caption}</p><p className="xx-transcript-source-help mt-2">Computer audio appears on the left and microphone audio on the right. Speaker numbers are estimates for this meeting.</p></>}</header>
      {run?.languageDetection && <div className="mb-4 text-xs text-[var(--xx-muted)]"><RecordingLanguageStatus key={run.capture.session_id} run={run} /></div>}
      {(run?.error || run?.job?.error) && <p role="alert" className="mb-4 text-xs leading-5 text-amber-800">{failureMessage}</p>}
      {segments.map(segment => {
        const channel = segment.source_track === 'system' || segment.source_track === 'microphone' ? segment.source_track : 'unknown';
        const sourceLabel = channel === 'system' ? 'Computer audio' : channel === 'microphone' ? 'Microphone' : 'Source unavailable';
        return <article key={segment.id} data-segment-id={segment.id} data-source-channel={channel} aria-label={`${sourceLabel} at ${recordingTime(segment.start_seconds)}`} className={`xx-transcript-message xx-transcript-message-${channel} space-y-2`}>
          <div className="xx-transcript-message-meta flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-[var(--xx-muted)]">
            <span className="font-mono">{recordingTime(segment.start_seconds)}</span>
            {segment.provisional && <span className="text-[var(--xx-accent)]">Live</span>}
            {channel === 'system' && !segment.provisional && <WindowSpeakers estimate={segment.live_speakers} observed={segment.call_speakers}
              duration={(segment.end_seconds ?? 0) - (segment.start_seconds ?? 0)} />}
            {isDev && segment.recovery?.method === 'context_window_retry' && segment.end_seconds != null && <span className="font-mono -ml-2">–{recordingTime(segment.end_seconds)}</span>}
            {isDev && <span className="xx-transcript-source-label" title="Recording source; this label does not identify a person.">{sourceLabel}</span>}
            {isDev && (!!segment.quality_flags?.length || segment.recovery?.requires_review) && <span className="text-amber-800">Review suggested</span>}
          </div>
          <p dir="auto" className="xx-transcript-message-text whitespace-pre-wrap text-[15px] leading-[1.85]">{romanizeTranscriptFillers(segment.text)}</p>
          {isDev && !segment.provisional && <TranscriptProcessingChecks metadata={{ ...segment, original_recognition_text: segment.original_recognition_text ?? segment.recognition_original?.text }} startSeconds={segment.start_seconds} endSeconds={segment.end_seconds} />}
        </article>;
      })}
      {isDev && <p className="mt-5 text-xs leading-5 text-[var(--xx-muted)]">Times mark audio windows. Numbered speakers are estimates for computer audio.</p>}
    </div>}
    {isDev && !!omitted.length && <details className="mt-4 text-xs text-[var(--xx-muted)]"><summary>{omitted.length} quiet microphone chunks omitted</summary><p>Original recognition retained for inspection; excluded from transcript exports.</p>{omitted.map(segment => <p dir="auto" key={segment.id} className="mt-2 whitespace-pre-wrap">{recordingTime(segment.start_seconds)} · {segment.text}</p>)}</details>}
  </section>;
}
