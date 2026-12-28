'use client';
import { memo, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { AudioLines, Check, Mic, NotebookPen } from 'lucide-react';
import { useLocalWorkflow } from '@/contexts/LocalWorkflowContext';
import { useRecordingState } from '@/contexts/RecordingStateContext';
import { omitQuietMicrophoneText, recordingTime, romanizeTranscriptFillers } from '@/lib/transcript-workspace';
import { type LocalSegment, isTerminalJob, profileChunkSeconds, trelisRunProfile, trelisWindowDescription } from '@/lib/local-transcription-workflow';
import { localModelName } from '@/lib/local-transcription-languages';
import { usePermissionCheck } from '@/hooks/usePermissionCheck';
import { PermissionWarning } from '@/components/PermissionWarning';
import { TranscriptProcessingChecks } from '@/components/TranscriptProcessingChecks';
import { WindowSpeakers } from '@/components/WindowSpeakers';
import { RecordingLanguageStatus } from '@/components/RecordingLanguageStatus';
import { useDisplayMode, useDisplayModeScroll } from '@/contexts/DisplayModeContext';

const LIVE_ROWS = 100;

// A scroll and a synchronous transcript refresh can land in the same frame.
// Read the user's position even when React has not flushed the scroll event.
// This store belongs to a single panel and is discarded on session change.
function useReadingPosition(session?: string) {
  const position = useMemo(() => {
    let first: number | undefined;
    let notify: (() => void) | undefined;
    return {
      read: () => first,
      subscribe(refresh: () => void) {
        notify = refresh;
        return () => { notify = undefined; };
      },
      set(next?: number) {
        if (first === next) return;
        first = next;
        notify?.();
      },
    };
  }, [session]);
  return [useSyncExternalStore(position.subscribe, position.read, position.read), position.set] as const;
}

const TranscriptRow = memo(function TranscriptRow({ segment, isDev }: { segment: LocalSegment; isDev: boolean }) {
  const channel = segment.source_track === 'system' || segment.source_track === 'microphone' ? segment.source_track : 'unknown';
  const sourceLabel = channel === 'system' ? 'Them' : channel === 'microphone' ? 'You' : 'Source unavailable';
  return <article data-segment-id={segment.id} data-source-channel={channel} aria-label={`${sourceLabel} at ${recordingTime(segment.start_seconds)}`} className={`xx-transcript-message xx-transcript-message-${channel} space-y-2`}>
    <div className="xx-transcript-message-meta flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-[var(--xx-muted)]">
      <span className="font-mono">{recordingTime(segment.start_seconds)}</span>
      {segment.provisional && <span className="text-[var(--xx-accent)]">Live</span>}
      {channel === 'system' ? <WindowSpeakers estimate={segment.live_speakers} observed={segment.call_speakers}
        duration={(segment.end_seconds ?? 0) - (segment.start_seconds ?? 0)} />
        : (channel === 'microphone' || isDev) && <span className="xx-transcript-source-label">{sourceLabel}</span>}
      {isDev && segment.recovery?.method === 'context_window_retry' && segment.end_seconds != null && <span className="font-mono -ml-2">–{recordingTime(segment.end_seconds)}</span>}
      {isDev && (!!segment.quality_flags?.length || segment.recovery?.requires_review) && <span className="text-amber-800">Review suggested</span>}
    </div>
    <p dir="auto" className="xx-transcript-message-text whitespace-pre-wrap text-[15px] leading-[1.85]">{romanizeTranscriptFillers(segment.text)}</p>
    {isDev && !segment.provisional && <TranscriptProcessingChecks metadata={{ ...segment, original_recognition_text: segment.original_recognition_text ?? segment.recognition_original?.text }} startSeconds={segment.start_seconds} endSeconds={segment.end_seconds} />}
  </article>;
}, (before, after) => {
  // A full checkpoint can contain fresh objects for every old sentence.
  // Developer view includes extra metadata and must reflect any change.
  if (before.isDev !== after.isDev) return false;
  const a = before.segment;
  const b = after.segment;
  if (a === b) return true;
  if (after.isDev || a.id !== b.id || a.text !== b.text || a.start_seconds !== b.start_seconds
    || a.end_seconds !== b.end_seconds || a.source_track !== b.source_track || a.provisional !== b.provisional) return false;
  if (a.source_track !== 'system') return true;
  return (a.live_speakers === b.live_speakers || JSON.stringify(a.live_speakers) === JSON.stringify(b.live_speakers))
    && (a.call_speakers === b.call_speakers || JSON.stringify(a.call_speakers) === JSON.stringify(b.call_speakers));
});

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
  const fastEnglish = run?.preferences.streaming && run.preferences.languageMode === 'english'
    && state.profiles?.some(item => item.id === profile && item.preview_english);
  const model = (run?.job?.live_engine === 'zipformer' || fastEnglish) ? 'Zipformer'
    : localModelName(run?.job?.live_profile ?? profile) ?? 'The local model';
  const windows = (run?.preferences.streaming || run?.job?.stream_id) ? 'one-second updates' : model === 'Trelis' || run?.job?.live_auto ? trelisWindowDescription(trelisRunProfile(profile))
    : `${profileChunkSeconds(profile) || 20}-second windows`;
  const caption = isFallback ? 'Apex fallback · separate version · Roman Hinglish' : isLegacyDraft ? 'Apex live draft · Trelis final after the call' : `${model} · ${windows} plus processing`;
  const failureMessage = `Transcription needs attention. ${isRecording ? 'Your recording continues independently.' : 'Your saved audio is kept.'} Open Recording options to retry.`;
  const committed = run?.job?.segments;
  const partials = run?.job?.state === 'running'
    && (run.job.profile !== 'trelis-auto' || (isRecording && !committed?.some(s => s.text.trim()))) ? run.job.live_partials : undefined;
  const { segments, omitted } = useMemo(() => {
    const visible: LocalSegment[] = [];
    const omitted: LocalSegment[] = [];
    for (const group of [committed, partials]) {
      for (const segment of group ?? []) {
        if (!segment.text.trim()) continue;
        (omitQuietMicrophoneText(segment) ? omitted : visible).push(segment);
      }
    }
    visible.sort((a, b) => (a.start_seconds ?? 0) - (b.start_seconds ?? 0)
      || (a.source_track ?? '').localeCompare(b.source_track ?? ''));
    return { segments: visible, omitted };
  }, [committed, partials]);
  // While following a long call, render a bounded tail. Retain every word
  // in the transcript and keep the view still while someone reads earlier lines.
  const [expanded, setExpanded] = useState(false);
  const [readingFrom, setReadingFrom] = useReadingPosition(state.currentSession);
  const tail = Math.max(0, segments.length - LIVE_ROWS);
  const firstRow = !isRecording || expanded ? 0 : Math.min(readingFrom ?? tail, tail);
  // Leave a second page for new words while someone reads. After that, keep
  // the view still and offer a way to see every new word or return to live.
  const lastRow = isRecording && !expanded && readingFrom !== undefined
    ? Math.min(segments.length, firstRow + 2 * LIVE_ROWS) : segments.length;
  const newer = segments.length - lastRow;
  const anchor = useRef<{ id: string; top: number }>();
  const showHistory = (atEnd: boolean) => {
    const rows = scroll.current?.querySelectorAll<HTMLElement>('article[data-segment-id]');
    const selected = rows?.length ? rows[atEnd ? rows.length - 1 : 0] : undefined;
    if (selected?.dataset.segmentId) {
      anchor.current = { id: selected.dataset.segmentId, top: selected.getBoundingClientRect().top };
    }
    follow.current = false;
    setExpanded(true);
  };
  const follow = useRef(true);
  useLayoutEffect(() => {
    follow.current = true;
    anchor.current = undefined;
    setExpanded(false);
  }, [state.currentSession]);
  useLayoutEffect(() => {
    const panel = scroll.current;
    if (!panel) return;
    const saved = anchor.current;
    if (saved) {
      anchor.current = undefined;
      const rows = panel.querySelectorAll<HTMLElement>('article[data-segment-id]');
      const row = Array.from(rows).find(node => node.dataset.segmentId === saved.id);
      if (row) panel.scrollTop += row.getBoundingClientRect().top - saved.top;
    } else if (isRecording && follow.current) panel.scrollTop = panel.scrollHeight;
  }, [isRecording, segments, expanded, readingFrom, scroll]);
  const followLatest = () => {
    anchor.current = undefined;
    follow.current = true;
    setReadingFrom(undefined);
    setExpanded(false);
    const panel = scroll.current;
    if (panel) panel.scrollTop = panel.scrollHeight;
  };
  return <section ref={scroll} onScroll={event => {
    const panel = event.currentTarget;
    const nearEnd = newer === 0 && panel.scrollHeight - panel.scrollTop - panel.clientHeight < 72;
    if (follow.current === nearEnd) return;
    follow.current = nearEnd;
    setReadingFrom(nearEnd ? undefined : firstRow);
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
      <header className="mb-5"><p className="xx-eyebrow">{isPaused ? 'Paused' : isFallback && isDev ? 'Apex fallback' : run?.job?.state === 'complete' ? 'Final transcript' : isRecording ? 'Live transcript' : 'Finishing transcript'}</p><h2 className="xx-heading text-3xl mt-2">The conversation so far</h2>{isDev && <><p className="mt-2 text-xs text-[var(--xx-muted)]">{caption}</p><p className="xx-transcript-source-help mt-2">Them marks computer audio on the left. You marks microphone audio on the right. Speaker numbers are estimates.</p></>}</header>
      {run?.languageDetection && <div className="mb-4 text-xs text-[var(--xx-muted)]"><RecordingLanguageStatus key={run.capture.session_id} run={run} /></div>}
      {(run?.error || run?.job?.error) && <p role="alert" className="mb-4 text-xs leading-5 text-amber-800">{failureMessage}</p>}
      {run?.job?.live_speaker_error && <p role="status" className="mb-4 text-xs leading-5 text-[var(--xx-muted)]">
        Some computer audio has no speaker numbers. You can still read both sides of the transcript.
      </p>}
      {firstRow > 0 && <button type="button" className="mb-4 text-sm text-[var(--xx-accent)] hover:underline"
        onClick={() => showHistory(false)}>Show {firstRow} earlier {firstRow === 1 ? 'entry' : 'entries'}</button>}
      {isRecording && expanded && <button type="button" className="mb-4 text-sm text-[var(--xx-accent)] hover:underline"
        onClick={followLatest}>Back to live transcript</button>}
      {segments.slice(firstRow, lastRow).map(segment => <TranscriptRow key={segment.id} segment={segment} isDev={isDev} />)}
      {isRecording && (newer > 0 || expanded) && <div className="mt-4 flex flex-wrap gap-4 text-sm text-[var(--xx-accent)]">
        {newer > 0 && <button type="button" className="hover:underline" onClick={() => showHistory(true)}>
          Show full transcript ({newer} newer {newer === 1 ? 'entry' : 'entries'})
        </button>}
        <button type="button" className="hover:underline" onClick={followLatest}>Back to live transcript</button>
      </div>}
      {isDev && <p className="mt-5 text-xs leading-5 text-[var(--xx-muted)]">Times mark audio windows. Numbered speakers are estimates for computer audio.</p>}
    </div>}
    {isDev && !!omitted.length && <details className="mt-4 text-xs text-[var(--xx-muted)]"><summary>{omitted.length} quiet microphone chunks omitted</summary><p>Original recognition retained for inspection; excluded from transcript exports.</p>{omitted.map(segment => <p dir="auto" key={segment.id} className="mt-2 whitespace-pre-wrap">{recordingTime(segment.start_seconds)} · {segment.text}</p>)}</details>}
  </section>;
}
