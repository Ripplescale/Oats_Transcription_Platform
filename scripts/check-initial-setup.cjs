// Render only the local onboarding components with stubbed native commands.
// Run on a disposable CI desktop. No microphone, app profile or installation.
const fs = require('node:fs');
const {execFileSync} = require('node:child_process');
if (process.env.RUNNER_ENVIRONMENT !== 'github-hosted') throw Error('Use the disposable layout check');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const {createRequire} = require('node:module');
const root = path.resolve('frontend');
const core = createRequire(path.join(root,'package.json'));
const ts = core('typescript'), React = core('react');
const {act, create} = core('react-test-renderer');
const {renderToStaticMarkup} = core('react-dom/server');
const read = name => fs.readFileSync(path.resolve(root, name),'utf8');
const src = name => read('src/'+name);
async function styles(){
  const tw = core('tailwindcss'), postcss = core('postcss');
  const config = core('./tailwind.config.js');
  const files = ['components/Brand.tsx','components/MacSpeechSetup.tsx','components/onboarding/LocalSetup.tsx','components/ui/button.tsx','app/layout.tsx'];
  const content = files.map(name=>({raw:src(name),extension:'tsx'}));
  const css = ['globals.css','xx.css','workspace-shell.css','user-mode.css'].map(name=>src('app/'+name)).join('\n');
  return (await postcss([tw({...config,content})]).process(css,{from:undefined})).css;
}
async function exercise(mac) {
  let ready=!mac, completed=0, installed=0, opened=0, renderer;
  const mocks = {
    '@/contexts/OnboardingContext':{ useOnboarding:()=>({databaseExists:true, completeOnboarding:async()=>{completed++}}) },
    '@tauri-apps/api/core': { invoke:async(command,args)=>{
      if(command==='get_local_stt_profiles') return ['trelis-20','nemotron-20','indicconformer-20'].map(id=>{
        const english=id==='nemotron-20' && ready;
        return {id,chunk_seconds:20,available:english,preview_english:english,
                streaming_language_modes:english?['english']:[],available_language_modes:[],language_modes:['english','hindi'],
                reason:'Additional models and language packs can be installed from the transcription settings.'};
      });
      if(command==='mac_setup_status' && mac)return {running:false,ready:false,english_ready:ready,can_install_english:!ready,multilingual:false,error:null};
      if(command==='install_mac_speech' && mac){
        assert.equal(args.englishOnly,true); assert.equal(args.multilingual,false);ready=true;installed++;return;
      }
      throw new Error('Unexpected native request '+command);
    }}
  };
  function component(name,source=src(name)){
    const context = {exports:{},require:k=>mocks[k]??core(k), window:Object.assign(new EventTarget(),{setTimeout,clearTimeout}), Event,
      process:{env:{NEXT_PUBLIC_OATS_MAC:mac?'1':'',NEXT_PUBLIC_OATS_LIVE_PREVIEW:'1'}}, console};
    const result = ts.transpileModule(source,{fileName:name,reportDiagnostics:true,compilerOptions:{
      target:ts.ScriptTarget.ES2020,module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.ReactJSX}});
    assert.equal(result.diagnostics.length,0);
    vm.runInNewContext(result.outputText,context,{filename:name});
    return context.exports;
  }
  const logic=src('lib/local-transcription-workflow.ts').match(/export function englishCallsOnly[^]*?\n}/)[0];
  mocks['@/lib/local-transcription-workflow']=component('selector.ts',logic);
  for(const name of ['lib/utils.ts','lib/local-transcription-languages.ts','components/ui/button.tsx','components/Brand.tsx','components/MacSpeechSetup.tsx']){
    mocks['@/'+name.replace(/\.tsx?$/,'')]=component(name);
  }
  const card=component('components/onboarding/LocalSetup.tsx').LocalSetup;
  await act(async()=>{renderer=create(React.createElement(card,{onComplete:()=>{opened++;}}))});
  function rebuild(t){
    if(!t||typeof t==='string')return t;
    const props=Object.fromEntries(Object.entries(t.props).filter(([k,v])=>typeof v!=='function'));
    if(t.type==='img')props.src='data:image/png;base64,'+fs.readFileSync(path.join(root,'public/oats-buddy.png')).toString('base64');
    return React.createElement(t.type,props,...(t.children||[]).map(rebuild));
  }
  function snapshot(){return renderToStaticMarkup(rebuild(renderer.toJSON()))}
  const frame=snapshot();
  const button=label=>renderer.root.findAllByType('button').find(btn=>btn.children.join('')===label);
  if(mac) {
    assert.ok(button('Set up English calls'));
    await act(async()=>{await button('Set up English calls').props.onClick()});
    assert.equal(installed,1); assert.equal(button('Set up English calls'),undefined);
  }else assert.doesNotMatch(frame,/Set up English calls/);
  const after=snapshot();
  assert.match(after,/English calls · Ready/);
  assert.equal(button('Open workspace').props.disabled,false);
  await act(async()=>{await button('Open workspace').props.onClick()});
  assert.equal(completed,1); assert.equal(opened,1);
  await act(async()=>renderer.unmount());
  return [frame,after];
}
(async()=>{
  const css=await styles();
  const [first,second]=await exercise(true);
  const [windows]=await exercise(false);
  const head='<!doctype html><html><head><meta charset="utf-8"><style>'+css+'</style></head><body class="font-sans antialiased" style="--font-source-sans-3: Segoe UI, Arial,sans-serif">';
  const measure = (pages, nativeSize) => {
    const out=[];
    for (const [phase,page] of Object.entries(pages)) {
      for(const [w,h] of (nativeSize ? [nativeSize] : [[600,560],[680,820]])) {
        let frame, d;
        if(nativeSize) {
          // WKWebView can defer the first layout of a dynamic iframe.
          // Measure the app's actual top-level viewport instead.
          d=document;
          d.body.innerHTML=page;
        } else {
          frame=document.createElement('iframe');
          frame.style.cssText='display:block;border:0;width:'+w+'px;height:'+h+'px';
          document.body.appendChild(frame);
          d=frame.contentDocument;
          d.open();d.write(page);d.close();
        }
        const container=d.querySelector('[data-oats-setup]');
        const buttons=[...d.querySelectorAll('button')];
        const workspace=buttons.find(b=>b.textContent.includes('Open workspace'));
        const exposed=b=>{
          let box=b.getBoundingClientRect();
          container.scrollTop+=box.top+box.height/2-h/2;
          box=b.getBoundingClientRect();
          return box.top>=0 && box.bottom<=h+.5 && box.left>=0 && box.right<=w+.5 &&
            box.width>0 && box.height>0 && b.contains(d.elementFromPoint(box.left+box.width/2,box.top+box.height/2));
        };
        const reachable=buttons.filter(exposed).length;
        container.scrollTop=container.scrollHeight;
        out.push({phase,w,h,content:container.scrollHeight,viewport:container.clientHeight,
          horizontal:container.scrollWidth-container.clientWidth,scroll:container.scrollTop,
          workspace:!!workspace && !workspace.disabled && exposed(workspace),actions:buttons.length,reachable});
        frame?.remove();
      }
    }
    return out;
  };
  const mac = process.platform==='darwin';
  const pages=Object.fromEntries(Object.entries({first,second,windows}).map(([k,body])=>[k,mac?body:head+body+'</body></html>']));
  const dir=fs.mkdtempSync(path.join(process.env.RUNNER_TEMP,'initial-layout-'));
  const filename=path.join(dir,'test.html');
  const payload=JSON.stringify(pages).replace(/</g,'\\u003c');
  const html=(size=null)=>(mac?head:'<!doctype html><html><body style="margin:0"><pre id="result"></pre>')+
    '<script>function run(){let result;try{result=JSON.stringify(('+measure.toString()+')('+payload+','+JSON.stringify(size)+'))}catch(e){result=String(e)}'+
    'if(window.webkit?.messageHandlers?.result){window.webkit.messageHandlers.result.postMessage(result)}else{document.getElementById("result").textContent=result}}'+
    (mac?'window.addEventListener("load",()=>setTimeout(run,100));':'run();')+
    '</script></body></html>';
  let data;
  if(mac) {
    const rows=[];
    for(const [label,dimensions] of [['minimum',[600,560]],['default',[680,820]]]){
      fs.writeFileSync(filename,html(dimensions));
      const result=execFileSync('swift',[path.join(__dirname,'check-live-view.swift'),filename,label],{encoding:'utf8',timeout:120000}).trim();
      console.log('Native setup window',label,result.slice(0,1000));
      rows.push(...JSON.parse(result));
    }
    data=JSON.stringify(rows);
  }else{
    fs.writeFileSync(filename,html());
    const exe=['ProgramFiles(x86)','ProgramFiles'].map(k=>path.join(process.env[k],'Microsoft/Edge/Application/msedge.exe')).find(p=>fs.existsSync(p));
    assert.ok(exe);
    const dump=execFileSync(exe,['--headless','--disable-gpu','--disable-sync','--no-first-run','--disable-background-networking',
      '--window-size=920,910','--user-data-dir='+path.join(dir,'edge'),'--dump-dom',require('node:url').pathToFileURL(filename).href],
      {encoding:'utf8',windowsHide:true,timeout:90000,maxBuffer:8*1024*1024});
    data=dump.match(/<pre id="result">([^<]+)<\/pre>/)?.[1];
  }
  console.log('Initial layout',data?.slice(0,2000));
  const results=JSON.parse(data);
  assert.equal(results.length,6);
  for(const row of results){
    assert.equal(row.h,row.viewport);
    assert.equal(row.horizontal,0);
    assert.ok(row.workspace && row.actions>=2 && row.actions===row.reachable,JSON.stringify(row));
  }
})().catch(err=>{console.error(err);process.exitCode=1});
