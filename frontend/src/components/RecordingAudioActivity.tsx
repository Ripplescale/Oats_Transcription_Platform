'use client';

import { invoke } from '@tauri-apps/api/core';
import { useEffect, useState } from 'react';

type TrackState = 'active' | 'quiet' | 'awaiting' | 'disconnected' | 'unavailable';
type TrackActivity = { state: TrackState; level: number };
type RecordingAudioHealth = {
  capture_id: string | null;
  state: 'recording' | 'paused' | 'inactive';
  microphone: TrackActivity;
  system: TrackActivity;
};
type VisibleState = TrackState | 'paused' | 'finishing';
const STATUS_TEXT: Record<VisibleState, string> = {
  active: 'Audio detected',
  quiet: 'Quiet',
  awaiting: 'Waiting for audio',
  disconnected: 'Disconnected',
  unavailable: 'Unavailable',
  paused: 'Paused',
  finishing: 'Finishing',
};
const POLL_MS = 300;

function TrackMeter({ label, reading, status }: { label: string; reading?: TrackActivity; status?: VisibleState }) {
  const state = status ?? reading?.state ?? 'awaiting';
  const rawLevel = reading?.level ?? 0;
  const level = state === 'active' && Number.isFinite(rawLevel)
    ? Math.round(Math.max(0, Math.min(rawLevel, 1)) * 100)
    : 0;

  return <div className="xx-recording-track" role="group" aria-label={label} data-state={state}>
    <span className="xx-recording-track-label">{label}</span>
    <span className="xx-recording-meter" aria-hidden="true"><span style={{ width: level + '%' }} /></span>
    <span className="xx-recording-track-status">{STATUS_TEXT[state]}</span>
  </div>;
}

export function RecordingAudioActivity({ captureId, paused, finishing }: { captureId?: string; paused: boolean; finishing: boolean }) {
  const [snapshot, setSnapshot] = useState<RecordingAudioHealth | 'unavailable'>();

  useEffect(() => {
    setSnapshot(undefined);
    if (paused || finishing) return;

    let stopped = false;
    let timer: number | undefined;
    async function poll() {
      try {
        const health = await invoke<RecordingAudioHealth>('recording_audio_health');
        if (!stopped) setSnapshot(
          health.capture_id && (!captureId || health.capture_id === captureId) ? health : undefined,
        );
      } catch {
        if (!stopped) setSnapshot('unavailable');
      }
      // Wait for the previous query to finish so a busy app has at most one query in flight.
      if (!stopped) timer = window.setTimeout(poll, POLL_MS);
    }

    void poll();
    return () => {
      stopped = true;
      window.clearTimeout(timer);
    };
  }, [captureId, paused, finishing]);

  const readings = snapshot && snapshot !== 'unavailable' && (!captureId || captureId === snapshot.capture_id)
    ? snapshot
    : undefined;
  const status = finishing ? 'finishing' : paused || readings?.state === 'paused' ? 'paused' : snapshot === 'unavailable' ? 'unavailable' : undefined;
  const current = readings?.state === 'recording' ? readings : undefined;

  return <section className="xx-recording-activity" aria-label="Recording audio activity">
    <TrackMeter label="You" reading={current?.microphone} status={status} />
    <TrackMeter label="Them" reading={current?.system} status={status} />
  </section>;
}
