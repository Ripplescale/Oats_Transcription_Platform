import { recordingTime, type TranscriptSegmentMetadata } from '@/lib/transcript-workspace';

function speakerList(slots: number[]) {
  return (slots.length === 1 ? 'Speaker ' : 'Speakers ') + slots.join(', ');
}

function turnTime(seconds: number) {
  const tenths = Math.round(seconds * 10);
  return recordingTime(Math.floor(tenths / 10)) + '.' + tenths % 10;
}

export function WindowSpeakers({ estimate, observed, duration }: {
  estimate?: TranscriptSegmentMetadata['live_speakers'];
  observed?: TranscriptSegmentMetadata['call_speakers'];
  duration?: number;
}) {
  if (!estimate?.slots.length && !observed?.length) return null;
  const durations = new Map<string, number>();
  for (const turn of observed ?? []) {
    const label = turn.name + ' (' + turn.app + ')';
    durations.set(label, (durations.get(label) ?? 0) + turn.end - turn.start);
  }
  const majority = duration && duration > 0
    ? [...durations].find(([, seconds]) => seconds > duration / 2)?.[0] : undefined;
  const label = (majority || (estimate?.slots.length ? speakerList(estimate.slots) : 'Call speaker activity'))
    + (estimate?.overlap ? ' · overlap' : '');
  if (!estimate?.turns?.length && !observed?.length) return <span title="Estimated computer-audio speakers">{label}</span>;
  return <details>
    <summary className="cursor-pointer" title="Show speaker times">{label}</summary>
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
  </details>;
}
