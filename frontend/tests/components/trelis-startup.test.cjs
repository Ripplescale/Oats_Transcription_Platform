const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const ts = require('typescript'), React = require('react');
const { create, act } = require('react-test-renderer');

async function render(t, invoke, userAgent = 'Windows NT 10.0') {
  const mocks = {
    '@tauri-apps/api/core': { invoke },
    '@/components/ui/switch': { Switch: props => React.createElement('button', props) },
  };
  const scope = { exports: {}, navigator: { userAgent }, require: name => mocks[name] ?? require(name) };
  vm.runInNewContext(ts.transpileModule(fs.readFileSync(path.join(__dirname, '../../src/components/TrelisStartup.tsx'), 'utf8'), {
    compilerOptions: { target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  }).outputText, scope);
  let view;
  await act(async () => { view = create(React.createElement(scope.exports.TrelisStartup)); });
  t.after(async () => { await act(async () => view.unmount()); });
  return view;
}

test('background preload explains when it runs and keeps the last saved value after an error', async t => {
  const calls = [];
  const view = await render(t, async (name, args) => {
    calls.push([name, args?.enabled]);
    if (args?.enabled === false) throw Error('Could not change startup');
    return { supported: true, enabled: args?.enabled ?? false };
  });
  const toggle = () => view.root.findByType('button').props;
  assert.equal(view.root.findByProps({ htmlFor: toggle().id }).children[0], 'Keep Trelis ready in the background');
  const detail = view.root.findByProps({ id: toggle()['aria-describedby'] }).children[0];
  assert.match(detail, /Windows sign-in.*after meetings.*quit Oats/);
  assert.match(detail, /GPU memory without opening an Oats window or recording audio/);
  assert.match(detail, /Turn this off to stop background starts/);
  assert.deepEqual(calls, [['get_trelis_startup', undefined]]);
  assert.equal(toggle().checked, false);
  await act(() => toggle().onCheckedChange(true));
  assert.equal(toggle().checked, true);
  await act(() => toggle().onCheckedChange(false));
  assert.equal(toggle().checked, true);
  assert.equal(toggle().disabled, false);
  assert.match(view.root.findByProps({ role: 'alert' }).children[0], /Could not change startup/);
  assert.deepEqual(calls.slice(1), [['set_trelis_startup', true], ['set_trelis_startup', false]]);
});

test('a previously enabled setting can be turned off even if the GPU is now unsupported', async t => {
  const view = await render(t, async (_, args) => ({ enabled: args?.enabled ?? true, supported: false }));
  const toggle = () => view.root.findByType('button').props;
  assert.equal(toggle().disabled, false);
  await act(() => toggle().onCheckedChange(false));
  assert.equal(toggle().checked, false);
  assert.equal(toggle().disabled, true);
});

test('startup errors are visible on Windows only', async t => {
  const failed = async () => { throw Error('Startup unavailable'); };
  const view = await render(t, failed);
  assert.match(view.root.findByProps({ role: 'alert' }).children[0], /Startup unavailable/);
  assert.equal((await render(t, failed, 'Linux')).toJSON(), null);
});
