// Exercise a full hour of transcript rows without starting the app or reading a meeting.
// Install frontend dependencies first, then run node scripts/qualify-live-panel.cjs.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { createRequire } = require('node:module');
const { performance } = require('node:perf_hooks');
const root = path.resolve(__dirname, '../frontend');
const frontend = createRequire(path.join(root, 'package.json'));
const ts = frontend('typescript');
const React = frontend('react');
const { act, create } = frontend('react-test-renderer');

function load(file, mocks = {}) {
  const source = fs.readFileSync(path.join(root, 'src', file), 'utf8');
  const context = { exports: {}, require: name => mocks[name] ?? frontend(name), console };
  const compiled = ts.transpileModule(source, { fileName: file, compilerOptions: {
    target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX,
  } });
  vm.runInNewContext(compiled.outputText, context);
  return context.exports;
}

function entry(i) {
  const start = Math.floor(i / 2) * 5;
  const slots = [i % 4 === 1 ? 1 : 2];
  return {
    id: 'row-' + i, text: 'Generated sentence number ' + i, start_seconds: start, end_seconds: start + 5,
    source_track: i % 2 ? 'system' : 'microphone',
    ...(i % 2 ? { live_speakers: { model: 'ls-eend-callhome', slots, overlap: false,
      turns: [{ start, end: start + 5, slots }] } } : {}),
  };
}

// Measure every phrase on its own track. A first-word error must not remove
// a slow result. When needed, a later content word confirms the same phrase.
// Keep the first word's timing and accuracy separately in the report.
function checkTimings(frames, markers, rounds) {
  const delays = [];
  const wordDelays = [];
  const totals = {};
  for (const { word, confirm, start, track } of markers) {
    let seen = 0;
    const counts = frames.map(frame => ({
      at: frame.at, count: frame[track][word] ?? 0, other: frame[track][confirm] ?? 0,
    }));
    for (let round = 0; round < rounds; round++) {
      const onset = start + round * 10;
      const current = counts.filter(frame => frame.at >= onset && frame.at < onset + 10);
      const match = current.find(frame => Math.max(frame.count, frame.other) > round);
      if (match) delays.push({ track, delay: match.at - onset });
      const first = current.find(frame => frame.count > round);
      if (first) {
        seen++;
        wordDelays.push({ track, delay: first.at - onset });
      }
    }
    totals[word] = [seen, counts.at(-1).count, counts.at(-1).other];
  }
  const measure = list => {
    const times = list.map(item => item.delay).sort((a, b) => a - b);
    const p = fraction => Number(times[Math.ceil(fraction * times.length) - 1]?.toFixed(3));
    return { found: times.length, median: p(.5), p95: p(.95), worst: p(1) };
  };
  const byTrack = track => measure(delays.filter(item => item.track === track));
  const report = { platform: process.env.PLATFORM, words: totals, total: measure(delays),
    first_words: measure(wordDelays), microphone: byTrack('microphone'), system: byTrack('system') };
  console.log('Panel timing', JSON.stringify(report));
  assert.equal(markers.length, 6);
  assert.ok(Object.values(totals).every(([, first, other]) => Math.max(first, other) === rounds));
  assert.equal(report.microphone.found, 3 * rounds);
  assert.equal(report.system.found, 3 * rounds);
  assert.ok(report.microphone.p95 <= 4 && report.system.p95 <= 4);
}

