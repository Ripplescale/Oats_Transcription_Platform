const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const ts = require('typescript');
const React = require('react');
const { act, create } = require('react-test-renderer');

function fixture(macBuild, folder) {
  const calls = [];
  const selected = [];
  const mocks = {
    '@/components/MacSpeechSetup': { macBuild },
    '@/components/MeetingDetectionSettings': { MeetingDetectionSettings: () => null },
    '@/contexts/RecordingStateContext': { useRecordingState: () => ({ isRecording: false }) },
    '@/contexts/ConfigContext': { useConfig: () => ({ setSelectedDevices: value => selected.push(value) }) },
    '@/lib/local-workflow': { LOCAL_TRANSCRIPT_ONLY: true },
    '@/lib/analytics': { default: { track: async () => {} } },
    '@/hooks/usePlatform': { useIsLinux: () => false },
    '@/components/ui/alert': { Alert: 'div', AlertTitle: 'div', AlertDescription: 'div' },
    '@/components/ui/switch': { Switch: 'switch' },
    '@/components/ui/label': { Label: 'label' },
    '@/components/ui/select': { Select: 'picker', SelectTrigger: 'button', SelectValue: 'span', SelectContent: 'div', SelectItem: 'span' },
    './AudioLevelMeter': {},
    './AudioBackendSelector': { AudioBackendSelector: 'backend' },
    'lucide-react': { Mic: 'i', RefreshCw: 'i', Speaker: 'i', AlertTriangle: 'i' },
    sonner: { toast: { success() {}, error() {} } },
    '@tauri-apps/api/event': { listen: async () => () => {} },
    '@tauri-apps/plugin-store': { Store: { load: async () => ({ get: async () => true }) } },
    '@tauri-apps/api/core': { invoke: async (command, args) => {
      calls.push({ command, args });
      if (command === 'get_recording_preferences') return {
        save_folder: 'stale-folder', auto_save: true, file_format: 'mp4',
        preferred_mic_device: null, preferred_system_device: macBuild ? 'Disconnected (output)' : 'Headset (output)',
      };
      if (command === 'get_default_recordings_folder_path') {
        if (!folder) throw new Error('No active folder');
        return folder;
      }
      if (command === 'get_audio_devices') return [
        { name: 'Desk mic', device_type: 'Input' }, { name: 'Headset', device_type: 'Output' },
      ];
    } },
  };
  function load(name) {
    const source = fs.readFileSync(path.resolve(__dirname, '../../src/components', name + '.tsx'), 'utf8');
    const scope = { exports: {}, require: key => mocks[key] ?? require(key), console: { log() {}, warn() {}, error() {} } };
    vm.runInNewContext(ts.transpileModule(source, { compilerOptions: {
      module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX,
    }}).outputText, scope);
    return scope.exports;
  }
  mocks['@/components/DeviceSelection'] = load('DeviceSelection');
  return { calls, selected, ...load('RecordingSettings'), ...load('PermissionWarning') };
}

for (const mac of [true, false]) {
  test((mac ? 'Mac' : 'Windows') + ' shows the active workspace and only supported audio choices', async () => {
    const folder = mac ? '/example/workspace/recordings' : 'C:/example/OatsEnglishPreview/recordings';
    const f = fixture(mac, folder);
    let view;
    await act(async () => { view = create(React.createElement(f.RecordingSettings)); });
    const text = JSON.stringify(view.toJSON());
    assert.ok(text.includes(folder));
    assert.doesNotMatch(text, /stale-folder|Test Mic|%LOCALAPPDATA%/);
    assert.equal(f.selected.length, 0);
    const pickers = view.root.findAllByType('picker');
    assert.equal(pickers.length, mac ? 1 : 2);
    assert.equal(view.root.findAllByType('backend').length, mac ? 0 : 1);
    if (mac) assert.match(text, /other apps and notifications/);
    else assert.equal(pickers[1].props.value, 'Headset (output)');
    await act(async () => { pickers[0].props.onValueChange('Desk mic (input)'); });
    const saved = f.calls.find(item => item.command === 'set_recording_preferences').args.preferences;
    assert.equal(saved.preferred_mic_device, 'Desk mic (input)');
    assert.equal(saved.preferred_system_device, mac ? null : 'Headset (output)');
    assert.equal(f.selected[0].systemDevice, saved.preferred_system_device);
    await act(async () => view.unmount());
  });
}

test('An unavailable workspace never displays a stale save folder', async () => {
  const f = fixture(true);
  let view;
  await act(async () => { view = create(React.createElement(f.RecordingSettings)); });
  assert.doesNotMatch(JSON.stringify(view.toJSON()), /stale-folder|%LOCALAPPDATA%/);
  assert.ok(view.root.findByProps({ id: 'mic-selection' }));
  await act(async () => view.unmount());
});

test('Mac audio guidance links to the two system settings panes without a virtual device', async () => {
  const f = fixture(true);
  let view;
  await act(async () => { view = create(React.createElement(f.PermissionWarning, {
    hasMicrophone: false, hasSystemAudio: false, onRecheck() {},
  })); });
  const text = JSON.stringify(view.toJSON());
  assert.match(text, /Screen & System Audio Recording/);
  assert.doesNotMatch(text, /BlackHole|virtual audio device/);
  for (const button of view.root.findAllByType('button').filter(b => b.children.some(child => typeof child === 'string' && child.startsWith('Open ')))) {
    await act(() => button.props.onClick());
  }
  assert.deepEqual(f.calls.filter(c => c.command === 'open_system_settings').map(c => c.args.preferencePane),
    ['Privacy_Microphone', 'Privacy_ScreenCapture']);
  await act(async () => view.unmount());
});
