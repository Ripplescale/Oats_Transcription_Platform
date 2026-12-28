const assert = require('node:assert/strict');
const { test } = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');
const vm = require('node:vm');
function loadSource(filename, load = require, macBuild = false) {
  const source = fs.readFileSync(path.join(__dirname, '../../src/lib', filename), 'utf8');
  const compiled = ts.transpileModule(source, { compilerOptions: { target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.CommonJS } });
  const context = { exports: {}, require: load, process: { env: { NEXT_PUBLIC_OATS_MAC: macBuild ? '1' : '0' } } };
  vm.runInNewContext(compiled.outputText, context);
  return context.exports;
}
const languages = loadSource('local-transcription-languages.ts');
const workflowRequire = name => name === './local-transcription-languages' ? languages : require(name);
const workflowExports = loadSource('local-transcription-workflow.ts', workflowRequire);
const macWorkflow = loadSource('local-transcription-workflow.ts', workflowRequire, true);
const { LocalWorkflow, readPreferences, pathKey, profileLabel } = workflowExports;
const clone = value => JSON.parse(JSON.stringify(value));
const capture = { session_id: 'session-one', session_dir: 'C:\\STTApp\\recordings\\one' };
const second = { session_id: 'session-two', session_dir: 'C:\\STTApp\\recordings\\two' };
const third = { session_id: 'session-three', session_dir: 'C:\\STTApp\\recordings\\three' };
const segment = (id = 'synthetic-one', text = 'मीरा ने seven notebooks कहा') => ({ id, text, source_track: 'system', start_seconds: 0, end_seconds: 20 });

const streaming = { id: 'nemotron-20', available: true, live_replay_supported: true,
  recommended_timing: 'during-recording', streaming_language_modes: ['english', 'hindi', 'hinglish', 'ja'] };

test('English-only controls require a working English preview with no other ready languages', () => {
  const english = { ...streaming, preview_english: true, available_language_modes: [], streaming_language_modes: ['english'] };
  const only = workflowExports.englishCallsOnly;
  assert.equal(only(undefined), false);
  assert.equal(only([english, { id: 'trelis-10', available: false }]), true);
  assert.equal(only([{ ...english, available: false }]), false);
  assert.equal(only([{ ...english, preview_english: false }]), false);
  assert.equal(only([{ ...english, available_language_modes: ['ja'] }]), false);
  assert.equal(only([{ ...english, streaming_language_modes: ['english', 'hindi'] }]), false);
  assert.equal(only([english, { id: 'trelis-10', available: true }]), false);
});

test('call-only setup can transcribe English without installed multilingual assets', async () => {
  const f = fixture();
  f.workflow.configureProfiles([{ ...streaming, preview_english: true, available_language_modes: [],
    streaming_language_modes: ['english'] }]);
  f.workflow.setPreferences({ languageMode: 'english' });
  assert.equal(f.workflow.nextRecordingPreferences().streaming, true);
  await f.workflow.captureStarted(capture);
  assert.equal(f.live().job.profile, 'nemotron-20');
  assert.equal(f.count('start_local_transcription'), 1);
});

test('live speech shares the installed multilingual pack and keeps saved settings', async () => {
  for (const languageMode of streaming.streaming_language_modes) {
    const f = fixture();
    f.workflow.configureProfiles([streaming]);
    f.workflow.setPreferences({languageMode, trelisChunkProfile: 'trelis-5'});
    await f.workflow.captureStarted(capture);
    const live = f.live();
    assert.equal(live.job.profile, 'nemotron-20');
    assert.equal(live.preferences.languageMode, languageMode);
    assert.equal(f.workflow.state.preferences.profile, languageMode === 'ja' ? 'nemotron-20' : 'trelis-5');
    assert.equal(live.preferences.streaming, true);
    assert.equal(f.count('start_local_transcription'), 1);
  }
});

test('an unavailable language or missing streaming capability keeps its original route', () => {
  const f = fixture();
  for (const overrides of [{available:false}, {streaming_language_modes:[]},
    {streaming_language_modes:undefined}, {live_replay_supported:false}, {recommended_timing:'after-recording'}]) {
    f.workflow.configureProfiles([{...streaming, ...overrides}]);
    assert.equal(f.workflow.nextRecordingPreferences().profile, 'trelis-auto');
  }
});

test('Windows and Mac first-text checks only read the active Trelis job until the first words arrive', async () => {
  for (const create of [fixture, macFixture]) {
    const f = create({ preferences: { detectLanguage: true } });
    await f.workflow.captureStarted(capture);
    const run = f.live();
    const id = run.job.job_id;
    // Between microphone/computer chunks, the worker can be waiting for
    // more audio even though its first words are ready.
    if (create === macFixture) run.job.state = 'waiting_for_audio';
    assert.equal(f.workflow.pendingFirstText, run);
    const calls = f.calls.length;
    await f.workflow.refreshFirstText('stale-id');
    assert.equal(f.calls.length, calls);
    await f.workflow.refreshFirstText(id);
    assert.equal(f.workflow.pendingFirstText, run);
    f.status(run, { state: run.job.state, segments_revision: 1, segments: [segment()] });
    await f.workflow.refreshFirstText(id);
    assert.equal(run.job.segments[0].text, segment().text);
    assert.equal(f.workflow.pendingFirstText, undefined);
    await f.workflow.refreshFirstText(id);
    assert.deepEqual(f.calls.slice(calls).map(call => call.command),
      ['get_local_transcription_status', 'get_local_transcription_status']);
    await f.workflow.tick();
    assert.equal(run.importedRevision, 1);
    assert.equal(f.count('import_local_transcription'), 1);
  }
});

test('a delayed first-text check cannot overwrite a newer checkpoint or a stopped recording', async () => {
  const f = macFixture();
  await f.workflow.captureStarted(capture);
  const run = f.live();
  const id = run.job.job_id;
  f.status(run, { segments_revision: 1, segments: [segment()] });
  const reading = f.workflow.refreshFirstText(id);
  f.status(run, { segments_revision: 2, segments: [segment('latest', 'Updated')] });
  await Promise.all([reading, f.workflow.tick()]);
  assert.equal(run.job.segments[0].text, 'Updated');
  await f.workflow.captureStopped(capture);
  run.job.segments = [];
  assert.equal(f.workflow.pendingFirstText, undefined);
  const calls = f.calls.length;
  await f.workflow.refreshFirstText(id);
  assert.equal(f.calls.length, calls);
});

const trelisDraft = { ...segment('first-window', 'Provisional words'), model_id: 'trelis',
  provisional: true, end_seconds: 5 };

test('Mac Trelis shows the first draft without a stream ID and imports only its committed replacement', async () => {
  const f = macFixture({ preferences: { detectLanguage: true } });
  await f.workflow.captureStarted(capture);
  const run = f.live();
  const id = run.job.job_id;
  assert.equal(run.job.profile, 'trelis-auto');
  assert.equal(run.job.stream_id, undefined);
  run.job.state = 'waiting_for_audio';
  f.status(run, { live_partials: [trelisDraft] });
  await f.workflow.refreshFirstText(id);
  assert.equal(run.job.live_partials[0].text, trelisDraft.text);
  assert.equal(run.job.segments.length, 0);
  assert.equal(f.workflow.pendingFirstText, run);
  await f.workflow.tick();
  assert.equal(run.job.live_partials[0].text, trelisDraft.text);
  assert.equal(f.count('import_local_transcription'), 0);
  assert.equal(f.count('get_local_live_progress'), 0);
  f.status(run, { live_partials: [{ ...trelisDraft, text: 'Revised draft' }] });
  await f.workflow.refreshFirstText(id);
  assert.equal(run.job.live_partials[0].text, 'Revised draft');
  assert.equal(f.workflow.pendingFirstText, run);
  // A stale draft in the same response cannot survive the first real text.
  f.status(run, { segments_revision: 1, segments: [segment('first-window', 'Committed words')] });
  await f.workflow.refreshFirstText(id);
  assert.equal(run.job.live_partials, undefined);
  assert.equal(run.job.segments[0].text, 'Committed words');
  assert.equal(f.workflow.pendingFirstText, undefined);
  assert.equal(f.count('import_local_transcription'), 0);
  await f.workflow.tick();
  assert.equal(run.job.live_partials, undefined);
  assert.equal(f.count('import_local_transcription'), 1);
  assert.equal(run.importedCount, 1);
});

test('Mac Trelis drops drafts on retraction, stop, interruption, cancellation or failure', async () => {
  for (const action of ['retract', 'finish', 'interrupt', 'cancel', 'failed', 'stopped', 'stop_requested']) {
    const f = macFixture();
    await f.workflow.captureStarted(capture);
    const run = f.live();
    f.status(run, { live_partials: [trelisDraft] });
    await f.workflow.tick();
    assert.equal(run.job.live_partials[0].text, trelisDraft.text);
    if (action === 'finish') await f.workflow.captureStopped(capture);
    else if (action === 'interrupt') await f.workflow.captureInterrupted(capture, 'Disconnected');
    else if (action === 'cancel') await f.workflow.stopWorker(run);
    else {
      f.status(run, action === 'retract' ? { live_partials: [] } : { state: action });
      await f.workflow.refreshFirstText(run.job.job_id);
    }
    assert.equal(run.job.live_partials, undefined, action);
    await f.workflow.tick();
    assert.equal(run.job.live_partials, undefined, action);
    assert.equal(run.job.segments.length, 0, action);
  }
});

test('Mac and Windows show the first system draft even if the microphone committed silence', async () => {
  for (const create of [fixture, macFixture]) {
    const f = create({ preferences: { detectLanguage: true } });
    await f.workflow.captureStarted(capture);
    const run = f.live();
    const silence = { ...segment('quiet', ''), source_track: 'microphone', end_seconds: 5 };
    f.status(run, { segments: [silence], live_partials: [trelisDraft] });
    await f.workflow.refreshFirstText(run.job.job_id);
    assert.equal(run.job.live_partials[0].text, trelisDraft.text);
    assert.equal(f.count('import_local_transcription'), 0);
    await f.workflow.tick();
    assert.equal(run.job.live_partials[0].text, trelisDraft.text);
    assert.equal(run.job.segments[0].text, '');
    await f.workflow.captureStopped(capture);
    assert.equal(run.job.live_partials, undefined);
    await f.workflow.tick();
    assert.equal(run.job.live_partials, undefined);
  }
});

test('lightweight live polls reject stale previews and fetch saved history only on a revision', async () => {
  const f = fixture();
  f.workflow.configureProfiles([streaming]);
  await f.workflow.captureStarted(capture);
  const live = f.live();
  const phrase = {...segment('active', 'now'), provisional: true};
  f.status(live, {stream_id:'current', segments_revision:0, processed_audio_seconds:0});
  await f.workflow.refreshLiveWords();
  assert.equal(live.job.stream_id, 'current');
  const original = f.count('get_local_transcription_status');
  const imports = f.count('import_local_transcription');
  f.status(live, {progress:{stream_id:'stale', live_partials:[phrase]}});
  await f.workflow.refreshLiveWords();
  assert.equal(live.job.live_partials, undefined);
  f.status(live, {progress:{stream_id:'current', processed_audio_seconds:2, live_partials:[phrase]}});
  await f.workflow.refreshLiveWords();
  assert.equal(live.job.live_partials[0].text, 'now');
  assert.equal(f.count('get_local_transcription_status'), original);
  assert.equal(f.count('import_local_transcription'), imports);
  await f.workflow.tick();
  assert.equal(live.job.live_partials[0].text, 'now');
  assert.equal(live.job.processed_audio_seconds, 2);
  assert.equal(f.count('get_local_live_status'), 1);
  assert.equal(live.job.segments.length, 0);
  f.status(live, {segments_revision:1, segments:[segment('active','now done')], progress:{live_partials:[]}});
  await f.workflow.refreshLiveWords();
  assert.equal(live.job.live_partials, undefined);
  assert.equal(live.job.segments[0].text, 'now done');
  assert.equal(f.count('import_local_transcription'), imports + 1);
});

test('changing provisional words are replaced, never counted as saved segments', async () => {
  const f = fixture();
  f.workflow.configureProfiles([streaming]);
  await f.workflow.captureStarted(capture);
  const live = f.live();
  const phrase = {...segment('unfinished', 'one'), provisional: true};
  f.status(live, {segments_revision:0, live_partials:[phrase]});
  await f.workflow.tick();
  const start = f.count('import_local_transcription');
  f.status(live, {live_partials:[{...phrase,text:'one two'}]});
  await f.workflow.tick();
  assert.equal(live.job.live_partials[0].text, 'one two');
  assert.equal(live.job.segments.length, 0);
  assert.equal(f.count('import_local_transcription'), start);
  f.status(live, {state:'complete', segments_revision:1, segments:[segment('finished','one two three')]});
  await f.workflow.tick();
  assert.equal(live.job.live_partials, undefined);
  assert.equal(live.job.segments.length, 1);
  assert.equal(f.count('import_local_transcription'), start + 1);
});