async function main() {
  const job = { state: 'running', live_engine: 'zipformer', segments: Array.from({ length: 1440 }, (_, i) => entry(i)) };
  const preferences = { timing: 'during-recording', profile: 'nemotron-20', languageMode: 'english', streaming: true };
  const run = { preferences, job, primary: true, role: 'live-final', recording: true, capture: { session_id: 'first' } };
  const state = { preferences, runs: [run], currentSession: 'first' };
  const nothing = () => null;
  const transcript = load('lib/transcript-workspace.ts', { './rich-notes': { stableNotesValue: value => value } });
  const languages = load('lib/local-transcription-languages.ts');
  const { LiveTranscriptPanel } = load('components/LiveTranscriptPanel.tsx', {
    'lucide-react': { AudioLines: nothing, Check: nothing, Mic: nothing, NotebookPen: nothing },
    '@/hooks/usePermissionCheck': { usePermissionCheck: () => ({ isChecking: true }) },
    '@/components/PermissionWarning': { PermissionWarning: nothing },
    '@/components/RecordingLanguageStatus': { RecordingLanguageStatus: nothing },
    '@/components/TranscriptProcessingChecks': { TranscriptProcessingChecks: nothing },
    '@/contexts/DisplayModeContext': { useDisplayMode: () => ({ isDev: false }), useDisplayModeScroll: () => React.useRef(null) },
    '@/contexts/LocalWorkflowContext': { useLocalWorkflow: () => ({ state }) },
    '@/contexts/RecordingStateContext': { useRecordingState: () => ({ isRecording: run.recording, isPaused: false }) },
    '@/lib/local-transcription-languages': languages,
    '@/lib/local-transcription-workflow': load('lib/local-transcription-workflow.ts', { './local-transcription-languages': languages }),
    '@/lib/transcript-workspace': transcript,
    '@/components/WindowSpeakers': load('components/WindowSpeakers.tsx', { '@/lib/transcript-workspace': transcript }),
  });
  let view;
  const render = () => React.createElement(LiveTranscriptPanel);
  const update = () => act(async () => view.update(render()));
  const ids = () => view.root.findAllByType('article').map(item => item.props['data-segment-id']);
  const tail = () => job.segments.slice(-100).map(row => row.id);
  await act(async () => { view = create(render()); });
  try {
    if (process.argv.includes('--generated')) {
      assert.equal(process.env.RUNNER_ENVIRONMENT, 'github-hosted');
      const timed = process.argv.includes('--timed');
      const base = path.join(process.env.RUNNER_TEMP, 'oats-recording-test', timed ? 'timed' : '');
      const read = name => JSON.parse(fs.readFileSync(path.join(base, name), 'utf8'));
      const frames = read('generated-views.json');
      const words = [];
      assert.ok(frames.length > 30);
      const seen = new Set();
      const final = new Set();
      let labels = 0;
      let previous = [];
      const committed = new Map();
      const duration = Number(process.env.OATS_CALL_SECONDS ?? 120);
      assert.ok([120, 3600].includes(duration));
      const updates = [];
      for (const { status, at, from } of frames) {
        assert.ok(Number.isInteger(from) && from >= 0 && from <= previous.length);
        status.segments = previous.slice(0, from).concat(status.segments);
        previous = status.segments;
        const frame = { at, microphone: Object.create(null), system: Object.create(null) };
        const count = (track, tokens) => {
          const values = frame[track];
          for (const token of tokens) values[token] = (values[token] ?? 0) + 1;
        };
        if (timed) words.push(frame);
        assert.equal(status.live_engine, 'zipformer');
        run.job = status;
        run.recording = status.state === 'running';
        const before = performance.now();
        await update();
        if (run.recording) updates.push(performance.now() - before);
        const history = [...status.segments, ...(status.live_partials ?? [])]
          .filter(row => row.text.trim() && !transcript.omitQuietMicrophoneText(row))
          .sort((a, b) => a.start_seconds - b.start_seconds || a.source_track.localeCompare(b.source_track));
        // While following, the actual panel shows the newest 100 entries.
        // Older words count only if a previous frame actually displayed them.
        const first = run.recording ? Math.max(0, history.length - 100) : 0;
        for (let i = 0; i < first; i++) {
          const row = history[i];
          const saved = committed.get(row.id);
          assert.ok(saved && saved.src === row.source_track && saved.text === row.text);
          if (timed) count(saved.src, saved.tokens);
        }
        const visible = history.slice(first);
        const articles = view.root.findAllByType('article');
        assert.deepEqual(ids(), visible.map(row => row.id));
        assert.equal(new Set(ids()).size, ids().length);
        for (const [i, row] of visible.entries()) {
          const article = articles[i];
          assert.equal(article.props['data-source-channel'], row.source_track);
          const text = article.findAllByType('p').find(p => p.props.dir === 'auto');
          assert.equal(text.children.join(''), transcript.romanizeTranscriptFillers(row.text));
          const tokens = text.children.join('').toLowerCase().match(/[a-z]+/g) ?? [];
          if (timed) count(row.source_track, tokens);
          if (!row.provisional) committed.set(row.id, { src: row.source_track, text: row.text, tokens });
          const liveBadge = article.findAllByType('span').some(s => s.children.join('') === 'Live');
          assert.equal(liveBadge, Boolean(row.provisional));
          if (liveBadge) {
            assert.ok(run.recording);
            seen.add(row.source_track);
          }
          if (!run.recording) final.add(row.source_track);
          if (row.live_speakers?.slots.length) {
            assert.equal(row.source_track, 'system');
            const label = [...article.findAllByType('summary'), ...article.findAllByType('span')]
              .some(s => /^Speakers? [0-9]/.test(s.children.join('')));
            assert.ok(label);
            if (liveBadge) labels++;
          }
        }
      }
      assert.deepEqual([...seen].sort(), ['microphone', 'system']);
      assert.deepEqual([...final].sort(), ['microphone', 'system']);
      assert.equal(run.job.state, 'complete');
      assert.ok(labels > 0);
      if (timed) checkTimings(words, read('markers.json'), duration / 10);
      updates.sort((a, b) => a - b);
      const update95 = updates[Math.ceil(.95 * updates.length) - 1];
      console.log('Recorder panel', JSON.stringify({ frames: frames.length, live_channels: seen.size,
        live_speaker_labels: labels, final_rows: ids().length, test_renderer_p95_ms: Number(update95.toFixed(2)) }));
      return;
    }
    assert.deepEqual(ids(), tail());
    const times = [];
    for (let i = 1440; i < 1450; i++) {
      job.segments = [...job.segments, entry(i)];
      const start = performance.now();
      await update();
      if (i >= 1442) times.push(performance.now() - start);
      assert.deepEqual(ids(), tail());
    }
    // Keep the first visible row in place when the reader scrolls back.
    const scroll = view.root.findByType('section').props.onScroll;
    await act(async () => scroll({ currentTarget: { scrollTop: 100, scrollHeight: 2000, clientHeight: 300 } }));
    const anchor = ids()[0];
    job.segments = [...job.segments, entry(1450)];
    await update();
    assert.equal(ids()[0], anchor);
    assert.equal(ids().length, 101);
    const more = view.root.findAllByType('button').find(x => x.children.join('').includes('earlier'));
    assert.ok(more);
    await act(async () => more.props.onClick());
    assert.deepEqual(ids(), job.segments.map(row => row.id));
    const expanded = ids().length;
    state.currentSession = run.capture.session_id = 'second';
    job.segments = [{ ...entry(0), id: 'fresh' }];
    await update();
    assert.deepEqual(ids(), ['fresh']);
    times.sort((a, b) => a - b);
    console.log(JSON.stringify({ initial_entries: 1440, following: 100, expanded, next_session: ids(),
      median_test_renderer_update_ms: Number(((times[3] + times[4]) / 2).toFixed(2)) }));
  } finally {
    await act(async () => view.unmount());
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
