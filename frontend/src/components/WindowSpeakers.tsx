import { recordingTime, type TranscriptSegmentMetadata } from '@/lib/transcript-workspace';

function speakerList(slots: number[]) {
  return (slots.length === 1 ? 'Speaker ' : 'Speakers ') + slots.join(', ');
}

function turnTime(seconds: number) {
  const tenths = Math.round(seconds * 10);
  return recordingTime(Math.floor(tenths / 10)) + '.' + tenths % 10;
}

export function WindowSpeakers({ estimate, observed, duration, assignedName, overlap, fallbackLabel = 'Them' }: {
  estimate?: TranscriptSegmentMetadata['live_speakers'];
  observed?: TranscriptSegmentMetadata['call_speakers'];
  duration?: number;
  assignedName?: string;
  overlap?: boolean;
  fallbackLabel?: string;
}) {
  const durations = new Map<string, number>();
  for (const turn of observed ?? []) {
    const label = turn.name + ' (' + turn.app + ')';
    durations.set(label, (durations.get(label) ?? 0) + turn.end - turn.start);
  }
  const majority = duration && duration > 0
    ? [...durations].find(([, seconds]) => seconds > duration / 2)?.[0] : undefined;
  const label = (assignedName || majority || fallbackLabel) + (overlap || estimate?.overlap ? ' · overlap' : '');
  if (!estimate?.slots.length && !observed?.length) return <span className="xx-transcript-source-label">{label}</span>;
  return <details>
    <summary className="xx-transcript-source-label cursor-pointer" title="Show speaker times">{label}</summary>
    {!!observed?.length && <ul aria-label="Active speakers shown by the call app" className="mt-1 space-y-1">
      {observed.map(turn => <li key={turn.start}>
        {turnTime(turn.start)}–{turnTime(turn.end)} · {turn.name} ({turn.app})
      </li>)}
    </ul>}
    {!!estimate?.turns?.length && <ul aria-label="Estimated speaker times" className="mt-1 space-y-1">
      {estimate.turns.map(turn => <li key={turn.start}>
        {turnTime(turn.start)}–{turnTime(turn.end)} · {speakerList(turn.slots)}
      </li>)}
    </ul>}
    {!!estimate?.slots.length && !estimate.turns?.length && <p className="mt-1">Estimated: {speakerList(estimate.slots)}</p>}
  </details>;
}