test('same-count context recovery revision reimports the selected text and survives reload', async () => {
  const f = fixture(); await f.workflow.captureStarted(capture);
  const live = f.live();
  f.status(live, { segments: [segment('provisional', 'जब '.repeat(12).trim())], segments_revision: 1 });
  await f.workflow.tick();
  const imported = f.count('import_local_transcription');
  const recovered = { ...segment('context-recovery', 'हाँ, seven notebooks and coloured pencils for the workshop.'), end_seconds: 30, replaces_segment_ids: ['provisional'] };
  f.status(live, { segments: [recovered], segments_revision: 2 });
  await f.workflow.tick();
  assert.equal(f.count('import_local_transcription'), imported + 1);
  assert.equal(live.importedCount, 1); assert.equal(live.importedRevision, 2);
  assert.equal(live.job.segments[0].text, recovered.text);
  await f.workflow.tick();
  assert.equal(f.count('import_local_transcription'), imported + 1, 'unchanged revision is not imported repeatedly');
  f.reload(); await f.workflow.refreshAfterReload(capture);
  assert.equal(f.live().importedRevision, 2);
  assert.equal(f.count('import_local_transcription'), imported + 1, 'reload retains the imported revision pointer');
  f.status(f.live(), { segments: [{ ...recovered, text: 'हाँ, checked workshop details.' }], segments_revision: 3 });
  f.failImport(f.live()); await f.workflow.tick();
  assert.equal(f.live().importedRevision, 2, 'failed import does not advance the pointer');
  f.failImport(f.live(), false); await f.workflow.tick();
  assert.equal(f.live().importedRevision, 3);
});

test('imports use the selected language and preserve live defaults through reload', async () => {
  for (const [language, profile] of [['english', 'trelis-10'], ['hinglish', 'trelis-10'], ['ja', 'nemotron-20'], ['ta', 'indicconformer-20']]) {
    const f = fixture();
    f.workflow.setPreferences({ ...f.workflow.state.preferences, detectLanguage: true });
    const before = clone(f.workflow.state.preferences);
    const note = await f.workflow.importRecording('call.m4a', language, 'folder-1');
    assert.equal(note.id, 'imported-note');
    assert.equal(note.folderWarning, undefined);
    assert.equal(f.final(second).preferences.profile, profile);
    assert.equal(f.final(second).recording, false);
    assert.equal(f.count('detect_local_recording_language'), 0);
    assert.equal(f.calls.find(call => call.command === 'start_local_transcription').args.languageMode, language);
    assert.equal(f.calls.find(call => call.command === 'move_meeting_to_project').args.projectId, 'folder-1');
    assert.deepEqual(clone(f.workflow.state.preferences), before);
    assert.equal(f.stops.length, 0);
    f.status(f.final(second), { state: 'complete', segments: [segment()] });
    await f.workflow.tick();
    assert.equal(f.bindings.get(note.id), f.final(second).job.job_id);
    f.reload(); await f.workflow.refreshAfterReload(null);
    assert.equal(f.count('start_local_transcription'), 1);
    assert.equal(f.final(second).preferences.languageMode, language);
  }
});

test('another version of an imported file keeps its source and per-file language', async () => {
  const f = fixture();
  const note = await f.workflow.importRecording('call.m4a', 'ta', null);
  const primary = f.final(second);
  f.status(primary, { state: 'complete', segments: [segment()] });
  await f.workflow.tick();
  const id = await f.workflow.createTranscriptVersion(second.session_dir, note.id, 'ja', 'nemotron-20');
  const version = f.workflow.state.runs.find(item => item.job?.job_id === id);
  assert.equal(version.importedFile, true);
  assert.equal(version.preferences.languageMode, 'ja');
  assert.equal(primary.preferences.languageMode, 'ta');
  assert.equal(f.workflow.state.preferences.languageMode, 'hinglish');
  assert.equal(f.count('import_recording_file'), 1);
});

test('unavailable models and invalid recordings never start jobs or create workflow entries', async () => {
  const f = fixture();
  await assert.rejects(f.workflow.importRecording('call.mp3', 'kn', null), /Kannada/);
  assert.equal(f.count('import_recording_file'), 0);
  await assert.rejects(f.workflow.importRecording('broken.wav', 'hindi', null), /Invalid audio/);
  assert.equal(f.workflow.state.runs.length, 0);
  assert.equal(f.jobs.size, 0);
});

test('an import waits for an active job and survives a folder disappearing', async () => {
  const f = fixture();
  await f.workflow.captureStarted(capture);
  await f.workflow.captureStopped(capture);
  const note = await f.workflow.importRecording('call.mp3', 'fr', 'removed');
  assert.match(note.folderWarning, /Unfiled/);
  assert.equal(f.count('start_local_transcription'), 1);
  f.status(f.live(), { state: 'complete', segments: [segment()] });
  await f.workflow.tick();
  assert.equal(f.final(second).job.profile, 'nemotron-20');
  assert.equal(f.count('import_recording_file'), 1);
});

test('live updates retain review text but release old meetings and recognition diagnostics', async () => {
  const f = fixture();
  await f.workflow.captureStarted(capture);
  const run = f.live();
  const words = { ...segment(), recognition: { diagnostics: 'large' },
    recognition_original: { text: 'first pass', diagnostics: 'large' } };
  f.status(run, { segments: [words], segments_revision: 1, superseded_segments: [words] });
  await f.workflow.tick();
  assert.equal(run.job.segments[0].text, words.text);
  assert.equal(run.job.segments[0].recognition_original.text, 'first pass');
  assert.equal(run.job.segments[0].recognition, undefined);
  assert.equal(run.job.superseded_segments, undefined);
  await f.workflow.captureStopped(capture);
  f.status(run, { state: 'complete' });
  await f.workflow.tick();
  assert.equal(run.importedCount, 1);
  assert.equal(run.job.segments.length, 1, 'current transcript stays visible');
  await f.workflow.captureStarted(second);
  assert.equal(run.job.segments, undefined);
  assert.equal(run.importedCount, 1);
  const before = f.count('get_local_transcription_status');
  f.reload();
  await f.workflow.refreshAfterReload(second);
  const oldPolls = f.calls.filter(call => call.command === 'get_local_transcription_status')
    .slice(before).filter(call => call.args.jobId === run.job.job_id);
  assert.equal(oldPolls.length, 0, 'a completed prior call is not read back into memory on restart');
});

function macFixture(previous) {
  return fixture(previous, macWorkflow.LocalWorkflow);
}

function fixture(previous, Workflow = LocalWorkflow) {
  const calls = [], imports = [], stops = [], jobs = new Map(), speakers = new Map(), meetings = new Map(), bindings = new Map();
  const importFailures = new Set(), startFailures = new Set();
  let nextJob = 0, stopFailures = 0, startGate, deletionGate, deletionError, profileGate, detection, background = async () => ({ state: 'monitoring' }), preferredTrelisAvailable = true, runtimeTiming='during-recording';
  const dependencies = {
    invoke: async (command, args = {}) => {
      calls.push({ command, args: clone(args) });
      if (command === 'get_local_stt_profiles') {
        if (profileGate) await profileGate;
        return [
          ...['trelis-5', 'trelis-10', 'trelis-20'].map(id => ({ id, available: true, recommended_timing: runtimeTiming,
            ...(preferredTrelisAvailable ? {} : { available_language_modes: ['english', 'hindi'] }) })),
          { id: 'trelis-auto', available: runtimeTiming === 'during-recording', recommended_timing: runtimeTiming,
            ...(preferredTrelisAvailable ? {} : { available_language_modes: ['english', 'hindi'] }) },
          { id: 'nemotron-20', available: true, recommended_timing: 'during-recording', live_replay_supported: true,
            available_language_modes: ['ar', 'bg', 'cs', 'da', 'de', 'es', 'et', 'fi', 'fr', 'hr', 'hu', 'it', 'ja', 'ko', 'nb', 'nl', 'pl', 'pt', 'ro', 'ru', 'sk', 'sv', 'tr', 'uk', 'vi', 'zh'] },
          { id: 'indicconformer-20', available: true, recommended_timing: 'after-recording', live_replay_supported: false, available_language_modes: ['ta', 'ur'] },
          { id: 'apex-20', available: true },
        ];
      }
      if (command === 'import_recording_file') {
        if (args.path === 'broken.wav') throw new Error('Invalid audio');
        return { capture: second, meeting_id: 'imported-note', title: 'call' };
      }
      if (command === 'move_meeting_to_project') {
        if (args.projectId === 'removed') throw new Error('Folder removed');
        return {};
      }
      if (command === 'api_delete_meeting') {
        if (deletionGate) await deletionGate;
        if (deletionError) throw new Error(deletionError);
        // Native deletion stops only workers belonging to this source meeting.
        for (const run of result.workflow.state.runs.filter(run => run.meetingId === args.meetingId || run.transcriptMeetingId === args.meetingId)) {
          if (run.job) jobs.get(run.job.job_id).state = 'stopped';
        }
        return { status: 'success' };
      }
      if (command === 'delete_recoverable_capture') {
        if (deletionGate) await deletionGate;
        if (deletionError) throw new Error(deletionError);
        return { status: 'deleted' };
      }
      if (command === 'ensure_capture_meeting') {
        const key = pathKey(args.sessionDir);
        if (!meetings.has(key)) meetings.set(key, `meeting-${meetings.size + 1}`);
        return { meeting_id: meetings.get(key) };
      }
      if (command === 'detect_local_recording_language') return detection(args.sessionDir);
      if (command === 'get_local_language_detection_ready') return !!background;
      if (command === 'configure_background_language_detection') return;
      if (command === 'get_background_language_detection') return background(args.sessionDir);
      if (command === 'start_local_transcription') {
        if (startFailures.has(args.workflowRole)) throw new Error('synthetic model unavailable');
        let job = args.workflowRole && [...jobs.values()].find(item => item.session_dir === args.sessionDir && item.workflow_role === args.workflowRole);
        if (!job) {
          job = { job_id: `job-${++nextJob}`, session_dir: args.sessionDir, profile: args.profile, final_profile: args.finalProfile, workflow_role: args.workflowRole, state: 'running', segments: [] };
          jobs.set(job.job_id, job);
        }
        if (startGate) await startGate;
        return clone(job);
      }
      if (command === 'get_local_live_progress') {
        const snapshot = jobs.get(args.jobId);
        if (snapshot.stream_id !== args.streamId) return null;
        return clone({...snapshot, ...snapshot.progress});
      }
      if (command === 'get_local_live_status') {
        const snapshot = jobs.get(args.jobId);
        return clone(snapshot.stream_id === args.knownStream && snapshot.segments_revision === args.knownRevision
          ? {...snapshot, segments:undefined} : snapshot);
      }
      if (command === 'get_local_transcription_status') {
        assert.ok(jobs.has(args.jobId), `unknown synthetic job ${args.jobId}`);
        return clone(jobs.get(args.jobId));
      }
      if (command === 'list_local_transcription_jobs') return clone([...jobs.values()].filter(job => pathKey(job.session_dir) === pathKey(args.sessionDir)));
      if (command === 'stop_local_transcription') {
        if (stopFailures > 0) { stopFailures--; throw new Error('synthetic stop request failed'); }
        // Acknowledgment deliberately does not change status: Python may still be saving/exiting.
        return { job_id: args.jobId, state: 'stop_requested' };
      }
      if (command === 'resume_local_transcription') {
        const job = jobs.get(args.jobId); assert.ok(['failed', 'stopped'].includes(job.state));
        job.state = 'running'; return { job_id: args.jobId, state: 'running' };
      }
      if (command === 'import_local_transcription') {
        if (importFailures.has(args.jobId)) throw new Error('synthetic import failure');
        const id = args.primary ? args.meetingId : `meeting-local-${args.jobId}`;
        assert.ok(!bindings.has(id) || bindings.get(id) === args.jobId, 'a new job must not overwrite an occupied workspace');
        bindings.set(id, args.jobId);
        return { meeting_id: id };
      }
      if (command === 'get_speaker_job_status') return clone(speakers.get(args.jobId));
      throw new Error(command);
    },
    changed: () => {}, imported: id => imports.push(id), stopped: (id, error) => stops.push({ id, error }),
  };
  const result = {
    workflow: new Workflow(dependencies, previous), calls, imports, stops, jobs, speakers, meetings, bindings,
    startLegacyCapture: async (session, withDraft = true) => {
      if (!result.runs(session).length) {
        const job = withDraft ? { job_id: `historical-draft-${session.session_id}`, session_dir: session.session_dir, profile: 'apex-20',
          workflow_role: 'live-draft', state: 'running', segments: [] } : undefined;
        if (job) jobs.set(job.job_id, job);
        result.workflow.state.runs.push(
          { capture: session, role: 'live-draft', primary: false, recording: false, job: job && clone(job),
            preferences: { profile: 'apex-20', timing: 'during-recording', languageMode: 'hinglish' } },
          { capture: session, role: 'final', primary: true, recording: false,
            preferences: { profile: 'trelis-20', timing: 'after-recording', languageMode: 'hinglish' } },
        );
      }
      return result.workflow.captureStarted(session);
    },
    seedHistoricalFallback: async (state = 'running') => {
      const live = result.live();
      live.pausedByUser = true;
      live.fallbackRequested = true;
      const job = { job_id: 'historical-fallback', session_dir: capture.session_dir, capture_session_id: capture.session_id,
        profile: 'apex-20', final_profile: live.preferences.profile, workflow_role: 'fallback', state, segments: [] };
      jobs.set(job.job_id, job);
      await result.workflow.adopt(clone(job), live.meetingId);
    },
    live: (session = capture) => result.runs(session).find(run => run.role === 'live-final'),
    fallback: (session = capture) => result.runs(session).find(run => run.role === 'fallback'),
    count: command => calls.filter(call => call.command === command).length,
    runs: (session = capture) => result.workflow.state.runs.filter(run => run.capture.session_id === session.session_id),
    draft: (session = capture) => result.runs(session).find(run => run.role === 'live-draft'),
    final: (session = capture) => result.runs(session).find(run => run.role === 'final'),
    status: (run, values) => Object.assign(jobs.get(run.job.job_id), clone(values)),
    failImport: (run, fail = true) => fail ? importFailures.add(run.job.job_id) : importFailures.delete(run.job.job_id),
    failStart: (role, fail = true) => fail ? startFailures.add(role) : startFailures.delete(role), failStops: count => { stopFailures = count; },
    gateStarts: promise => { startGate = promise; },
    gateDeletion: promise => { deletionGate = promise; },
    failDeletion: error => { deletionError = error; },
    gateProfiles: (promise,timing='after-recording') => {profileGate=promise;runtimeTiming=timing;},
    detect: implementation => { detection = implementation; },
    background: implementation => { background = implementation; },
    withoutHinglish: () => { preferredTrelisAvailable = false; },
    reload: () => {
      const saved = clone(result.workflow.state);
      for (const run of saved.runs) if (run.job) delete run.job.segments;
      result.workflow = new Workflow(dependencies, saved); return result.workflow;
    },
  };
  return result;
}
test('an exited job with an unreadable checkpoint does not block the next saved recording', async () => {
  const f = fixture();
  await f.workflow.captureStarted(capture);
  await f.workflow.captureStopped(capture);
  await f.workflow.captureStarted(second);
  await f.workflow.captureStopped(second);
  assert.equal(f.count('start_local_transcription'), 1);
  const old = f.live();
  // Reload removes checkpoint text, as the real provider does. Native status
  // reports the verified worker exit without inventing replacement segments.
  delete f.jobs.get(old.job.job_id).segments;
  f.status(old, { state: 'failed', checkpoint_unreadable: true,
    error: 'The saved progress file is unreadable. Audio is retained.' });
  const importsBefore = f.count('import_local_transcription');
  f.reload();
  await f.workflow.refreshAfterReload(null);
  assert.equal(f.live().job.state, 'failed');
  assert.equal(f.live(second).job.state, 'running');
  assert.equal(f.count('start_local_transcription'), 2);
  assert.equal(f.count('import_local_transcription'), importsBefore,
    'an unreadable checkpoint cannot replace an existing transcript');
});

