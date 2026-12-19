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
      const frames = JSON.parse(fs.readFileSync(path.join(
        process.env.RUNNER_TEMP, 'oats-recording-test/generated-views.json'), 'utf8'));
      assert.ok(frames.length > 30);
      const seen = new Set();
      const final = new Set();
      let labels = 0;
      for (const { status } of frames) {
        assert.equal(status.live_engine, 'zipformer');
        run.job = status;
        run.recording = status.state === 'running';
        await update();
        const visible = [...status.segments, ...(status.live_partials ?? [])]
          .filter(row => row.text.trim() && !transcript.omitQuietMicrophoneText(row))
          .sort((a, b) => a.start_seconds - b.start_seconds || a.source_track.localeCompare(b.source_track));
        const articles = view.root.findAllByType('article');
        assert.deepEqual(ids(), visible.map(row => row.id));
        assert.equal(new Set(ids()).size, ids().length);
        for (const [i, row] of visible.entries()) {
          const article = articles[i];
          assert.equal(article.props['data-source-channel'], row.source_track);
          const text = article.findAllByType('p').find(p => p.props.dir === 'auto');
          assert.equal(text.children.join(''), transcript.romanizeTranscriptFillers(row.text));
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
      console.log('Recorder panel', JSON.stringify({ frames: frames.length, live_channels: seen.size,
        live_speaker_labels: labels, final_rows: ids().length }));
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
