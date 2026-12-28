const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const ts = require('typescript'), React = require('react');
const { create, act } = require('react-test-renderer');

async function settings(t, initial, mac = true) {
  let status = initial;
  const calls = [], events = [];
  const host = {
    addEventListener() {}, removeEventListener() {}, clearTimeout() {},
    setTimeout(callback, ms) { assert.equal(ms, 3000); this.check = callback; },
    dispatchEvent(event) { events.push(event.type); },
  };
  const mocks = {
    '@tauri-apps/api/core': { invoke: async (name, args) => {
      calls.push([name, args && { ...args }]);
      if (name === 'mac_setup_status') return status;
      if (name === 'get_trelis_startup') return {
        enabled: false, supported: status.ready && !status.can_upgrade_trelis,
        platform: mac ? 'macos' : 'windows',
      };
      if (name !== 'install_mac_speech') throw Error(name);
      status = { ...status, ready: !args.englishOnly, multilingual: args.multilingual, can_upgrade_trelis: false };
    } },
    '@/components/ui/button': { Button: 'button' },
    '@/components/ui/switch': { Switch: 'button' },
    '@/components/ui/tabs': { Tabs: 'div', TabsList: 'div', TabsTrigger: 'div',
      TabsContent: ({ value, children }) => value === 'transcription' ? children : null },
    'lucide-react': { Settings2: 'i', Mic: 'i', AudioLines: 'i', ArrowUpRight: 'i', Keyboard: 'i' },
  };
  for (const name of ['PreferenceSettings', 'RecordingSettings', 'LocalTranscriptionPanel', 'DisplayModeControl', 'DictationSettings']) {
    mocks['@/components/' + name] = { [name]: () => null };
  }
  function load(file) {
    const code = fs.readFileSync(path.join(__dirname, '../../src', file), 'utf8');
    const scope = { exports: {}, window: host, Event, navigator: { userAgent: mac ? 'Macintosh' : 'Windows' },
      process: { env: { NEXT_PUBLIC_OATS_MAC: mac ? '1' : '0' } }, require: name => mocks[name] ?? require(name) };
    vm.runInNewContext(ts.transpileModule(code, {
      compilerOptions: { target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
    }).outputText, scope);
    return scope.exports;
  }
  for (const name of ['MacSpeechSetup', 'TrelisStartup']) mocks['@/components/' + name] = load('components/' + name + '.tsx');
  const Settings = load('app/settings/page.tsx').default;
  let view;
  await act(async () => { view = create(React.createElement(Settings)); });
  t.after(() => act(async () => view.unmount()));
  const buttons = () => view.root.findAllByType('button');
  const button = label => buttons().find(node => node.children[0] === label);
  return { calls, events, button, toggle: () => buttons().find(node => node.props.id === 'trelis-startup').props,
    click: label => act(async () => { button(label).props.onClick(); }),
    finish: next => act(async () => { status = next; await host.check(); }) };
}

test('existing CPU installs can upgrade Trelis without changing language packs or enabling startup', async t => {
  for (const multilingual of [false, true]) {
    const ui = await settings(t, { ready: true, can_upgrade_trelis: true, multilingual });
    const label = 'Update Trelis for Apple silicon';
    assert.equal(ui.toggle().disabled, true);
    await ui.click(label);
    assert.deepEqual(ui.calls.filter(([name]) => name === 'install_mac_speech'),
      [['install_mac_speech', { englishOnly: false, multilingual }]]);
    assert.deepEqual(ui.events, ['oats-speech-ready']);
    assert.equal(ui.button(label), undefined);
    assert.equal(ui.toggle().disabled, false);
    assert.equal(ui.toggle().checked, false);
    assert.ok(!ui.calls.some(([name]) => name === 'set_trelis_startup'));
  }
});

test('returning to Settings during setup refreshes startup availability when setup finishes', async t => {
  const ui = await settings(t, { ready: false, running: true });
  assert.equal(ui.toggle().disabled, true);
  await ui.finish({ ready: true, running: false });
  assert.equal(ui.toggle().disabled, false);
  assert.deepEqual(ui.events, ['oats-speech-ready']);
});

test('English-only Macs can still download full setup and Windows never invokes Mac setup', async t => {
  const ui = await settings(t, { ready: false, english_ready: true });
  await ui.click('Download full speech setup');
  assert.equal(ui.toggle().disabled, false);
  await ui.click('Install 21 more languages');
  assert.deepEqual(ui.calls.filter(([name]) => name === 'install_mac_speech').map(([, args]) => args),
    [{ englishOnly: false, multilingual: false }, { englishOnly: false, multilingual: true }]);
  const windows = await settings(t, { ready: true }, false);
  assert.deepEqual(windows.calls, [['get_trelis_startup', undefined]]);
});