test('deleting a postcall conversation waits for native stop and removes its queue before the next start', async () => {
  const f=fixture(); await f.workflow.captureStarted(capture); await f.workflow.captureStopped(capture);
  await f.workflow.captureStarted(second); await f.workflow.captureStopped(second);
  const old=f.live(); assert.ok(old.job); assert.equal(f.live(second).job,undefined);
  let release; f.gateDeletion(new Promise(resolve=>{release=resolve;}));
  const deleting=f.workflow.deleteMeeting(old.meetingId);
  for(let i=0;i<8;i++) await Promise.resolve();
  const imports=f.count('import_local_transcription');
  await f.workflow.tick();
  assert.equal(f.count('import_local_transcription'),imports,'polls cannot race the deletion transaction');
  assert.ok(f.live(),'run stays recoverable until deletion succeeds');
  release(); await deleting;
  assert.equal(f.live(),undefined);
  await f.workflow.tick();
  assert.equal(f.live(second).job.state,'running');
});

test('failed conversation deletion retains paused recoverable runs and recording cannot be deleted', async () => {
  const f=fixture(); await f.workflow.captureStarted(capture);
  await assert.rejects(f.workflow.deleteMeeting(f.live().meetingId),/Finish recording/);
  assert.equal(f.count('api_delete_meeting'),0);
  await f.workflow.captureStopped(capture); f.failDeletion('worker still exiting');
  await assert.rejects(f.workflow.deleteMeeting(f.live().meetingId),/worker still exiting/);
  assert.ok(f.live().job); assert.equal(f.live().pausedByUser,true);
  assert.equal(f.live().resumeRequested,false);
});

test('capture interruption pauses its worker and requires audio recovery without announcing saved completion', async () => {
  const f=fixture(); await f.workflow.captureStarted(capture); const live=f.live();
  const stopped=f.stops.length;
  await f.workflow.captureInterrupted(capture,'Device disconnected');
  assert.equal(live.recording,false); assert.equal(live.needsRecovery,true);
  assert.match(live.error,/Recover its saved audio/);
  assert.equal(f.workflow.state.currentSession,undefined);
  assert.equal(f.count('stop_local_transcription'),1);
  assert.equal(f.stops.length,stopped,'failure is not a saved recording event');
  f.status(live,{state:'stopped'}); await f.workflow.tick();
  assert.equal(f.count('start_local_transcription'),1,'recovery must precede any new transcript pass');
});

test('recovery audio deletion removes only its workflow pointers after native success', async () => {
  const f=fixture(); await f.workflow.captureStarted(capture); await f.workflow.captureInterrupted(capture,'test capture failure');
  await f.workflow.captureStarted(second); await f.workflow.captureStopped(second);
  let release; f.gateDeletion(new Promise(resolve=>{release=resolve;}));
  const deleting=f.workflow.deleteRecoveredAudio(capture);
  for(let i=0;i<10;i++) await Promise.resolve();
  assert.ok(f.live(),'workflow pointer remains until native audio deletion completes');
  const imports=f.count('import_local_transcription'); await f.workflow.tick();
  assert.equal(f.count('import_local_transcription'),imports);
  release(); await deleting;
  assert.equal(f.live(),undefined); assert.ok(f.live(second));
  assert.equal(f.count('api_delete_meeting'),0,'audio removal never deletes notes/transcript database rows');
  assert.equal(f.count('delete_recoverable_capture'),1);
});

test('failed recovery audio deletion retains the capture and still permits later polling', async () => {
  const f=fixture(); await f.workflow.captureStarted(capture);
  await assert.rejects(f.workflow.deleteRecoveredAudio(capture),/Finish recording/);
  assert.equal(f.count('delete_recoverable_capture'),0);
  await f.workflow.captureInterrupted(capture,'device lost'); f.failDeletion('audio busy');
  await assert.rejects(f.workflow.deleteRecoveredAudio(capture),/audio busy/);
  assert.equal(f.live().needsRecovery,true); assert.equal(f.live().pausedByUser,true);
  await f.workflow.tick();
});

test('CPU runtime records first and starts its same Trelis transcript only after capture finishes', async () => {
  const f=fixture(); f.workflow.configureProfiles([{id:'trelis-10',recommended_timing:'after-recording'}]);
  await f.workflow.captureStarted(capture);
  assert.equal(f.live().preferences.timing,'after-recording');
  assert.equal(f.live().job,undefined); assert.equal(f.count('start_local_transcription'),0);
  await f.workflow.captureStopped(capture);
  assert.equal(f.live().job.state,'running'); assert.equal(f.live().role,'live-final');
  assert.equal(f.live().job.profile,'trelis-10');
  assert.equal(f.count('start_local_transcription'),1); assert.equal(f.workflow.state.runs.length,1);
});

test('an early capture start waits for runtime timing inspection before creating or launching a run', async () => {
  const f=fixture(); let release; f.gateProfiles(new Promise(resolve=>{release=resolve;}));
  const started=f.workflow.captureStarted(capture);
  for(let i=0;i<10;i++) await Promise.resolve();
  assert.equal(f.workflow.state.runs.length,0); assert.equal(f.count('start_local_transcription'),0);
  release(); await started;
  assert.equal(f.live().preferences.timing,'after-recording'); assert.equal(f.live().job,undefined);
  await f.workflow.captureStopped(capture);
  assert.equal(f.live().job.state,'running'); assert.equal(f.count('get_local_stt_profiles'),1);
});

test('Finish during startup inspection creates one automatic job for the saved capture', async () => {
  const f = fixture({ preferences: { profile: 'trelis-20' } });
  let release;
  f.gateProfiles(new Promise(resolve => { release = resolve; }), 'during-recording');
  const handles = [f.workflow.captureStarted(capture), f.workflow.captureStopped(capture)];
  await Promise.resolve();
  assert.equal(f.count('get_local_stt_profiles'), 1);
  assert.equal(f.count('start_local_transcription'), 0);
  release();
  await Promise.all(handles);
  assert.equal(f.live().job.profile, 'trelis-auto');
  assert.equal(f.live().recording, false);
  assert.equal(f.live().captureEnded, true);
  assert.equal(f.count('start_local_transcription'), 1);
  assert.equal(f.count('stop_local_transcription'), 0);
});

test('a failed startup profile probe keeps its capture deferred while a later setup check enables automatic live transcription', async () => {
  const f = fixture({ preferences: { profile: 'trelis-5' } });
  f.gateProfiles(Promise.reject(new Error('synthetic local probe failure')));
  await f.workflow.captureStarted(capture);
  assert.equal(f.live().preferences.timing, 'after-recording');
  assert.equal(f.live().preferences.profile, 'trelis-5');
  assert.equal(f.live().job, undefined);
  f.workflow.configureProfiles([
    { id: 'trelis-auto', available: true, recommended_timing: 'during-recording' },
    { id: 'trelis-5', available: true, recommended_timing: 'during-recording' },
  ]);
  await f.workflow.captureStopped(capture);
  assert.equal(f.live().job.profile, 'trelis-5');
  f.status(f.live(), { state: 'complete' }); await f.workflow.tick();
  await f.workflow.captureStarted(second);
  assert.equal(f.live(second).job.profile, 'trelis-auto');
  assert.equal(f.workflow.state.preferences.profile, 'trelis-5');
});

test('runtime timing changes affect future captures without rewriting active job preferences', async () => {
  const f=fixture(); await f.workflow.captureStarted(capture); const old=f.live();
  f.workflow.configureProfiles([{id:'trelis-10',recommended_timing:'after-recording'}]);
  assert.equal(old.preferences.timing,'during-recording');
  await f.workflow.captureStopped(capture); f.status(old,{state:'complete'}); await f.workflow.tick();
  await f.workflow.captureStarted(second);
  assert.equal(f.live(second).preferences.timing,'after-recording'); assert.equal(f.live(second).job,undefined);
});

async function finishDraft(f, values = {}) {
  f.status(f.draft(), { state: 'stopped', ...values }); await f.workflow.tick();
}
async function startFinal(f) {
  await f.startLegacyCapture(capture); await f.workflow.captureStopped(capture); await finishDraft(f);
  assert.ok(f.final().job); return f.final();
}

test('new recording defaults migrate profile/timing while preserving language and legacy run settings', () => {
  const preferences = readPreferences({ profile: 'trelis-15', timing: 'after-recording', languageMode: 'english' });
  assert.equal(preferences.profile, 'trelis-10'); assert.equal(preferences.timing, 'during-recording'); assert.equal(preferences.languageMode, 'english');
  assert.equal(pathKey('\\\\?\\C:\\STTApp\\recordings\\one'), pathKey(capture.session_dir));
  const old = { capture, recording: false, primary: true, preferences: { profile: 'trelis-20', timing: 'after-recording', languageMode: 'hinglish' } };
  const f = fixture({ preferences, runs: [old] });
  assert.equal(f.workflow.state.runs[0].preferences.profile, 'trelis-20'); assert.equal(f.workflow.state.runs[0].role, undefined);
});

