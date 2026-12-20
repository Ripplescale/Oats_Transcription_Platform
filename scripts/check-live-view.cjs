// Run the production React panel inside WebKit or Edge, using only generated rows.
// This exercise runs in its own browser and omits Tauri, audio and the rest of the window.
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const assert = require("node:assert/strict");
const { createRequire } = require("node:module");
const { execFileSync } = require("node:child_process");
const project = path.resolve(__dirname, "../frontend");
const req = createRequire(path.join(project, "package.json"));
const ts = req("typescript");
const read = file => fs.readFileSync(file, "utf8");

function bundle() {
  const scripts = [];
  for (const name of ["react", "react-dom"]) {
    const dir = path.dirname(req.resolve(name + "/package.json"));
    scripts.push(read(path.join(dir, "umd", name + ".production.min.js")));
  }
  scripts.push("(() => { 'use strict';");
  scripts.push(String.raw`
    const preferences = { timing: "during-recording", profile: "nemotron-20", languageMode: "english", streaming: true };
    const job = { state: "running", live_engine: "zipformer", segments: [] };
    const run = { preferences, job, primary: true, role: "live-final", recording: true, capture: { session_id: "sample" } };
    const state = { preferences, runs: [run], currentSession: "sample" };
    const nothing = () => null;
    const modules = {
      react: React,
      "lucide-react": { AudioLines: nothing, Check: nothing, Mic: nothing, NotebookPen: nothing },
      "./rich-notes": { stableNotesValue: value => value },
      "@/hooks/usePermissionCheck": { usePermissionCheck: () => ({ isChecking: true }) },
      "@/components/PermissionWarning": { PermissionWarning: nothing },
      "@/components/RecordingLanguageStatus": { RecordingLanguageStatus: nothing },
      "@/components/TranscriptProcessingChecks": { TranscriptProcessingChecks: nothing },
      "@/contexts/DisplayModeContext": { useDisplayMode: () => ({ isDev: false }), useDisplayModeScroll: () => React.useRef(null) },
      "@/contexts/LocalWorkflowContext": { useLocalWorkflow: () => ({ state }) },
      "@/contexts/RecordingStateContext": { useRecordingState: () => ({ isRecording: run.recording, isPaused: false }) },
    };
    const load = name => {
      const key = name === "./local-transcription-languages" ? "@/lib/local-transcription-languages" : name;
      if (!modules[key]) throw Error("Missing test module " + key);
      return modules[key];
    };
  `);
  for (const file of ["lib/transcript-workspace.ts", "lib/local-transcription-languages.ts",
                      "lib/local-transcription-workflow.ts", "components/WindowSpeakers.tsx", "components/LiveTranscriptPanel.tsx"]) {
    const code = ts.transpileModule(read(path.join(project, "src", file)), { fileName: file, compilerOptions: {
      target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.React,
    } }).outputText;
    const name = JSON.stringify("@/" + file.replace(/\.tsx?$/, ""));
    scripts.push("(function(exports, require){\n" + code + "\n})(modules[" + name + "] = {}, load);");
  }
  scripts.push("(" + exercise.toString() + ")(state, run, job, modules['@/components/LiveTranscriptPanel'].LiveTranscriptPanel);})();");
  const css = ["xx.css", "user-mode.css"].map(f => read(path.join(project, "src/app", f))).join("\n");
  return '<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" ' +
    'content="default-src \'none\'; style-src \'unsafe-inline\'; script-src \'unsafe-inline\'"><style>' +
    css + '\n*{box-sizing:border-box} #mount{display:flex;width:800px;height:580px} ' +
    '.xx-live-panel{display:block;overflow:auto;font:15px/1.8 system-ui}.xx-transcript-message-meta{display:flex;gap:12px}</style>' +
    '<div id="mount"></div><pre id="out"></pre><script>' +
    'function done(v){const s=JSON.stringify(v);document.getElementById("out").textContent=s;' +
    'window.webkit?.messageHandlers?.result?.postMessage(s)}onerror=(msg,url,line)=>done({error:msg,line});\n' +
    scripts.join("\n;\n").replace(/<\/script/gi, "<\\/script") + "<\/script>";
}

