'use client';

import { useRef, useState } from 'react';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { recordingTime } from '@/lib/transcript-workspace';

export interface SegmentRetryPreview {
  state: 'preview' | 'unchanged' | 'no_speech';
  meeting_id: string;
  job_id: string;
  segment_id: string;
  original_text: string;
  preview_text: string;
  source_track: 'microphone' | 'system';
  start_seconds: number;
  end_seconds: number;
}

export interface SegmentRetryTarget {
  meetingId: string;
  jobId: string;
  segmentId: string;
  originalText: string;
  currentText: string;
  track: SegmentRetryPreview['source_track'];
  start: number;
  end: number;
  revision?: number;
  audioUrl: string;
}

export type SegmentRetry =
  | { target: SegmentRetryTarget; state: 'loading' }
  | { target: SegmentRetryTarget; state: 'failed' }
  | { target: SegmentRetryTarget; state: 'complete'; preview: SegmentRetryPreview };

function SavedAudioClip({ target, pauseRecording }: { target: SegmentRetryTarget; pauseRecording: () => void }) {
  const player = useRef<HTMLAudioElement>(null);
  const [playing, setPlaying] = useState(false);
  const [audioFailed, setAudioFailed] = useState(false);
  const togglePlayback = async () => {
    const element = player.current;
    if (!element) return;
    if (!element.paused) { element.pause(); return; }
    pauseRecording();
    try {
      element.currentTime = target.start;
      await element.play();
    } catch {
      if (player.current === element) setAudioFailed(true);
    }
  };
  return <div className="flex flex-wrap items-center gap-2 text-xs text-[var(--xx-muted)]">
    <audio ref={player} src={target.audioUrl} preload="metadata" onPlay={() => setPlaying(true)} onPause={() => setPlaying(false)}
      onEnded={() => setPlaying(false)} onError={() => setAudioFailed(true)}
      onTimeUpdate={event => { if (event.currentTarget.currentTime >= target.end) event.currentTarget.pause(); }} />
    <Button type="button" variant="outline" size="sm" disabled={audioFailed} onClick={() => void togglePlayback()}>
      {playing ? 'Pause saved audio' : 'Play saved audio'}
    </Button>
    <span>{recordingTime(target.start)}–{recordingTime(target.end)}</span>
    {audioFailed && <span role="status">The saved audio could not be played.</span>}
  </div>;
}

export function SegmentRetryDialog({ retry, canApply, stale, keepOriginal, apply, restoreFocus, pauseRecording }: {
  retry: SegmentRetry | null;
  canApply: boolean;
  stale: boolean;
  keepOriginal: () => void;
  apply: () => void;
  restoreFocus: () => void;
  pauseRecording: () => void;
}) {
  const preview = retry?.state === 'complete' ? retry.preview : undefined;
  return <Dialog open={retry !== null} onOpenChange={open => { if (!open) keepOriginal(); }}>
    <DialogContent className="max-h-[85vh] w-[calc(100%-2rem)] max-w-3xl overflow-y-auto rounded-2xl bg-[var(--xx-paper)] text-[var(--xx-ink)]"
      onCloseAutoFocus={event => { event.preventDefault(); restoreFocus(); }}>
      {retry && <>
        <DialogHeader>
          <DialogTitle>Fix this part</DialogTitle>
          <DialogDescription>Compare the saved transcript with a fresh transcription of this part.</DialogDescription>
        </DialogHeader>
        <SavedAudioClip key={retry.target.segmentId} target={retry.target} pauseRecording={pauseRecording} />
        <div className="grid min-w-0 gap-3 sm:grid-cols-2">
          <section className="min-w-0 space-y-2 rounded-xl border border-[var(--xx-border)] p-3" aria-label="Original text">
            <h3 className="text-sm font-medium">Original text</h3>
            <p dir="auto" className="whitespace-pre-wrap break-words text-sm leading-6">{retry.target.currentText}</p>
          </section>
          <section className="min-w-0 space-y-2 rounded-xl border border-[var(--xx-border)] p-3" aria-label="Retried text">
            <h3 className="text-sm font-medium">Retried text</h3>
            {retry.state === 'loading' && <p role="status" className="text-sm">Transcribing this part…</p>}
            {retry.state === 'failed' && <p role="alert" className="text-sm">The retry could not finish. Keep the original and try again later.</p>}
            {preview?.state === 'no_speech' && <p role="status" className="text-sm">The retry found no speech to use.</p>}
            {preview?.state === 'unchanged' && <p role="status" className="text-sm">The retry matched the original recognition.</p>}
            {preview && preview.state !== 'no_speech' && !!preview.preview_text.trim()
              && <p dir="auto" className="whitespace-pre-wrap break-words text-sm leading-6">{preview.preview_text}</p>}
          </section>
        </div>
        {stale && <p role="alert" className="text-sm text-amber-800">This part changed while the comparison was open. Open it again to retry the current text.</p>}
        <DialogFooter className="gap-2">
          <Button type="button" variant="outline" onClick={keepOriginal}>Keep original</Button>
          <Button type="button" disabled={!canApply} onClick={apply}>Apply</Button>
        </DialogFooter>
      </>}
    </DialogContent>
  </Dialog>;
}