test('existing dual-pass capture keeps one base meeting and distinct saved draft/final records', async () => {
  const f = fixture(); await f.startLegacyCapture(capture);
  assert.equal(f.runs().length, 2); assert.equal(f.count('ensure_capture_meeting'), 1); assert.equal(f.count('start_local_transcription'), 0);
  assert.equal(f.draft().preferences.profile, 'apex-20'); assert.equal(f.draft().primary, false);
  assert.equal(f.final().preferences.profile, 'trelis-20'); assert.equal(f.final().primary, true);
  assert.equal(f.final().job, undefined); assert.equal(f.final().recording, true);
  assert.equal(f.draft().meetingId, f.final().meetingId);
  assert.equal(f.draft().job.job_id, 'historical-draft-session-one');
});

test('duplicate events request one graceful handoff, import the final draft checkpoint, then start distinct Final', async () => {
  const f = fixture(); await Promise.all([f.startLegacyCapture(capture), f.startLegacyCapture(capture)]);
  const raw = segment(); f.status(f.draft(), { segments: [raw] }); await f.workflow.tick();
  const draftId = f.draft().job.job_id, childId = f.draft().transcriptMeetingId;
  await Promise.all([f.workflow.captureStopped(capture), f.workflow.captureStopped(capture)]);
  assert.equal(f.count('stop_local_transcription'), 1); assert.equal(f.count('start_local_transcription'), 0);
  assert.equal(f.stops.length, 1); assert.equal(f.stops[0].id, f.final().meetingId); assert.notEqual(f.stops[0].id, childId);
  assert.equal(f.draft().job.state, 'running'); assert.equal(f.draft().recording, false); assert.equal(f.final().recording, false);
  await finishDraft(f, { segments: [raw, segment('synthetic-tail', 'The workshop is ready.')] });
  assert.equal(f.count('start_local_transcription'), 1); assert.equal(f.final().job.profile, 'trelis-20');
  assert.notEqual(f.final().job.job_id, draftId); assert.equal(f.draft().job.job_id, draftId); assert.equal(f.draft().job.segments[0].text, raw.text);
  const importAt = f.calls.findLastIndex(call => call.command === 'import_local_transcription' && call.args.jobId === draftId);
  const finalAt = f.calls.findIndex(call => call.command === 'start_local_transcription' && call.args.workflowRole === 'final');
  assert.ok(importAt < finalAt); assert.equal(f.draft().importedCount, 2); assert.equal(f.draft().importedState, 'stopped');
  f.status(f.final(), { segments: [segment('final-own-id', 'मीरा ने सात notebooks कहे')] }); await f.workflow.tick();
  assert.equal(f.final().transcriptMeetingId, f.final().meetingId); assert.notEqual(f.final().transcriptMeetingId, childId);
  await f.startLegacyCapture(capture); await f.workflow.captureStopped(capture);
  assert.equal(f.runs().length, 2); assert.equal(f.count('start_local_transcription'), 1); assert.equal(f.stops.length, 1);
});

test('a terminal checkpoint masked as running does not release the model slot early', async () => {
  const f = fixture(); await f.startLegacyCapture(capture); await f.workflow.captureStopped(capture);
  f.status(f.draft(), { state: 'running', checkpoint_state: 'stopped' }); await f.workflow.tick();
  assert.equal(f.final().job, undefined);
  await finishDraft(f); assert.ok(f.final().job);
});

test('failed draft import blocks handoff and explicit retry repairs import without resuming Apex', async () => {
  const f = fixture(); await f.startLegacyCapture(capture); await f.workflow.captureStopped(capture);
  f.failImport(f.draft()); await finishDraft(f, { segments: [segment()] });
  assert.equal(f.final().job, undefined); assert.match(f.draft().error, /import failure/);
  await f.workflow.tick(); assert.equal(f.final().job, undefined);
  f.failImport(f.draft(), false); await f.workflow.retry(f.draft());
  assert.ok(f.final().job); assert.equal(f.count('resume_local_transcription'), 0);
});

test('Unstarted historical Apex draft never blocks saved capture or the Final stage', async () => {
  const f = fixture(); await f.startLegacyCapture(capture, false);
  assert.equal(f.draft().recording, true); assert.equal(f.draft().job, undefined); assert.equal(f.count('start_local_transcription'), 0);
  await f.workflow.captureStopped(capture);
  assert.equal(f.draft().draftSkipped, true); assert.equal(f.draft().job, undefined); assert.ok(f.final().job);
  assert.equal(f.final().job.profile, 'trelis-20'); assert.equal(f.stops.length, 1);
});

test('failed Apex with an empty saved checkpoint can hand off to Final', async () => {
  const f = fixture(); await f.startLegacyCapture(capture);
  f.status(f.draft(), { state: 'failed', segments: [], error: 'synthetic decoder failure' });
  await f.workflow.captureStopped(capture);
  assert.equal(f.draft().importedState, 'failed'); assert.equal(f.draft().importedCount, 0); assert.ok(f.final().job);
});

test('an eligible Final gets the free worker while another historical live Draft stays unstarted', async () => {
  const f = fixture(); await f.startLegacyCapture(capture); await f.workflow.captureStopped(capture);
  await f.startLegacyCapture(second, false); assert.equal(f.draft(second).job, undefined);
  await finishDraft(f);
  assert.ok(f.final().job); assert.equal(f.draft(second).job, undefined);
  assert.equal(f.calls.filter(call => call.command === 'start_local_transcription')[0].args.workflowRole, 'final');
});

test('missed live Draft stays visibly skipped after stop and is never backfilled', async () => {
  const f = fixture(); await startFinal(f); await f.startLegacyCapture(second, false); await f.workflow.captureStopped(second);
  assert.equal(f.draft(second).draftSkipped, true); assert.equal(f.draft(second).job, undefined);
  await f.startLegacyCapture(third, false);
  f.status(f.final(), { state: 'complete' }); await f.workflow.tick();
  assert.ok(f.final(second).job); assert.equal(f.draft(second).job, undefined); assert.equal(f.draft(third).job, undefined);
  assert.ok(!f.calls.some(call => call.command === 'start_local_transcription' && call.args.sessionDir === second.session_dir && call.args.workflowRole === 'live-draft'));
});

test('user pause during capture persists without resuming Draft, and Final still runs after stop', async () => {
  const f = fixture(); await f.startLegacyCapture(capture); await f.workflow.stopWorker(f.draft());
  await finishDraft(f); await f.workflow.tick();
  assert.equal(f.draft().pausedByUser, true); assert.equal(f.draft().recording, true); assert.equal(f.final().job, undefined);
  assert.equal(f.count('resume_local_transcription'), 0); assert.equal(f.count('stop_recording'), 0);
  await f.workflow.captureStopped(capture); assert.ok(f.final().job);
});

test('pausing a queued Final persists across reload until explicit Retry', async () => {
  const f = fixture(); await f.startLegacyCapture(capture); await f.workflow.stopWorker(f.final());
  await f.workflow.captureStopped(capture); await finishDraft(f);
  assert.equal(f.final().job, undefined); assert.equal(f.final().pausedByUser, true);
  f.reload(); await f.workflow.refreshAfterReload(null); assert.equal(f.final().job, undefined);
  await f.workflow.retry(f.final()); assert.ok(f.final().job); assert.equal(f.count('resume_local_transcription'), 0);
});

test('paused Final does not resume automatically after reload; Retry uses the same job', async () => {
  const f = fixture(); const final = await startFinal(f); const id = final.job.job_id;
  await f.workflow.stopWorker(final); f.status(final, { state: 'stopped' }); await f.workflow.tick();
  f.reload(); await f.workflow.refreshAfterReload(null);
  assert.equal(f.final().pausedByUser, true); assert.equal(f.count('resume_local_transcription'), 0);
  await f.workflow.retry(f.final()); assert.equal(f.count('resume_local_transcription'), 1); assert.equal(f.final().job.job_id, id);
});

test('failed Final requires explicit retry and preserves its identity', async () => {
  const f = fixture(); const final = await startFinal(f); const id = final.job.job_id;
  f.status(final, { state: 'failed', error: 'synthetic inference failure' }); await f.workflow.tick(); await f.workflow.tick();
  assert.equal(f.count('resume_local_transcription'), 0);
  await f.workflow.retry(final); assert.equal(f.count('resume_local_transcription'), 1); assert.equal(final.job.job_id, id);
});

test('a duplicate stop cannot clear a failed Final start and silently retry it', async () => {
  const f = fixture(); f.failStart('final');
  await f.startLegacyCapture(capture); await f.workflow.captureStopped(capture); await finishDraft(f);
  assert.equal(f.final().job, undefined); assert.match(f.final().error, /unavailable/);
  const attempts = () => f.calls.filter(call => call.command === 'start_local_transcription' && call.args.workflowRole === 'final').length;
  await f.workflow.captureStopped(capture); await f.workflow.tick(); assert.equal(attempts(), 1);
  f.failStart('final', false); await f.workflow.retry(f.final()); assert.equal(attempts(), 2); assert.ok(f.final().job);
});

test('reload during handoff hydrates saved text and does not repeat stop or start', async () => {
  const f = fixture(); await f.startLegacyCapture(capture); await f.workflow.captureStopped(capture);
  f.status(f.draft(), { state: 'stopped', segments: [segment()] }); f.reload(); await f.workflow.refreshAfterReload(null);
  assert.equal(f.count('stop_local_transcription'), 1); assert.equal(f.count('start_local_transcription'), 1);
  assert.equal(f.draft().job.segments.length, 1); assert.ok(f.final().job);
  await f.workflow.captureStopped(capture); assert.equal(f.stops.length, 1); assert.equal(f.count('start_local_transcription'), 1);
});

test('interrupted capture requires audio recovery before automatic Final', async () => {
  const f = fixture(); await f.startLegacyCapture(capture);
  f.status(f.draft(), { state: 'failed', error: 'parent restarted' }); f.reload(); await f.workflow.refreshAfterReload(null);
  assert.ok(f.runs().every(run => run.needsRecovery)); assert.equal(f.final().job, undefined);
  await f.workflow.captureStopped(capture);
  assert.ok(f.runs().every(run => !run.needsRecovery)); assert.ok(f.final().job);
});

test('missing browser pointers rediscover native role jobs without starting or resuming a duplicate', async () => {
  const f = fixture(); await f.startLegacyCapture(capture);
  const id = f.draft().job.job_id;
  f.status(f.draft(), { state: 'stopped', segments: [segment()] });
  f.workflow.state.runs = []; await f.workflow.refreshAfterReload(capture);
  assert.equal(f.runs().length, 2); assert.equal(f.draft().job.job_id, id);
  assert.equal(f.count('start_local_transcription'), 0); assert.equal(f.count('resume_local_transcription'), 0);
  assert.equal(f.final().job, undefined);
});

test('native legacy jobs stay roleless when browser pointers are missing', async () => {
  const f = fixture(); const job = { job_id: 'old-native-job', session_dir: capture.session_dir, profile: 'apex-20', state: 'stopped', segments: [segment()] };
  f.jobs.set(job.job_id, job); await f.workflow.refreshAfterReload(capture);
  assert.equal(f.runs().length, 1); assert.equal(f.runs()[0].role, undefined);
  assert.equal(f.count('start_local_transcription'), 0); assert.equal(f.count('resume_local_transcription'), 0);
  await f.workflow.captureStopped(capture); assert.equal(f.runs().length, 1); assert.equal(f.count('start_local_transcription'), 0);
});

test('failed graceful stop remains visible, is not flooded, and can be retried once explicitly', async () => {
  const f = fixture(); await f.startLegacyCapture(capture); f.failStops(1); await f.workflow.captureStopped(capture);
  f.status(f.draft(), { segments: [segment()] }); await f.workflow.tick(); await f.workflow.tick();
  assert.equal(f.count('stop_local_transcription'), 1); assert.match(f.draft().error, /stop request failed/); assert.equal(f.final().job, undefined);
  await f.workflow.retry(f.draft()); assert.equal(f.count('stop_local_transcription'), 2);
  await finishDraft(f); assert.ok(f.final().job);
});

test('finishing a transcript skips retired speaker setup and processing', async () => {
  const f = fixture();
  await f.startLegacyCapture(capture);
  f.status(f.draft(), { state: 'complete', segments: [segment()] });
  await f.workflow.captureStopped(capture);
  f.status(f.final(), { state: 'complete', segments: [segment('final-segment')] });
  await f.workflow.tick();

  assert.equal(f.final().importedState, 'complete');
  assert.equal(f.final().importedCount, 1);
  assert.ok(f.calls.every(call => !call.command.includes('speaker')));
});

test('legacy roleless captures remain single-model and never gain an automatic Final', async () => {
  const oldPreferences = { profile: 'apex-20', languageMode: 'english', timing: 'during-recording' };
  const legacy = { capture, meetingId: 'legacy-meeting', recording: true, primary: true, preferences: oldPreferences };
  const f = fixture({ runs: [legacy] }); await f.startLegacyCapture(capture); await f.workflow.captureStopped(capture);
  assert.equal(f.runs().length, 1); assert.equal(f.runs()[0].role, undefined); assert.equal(f.runs()[0].preferences.languageMode, 'english');
  assert.equal(f.count('start_local_transcription'), 0); assert.equal(f.count('stop_local_transcription'), 0);
});