// Layout is forced by reading height. Timings include React and layout, excluding GPU painting.
function exercise(state, run, job, Panel) {
  const mount = document.getElementById("mount");
  const root = ReactDOM.createRoot(mount);
  function row(i) {
    const start = Math.floor(i / 2) * 10 / 3;
    const slots = [i % 4 === 1 ? 1 : 2];
    return {
      id: "row-" + i, text: "This is one short sentence from our call, number " + i + ".",
      start_seconds: start, end_seconds: start + 3, source_track: i % 2 ? "system" : "microphone",
      ...(i % 2 ? { live_speakers: { slots, overlap: false, turns: [{ start, end: start + 3, slots }] } } : {}),
    };
  }
  const articles = () => [...mount.querySelectorAll("article")];
  const update = () => {
    const time = performance.now();
    ReactDOM.flushSync(() => root.render(React.createElement(Panel)));
    const panel = mount.querySelector("section");
    const height = panel.scrollHeight;
    if (height <= panel.clientHeight) throw Error("Expected scrollable text");
    return performance.now() - time;
  };
  const check = (ok, msg) => { if (!ok) throw Error(msg); };
  const summarize = times => {
    const order = times.sort((a,b) => a-b);
    const q = p => +order[Math.ceil(p * order.length) - 1].toFixed(2);
    return { samples: order.length, median_ms: q(.5), p95_ms: q(.95), worst_ms: q(1) };
  };
  function runUpdates(count, expanded) {
    const partial = [], fresh = [];
    for (let i = 0; i < 24; i++) {
      // A new progress packet only changes the draft. A full status read
      // reproduces the committed rows as fresh objects from the native layer.
      if (i % 2) job.segments = JSON.parse(JSON.stringify(job.segments));
      job.live_partials = [count, count + 1].map(n => ({
        ...row(n), text: "New words from track " + (n - count) + " update " + i, provisional: true,
      }));
      const ms = update();
      (i % 2 ? fresh : partial).push(ms);
      const list = articles();
      check(list.length === (expanded ? count + 2 : 100), "Number of visible rows changed");
      check(list.slice(-2).every((node, n) => node.dataset.sourceChannel === (n ? "system" : "microphone")
        && node.querySelector("p[dir]").textContent.endsWith("update " + i)), "A draft is missing");
      const panel = mount.querySelector("section");
      if (!expanded) check(panel.scrollHeight - panel.scrollTop - panel.clientHeight < 2, "Did not follow live text");
    }
    return { rows: articles().length, elements: mount.querySelectorAll("*").length,
      partial: summarize(partial), full: summarize(fresh) };
  }
  const result = {};
  for (const count of [120, 2160]) {
    job.segments = Array.from({ length: count }, (_, i) => row(i));
    delete job.live_partials;
    update();
    result[count === 120 ? "early" : "hour"] = runUpdates(count, false);
  }
  const panel = mount.querySelector("section");
  const move = pos => ReactDOM.flushSync(() => {
    panel.scrollTop = pos;
    panel.dispatchEvent(new Event("scroll"));
  });
  move(1300);
  const anchor = articles()[7];
  const y = () => anchor.getBoundingClientRect().top;
  const before = y();
  job.segments = [...job.segments, ...job.live_partials.map(r => ({ ...r, provisional: false }))];
  job.live_partials = [2162,2163].map(i => ({ ...row(i), provisional: true }));
  update();
  check(articles().length === 102 && anchor.isConnected && Math.abs(y() - before) < 2, "Reading position moved");
  move(panel.scrollHeight);
  update();
  check(articles().length === 100, "Did not resume following the end");
  const start = performance.now();
  ReactDOM.flushSync(() => mount.querySelector("button").click());
  result.expand_ms = +(performance.now() - start).toFixed(2);
  check(articles().length === 2164 && articles()[0].dataset.segmentId === "row-0", "Early words missing");
  result.expanded = runUpdates(2162, true);
  check(mount.querySelectorAll("article summary").length === 1082, "Speaker labels missing");
  result.labels = 1082;
  state.currentSession = run.capture.session_id = "another";
  job.segments = Array.from({ length: 120 }, (_, i) => row(i));
  delete job.live_partials;
  update();
  check(articles().length === 100 && articles().at(-1).dataset.segmentId === "row-119", "Session did not reset");
  result.followed = true;
  root.unmount();
  done(result);
}

function run() {
  if (process.env.RUNNER_ENVIRONMENT !== "github-hosted") throw Error("Use a disposable GitHub runner");
  const temp = fs.mkdtempSync(path.join(process.env.RUNNER_TEMP || os.tmpdir(), "oats-layout-"));
  const html = path.join(temp, "panel.html");
  fs.writeFileSync(html, bundle(), { flag: "wx" });
  const exec = (bin, args) => execFileSync(bin, args,
    { cwd: temp, timeout: 90000, windowsHide: true, encoding: "utf8", maxBuffer: 12 * 1024 * 1024 });
  let json, engine;
  if (process.platform === "darwin") {
    engine = "WKWebView";
    const reader = path.join(temp, "WebViewTest");
    exec("xcrun", ["swiftc", "-swift-version", "5", path.join(__dirname, "check-live-view.swift"), "-o", reader]);
    json = exec(reader, [html]);
  } else {
    assert.equal(process.platform, "win32");
    engine = "Edge";
    const edge = path.join(process.env["ProgramFiles(x86)"], "Microsoft/Edge/Application/msedge.exe");
    const dump = exec(edge, ["--headless", "--disable-gpu", "--no-first-run", "--disable-extensions",
      "--disable-background-networking", "--disable-component-update", "--no-default-browser-check",
      "--user-data-dir=" + path.join(temp, "test-profile"), "--window-size=900,760", "--dump-dom",
      require("node:url").pathToFileURL(html).href]);
    json = dump.match(/<pre id="out">([^<]*)<\/pre>/)?.[1];
    assert.ok(json, "Expected the transcript exercise result");
  }
  const data = JSON.parse(json);
  console.log("Panel layout", JSON.stringify({ platform: process.env.PLATFORM, engine, ...data }));
  assert.ok(!data.error, data.error);
  assert.ok(data.followed && data.early.rows === 100 && data.hour.rows === 100 && data.expanded.rows === 2164);
  assert.ok(data.hour.elements < data.expanded.elements / 10 && data.hour.full.samples === 12);
}
run();
