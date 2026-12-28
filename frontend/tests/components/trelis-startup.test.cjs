const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const ts = require('typescript'), React = require('react');
const { create, act } = require('react-test-renderer');

async function render(t, invoke, userAgent = 'Windows NT 10.0', macWindow) {
  const mocks = {
    '@tauri-apps/api/core': { invoke },
    '@/components/ui/switch': { Switch: props => React.createElement('button', props) },
  };
  const scope = { exports: {}, navigator: { userAgent }, window: macWindow,
    process: { env: { NEXT_PUBLIC_OATS_MAC: macWindow ? '1' : '0' } },
    require: name => mocks[name] ?? require(name) };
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

test('Windows startup errors are visible and the control is hidden on unsupported hosts', async t => {
  const failed = async () => { throw Error('Startup unavailable'); };
  const view = await render(t, failed);
  assert.match(view.root.findByProps({ role: 'alert' }).children[0], /Startup unavailable/);
  assert.equal((await render(t, failed, 'Linux')).toJSON(), null);
});

function macWindow() {
  let id = 0;
  const listeners = new Map(), timers = new Map();
  return {
    timers, listeners,
    addEventListener: (name, handler) => listeners.set(name, handler),
    removeEventListener: (name, handler) => {
      if (listeners.get(name) === handler) listeners.delete(name);
    },
    setTimeout: (handler, ms) => {
      assert.equal(ms, 5000);
      timers.set(++id, handler);
      return id;
    },
    clearTimeout: key => timers.delete(key),
    poll: () => {
      assert.equal(timers.size, 1);
      const [key, handler] = timers.entries().next().value;
      timers.delete(key);
      return handler();
    },
  };
}

const macStatus = { platform: 'macos', enabled: false, supported: true, needsApproval: false,
  ready: false, busy: false, missingApp: false };
const toggleOf = view => view.root.findAllByType('button').find(node => node.props.id === 'trelis-startup').props;
const detailOf = view => view.root.findByProps({ id: 'trelis-startup-detail' }).children.join('');
const statusOf = view => view.root.findByProps({ role: 'status' }).children.join('');

test('a foreground first meeting never advertises login startup or a persistent model', async t => {
  const host = macWindow();
  let status = { ...macStatus, inApp: 'loading' };
  const view = await render(t, async () => status, 'Macintosh', host);
  assert.equal(toggleOf(view).checked, false);
  assert.match(statusOf(view), /Preparing Trelis for the first meeting/);
  status = { ...macStatus, inApp: 'ready' };
  await act(host.poll);
  assert.match(statusOf(view), /ready.*while Oats is open/);
  assert.equal(toggleOf(view).checked, false);
  status = macStatus;
  await act(host.poll);
  assert.equal(host.timers.size, 0);
  assert.equal(view.root.findAllByProps({ role: 'status' }).length, 0);
});

test('Mac startup is opt-in, opens Login Items on request, and refreshes pending and active status', async t => {
  const host = macWindow(), calls = [];
  let status = macStatus;
  const view = await render(t, async (name, args) => {
    calls.push([name, args?.enabled]);
    if (name === 'set_trelis_startup') status = args.enabled ? { ...macStatus, needsApproval: true } : macStatus;
    return status;
  }, 'Macintosh', host);
  assert.deepEqual(calls, [['get_trelis_startup', undefined]]);
  assert.equal(toggleOf(view).checked, false);
  assert.equal(host.timers.size, 0);
  assert.match(detailOf(view), /sign in.*quit Oats.*memory.*without.*recording audio/);
  await act(() => toggleOf(view).onCheckedChange(true));
  assert.equal(toggleOf(view).checked, true);
  assert.match(statusOf(view), /Allow Oats.*Login Items/);
  assert.equal(host.timers.size, 1);
  const open = view.root.findAllByType('button').find(node => node.children[0] === 'Open Login Items');
  assert.ok(open);
  await act(() => open.props.onClick());
  assert.deepEqual(calls.at(-1), ['open_trelis_login_items', undefined]);
  status = { ...macStatus, enabled: true };
  await act(() => host.listeners.get('focus')());
  assert.match(statusOf(view), /Preparing/);
  assert.equal(view.root.findAllByType('button').length, 1);
  status = { ...macStatus, enabled: true, waitingForHelper: true };
  await act(() => host.poll());
  assert.match(statusOf(view), /Waiting.*still start a meeting/);
  status = { ...macStatus, enabled: true, paused: true };
  await act(() => host.poll());
  assert.match(statusOf(view), /paused.*still start a meeting/);
  status = { ...macStatus, enabled: true, ready: true };
  await act(() => host.poll());
  assert.match(statusOf(view), /ready for your next meeting/);
  status = { ...status, busy: true };
  await act(() => host.poll());
  assert.match(statusOf(view), /in use/);
  await act(() => toggleOf(view).onCheckedChange(false));
  assert.equal(toggleOf(view).checked, false);
  assert.equal(host.timers.size, 0);
  assert.deepEqual(calls.filter(([name]) => name === 'set_trelis_startup'),
    [['set_trelis_startup', true], ['set_trelis_startup', false]]);
});

test('Mac startup explains installation and speech prerequisites and lets users disable an old preference', async t => {
  const host = macWindow();
  let status = { ...macStatus, missingApp: true };
  const view = await render(t, async (_, args) => ({ ...status, enabled: args?.enabled ?? status.enabled }), 'Macintosh', host);
  assert.match(detailOf(view), /Install Oats in Applications/);
  assert.equal(toggleOf(view).disabled, true);
  status = { ...macStatus, supported: false };
  await act(() => host.listeners.get('focus')());
  assert.match(detailOf(view), /Apple silicon.*multilingual Trelis/);
  assert.equal(toggleOf(view).disabled, true);
  status = { ...status, enabled: true };
  await act(() => host.listeners.get('focus')());
  assert.equal(toggleOf(view).disabled, false);
  await act(() => toggleOf(view).onCheckedChange(false));
  assert.equal(toggleOf(view).disabled, true);
});

test('Intel Macs receiving the generic unsupported response show Mac prerequisites', async t => {
  const view = await render(t, async () => ({ supported: false, enabled: false }), 'Macintosh', macWindow());
  assert.match(detailOf(view), /Apple silicon.*multilingual Trelis/);
  assert.doesNotMatch(detailOf(view), /Windows|GPU/);
  assert.equal(toggleOf(view).disabled, true);
});

test('late Mac reads cannot undo an explicit opt-out or schedule new polls after unmount', async t => {
  const host = macWindow();
  const active = { ...macStatus, enabled: true, ready: true };
  let resolveRead, block = false;
  const view = await render(t, (name, args) => {
    if (name === 'set_trelis_startup') return { ...active, enabled: args.enabled };
    return block ? new Promise(resolve => { resolveRead = resolve; }) : active;
  }, 'Macintosh', host);
  block = true;
  const stale = host.poll();
  await act(() => toggleOf(view).onCheckedChange(false));
  await act(async () => { resolveRead(active); await stale; });
  assert.equal(toggleOf(view).checked, false);
  assert.equal(host.timers.size, 0);
  await act(() => toggleOf(view).onCheckedChange(true));
  const late = host.poll();
  await act(async () => view.unmount());
  resolveRead(active);
  await late;
  assert.equal(host.listeners.size, 0);
  assert.equal(host.timers.size, 0);
});