test('manual reruns retain the selected model and separate workspace without creating a pair', async () => {
  const f = fixture();
  const job = { job_id: 'manual-job', session_dir: capture.session_dir, profile: 'trelis-20', state: 'complete', segments: [segment()] };
  f.jobs.set(job.job_id, job); await f.workflow.adopt(job, 'base-meeting', false);
  const run = f.workflow.state.runs[0];
  assert.equal(run.role, undefined); assert.equal(run.preferences.profile, 'trelis-20'); assert.equal(run.transcriptMeetingId, 'meeting-local-manual-job');
  assert.equal(f.workflow.state.runs.length, 1); assert.equal(f.count('start_local_transcription'), 0);
});

test('manual versions cannot hijack a paired capture when a duplicate stop arrives', async () => {
  const f = fixture(); await startFinal(f);
  f.status(f.final(), { state: 'complete' }); await f.workflow.tick();
  const manual = { job_id: 'manual-copy', session_dir: capture.session_dir, capture_session_id: capture.session_id,
    profile: 'apex-20', state: 'complete', segments: [segment('manual-segment')] };
  f.jobs.set(manual.job_id, manual); await f.workflow.adopt(manual, f.final().meetingId, false);
  await f.workflow.captureStopped(capture);
  assert.equal(f.count('start_local_transcription'), 1); assert.equal(f.stops.length, 1);
  assert.equal(f.draft().captureEnded, true); assert.equal(f.final().captureEnded, true);
  assert.equal(f.workflow.state.runs.find(run => run.job?.job_id === manual.job_id).role, undefined);
});

test('new calls start a single primary Trelis live job and drain that same job after stop', async () => {
  const f = fixture(); await Promise.all([f.workflow.captureStarted(capture), f.workflow.captureStarted(capture)]);
  assert.equal(f.runs().length, 1); const live = f.live(), id = live.job.job_id;
  assert.equal(live.primary, true); assert.equal(live.preferences.profile, 'trelis-auto');
  assert.equal(live.preferences.timing, 'during-recording'); assert.equal(f.count('start_local_transcription'), 1);
  f.status(live, { segments: [segment()] }); await f.workflow.tick();
  assert.equal(live.transcriptMeetingId, live.meetingId);
  await Promise.all([f.workflow.captureStopped(capture), f.workflow.captureStopped(capture)]);
  assert.equal(f.count('stop_local_transcription'), 0); assert.equal(f.count('start_local_transcription'), 1);
  assert.equal(live.job.job_id, id); assert.equal(live.recording, false); assert.equal(f.stops.length, 1);
  f.status(live, { state: 'complete', segments: [segment(), segment('tail')] }); await f.workflow.tick();
  await f.workflow.captureStarted(capture); await f.workflow.captureStopped(capture);
  assert.equal(live.recording, false); assert.equal(live.importedCount, 2); assert.equal(f.runs().length, 1);
  assert.equal(f.count('start_local_transcription'), 1);
});

test('a missed start event still creates only Trelis and processes saved audio once', async () => {
  const f = fixture(); await f.workflow.captureStopped(capture);
  assert.equal(f.runs().length, 1); assert.equal(f.live().recording, false);
  assert.equal(f.live().job.workflow_role, 'live-final'); assert.equal(f.count('stop_local_transcription'), 0);
});

test('an unstarted historical fallback never dispatches Apex', async () => {
  const f = fixture();
  await f.workflow.captureStarted(capture);
  const live = f.live();
  f.status(live, { state: 'stopped', segments: [segment()] });
  await f.workflow.tick();
  live.pausedByUser = true;
  live.fallbackRequested = true;
  f.workflow.state.runs.push({ capture, meetingId: live.meetingId, role: 'fallback', primary: false, recording: true,
    preferences: { profile: 'apex-20', timing: 'during-recording', languageMode: 'hinglish' } });
  f.reload();
  await f.workflow.refreshAfterReload(capture);
  assert.equal(f.fallback().job, undefined);
  await f.workflow.retry(f.live());
  assert.equal(f.count('start_local_transcription'), 1);
  assert.equal(f.count('resume_local_transcription'), 1);
  assert.equal(f.fallback().job, undefined);
});

test('Trelis start failure preserves the recording and explicit retry uses the same route', async () => {
  const f = fixture();
  f.failStart('live-final');
  await f.workflow.captureStarted(capture);
  assert.equal(f.live().job, undefined);
  assert.equal(f.live().recording, true);
  await f.workflow.captureStopped(capture);
  assert.equal(f.count('start_local_transcription'), 1);
  f.failStart('live-final', false);
  await f.workflow.retry(f.live());
  assert.equal(f.live().job.profile, 'trelis-auto');
  assert.equal(f.count('start_local_transcription'), 2);
});

test('native fallback rediscovery preserves roles and identities when browser pointers are missing', async () => {
  const f = fixture(); await f.workflow.captureStarted(capture); await f.seedHistoricalFallback();
  f.status(f.live(), { state: 'stopped' }); await f.workflow.tick();
  const id = f.fallback().job.job_id; f.workflow.state.runs = []; await f.workflow.refreshAfterReload(capture);
  assert.equal(f.runs().length, 2); assert.equal(f.live().pausedByUser, true); assert.equal(f.live().fallbackRequested, true);
  assert.equal(f.fallback().job.job_id, id); assert.equal(f.fallback().primary, false);
  assert.equal(f.count('start_local_transcription'), 1); assert.equal(f.count('resume_local_transcription'), 0);
});

test('explicit Trelis retry waits for fallback checkpoint and resumes its original primary job', async () => {
  const f = fixture(); await f.workflow.captureStarted(capture); const id = f.live().job.job_id;
  await f.seedHistoricalFallback(); f.status(f.live(), { state: 'stopped' }); await f.workflow.tick();
  await assert.rejects(f.workflow.retry(f.live()), /Pause the historical Apex run/);
  assert.equal(f.live().pausedByUser, true); assert.equal(f.live().fallbackRequested, true);
  await f.workflow.stopWorker(f.fallback()); await assert.rejects(f.workflow.retry(f.live()), /Pause the historical Apex run/);
  f.status(f.fallback(), { state: 'stopped', segments: [segment('fallback-tail')] }); await f.workflow.tick();
  await f.workflow.retry(f.live()); assert.equal(f.live().job.job_id, id);
  assert.equal(f.count('resume_local_transcription'), 1); assert.equal(f.fallback().pausedByUser, true);
  assert.equal(f.live().fallbackRequested, false);
});

test('paused queued Trelis stays paused through stop and reload until explicit retry', async () => {
  const f = fixture(); await f.workflow.captureStarted(capture); await f.workflow.captureStarted(second);
  assert.equal(f.live(second).job, undefined); await f.workflow.stopWorker(f.live(second));
  await f.workflow.captureStopped(second); f.status(f.live(), { state: 'complete' }); await f.workflow.captureStopped(capture);
  f.reload(); await f.workflow.refreshAfterReload(null);
  assert.equal(f.live(second).job, undefined); await f.workflow.retry(f.live(second)); assert.ok(f.live(second).job);
});

test('capture stop while Trelis starts drains it without requesting stop or making a second pass', async () => {
  const f = fixture(); let release; f.gateStarts(new Promise(resolve => { release = resolve; }));
  const started = f.workflow.captureStarted(capture);
  for (let i = 0; i < 30 && !f.count('start_local_transcription'); i++) await Promise.resolve();
  await f.workflow.captureStopped(capture); release(); await started; f.gateStarts(undefined); await f.workflow.tick();
  assert.equal(f.count('stop_local_transcription'), 0); assert.equal(f.count('start_local_transcription'), 1);
  assert.equal(f.live().captureEnded, true); assert.equal(f.live().job.state, 'running');
});

test('interrupted Trelis capture requires recovery and never silently resumes a failed job', async () => {
  const f = fixture(); await f.workflow.captureStarted(capture);
  f.status(f.live(), { state: 'failed', segments: [segment()], error: 'synthetic interrupted process' });
  f.reload(); await f.workflow.refreshAfterReload(null); assert.equal(f.live().needsRecovery, true);
  await f.workflow.captureStopped(capture); assert.equal(f.live().needsRecovery, false);
  assert.equal(f.count('resume_local_transcription'), 0); await f.workflow.retry(f.live());
  assert.equal(f.count('resume_local_transcription'), 1); assert.equal(f.count('start_local_transcription'), 1);
});

test('a completed speaker result from before retirement is imported after reload', async () => {
  const f = fixture();
  await f.workflow.captureStarted(capture);
  await f.workflow.captureStopped(capture);
  f.status(f.live(), { state: 'complete', segments: [segment('final-speaker-segment')] });
  await f.workflow.tick();
  const oldJob = { job_id: 'speaker-legacy', state: 'diarizing' };
  f.live().speakerJob = oldJob;
  f.speakers.set(oldJob.job_id, { ...oldJob, state: 'complete' });
  f.reload();
  await f.workflow.refreshAfterReload(null);

  assert.equal(f.live().speakerJob.state, 'complete');
  assert.equal(f.imports.at(-1), f.live().transcriptMeetingId);
  assert.deepEqual(f.calls.map(call => call.command).filter(command => command.includes('speaker')), ['get_speaker_job_status']);
});

test('two transcription jobs remain serialized', async () => {
  const f = fixture(); await f.workflow.captureStarted(capture); await f.workflow.captureStopped(capture);
  f.status(f.live(), { state: 'complete' }); await f.workflow.tick();
  await f.workflow.captureStarted(second); await f.workflow.captureStarted(third);
  assert.ok(f.live(second).job); assert.equal(f.live(third).job, undefined);
  await f.workflow.captureStopped(second);
  assert.equal(f.live(third).job, undefined, 'capture stop does not free a draining transcription');
  f.status(f.live(second), { state: 'complete' }); await f.workflow.tick();
  assert.ok(f.live(third).job); assert.equal(f.live(third).recording, true);
  assert.equal(f.count('start_local_transcription'), 3);
});

test('reload retains the transcription job and explicit Trelis retry retains its checkpoint', async () => {
  const f = fixture(); await f.workflow.captureStarted(capture); await f.workflow.captureStopped(capture);
  f.status(f.live(), { state: 'complete', segments: [segment('first-final')] }); await f.workflow.tick();
  await f.workflow.captureStarted(second);
  const asrId = f.live(second).job.job_id;
  f.status(f.live(second), { state: 'failed', segments: [segment('second-checkpoint')], segments_revision: 1 }); await f.workflow.tick();
  f.reload(); await f.workflow.refreshAfterReload(second);
  assert.equal(f.live(second).job.job_id, asrId);
  assert.equal(f.count('resume_local_transcription'), 0, 'reload does not silently retry a failed ASR job');
  await f.workflow.retry(f.live(second));
  assert.equal(f.count('resume_local_transcription'), 1);
  assert.equal(f.live(second).job.job_id, asrId); assert.equal(f.live(second).job.state, 'running');
  assert.equal(f.live(second).job.segments[0].id, 'second-checkpoint');
  assert.equal(f.count('start_local_transcription'), 2);
});

test('duplicate capture events cannot launch two ASR jobs', async () => {
  const f = fixture(); await f.workflow.captureStarted(capture); await f.workflow.captureStopped(capture);
  f.status(f.live(), { state: 'complete' }); await f.workflow.tick();
  let release; f.gateStarts(new Promise(resolve => { release = resolve; }));
  const started = f.workflow.captureStarted(second);
  for (let i = 0; i < 60 && f.count('start_local_transcription') < 2; i++) await Promise.resolve();
  assert.equal(f.count('start_local_transcription'), 2);
  await Promise.all([f.workflow.captureStarted(second), f.workflow.captureStarted(third), f.workflow.tick()]);
  assert.equal(f.count('start_local_transcription'), 2);
  release(); await started; f.gateStarts(undefined); await f.workflow.tick();
  assert.ok(f.live(second).job); assert.equal(f.live(third).job, undefined);
});

