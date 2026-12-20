const assert = require('node:assert/strict');
const { test } = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const ts = require('typescript');
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');

function load(relative, overrides = {}) {
  const source = fs.readFileSync(path.join(__dirname, '../../src', relative), 'utf8');
  const compiled = ts.transpileModule(source, { compilerOptions: {
    target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX,
  } });
  const context = { exports: {}, require: name => overrides[name] ?? require(name) };
  vm.runInNewContext(compiled.outputText, context);
  return context.exports;
}

test('live bubbles render Roman fillers without changing the job or other Hindi', () => {
  const rich = load('lib/rich-notes.ts');
  const workspace = load('lib/transcript-workspace.ts', { './rich-notes': rich });
  const rows = [
    { id: 'mic', source_track: 'microphone', start_seconds: 0, end_seconds: 10, text: 'अम्म, अः — हम ठीक हैं।' },
    { id: 'sys', source_track: 'system', start_seconds: 0, end_seconds: 10, text: 'हम्म, हाँ जी। अम्मा आएँगी।' },
    { id: 'quiet-mic', source_track: 'microphone', start_seconds: 10, end_seconds: 20,
      text: 'UNWANTED microphone leakage', quality_flags: ['very_quiet_audio'] },
    { id: 'quiet-sys', source_track: 'system', start_seconds: 10, end_seconds: 20,
      text: 'KEEP quiet computer audio', quality_flags: ['very_quiet_audio'] },
  ];
  const state = { currentSession: 's', preferences: { profile: 'trelis-10' }, runs: [{
    capture: { session_id: 's' }, role: 'live-final', preferences: { profile: 'trelis-10', timing: 'during-recording' },
    job: { state: 'complete', segments: rows },
  }] };
  const before = JSON.stringify(state);
  const LiveTranscriptPanel = panelUsing(state, workspace, false);
  const html = renderToStaticMarkup(React.createElement(LiveTranscriptPanel));
  assert.ok(html.includes('umm, uh — हम ठीक हैं।'));
  assert.ok(html.includes('hmm, हाँ जी। अम्मा आएँगी।'));
  assert.ok(!html.includes('अम्म,'));
  assert.ok(!html.includes('UNWANTED'));
  assert.ok(html.includes('KEEP quiet computer audio'));
  assert.equal(JSON.stringify(state), before);
});

function panelUsing(state, workspace, recording) {
  const { LiveTranscriptPanel } = load('components/LiveTranscriptPanel.tsx', {
    '@/lib/local-transcription-languages': load('lib/local-transcription-languages.ts'),
    '@/components/RecordingLanguageStatus': { RecordingLanguageStatus: () => null },
    '@/components/WindowSpeakers': load('components/WindowSpeakers.tsx', { '@/lib/transcript-workspace': workspace }),
    'lucide-react': { AudioLines: () => null, Check: () => null, Mic: () => null, NotebookPen: () => null },
    '@/contexts/LocalWorkflowContext': { useLocalWorkflow: () => ({ state }) },
    '@/contexts/RecordingStateContext': { useRecordingState: () => ({ isRecording: recording, isPaused: false }) },
    '@/lib/transcript-workspace': workspace,
    '@/lib/local-transcription-workflow': { trelisWindowDescription: () => '10-second windows', trelisRunProfile: x => x },
    '@/hooks/usePermissionCheck': { usePermissionCheck: () => ({ isChecking: true }) },
    '@/components/PermissionWarning': { PermissionWarning: () => null },
    '@/components/TranscriptProcessingChecks': { TranscriptProcessingChecks: () => null },
    '@/contexts/DisplayModeContext': { useDisplayMode: () => ({ isDev: false }), useDisplayModeScroll: () => ({ current: null }) },
  });
  return LiveTranscriptPanel;
}

test('reading a long call bounds live rows and preserves drafts, corrections and earlier text', async () => {
  const { act, create } = require('react-test-renderer');
  const display = load('lib/transcript-workspace.ts', { './rich-notes': load('lib/rich-notes.ts') });
  const pair = n => ({ id: 'entry-' + n, text: 'Test words ' + n, start_seconds: n, end_seconds: n + 1,
    source_track: n % 2 ? 'system' : 'microphone' });
  const preferences = { profile: 'nemotron-20', languageMode: 'english', streaming: true, timing: 'during-recording' };
  const job = { state: 'running', live_engine: 'zipformer', segments: Array.from({ length: 300 }, (_, i) => pair(i)) };
  const run = { preferences, job, capture: { session_id: 'call' }, role: 'live-final', primary: true };
  const state = { preferences, runs: [run], currentSession: 'call' };
  const Panel = panelUsing(state, display, true);
  let view;
  const update = () => act(async () => view.update(React.createElement(Panel)));
  const rows = () => view.root.findAllByType('article');
  const first = () => rows()[0].props['data-segment-id'];
  const click = async text => {
    const button = view.root.findAllByType('button').find(item => item.children.join('').includes(text));
    assert.ok(button, text);
    await act(async () => button.props.onClick());
  };
  await act(async () => { view = create(React.createElement(Panel)); });
  try {
    assert.equal(rows().length, 100);
    const readEarlier = () => view.root.findByType('section').props.onScroll({
      currentTarget: { scrollTop: 50, scrollHeight: 9000, clientHeight: 500 },
    });
    await act(async () => readEarlier());
    job.segments = Array.from({ length: 1400 }, (_, i) => pair(i));
    await update();
    assert.equal(first(), 'entry-200');
    assert.equal(rows().length, 200);
    await click('Back to live transcript');
    assert.equal(first(), 'entry-1300');
    assert.equal(rows().length, 100);
    job.live_partials = [{ ...pair(1401), provisional: true, live_speakers: { slots: [1] } }];
    await update();
    const latest = () => JSON.stringify(rows().at(-1).findAllByType('span').map(item => item.children));
    assert.match(latest(), /Speaker 1/);
    job.live_partials = [{ ...job.live_partials[0], text: 'Corrected words', live_speakers: { slots: [2] } }];
    await update();
    assert.match(latest(), /Speaker 2/);
    assert.ok(rows().at(-1).findByType('p').children.join('').includes('Corrected words'));
    await act(async () => readEarlier());
    job.segments = Array.from({ length: 1600 }, (_, i) => pair(i));
    job.live_partials = [];
    await update();
    assert.equal(rows().length, 200);
    await click('Show full transcript');
    assert.equal(rows().length, 1600);
    await click('Back to live transcript');
    assert.equal(first(), 'entry-1500');
    await click('earlier');
    assert.equal(rows().length, 1600);
    state.currentSession = run.capture.session_id = 'next';
    job.segments = Array.from({ length: 120 }, (_, i) => pair(i));
    await update();
    assert.equal(rows().length, 100);
    assert.equal(first(), 'entry-20');
  } finally {
    await act(async () => view.unmount());
  }
});