test('Home imports one dropped or picked file only after confirming a spoken language', async () => {
  const React = require('react');
  const { create, act } = require('react-test-renderer');
  const f = fixture();
  const source = fs.readFileSync(path.join(__dirname, '../../src/components/RecordingImport.tsx'), 'utf8');
  const compiled = ts.transpileModule(source, { compilerOptions: {
    target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX,
  } });
  const listeners = new Set(), notices = [], opened = [];
  let picked = null;
  const panel = {
    window: { __TAURI_INTERNALS__: {} }, document: { querySelector: () => null }, exports: {},
    require: id => {
      if (id === '@tauri-apps/api/webview') return { getCurrentWebview: () => ({
        onDragDropEvent: async callback => { listeners.add(callback); return () => listeners.delete(callback); },
      }) };
      if (id === '@tauri-apps/api/core') return { invoke: async command => { assert.equal(command, 'choose_recording_file'); return picked; } };
      if (id === 'lucide-react') return { Upload: 'svg', FileAudio: 'svg' };
      if (id === 'sonner') return { toast: { error: message => notices.push(message) } };
      if (id === '@/components/ui/dialog') return {
        Dialog: ({ open, children }) => open ? children : null, DialogContent: 'section', DialogDescription: 'p', DialogTitle: 'h2',
      };
      if (id === '@/contexts/LocalWorkflowContext') return { useLocalWorkflow: () => ({ state: f.workflow.state, workflow: f.workflow }) };
      if (id === '@/lib/local-transcription-workflow') return workflowExports;
      if (id === '@/lib/local-transcription-languages') return languages;
      return require(id);
    },
  };
  vm.runInNewContext(compiled.outputText, panel);
  const view = disabled => React.createElement(panel.exports.RecordingImport, { disabled, projectId: null, onImported: note => opened.push(note) });
  let renderer;
  await act(async () => { renderer = create(view(true)); });
  assert.equal(listeners.size, 0);
  await act(async () => { renderer.update(view(false)); });
  const button = () => renderer.root.findByProps({ 'aria-label': 'Import recording' });
  await act(async () => { button().props.onClick(); });
  assert.equal(renderer.root.findAllByType('select').length, 0);
  picked = 'C:\\Calls\\plan.mp3';
  await act(async () => { button().props.onClick(); });
  assert.match(JSON.stringify(renderer.toJSON()), /plan.mp3/);
  await act(async () => { renderer.root.findByType('section').findAllByType('button')[0].props.onClick(); });
  assert.equal(listeners.size, 1);
  const drop = paths => act(async () => { for (const listener of listeners) listener({ payload: { type: 'drop', paths } }); });
  await drop(['a.wav', 'b.wav']);
  assert.match(notices[0], /one recording/i);
  await drop(['C:\\Calls\\sales.m4a']);
  assert.equal(f.count('import_recording_file'), 0);
  assert.equal(listeners.size, 0);
  await act(async () => { renderer.root.findByType('select').props.onChange({ target: { value: 'ja' } }); });
  const confirm = renderer.root.findByType('section').findAllByType('button')[1];
  assert.equal(confirm.props.disabled, false);
  await act(async () => { confirm.props.onClick(); confirm.props.onClick(); });
  assert.equal(opened.length, 1);
  assert.equal(f.count('import_recording_file'), 1);
  assert.equal(f.final(second).preferences.languageMode, 'ja');
  await act(async () => renderer.unmount());
  assert.equal(listeners.size, 0);
});

test('rendered transcription controls respect running jobs and live profile availability', async () => {
  const React = require('react');
  const { renderToStaticMarkup } = require('react-dom/server');
  const panelSource = fs.readFileSync(path.join(__dirname, '../../src/components/LocalTranscriptionPanel.tsx'), 'utf8');
  const panelCompiled = ts.transpileModule(panelSource, { compilerOptions: {
    target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX,
  } });
  const f = fixture(); await f.workflow.captureStarted(capture); await f.workflow.captureStopped(capture);
  f.status(f.live(), { state: 'complete' }); await f.workflow.tick();
  await f.workflow.captureStarted(second); await f.workflow.captureStopped(second);
  f.status(f.live(second), { state: 'failed' }); await f.workflow.tick();
  const props = { sessionDir: second.session_dir, meetingId: f.live(second).meetingId };
  const render = (panelProps = props, profiles, macBuild = false) => {
    if (profiles) f.workflow.configureProfiles(profiles);
    const panel = { exports: {}, require: id => {
      if (id === 'react') return { ...React, useEffect: () => {}, useState: initial => [initial, () => {}] };
      if (id === '@tauri-apps/api/core') return { invoke: () => { throw new Error('render must not invoke native commands'); } };
      if (id === '@/components/MacSpeechSetup') return { macBuild };
      if (id === 'next/navigation') return { useRouter: () => ({ push: () => {} }) };
      if (id === '@/components/ui/button') return { Button: buttonProps => React.createElement('button', buttonProps) };
      if (id === '@/contexts/LocalWorkflowContext') return { useLocalWorkflow: () => ({ state: f.workflow.state, workflow: f.workflow }) };
      if (id === '@/contexts/RecordingStateContext') return { useRecordingState: () => ({ isRecording: false }) };
      if (id === '@/lib/local-transcription-workflow') return workflowExports;
      if (id === '@/lib/local-transcription-languages') return languages;
      return require(id);
    } };
    vm.runInNewContext(panelCompiled.outputText, panel);
    return renderToStaticMarkup(React.createElement(panel.exports.LocalTranscriptionPanel, panelProps));
  };
  const enabled = (html, label) => {
    const match = html.match(new RegExp(`<button\\b[^>]*>${label}</button>`));
    assert.ok(match, `missing rendered ${label} control`);
    return !/\bdisabled=/.test(match[0]);
  };
  let html = render();
  assert.equal(enabled(html, 'Retry transcription'), true);
  assert.equal(enabled(html, 'Create another version'), true);
  const pending = f.live(second).job; delete f.live(second).job;
  html = render(); assert.match(html, /Audio is saved\. Preparing transcription\./);
  f.live(second).job = pending;
  await f.workflow.captureStarted(third);
  html = render(); assert.equal(enabled(html, 'Retry transcription'), false);
  assert.equal(enabled(html, 'Create another version'), false);
  delete f.live(second).job;
  assert.match(render(), /Waiting for another transcription to finish/);
  f.live(second).job = pending;
  f.workflow.setPreferences({ profile: 'trelis-20', languageMode: 'hinglish', timing: 'during-recording' });
  const fixed = { id: 'trelis-20', available: true, recommended_timing: 'during-recording' };
  const auto = { id: 'trelis-auto', available: true, recommended_timing: 'during-recording' };
  html = render({}, [fixed, { ...auto, available: false }]);
  assert.match(html, /aria-label="Trelis chunk length"/);
  assert.match(html, /Trelis uses 20-second windows/);
  html = render({}, [fixed, auto]);
  assert.doesNotMatch(html, /aria-label="Trelis chunk length"/);
  assert.match(html, /Trelis uses two 5-second windows, then 10-second windows/);

  const englishOnly = [{ ...streaming, preview_english: true, available_language_modes: [],
    streaming_language_modes: ['english'] }];
  html = render({}, englishOnly);
  assert.match(html, /Use English/);
  assert.doesNotMatch(html, /Set up Auto|117 MB|Trelis chunk length|full speech setup/);
  f.workflow.setPreferences({ languageMode: 'english' });
  html = render({}, englishOnly, true);
  assert.match(html, /English live transcription/);
  assert.match(html, /download full speech setup/);
  assert.doesNotMatch(html, /Use English|Set up Auto|Recording language/);
  html = render(props, englishOnly);
  assert.doesNotMatch(html, /Create another version|Setup needed/);
  assert.match(html, /Retry transcription/);
  html = render({}, [{ ...streaming, preview_english: true, available_language_modes: ['ja'] }]);
  assert.match(html, /Recording language/);
});

test('adopting a durable fallback cannot bind it as the primary transcript', async () => {
  const f = fixture(); const job = { job_id: 'fallback-existing', session_dir: capture.session_dir,
    workflow_role: 'fallback', profile: 'apex-20', state: 'complete', segments: [segment()] };
  f.jobs.set(job.job_id, job); await f.workflow.adopt(job, 'base-meeting', true);
  const run = f.workflow.state.runs[0]; assert.equal(run.primary, false);
  assert.equal(run.transcriptMeetingId, 'meeting-local-fallback-existing');
});

test('rediscovery does not pause Trelis that was explicitly resumed after fallback', async () => {
  const f = fixture(); await f.workflow.captureStarted(capture); await f.seedHistoricalFallback();
  f.status(f.live(), { state: 'stopped' }); await f.workflow.tick();
  f.status(f.fallback(), { state: 'complete' }); await f.workflow.tick(); await f.workflow.retry(f.live());
  const stopCount = f.count('stop_local_transcription'); f.workflow.state.runs = [];
  await f.workflow.refreshAfterReload(capture);
  assert.equal(f.live().job.state, 'running'); assert.notEqual(f.live().fallbackRequested, true);
  assert.notEqual(f.live().pausedByUser, true); assert.equal(f.count('stop_local_transcription'), stopCount);
  assert.equal(f.count('start_local_transcription'), 1); assert.equal(f.count('resume_local_transcription'), 1);
});

test('chunk preferences default to 10 and persist each valid Trelis duration', () => {
  assert.equal(readPreferences().profile, 'trelis-10');
  assert.equal(readPreferences({ profile: 'apex-20' }).profile, 'trelis-10');
  for (const seconds of [5, 10, 20]) {
    const profile = `trelis-${seconds}`;
    assert.equal(readPreferences({ profile }).profile, profile);
    assert.equal(profileLabel(profile), `Trelis · ${seconds}s`);
    const f = fixture(); f.workflow.setPreferences({ profile, languageMode: 'english', timing: 'during-recording' });
    f.reload(); assert.equal(f.workflow.state.preferences.profile, profile);
  }
});

test('new live calls use automatic windows despite fixed saved replay preferences', async () => {
  for (const profile of ['trelis-5', 'trelis-10', 'trelis-20']) {
    const f = fixture({ preferences: { profile } }); await f.workflow.captureStarted(capture);
    const id = f.live().job.job_id; assert.equal(f.live().job.profile, 'trelis-auto');
    assert.equal(f.workflow.state.preferences.profile, profile);
    f.workflow.setPreferences({ profile: 'trelis-20', languageMode: 'hinglish', timing: 'during-recording' });
    await f.workflow.stopWorker(f.live()); f.status(f.live(), { state: 'stopped' }); await f.workflow.tick();
    assert.equal(f.count('start_local_transcription'), 1);
    await f.workflow.retry(f.live()); await f.workflow.captureStopped(capture);
    assert.equal(f.live().job.job_id, id); assert.equal(f.live().job.profile, 'trelis-auto');
  }
});

test('a new client attaching to a durable fixed-window live job preserves the native profile', async () => {
  const f = fixture({ preferences: { profile: 'trelis-5' } });
  const job = { job_id: 'old-primary', session_dir: capture.session_dir, workflow_role: 'live-final',
    profile: 'trelis-20', state: 'stopped', segments: [] };
  f.jobs.set(job.job_id, job);
  await f.workflow.captureStarted(capture);
  assert.equal(f.calls.find(call => call.command === 'start_local_transcription').args.profile, 'trelis-auto');
  assert.equal(f.live().job.job_id, job.job_id);
  assert.equal(f.live().preferences.profile, 'trelis-20');
  f.reload();
  await f.workflow.refreshAfterReload(capture);
  await f.workflow.retry(f.live());
  assert.equal(f.live().job.profile, 'trelis-20');
  assert.equal(f.count('resume_local_transcription'), 1);
  assert.equal(f.workflow.state.preferences.profile, 'trelis-5');
});

test('an older GPU registry can still run its supported fixed live profile', async () => {
  const f = fixture({ preferences: { profile: 'trelis-20' } });
  f.workflow.configureProfiles([
    { id: 'trelis-auto', available: false, recommended_timing: 'during-recording' },
    { id: 'trelis-20', available: true, recommended_timing: 'during-recording' },
  ]);
  await f.workflow.captureStarted(capture);
  assert.equal(f.live().preferences.timing, 'during-recording');
  assert.equal(f.live().job.profile, 'trelis-20');
  assert.equal(f.workflow.state.preferences.profile, 'trelis-20');
});

test('native rediscovery keeps a stopped automatic job on its original profile after a CPU setup change', async () => {
  const f = fixture({ preferences: { profile: 'trelis-20' } });
  f.workflow.configureProfiles([
    { id: 'trelis-auto', available: false, recommended_timing: 'after-recording' },
    { id: 'trelis-20', available: true, recommended_timing: 'after-recording' },
  ]);
  const job = { job_id: 'automatic-prior', session_dir: capture.session_dir, capture_session_id: capture.session_id,
    profile: 'trelis-auto', workflow_role: 'live-final', state: 'stopped', segments: [segment()] };
  f.jobs.set(job.job_id, job);
  await f.workflow.refreshAfterReload(capture);
  assert.equal(f.live().job.job_id, job.job_id);
  assert.equal(f.live().preferences.profile, 'trelis-auto');
  assert.equal(f.count('start_local_transcription'), 0);
  assert.equal(f.count('resume_local_transcription'), 0);
  await f.workflow.captureStopped(capture);
  await f.workflow.retry(f.live());
  assert.equal(f.count('resume_local_transcription'), 1);
  assert.equal(f.live().job.profile, 'trelis-auto');
  assert.equal(f.workflow.state.preferences.profile, 'trelis-20');
});

test('manual versions preserve all chosen Trelis durations without rewriting historical20', async () => {
  const f = fixture();
  for (const seconds of [5, 10, 20]) {
    const job = { job_id: `manual-${seconds}`, session_dir: capture.session_dir, profile: `trelis-${seconds}`, state: 'complete', segments: [segment()] };
    f.jobs.set(job.job_id, job); await f.workflow.adopt(job, 'base-meeting');
    assert.equal(f.workflow.state.runs.find(run => run.job.job_id === job.job_id).preferences.profile, job.profile);
  }
});

test('fallback-only native recovery restores selected final duration while old fallback remains20', async () => {
  for (const finalProfile of ['trelis-auto', 'trelis-5', 'trelis-10', 'trelis-20', undefined]) {
    const f = fixture({ preferences: { profile: 'trelis-10', languageMode: 'ja' } });
    const job = { job_id: 'fallback-only', session_dir: capture.session_dir, capture_session_id: capture.session_id,
      profile: 'apex-20', final_profile: finalProfile, workflow_role: 'fallback', state: 'complete', segments: [] };
    f.jobs.set(job.job_id, job); await f.workflow.refreshAfterReload(capture);
    assert.equal(f.live().preferences.profile, finalProfile ?? 'trelis-20');
    assert.equal(f.live().preferences.languageMode, 'hinglish');
    assert.equal(f.live().pausedByUser, true); assert.equal(f.count('start_local_transcription'), 0);
    await f.workflow.retry(f.live()); assert.equal(f.live().job.profile, finalProfile ?? 'trelis-20');
  }
});

test('legacy dual-pass creation keeps a saved Trelis final duration and Apex draft duration', async () => {
  const f = fixture({ preferences: { profile: 'trelis-5' }, runs: [{ capture, role: 'live-draft', recording: true, primary: false,
    preferences: { profile: 'apex-20', languageMode: 'hinglish', timing: 'during-recording' }, finalProfile: 'trelis-10' }] });
  await f.workflow.captureStarted(capture);
  assert.equal(f.draft().preferences.profile, 'apex-20'); assert.equal(f.final().preferences.profile, 'trelis-10');
  await f.workflow.captureStopped(capture);
  assert.equal(f.draft().job, undefined); assert.equal(f.final().job.profile, 'trelis-10');
});

test('explicit language choices route to Trelis, Nemotron, and each supported non-Hindi Indic language', () => {
  const expectedLanguages = {
    'trelis-10': ['hinglish', 'english', 'hindi'],
    'nemotron-20': ['ar', 'bg', 'cs', 'da', 'de', 'es', 'et', 'fi', 'fr', 'hr', 'hu', 'it', 'ja', 'ko', 'nb', 'nl', 'pl', 'pt', 'ro', 'ru', 'sk', 'sv', 'tr', 'uk', 'vi', 'zh'],
    'indicconformer-20': ['as', 'bn', 'brx', 'doi', 'gu', 'kn', 'ks', 'kok', 'mai', 'ml', 'mni', 'mr', 'ne', 'or', 'pa', 'sa', 'sat', 'sd', 'ta', 'te', 'ur'],
  };
  assert.deepEqual(Object.keys(languages.LOCAL_TRANSCRIPTION_LANGUAGES).sort(), Object.values(expectedLanguages).flat().sort());
  for (const [profile, modes] of Object.entries(expectedLanguages)) {
    for (const languageMode of modes) assert.equal(readPreferences({ languageMode }).profile, profile);
  }
});

test('IndicConformer waits for capture to finish and keeps the language chosen at start', async () => {
  const f = fixture();
  f.workflow.setPreferences({ languageMode: 'ur' });
  await f.workflow.captureStarted(capture);
  assert.equal(f.final().recording, true);
  assert.equal(f.count('start_local_transcription'), 0);
  f.workflow.setPreferences({ languageMode: 'hindi' });
  await Promise.all([f.workflow.captureStopped(capture), f.workflow.captureStopped(capture)]);
  const result = f.calls.find(call => call.command === 'start_local_transcription').args;
  assert.equal(result.workflowRole, 'final');
  assert.equal(result.profile, 'indicconformer-20');
  assert.equal(result.languageMode, 'ur');
  assert.equal(f.count('start_local_transcription'), 1);
  assert.equal(f.runs().length, 1);
});

test('switching language preserves the configured Trelis chunk length', async () => {
  const f = fixture({ preferences: { profile: 'trelis-5', languageMode: 'english' } });
  const choose = languageMode => f.workflow.setPreferences({ ...f.workflow.state.preferences, languageMode });
  choose('es');
  assert.equal(f.workflow.state.preferences.profile, 'nemotron-20');
  f.reload();
  choose('hindi');
  assert.equal(f.workflow.state.preferences.profile, 'trelis-5');
  await f.workflow.captureStarted(capture);
  const start = f.calls.find(call => call.command === 'start_local_transcription').args;
  assert.equal(start.profile, 'trelis-auto');
  assert.equal(f.workflow.state.preferences.trelisChunkProfile, 'trelis-5');
  assert.equal(start.languageMode, 'hindi');
});

test('Nemotron starts and drains one live job for Japanese, German, and French', async () => {
  for (const languageMode of ['ja', 'de', 'fr']) {
    const f = fixture();
    f.workflow.setPreferences({ ...f.workflow.state.preferences, languageMode });
    await f.workflow.captureStarted(capture);
    const live = f.live();
    assert.equal(live.job.profile, 'nemotron-20');
    const start = f.calls.find(call => call.command === 'start_local_transcription').args;
    assert.equal(start.languageMode, languageMode);
    assert.equal(start.finalProfile, undefined);
    await f.workflow.captureStopped(capture);
    assert.equal(f.live().job.job_id, live.job.job_id);
    assert.equal(f.count('start_local_transcription'), 1);
    assert.equal(f.count('stop_local_transcription'), 0);
    assert.ok(!f.workflow.state.profiles.some(profile => profile.id === 'apex-20'));
  }
});

test('a failed setup refresh keeps the last reported adaptive Trelis cadence', async () => {
  const f = fixture();
  await f.workflow.prepareProfiles();
  f.gateProfiles(Promise.reject(new Error('temporary runtime read failure')));
  await f.workflow.prepareProfiles(true);
  await f.workflow.captureStarted(capture);
  assert.equal(f.live().job.profile, 'trelis-auto');
  assert.match(f.workflow.state.profileError, /temporary runtime read failure/);
});

test('missing Nemotron language assets defer the selected route until recording finishes', async () => {
  const f = fixture();
  f.workflow.configureProfiles([
    { id: 'nemotron-20', available: true, recommended_timing: 'during-recording',
      live_replay_supported: true, available_language_modes: ['ja'] },
  ]);
  f.workflow.setPreferences({ ...f.workflow.state.preferences, languageMode: 'de' });
  await f.workflow.captureStarted(capture);
  assert.equal(f.final().preferences.profile, 'nemotron-20');
  assert.equal(f.count('start_local_transcription'), 0);
  await f.workflow.captureStopped(capture);
  const start = f.calls.find(call => call.command === 'start_local_transcription').args;
  assert.equal(start.profile, 'nemotron-20');
  assert.equal(start.languageMode, 'de');
  assert.equal(start.workflowRole, 'final');
});

const settleDetection = async workflow => {
  await new Promise(resolve => setImmediate(resolve));
  await workflow.tick();
};

test('live Auto uses Trelis even when Nemotron can stream Hinglish and keeps one job across Tamil and back', async () => {
  const f = macFixture({ preferences: { detectLanguage: true, languageMode: 'ja' } });
  f.background(async () => ({ state: 'monitoring' }));
  f.workflow.configureProfiles([
    streaming,
    ...['trelis-auto', 'trelis-10'].map(id => ({ id, available: true, recommended_timing: 'during-recording' })),
    { id: 'indicconformer-20', available: true, recommended_timing: 'after-recording', available_language_modes: ['ta'] },
  ]);
  await Promise.all([f.workflow.captureStarted(capture), f.workflow.captureStarted(capture)]);
  const start = f.calls.find(call => call.command === 'start_local_transcription').args;
  assert.equal(start.profile, 'trelis-auto');
  assert.equal(start.languageMode, 'hinglish');
  assert.equal(start.liveAuto, true);
  assert.equal(f.count('detect_local_recording_language'), 0);
  assert.equal(f.count('configure_background_language_detection'), 1);
  assert.ok(f.count('get_background_language_detection') > 0);
  assert.equal(f.live().languageDetection.state, 'background');
  const jobId = f.live().job.job_id;
  let revision = 0;
  for (const [language, profile] of [['hinglish', 'trelis-auto'], ['ta', 'indicconformer-20'], ['hinglish', 'trelis-auto']]) {
    f.status(f.live(), {live_auto:true, live_language:language, live_profile:profile, segments_revision:++revision,
      segments:[segment('same-id', language)]});
    await f.workflow.tick();
    assert.equal(f.live().importedRevision, revision);
    assert.equal(f.live().job.live_language, language);
    assert.equal(f.live().job.live_profile, profile);
    assert.equal(f.live().job.job_id, jobId);
    if (language === 'ta') {
      f.reload();
      await f.workflow.refreshAfterReload(capture);
      assert.equal(f.live().job.live_language, 'ta');
      assert.equal(f.live().languageDetection.state, 'background');
    }
  }
  assert.equal(f.count('start_local_transcription'), 1);
  assert.equal(f.workflow.state.preferences.languageMode, 'ja');
  f.background(async () => ({ state: 'stopped' }));
  await f.workflow.captureStopped(capture);
  await settleDetection(f.workflow);
  const polls = f.count('get_background_language_detection');
  await settleDetection(f.workflow);
  assert.equal(f.count('get_background_language_detection'), polls);
});

test('saved-only Trelis uses one-shot detection even when Auto is installed', async () => {
  const f = macFixture({ preferences:{ detectLanguage:true } });
  f.background(async () => ({state:'monitoring'}));
  f.gateProfiles(Promise.resolve(), 'after-recording');
  f.detect(async () => ({state:'detected', language:'ta'}));
  await f.workflow.captureStarted(capture);
  await settleDetection(f.workflow);
  assert.equal(f.count('configure_background_language_detection'), 0);
  assert.equal(f.count('detect_local_recording_language'), 1);
  assert.equal(f.count('start_local_transcription'), 0);
  await f.workflow.captureStopped(capture);
  const start = f.calls.find(call => call.command === 'start_local_transcription').args;
  assert.equal(start.profile, 'indicconformer-20');
  assert.equal(start.liveAuto, undefined);
});

test('manual Hinglish stays pinned even with the detector installed', async () => {
  const f = macFixture();
  f.background(async () => ({ state: 'monitoring' }));
  await f.workflow.captureStarted(capture);
  assert.equal(f.calls.find(call => call.command === 'start_local_transcription').args.liveAuto, undefined);
  assert.equal(f.count('configure_background_language_detection'), 0);
  assert.equal(f.count('get_background_language_detection'), 0);
});

test('Auto warms the detector and starts Trelis Hinglish before background results arrive', async () => {
  const f = fixture();
  assert.equal(f.workflow.state.preferences.detectLanguage, undefined);
  f.workflow.setPreferences({ detectLanguage: true, languageMode: 'ja', trelisChunkProfile: 'trelis-5' });
  f.reload();
  let reply;
  const pending = new Promise(resolve => { reply = resolve; });
  f.background(() => pending);
  await Promise.all([f.workflow.captureStarted(capture), f.workflow.captureStarted(capture), f.workflow.tick()]);
  const run = f.live();
  assert.equal(run.languageDetection.state, 'background');
  assert.equal(f.count('get_background_language_detection'), 1);
  assert.equal(f.count('detect_local_recording_language'), 0);
  assert.equal(f.count('start_local_transcription'), 1);
  assert.equal(run.job.profile, 'trelis-auto');
  assert.equal(run.preferences.languageMode, 'hinglish');
  assert.equal(run.preferences.trelisChunkProfile, 'trelis-5');
  assert.equal(f.workflow.state.preferences.languageMode, 'ja');
  assert.ok(f.calls.some(call => call.command === 'configure_background_language_detection' && call.args.enabled));
  reply({ state: 'monitoring' });
  await new Promise(resolve => setImmediate(resolve));
});

test('Live Auto opts in once, imports same-count revisions and follows the active route on reload', async () => {
  const f = fixture({ preferences: { detectLanguage: true } });
  await f.workflow.captureStarted(capture);
  assert.equal(f.calls.find(c => c.command === 'start_local_transcription').args.liveAuto, true);
  const id = f.live().job.job_id;
  const routes = [['es', 'nemotron-20'], ['ta', 'indicconformer-20'], ['hinglish', 'trelis-auto']];
  for (const [index, [language, profile]] of routes.entries()) {
    f.status(f.live(), { live_auto: true, live_language: language, live_profile: profile,
      segments_revision: index + 1, segments: [{ id: id + '-system-0', text: language }] });
    await f.workflow.tick();
    assert.equal(f.live().importedRevision, index + 1);
    assert.equal(f.live().job.live_language, language);
    assert.equal(f.live().job.live_profile, profile);
    assert.equal(f.live().job.job_id, id);
    f.reload();
    await f.workflow.refreshAfterReload(capture);
  }
  assert.equal(f.count('start_local_transcription'), 1);
  assert.equal(f.count('stop_local_transcription'), 0);
});

test('manual Hinglish and Spanish never opt into live switching', async () => {
  for (const languageMode of ['hinglish', 'es']) {
    const f = fixture({ preferences: { languageMode } });
    await f.workflow.captureStarted(capture);
    const start = f.calls.find(c => c.command === 'start_local_transcription');
    assert.equal(start.args.languageMode, languageMode);
    assert.equal(start.args.liveAuto, undefined);
    assert.equal(f.count('get_background_language_detection'), 0);
  }
});

test('background suggestions can change without replacing the Hinglish job and settle when the recording ends', async () => {
  const f = fixture({ preferences: { detectLanguage: true } });
  let result = { state: 'monitoring' };
  f.background(async () => result);
  await f.workflow.captureStarted(capture);
  await settleDetection(f.workflow);
  assert.equal(f.live().languageDetection.suggestedLanguage, undefined);
  const jobId = f.live().job.job_id;
  result = { state: 'suggested', language: 'ta' };
  await settleDetection(f.workflow);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.live().languageDetection.suggestedLanguage, 'ta');
  result = { state: 'monitoring' };
  await settleDetection(f.workflow);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.live().languageDetection.suggestedLanguage, undefined);
  result = { state: 'suggested', language: 'gu' };
  await settleDetection(f.workflow);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.live().languageDetection.suggestedLanguage, undefined, 'an uninstalled language has no alternate action');
  result = { state: 'stopped', language: 'ta' };
  await Promise.all([f.workflow.captureStopped(capture), f.workflow.captureStopped(capture)]);
  await settleDetection(f.workflow);
  assert.equal(f.stops.length, 1);
  assert.equal(f.live().languageDetection.finished, true);
  assert.equal(f.live().languageDetection.suggestedLanguage, 'ta');
  f.reload();
  await f.workflow.refreshAfterReload(null);
  assert.equal(f.count('start_local_transcription'), 1);
  assert.equal(f.live().job.job_id, jobId);
  assert.equal(f.live().preferences.languageMode, 'hinglish');
  const polls = f.count('get_background_language_detection');
  await f.workflow.tick();
  assert.equal(f.count('get_background_language_detection'), polls);
});

test('a saved-language override creates an alternate instead of overwriting the Hinglish transcript', async () => {
  const f = fixture({ preferences: { detectLanguage: true } });
  f.background(async () => ({ state: 'stopped', language: 'ta' }));
  await f.workflow.captureStarted(capture);
  const primary = f.live();
  await assert.rejects(f.workflow.createTranscriptVersion(capture.session_dir, primary.meetingId, 'ta', 'indicconformer-20'), /Finish the current/);
  await f.workflow.captureStopped(capture);
  f.status(primary, { state: 'complete', segments: [segment()] });
  await f.workflow.tick();
  const id = await f.workflow.createTranscriptVersion(capture.session_dir, primary.meetingId, 'ta', 'indicconformer-20', 'project-one');
  const alternate = f.workflow.state.runs.find(run => run.job?.job_id === id);
  assert.equal(alternate.primary, false);
  assert.equal(alternate.preferences.languageMode, 'ta');
  assert.equal(alternate.transcriptMeetingId, 'meeting-local-' + id);
  assert.equal(f.bindings.get(primary.meetingId), primary.job.job_id);
  const start = f.calls.filter(call => call.command === 'start_local_transcription').at(-1).args;
  assert.equal(start.projectId, 'project-one');
});

for (const [scenario, create] of [
  ['no installed Hinglish model', fixture],
  ['an unavailable Mac background detector', macFixture],
]) test(`Auto with ${scenario} joins duplicate detection calls`, async () => {
  const f = create();
  assert.equal(f.workflow.state.preferences.detectLanguage, undefined);
  f.workflow.setPreferences({ detectLanguage: true, languageMode: 'ja', trelisChunkProfile: 'trelis-5' });
  f.reload();
  if (create === macFixture) f.background(undefined);
  else f.withoutHinglish();
  assert.equal(f.workflow.state.preferences.detectLanguage, true);
  assert.equal(f.workflow.state.preferences.languageMode, 'ja');
  let resolveDetection;
  const pending = new Promise(resolve => { resolveDetection = resolve; });
  f.detect(() => pending);
  await Promise.all([f.workflow.captureStarted(capture), f.workflow.captureStarted(capture), f.workflow.tick()]);
  const run = f.runs()[0];
  assert.equal(run.languageDetection.state, 'detecting');
  assert.equal(f.count('detect_local_recording_language'), 1);
  assert.equal(f.count('start_local_transcription'), 0);
  assert.ok(run.meetingId, 'notes open while the asynchronous detector waits');

  f.workflow.setPreferences({ detectLanguage: false, languageMode: 'de' });
  resolveDetection({ state: 'detected', language: 'en' });
  await settleDetection(f.workflow);
  assert.equal(run.languageDetection.language, 'english');
  assert.equal(run.job.profile, 'trelis-auto');
  assert.equal(run.preferences.trelisChunkProfile, 'trelis-5');
  assert.equal(f.workflow.state.preferences.languageMode, 'de');
  assert.equal(f.calls.find(call => call.command === 'start_local_transcription').args.languageMode, 'english');
  await f.workflow.captureStopped(capture);
  f.reload();
  await f.workflow.refreshAfterReload(null);
  assert.equal(f.count('detect_local_recording_language'), 1);
  assert.equal(f.count('start_local_transcription'), 1);
});

test('Auto lets Finish save the note before detection resolves and routes Hindi and Indic explicitly', async () => {
  for (const [detected, language, profile] of [['hi', 'hindi', 'trelis-auto'], ['ta', 'ta', 'indicconformer-20']]) {
    const f = fixture({ preferences: { detectLanguage: true } });
    f.withoutHinglish();
    let resolveDetection;
    const pending = new Promise(resolve => { resolveDetection = resolve; });
    f.detect(() => pending);
    await f.workflow.captureStarted(capture);
    await Promise.all([f.workflow.captureStopped(capture), f.workflow.captureStopped(capture)]);
    assert.equal(f.stops.length, 1);
    assert.equal(f.runs()[0].recording, false);
    assert.equal(f.count('start_local_transcription'), 0);
    resolveDetection({ state: 'detected', language: detected });
    await settleDetection(f.workflow);
    const start = f.calls.find(call => call.command === 'start_local_transcription').args;
    assert.equal(start.profile, profile);
    assert.equal(start.languageMode, language);
    assert.equal(f.count('start_local_transcription'), 1);
  }
});

test('Auto rejoins a saved pending capture after reload and nominates the live Nemotron route', async () => {
  const pendingRun = { capture, meetingId: 'meeting-1', primary: true, recording: true, role: 'live-final',
    languageDetection: { state: 'detecting' }, preferences: readPreferences({ detectLanguage: true }) };
  const f = fixture({ preferences: { detectLanguage: true }, runs: [pendingRun], currentSession: capture.session_id });
  f.detect(async sessionDir => {
    assert.equal(sessionDir, capture.session_dir);
    return { state: 'detected', language: 'fr' };
  });
  await f.workflow.refreshAfterReload(capture);
  await settleDetection(f.workflow);
  assert.equal(f.count('detect_local_recording_language'), 1);
  assert.equal(f.count('start_local_transcription'), 1);
  assert.equal(f.live().job.profile, 'nemotron-20');
  assert.equal(f.live().preferences.languageMode, 'fr');
  assert.equal(f.live().meetingId, 'meeting-1');
});

test('Auto preserves an unresolved recording for one pinned recovery, without guessing or changing the default', async () => {
  for (const detection of [
    async () => ({ state: 'unresolved', reason: 'insufficient_speech' }),
    async () => ({ state: 'detected', language: 'af' }),
    async () => ({ state: 'detected', language: 'hinglish' }),
    async () => { throw Error('Detector executable could not run at C:\\private\\runtime'); },
  ]) {
    const f = fixture({ preferences: { detectLanguage: true, languageMode: 'ja' } });
    f.withoutHinglish();
    f.detect(detection);
    await f.workflow.captureStarted(capture);
    await f.workflow.captureStopped(capture);
    await settleDetection(f.workflow);
    f.reload();
    await f.workflow.refreshAfterReload(null);
    const run = f.runs()[0];
    assert.equal(run.languageDetection.state, 'unresolved');
    assert.doesNotMatch(run.languageDetection.reason, /private/);
    assert.equal(f.count('detect_local_recording_language'), 1);
    assert.equal(f.count('start_local_transcription'), 0);
    assert.ok(run.meetingId);
    await assert.rejects(f.workflow.chooseRecordingLanguage(run, 'bn'), /Bengali needs setup/);
    await f.workflow.chooseRecordingLanguage(run, 'hindi');
    assert.equal(run.languageDetection.state, 'manual');
    assert.equal(f.workflow.state.preferences.detectLanguage, true);
    assert.equal(f.workflow.state.preferences.languageMode, 'ja');
    assert.equal(f.calls.find(call => call.command === 'start_local_transcription').args.languageMode, 'hindi');
    assert.equal(f.count('start_local_transcription'), 1);
  }
});

test('Auto reports the detected language when its model is missing and keeps other sessions pinned', async () => {
  const f = fixture({ preferences: { detectLanguage: true } });
  f.withoutHinglish();
  f.detect(async () => ({ state: 'detected', language: 'bn' }));
  await f.workflow.captureStarted(capture);
  await f.workflow.captureStopped(capture);
  await settleDetection(f.workflow);
  assert.equal(f.runs()[0].languageDetection.suggestedLanguage, 'bn');
  assert.match(f.runs()[0].languageDetection.reason, /Bengali needs setup/);
  assert.equal(f.count('start_local_transcription'), 0);

  f.workflow.setPreferences({ languageMode: 'de' });
  await f.workflow.captureStarted(second);
  assert.equal(f.live(second).job.profile, 'nemotron-20');
  assert.equal(f.count('detect_local_recording_language'), 1);
  assert.equal(f.calls.find(call => call.command === 'start_local_transcription').args.languageMode, 'de');
});

test('Auto waits for saved-audio recovery after an interruption and discards the stale detector result', async () => {
  const f = fixture({ preferences: { detectLanguage: true } });
  f.withoutHinglish();
  let resolveOld;
  const firstDetection = new Promise(resolve => { resolveOld = resolve; });
  f.detect(() => firstDetection);
  await f.workflow.captureStarted(capture);
  await f.workflow.captureInterrupted(capture, 'test capture interruption');
  resolveOld({ state: 'detected', language: 'en' });
  await settleDetection(f.workflow);
  assert.equal(f.runs()[0].needsRecovery, true);
  assert.equal(f.runs()[0].languageDetection.state, 'detecting');
  assert.equal(f.count('start_local_transcription'), 0);

  f.detect(async () => ({ state: 'detected', language: 'de' }));
  await f.workflow.captureStopped(capture);
  await settleDetection(f.workflow);
  assert.equal(f.runs()[0].needsRecovery, false);
  assert.equal(f.count('detect_local_recording_language'), 2);
  assert.equal(f.count('start_local_transcription'), 1);
  assert.equal(f.calls.find(call => call.command === 'start_local_transcription').args.languageMode, 'de');
});

test('native capture recovery is required before Auto can retry detection or start transcription', async () => {
  const f = fixture({ preferences: { detectLanguage: true } });
  f.withoutHinglish();
  f.detect(async () => ({ state: 'unresolved', reason: 'capture_needs_recovery' }));
  await f.workflow.captureStopped(capture);
  await settleDetection(f.workflow);
  const run = f.runs()[0];
  assert.equal(run.needsRecovery, true);
  assert.match(run.error, /Saved audio recovery/);
  assert.equal(f.count('start_local_transcription'), 0);
  await assert.rejects(f.workflow.chooseRecordingLanguage(run, 'english'), /no longer waiting/);
  await f.workflow.tick();
  assert.equal(f.count('detect_local_recording_language'), 1);

  f.detect(async () => ({ state: 'detected', language: 'en' }));
  await f.workflow.captureStopped(capture);
  await settleDetection(f.workflow);
  assert.equal(f.count('detect_local_recording_language'), 2);
  assert.equal(f.count('start_local_transcription'), 1);
});
