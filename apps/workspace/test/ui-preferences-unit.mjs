// Exercise the real client queue with controlled transport timing, no server.
import assert from 'node:assert/strict';
import { build } from 'esbuild';
import vm from 'node:vm';
import { readFileSync } from 'node:fs';
import ts from 'typescript';
import { fileURLToPath } from 'node:url';
const bundled = await build({stdin:{contents:'export * from "./src/uiPreferences"; export * from "./src/themes"; export { copyToClipboardResult } from "./src/clipboard";',resolveDir:fileURLToPath(new URL('../',import.meta.url))},bundle:true,write:false,format:'iife',globalName:'Preferences',platform:'browser'});
const defaults={theme:'system',sidebar_width:208,server_nav_collapsed:true,health_auto_production:-1,health_auto_development:-1,inspector_width:340,explain_format:'table',files_show_hidden:false,hide_secret_parameter_values:true,files_transfers_open:true,diagram_zoom_speed:100,ui_font:'system',ui_text_size:13,code_font:'system',code_text_size:13,galera_host_commands:'show'};
function harness(timers = {setTimeout,clearTimeout}, options = {}) {
  const requests=[],style={},storage=options.storage ?? new Map([['myflames.inspector.width','420'],['myflames.editor.explainFormat','json'],['myflames.files.showHidden','1'],['myflames.files.transfersOpen','0'],['myflames.serverNavCollapsed','false'],['myflames.health.auto.production','30'],['myflames.health.auto.development','0']]);
  if (options.pending) storage.set('myflames.parameterPrivacyPendingHide', '1');
  const events = new Map();
  const localStorage = {
    getItem(key) { if (options.throwStorage) throw Error('storage blocked'); return storage.get(key) ?? null; },
    setItem(key, value) { if (options.throwStorage) throw Error('storage blocked'); storage.set(key, value); },
    removeItem(key) { if (options.throwStorage) throw Error('storage blocked'); storage.delete(key); },
  };
  const sandbox={console,...timers,URLSearchParams,AbortController,window:{location:{hash:'',pathname:'/',search:''},history:{replaceState(){}},localStorage,...(options.noEvents ? {} : {addEventListener:(type,listener)=>events.set(type,listener)})},document:{documentElement:{dataset:{theme:'dark'},style:{setProperty:(k,v)=>style[k]=v}}}};
  sandbox.localStorage=sandbox.window.localStorage;
  sandbox.fetch=async (url,options)=>{
    if (url==='/api/auth/session') return {ok:true,json:async()=>({token:'test-token'})};
    assert.equal(url,'/api/settings/ui');
    return new Promise(resolve=>requests.push({body:JSON.parse(options.body),reply:(preferences,ok=true)=>resolve({ok,status:ok?200:500,json:async()=>ok?{preferences}:{error:'failed'}})}));
  };
  vm.runInNewContext(bundled.outputFiles[0].text,sandbox);
  return {sandbox,store:sandbox.Preferences,requests,style,storage,root:sandbox.document.documentElement, storageEvent:event=>events.get("storage")?.(event)};
}
const tick=()=>new Promise(resolve=>setImmediate(resolve));
{
  let timeout,delay,cleared,done=false;
  const {store,requests,style,root}=harness({setTimeout:(fn,ms)=>{timeout=fn;delay=ms;return 1;},clearTimeout:id=>{cleared=id;}});
  const wait=store.loadUiPreferencesWithin().then(()=>{done=true;});
  await tick();
  assert.equal(delay,1500,'startup waits at most 1.5 seconds');
  assert.equal(done,false,'startup waits for preferences before the deadline');
  timeout(); await tick();
  assert.equal(done,true,'a stalled read cannot block the first render');
  await wait;
  assert.equal(cleared,1,'the bounded wait clears its timer');
  assert.equal(store.currentUiPreferences().inspector_width,420,'timeout keeps the current values');
  assert.equal(root.dataset.theme,'dark','timeout keeps the injected theme');
  let published;
  const stop=store.subscribeUiPreferences(value=>{published=value;});
  const late=store.loadUiPreferences();
  assert.equal(requests.length,1,'timeout does not cancel or duplicate the pending read');
  const answer={...defaults,theme:'nord',sidebar_width:280,inspector_width:500,explain_format:'tree',files_show_hidden:true,files_transfers_open:false,server_nav_collapsed:false,health_auto_production:60,health_auto_development:10};
  requests.shift().reply(answer); await late;
  assert.deepEqual(JSON.parse(JSON.stringify(published)),answer,'a listener mounted after timeout receives all late preferences');
  assert.equal(style['--sidebar-w'],'280px','late read updates the sidebar width');
  assert.equal(root.dataset.theme,'nord','the existing theme listener paints the late theme');
  stop();
}
{
  for (const ok of [true,false]) {
    let delay,cleared;
    const {store,requests}=harness({setTimeout:(_,ms)=>{delay=ms;return 2;},clearTimeout:id=>{cleared=id;}});
    const wait=store.loadUiPreferencesWithin(25);
    const checked=ok ? wait : assert.rejects(wait);
    await tick(); requests.shift().reply(defaults,ok); await checked;
    assert.equal(delay,25,'callers may choose a shorter deadline');
    assert.equal(cleared,2,'a prompt answer or error clears the timer');
    if (ok) assert.equal(store.currentUiPreferences().theme,'system','prompt reads apply before startup continues');
  }
}
console.log('UI preference bounded startup, late theme and width publication, prompt reads and errors passed.');
{
  const {store,requests,style}=harness();
  assert.equal(store.currentUiPreferences().theme,'dark');
  assert.equal(store.currentUiPreferences().inspector_width,420);
  assert.equal(store.currentUiPreferences().explain_format,'json');
  assert.equal(store.currentUiPreferences().files_show_hidden,true);
  assert.equal(store.currentUiPreferences().files_transfers_open,false);
  assert.equal(store.currentUiPreferences().server_nav_collapsed,false);
  assert.equal(store.currentUiPreferences().health_auto_production,30);
  assert.equal(store.currentUiPreferences().health_auto_development,0,'each legacy type keeps its own choice');
  const load=store.loadUiPreferences(); await tick(); requests.shift().reply(defaults); await load;
  assert.equal(store.currentUiPreferences().theme,'system','backend default wins over legacy theme');
  assert.equal(store.currentUiPreferences().inspector_width,340);
  assert.equal(store.currentUiPreferences().explain_format,'table');
  assert.equal(store.currentUiPreferences().files_show_hidden,false);
  assert.equal(store.currentUiPreferences().files_transfers_open,true);
  assert.equal(store.currentUiPreferences().health_auto_production,-1);
  assert.equal(store.currentUiPreferences().health_auto_development,-1);
  assert.equal(style['--sidebar-w'],'208px');
  const first=store.setUiPreference('theme','dark');
  const last=store.setUiPreference('theme','nord');
  assert.equal(store.currentUiPreferences().theme,'nord','latest choice paints immediately');
  await tick(); assert.equal(requests.length,1,'one write at a time');
  assert.equal(requests[0].body.set.theme,'dark');
  requests.shift().reply({...defaults,theme:'dark'}); await first; await tick();
  assert.equal(store.currentUiPreferences().theme,'nord','older answer cannot replace latest choice');
  requests.shift().reply({...defaults,theme:'nord'}); await last;
  assert.equal(store.currentUiPreferences().theme,'nord');
  const failed=store.setUiPreference('sidebar_width',280); const caught=assert.rejects(failed);
  await tick(); requests.shift().reply(null,false); await caught; await tick();
  assert.deepEqual(requests[0].body,{},'failed latest write re-reads');
  requests.shift().reply({...defaults,theme:'nord',sidebar_width:256}); await tick();
  assert.equal(store.currentUiPreferences().sidebar_width,256);
  assert.equal(style['--sidebar-w'],'256px','readback restores authoritative width');
  assert.equal(store.clampSidebarWidth(-100),208); assert.equal(store.clampSidebarWidth(9999),320);
}
{
  const {store,requests}=harness();
  const load=store.loadUiPreferences(); await tick();
  const changed=store.setUiPreference('health_auto_production',60); await tick();
  requests.shift().reply(defaults); await load;
  assert.equal(store.currentUiPreferences().health_auto_production,60,'late initial read cannot undo an interaction');
  requests.shift().reply({...defaults,health_auto_production:60}); await changed;
}
{
  const {store,requests,style}=harness();
  const load=store.loadUiPreferences(); const caught=assert.rejects(load);
  await tick(); requests.shift().reply(null,false); await caught;
  assert.equal(style['--sidebar-w'],'208px','failed startup read still reserves fallback width');
}
console.log('UI preferences: backend precedence, optimistic choices, serial latest writes, stale reads and failed-write readback passed.');

{
  const {store,requests}=harness();
  const write=store.setUiPreference('inspector_width',560);
  let done=false;
  const flush=store.flushUiPreferences().then(()=>{done=true;});
  await tick(); assert.equal(done,false,'flush waits for a delayed write');
  const next=store.setUiPreference('explain_format','tree');
  requests.shift().reply({...defaults,inspector_width:560}); await write; await tick();
  assert.equal(done,false,'flush includes a write queued during the drain');
  requests.shift().reply({...defaults,inspector_width:560,explain_format:'tree'}); await next; await flush;
  assert.equal(done,true); assert.equal(store.currentUiPreferences().explain_format,'tree');
  for (const [key,value] of [['files_show_hidden',true],['files_transfers_open',false]]) {
    const saved=store.setUiPreference(key,value); await tick();
    assert.deepEqual(requests[0].body.set,{[key]:value});
    requests.shift().reply({...store.currentUiPreferences(),[key]:value}); await saved;
  }
}
{
  const {store,requests}=harness();
  const write=store.setUiPreference('explain_format','json'); await tick();
  const started=Date.now(); await store.flushUiPreferences(25);
  assert.ok(Date.now()-started>=20,'hung write waits for the timeout');
  assert.ok(Date.now()-started<1000,'hung write cannot block shutdown indefinitely');
  requests.shift().reply({...defaults,explain_format:'json'}); await write;
}
console.log('UI preference delayed drains, concurrent queued writes, hung-write timeout and additional stored choices passed.');

{
  const {store,storage}=harness();
  storage.set('myflames.inspector.width','560'); storage.set('myflames.editor.explainFormat','tree');
  assert.equal(store.currentUiPreferences().inspector_width,420,'legacy width is read only once');
  assert.equal(store.currentUiPreferences().explain_format,'json','legacy Explain format is read only once');
}

{
  const {store,requests}=harness();
  assert.equal(store.currentUiPreferences().diagram_zoom_speed,100,'Normal is the fallback');
  const load=store.loadUiPreferences(); await tick();
  requests.shift().reply({...defaults,diagram_zoom_speed:50}); await load;
  assert.equal(store.currentUiPreferences().diagram_zoom_speed,50,'stored speed is restored');
  const published=[];
  const stop=store.subscribeUiPreferences(value=>published.push(value.diagram_zoom_speed));
  const first=store.setUiPreference('diagram_zoom_speed',25);
  const last=store.setUiPreference('diagram_zoom_speed',200);
  assert.equal(store.currentUiPreferences().diagram_zoom_speed,200,'speed changes publish immediately');
  await tick(); assert.equal(requests.length,1);
  assert.deepEqual(requests[0].body.set,{diagram_zoom_speed:25});
  requests.shift().reply({...defaults,diagram_zoom_speed:25}); await first; await tick();
  assert.equal(store.currentUiPreferences().diagram_zoom_speed,200,'stale speed answer cannot undo the latest change');
  assert.deepEqual(requests[0].body.set,{diagram_zoom_speed:200});
  requests.shift().reply({...defaults,diagram_zoom_speed:200}); await last;
  assert.deepEqual(published,[25,200,200]);
  for (const speed of [25,50,100,150,200]) {
    const saved=store.setUiPreference('diagram_zoom_speed',speed); await tick();
    assert.deepEqual(requests[0].body.set,{diagram_zoom_speed:speed});
    requests.shift().reply({...defaults,diagram_zoom_speed:speed}); await saved;
    assert.equal(store.currentUiPreferences().diagram_zoom_speed,speed);
  }
  stop();
}
console.log('Diagram zoom speed: Normal fallback, stored restore, live subscribers and serialized persistence passed.');

// Execute the real wheel hook's effects against controlled DOM/RAF probes.
// Browser geometry is exercised separately by schema-diagram.mjs.
{
  const wheelBundle=await build({
    stdin:{contents:'export * from "./src/wheelZoom";',resolveDir:fileURLToPath(new URL('../',import.meta.url))},
    bundle:true,write:false,format:'iife',globalName:'WheelZoom',platform:'browser',
    plugins:[{name:'controlled-hooks',setup(builder){
      builder.onResolve({filter:/^react$/},()=>({path:'react',namespace:'controlled-hooks'}));
      builder.onLoad({filter:/.*/,namespace:'controlled-hooks'},()=>({contents:'export const {useRef,useEffect}=globalThis.__hooks;'}));
    }}],
  });
  const refs=[],effects=[],pending=[],frames=new Map();
  let refIndex=0,effectIndex=0,nextFrame=0,canceledFrames=0;
  const sandbox={
    __hooks:{
      useRef:initial=>refs[refIndex++] ||= {current:initial},
      useEffect:(callback,deps)=>{
        const index=effectIndex++,old=effects[index];
        if (!old || !deps || deps.some((value,i)=>value!==old.deps?.[i])) pending.push(()=>{
          old?.cleanup?.(); effects[index]={deps,cleanup:callback()};
        });
      },
    },
    requestAnimationFrame:callback=>{const id=++nextFrame;frames.set(id,callback);return id;},
    cancelAnimationFrame:id=>{canceledFrames++;frames.delete(id);},
  };
  vm.runInNewContext(wheelBundle.outputFiles[0].text,sandbox);
  const {wheelZoomStep,useWheelZoom}=sandbox.WheelZoom;
  const near=(value,expected)=>assert.ok(Math.abs(value-expected)<1e-12,`${value} vs ${expected}`);
  for (const [event,expected] of [
    [{deltaX:0,deltaY:20,deltaMode:0},-.02],
    [{deltaX:0,deltaY:-2,deltaMode:1},.032],
    [{deltaX:0,deltaY:.1,deltaMode:2},-.06],
    [{deltaX:0,deltaY:10000,deltaMode:0},-.1],
    [{deltaX:0,deltaY:-10000,deltaMode:0},.1],
  ]) for (const speed of [25,50,100,150,200]) near(wheelZoomStep(event,speed,600),expected*speed/100);
  for (const event of [{deltaX:0,deltaY:0},{deltaX:20,deltaY:0},{deltaX:30,deltaY:20},
    {deltaX:0,deltaY:.001},{deltaX:0,deltaY:NaN},{deltaX:0,deltaY:Infinity}]) {
    assert.equal(wheelZoomStep({...event,deltaMode:0},100,600),null);
  }
  const target=()=>({clientHeight:600,adds:0,removes:0,listener:null,
    addEventListener(type,listener,options){assert.equal(type,'wheel');assert.equal(options.passive,false);this.listener=listener;this.adds++;},
    removeEventListener(type,listener){assert.equal(type,'wheel');assert.equal(listener,this.listener);this.listener=null;this.removes++;},
    fire(event){let prevented=false;this.listener({...event,deltaX:event.deltaX??0,deltaY:event.deltaY??0,deltaMode:event.deltaMode??0,
      clientX:event.clientX??40,clientY:event.clientY??60,preventDefault(){prevented=true;}});return prevented;},
  });
  const ref={current:null},applied=[],element=target();
  const render=(node,speed,apply=(...args)=>applied.push(args))=>{
    ref.current=node;refIndex=effectIndex=0;useWheelZoom(ref,apply,speed);pending.splice(0).forEach(effect=>effect());
  };
  const flush=()=>{const callbacks=[...frames.values()];frames.clear();callbacks.forEach(callback=>callback());};
  render(null,100);render(element,100);
  assert.equal(element.adds,1,'conditional canvas attaches after mounting');
  for (let i=0;i<40;i++) assert.equal(element.fire({deltaY:.5,ctrlKey:true,clientX:i,clientY:i+1}),true);
  assert.equal(frames.size,1,'forty trackpad events share one frame');
  assert.equal(applied.length,0,'zoom waits for the frame');flush();
  near(applied[0][0],Math.exp(-.02));assert.deepEqual(applied[0].slice(1),[39,40],'last pointer is used');
  for (const event of [{deltaX:20},{deltaX:30,deltaY:20},{deltaY:0}]) assert.equal(element.fire(event),false);
  assert.equal(frames.size,0,'ignored events do not schedule work');
  const latest=[];render(element,200,(...args)=>latest.push(args));
  assert.equal(element.adds,1,'ordinary renders retain the listener');
  element.fire({deltaY:20});flush();near(latest[0][0],Math.exp(-.04));
  assert.equal(applied.length,1,'the callback is current');
  element.fire({deltaY:50});render(null,200);
  assert.equal(element.removes,1);assert.equal(frames.size,0,'detach cancels pending work');
  const replacement=target();render(replacement,50);
  replacement.fire({deltaY:-2,deltaMode:1});flush();near(applied.at(-1)[0],Math.exp(.016));
  replacement.fire({deltaY:20});effects.forEach(effect=>effect.cleanup?.());
  assert.equal(replacement.removes,1);assert.equal(frames.size,0,'unmount cancels the pending frame');
  assert.equal(canceledFrames,2);
}
console.log('Wheel normalization, caps, speed, trackpad/pinch batching, current callbacks, conditional mounts and unmount cancellation passed.');

// Controlled transport and timers cover privacy reconciliation without sleeps,
// real storage, or a server. Run every case so independent regressions report.
const pendingHideKey = 'myflames.parameterPrivacyPendingHide';
function fakeTimers() {
  let next = 0;
  const pending = new Map();
  return {
    setTimeout(fn, delay) { const id = ++next; pending.set(id, {fn, delay}); return id; },
    clearTimeout(id) { pending.delete(id); },
    delays: () => [...pending.values()].map(timer => timer.delay),
    fire() {
      assert.equal(pending.size, 1, 'one retry timer at a time');
      const [id, timer] = pending.entries().next().value;
      pending.delete(id); timer.fn();
    },
  };
}
const privacyTests = [
  ['minimal window imports without event APIs', async () => { harness(fakeTimers(), {noEvents:true}); }],
  ...[false, true].map(throwStorage => [`pending hide refuses reveal (storage throwing: ${throwStorage})`, async () => {
    const timers = fakeTimers();
    const {store,requests} = harness(timers, {throwStorage});
    const hide = store.setUiPreference('hide_secret_parameter_values', true);
    const failed = assert.rejects(hide);
    let rejection;
    void store.setUiPreference('hide_secret_parameter_values', false).catch(error => { rejection = error; });
    await tick();
    assert.equal(rejection?.message, 'Hiding is not saved yet; try again when it is.', 'refuse immediately before queuing a reveal');
    assert.equal(requests.length, 1);
    assert.equal(requests[0].body.set.hide_secret_parameter_values, true);
    requests.shift().reply(null, false); await failed; await tick();
    assert.equal(store.currentUiPreferences().hide_secret_parameter_values, true);
    assert.equal(store.pendingParameterHide(), true);
    assert.deepEqual(timers.delays(), [1000], 'refused reveal preserves automatic retry');
    timers.fire(); await tick();
    assert.equal(requests.length, 1);
    assert.equal(requests[0].body.set.hide_secret_parameter_values, true, 'only hiding is sent');
    requests.shift().reply(defaults); await tick();
    assert.equal(store.pendingParameterHide(), false);
    assert.deepEqual(timers.delays(), []);
  }]),
  ['stored hide refuses reveal before the storage event arrives', async () => {
    const timers = fakeTimers();
    const {store,requests,storage} = harness(timers);
    storage.set(pendingHideKey, '1');
    let rejection;
    void store.setUiPreference('hide_secret_parameter_values', false).catch(error => { rejection = error; });
    await tick();
    assert.equal(rejection?.message, 'Hiding is not saved yet; try again when it is.');
    assert.equal(requests.length, 0, 'stale React state must not send a reveal');
    assert.equal(store.currentUiPreferences().hide_secret_parameter_values, true);
    assert.deepEqual(timers.delays(), [1000]);
  }],
  ['out-of-order pending-hide load cannot restore false', async () => {
    const {store,requests} = harness(fakeTimers(), {pending:true});
    const published = [];
    store.subscribeUiPreferences(value => published.push(value.hide_secret_parameter_values));
    const load = store.loadUiPreferences(); await tick();
    const hide = requests.find(request => request.body.set?.hide_secret_parameter_values === true);
    const read = requests.find(request => !request.body.set);
    assert.ok(hide); assert.ok(read);
    hide.reply(defaults); await tick();
    assert.equal(store.pendingParameterHide(), false, 'hide acknowledgement reconciles first');
    read.reply({...defaults,hide_secret_parameter_values:false}); await load;
    assert.equal(store.currentUiPreferences().hide_secret_parameter_values, true, 'late read must not undo acknowledged hiding');
    assert.ok(published.every(Boolean), 'no subscriber sees a transient reveal');
  }],
  ['automatic retry backs off, survives unavailable storage, and stops after acknowledgement', async () => {
    const timers = fakeTimers();
    const {store,requests} = harness(timers, {throwStorage:true});
    const hide = store.setUiPreference('hide_secret_parameter_values', true);
    const failed = assert.rejects(hide);
    await tick(); requests.shift().reply(null, false); await failed;
    for (const delay of [1000, 5000, 30000, 30000]) {
      assert.deepEqual(timers.delays(), [delay]);
      timers.fire(); await tick();
      const retry = requests.shift();
      assert.equal(retry.body.set.hide_secret_parameter_values, true);
      retry.reply(null, false); await tick();
      assert.equal(store.currentUiPreferences().hide_secret_parameter_values, true);
    }
    timers.fire(); await tick(); requests.shift().reply(defaults); await tick();
    assert.equal(store.pendingParameterHide(), false);
    assert.deepEqual(timers.delays(), [], 'acknowledgement cancels the automatic retry');
    const again = assert.rejects(store.setUiPreference('hide_secret_parameter_values', true));
    await tick(); requests.shift().reply(null, false); await again;
    assert.deepEqual(timers.delays(), [1000], 'a new failure restarts the backoff');
  }],
  ['stale storage event hides once without restarting the cleared intent', async () => {
    const timers = fakeTimers();
    const {store,requests,storage,storageEvent} = harness(timers);
    const load = store.loadUiPreferences(); await tick();
    requests.shift().reply({...defaults,hide_secret_parameter_values:false}); await load;
    // Another window has already acknowledged and removed the key by delivery.
    storageEvent({key:pendingHideKey,newValue:'1'}); await tick();
    assert.equal(store.currentUiPreferences().hide_secret_parameter_values, true);
    assert.equal(store.pendingParameterHide(), false, 'delayed event does not resurrect a cleared hide');
    assert.equal(storage.has(pendingHideKey), false, 'never writes the old event back to storage');
    assert.equal(requests.length, 0, 'no cross-window write ping-pong');
    assert.deepEqual(timers.delays(), []);
  }],
  ['storage removal cannot acknowledge a local failed hide', async () => {
    const timers = fakeTimers();
    const {store,requests,storage,storageEvent} = harness(timers);
    const failed = assert.rejects(store.setUiPreference('hide_secret_parameter_values', true));
    await tick(); requests.shift().reply(null, false); await failed;
    assert.deepEqual(timers.delays(), [1000]);
    storage.delete(pendingHideKey);
    storageEvent({key:pendingHideKey,newValue:null});
    assert.equal(store.pendingParameterHide(), true, 'remote acknowledgement cannot clear an unacknowledged local hide');
    assert.equal(storage.get(pendingHideKey), '1', 'local intent is persisted again');
    assert.deepEqual(timers.delays(), [1000], 'remote acknowledgement preserves the local retry');
    timers.fire(); await tick(); requests.shift().reply(defaults); await tick();
    assert.equal(store.pendingParameterHide(), false);
    assert.deepEqual(timers.delays(), []);
  }],
  ['invalidated reveal repairs hiding after the other window acknowledged first', async () => {
    const timersA = fakeTimers(), timersB = fakeTimers();
    const a = harness(timersA);
    const b = harness(timersB, {storage:a.storage});
    const reveal = a.store.setUiPreference('hide_secret_parameter_values', false); await tick();
    const hide = b.store.setUiPreference('hide_secret_parameter_values', true); await tick();
    a.storageEvent({key:pendingHideKey,newValue:'1'});
    b.requests.shift().reply(defaults); await hide;
    a.storageEvent({key:pendingHideKey,newValue:null});
    assert.equal(a.store.pendingParameterHide(), false, 'remote hide was acknowledged before the reveal');
    a.requests.shift().reply({...defaults,hide_secret_parameter_values:false}); await reveal; await tick();
    assert.equal(a.store.currentUiPreferences().hide_secret_parameter_values, true);
    assert.equal(a.requests.length, 1, 'invalidated reveal must repair the backend with a hide write');
    assert.deepEqual(a.requests[0].body.set, {hide_secret_parameter_values:true});
    assert.equal(a.store.pendingParameterHide(), true, 'repair remains pending until acknowledged');
    assert.equal(a.storage.get(pendingHideKey), '1', 'repair survives a reload');
    b.storageEvent({key:pendingHideKey,newValue:'1'});
    a.requests.shift().reply(defaults); await tick();
    b.storageEvent({key:pendingHideKey,newValue:null});
    for (const window of [a,b]) {
      assert.equal(window.store.currentUiPreferences().hide_secret_parameter_values, true);
      assert.equal(window.store.pendingParameterHide(), false);
      assert.equal(window.requests.length, 0, 'repair does not cause cross-window write ping-pong');
    }
    assert.deepEqual(timersA.delays(), []); assert.deepEqual(timersB.delays(), []);
  }],
  ...[false, true].map(local => [`clear-all preserves pending hide (local: ${local})`, async () => {
    const timers = fakeTimers();
    const {store,requests,storage,storageEvent} = harness(timers);
    if (local) {
      const failed = assert.rejects(store.setUiPreference('hide_secret_parameter_values', true));
      await tick(); requests.shift().reply(null, false); await failed;
    } else {
      storage.set(pendingHideKey, '1');
      storageEvent({key:pendingHideKey,newValue:'1'});
    }
    storage.clear(); storageEvent({key:null,newValue:null});
    assert.equal(store.pendingParameterHide(), true, 'clear-all is not a hide acknowledgement');
    assert.equal(storage.get(pendingHideKey), '1', 'clear-all re-persists pending intent');
    assert.deepEqual(timers.delays(), [1000], 'clear-all preserves the retry backoff');
    await assert.rejects(store.setUiPreference('hide_secret_parameter_values', false));
    timers.fire(); await tick();
    assert.deepEqual(requests[0].body.set, {hide_secret_parameter_values:true});
    requests.shift().reply(defaults); await tick();
    assert.equal(store.pendingParameterHide(), false);
    assert.deepEqual(timers.delays(), []);
  }]),
  ...[pendingHideKey].map(key => [`storage removal clears stale intent and timer (${key})`, async () => {
    const timers = fakeTimers();
    const {store,requests,storage,storageEvent} = harness(timers);
    storage.set(pendingHideKey, '1');
    storageEvent({key:pendingHideKey,newValue:'1'}); await tick();
    assert.equal(store.pendingParameterHide(), true);
    assert.equal(requests.length, 0, 'storage notification schedules a retry without writing immediately');
    assert.deepEqual(timers.delays(), [1000]);
    storage.delete(pendingHideKey);
    storageEvent({key,newValue:null}); await tick();
    assert.equal(store.pendingParameterHide(), false);
    assert.deepEqual(timers.delays(), [], 'other window acknowledgement cancels this retry');
    assert.equal(store.currentUiPreferences().hide_secret_parameter_values, true, 'clearing pending state never reveals');
    // An older removal must not clear a newly stored hide.
    storage.set(pendingHideKey, '1');
    storageEvent({key:pendingHideKey,newValue:'1'});
    storageEvent({key,newValue:null});
    assert.equal(store.pendingParameterHide(), true);
    assert.deepEqual(timers.delays(), [1000]);
  }]),
  ['unrelated preference writes stay ahead of their hide retry', async () => {
    const {store,requests} = harness(fakeTimers(), {pending:true});
    const zoom = store.setUiPreference('diagram_zoom_speed', 50); await tick();
    assert.deepEqual(requests[0].body.set, {diagram_zoom_speed:50}, 'piggybacked hide cannot jump the queue');
    requests.shift().reply({...defaults,diagram_zoom_speed:50,hide_secret_parameter_values:false});
    await zoom; await tick();
    assert.equal(store.currentUiPreferences().diagram_zoom_speed, 50);
    assert.equal(requests[0].body.set.hide_secret_parameter_values, true);
    requests.shift().reply({...defaults,diagram_zoom_speed:50}); await tick();
    assert.equal(store.currentUiPreferences().diagram_zoom_speed, 50);
    assert.equal(store.pendingParameterHide(), false);
  }],
];
let privacyFailures = 0;
for (const [name, run] of privacyTests) {
  try { await run(); console.log(`Privacy: ${name} passed.`); }
  catch (error) { privacyFailures++; console.error(`Privacy: ${name} FAILED: ${error.message}`); }
}
assert.equal(privacyFailures, 0, 'all privacy regression cases pass');
console.log('UI preferences: pending-hide refusal, stale loads, retry backoff, unavailable storage, storage events and queued writes passed.');

// The epoch covers local hides, another window, and hide/reveal round trips.
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
};
async function privacyHarness() {
  const h = harness({ setTimeout: () => 1, clearTimeout() {} });
  const load = h.store.loadUiPreferences();
  await tick(); h.requests.shift().reply({ ...defaults, hide_secret_parameter_values: false }); await load;
  h.hide = async (otherWindow = false) => {
    if (otherWindow) h.storageEvent({ key: 'myflames.parameterPrivacyPendingHide', newValue: '1' });
    else {
      const saving = h.store.setUiPreference('hide_secret_parameter_values', true);
      await tick(); h.requests.shift().reply(defaults); await saving;
    }
  };
  h.reveal = async () => {
    const saving = h.store.setUiPreference('hide_secret_parameter_values', false);
    await tick(); h.requests.shift().reply({ ...defaults, hide_secret_parameter_values: false }); await saving;
  };
  return h;
}
for (const otherWindow of [false, true]) {
  const h = await privacyHarness();
  assert.equal(h.store.currentParameterHideEpoch(), 0);
  await h.hide(otherWindow);
  assert.equal(h.store.currentParameterHideEpoch(), 1, 'each false to true transition advances the epoch');
  await h.hide(otherWindow);
  assert.equal(h.store.currentParameterHideEpoch(), 1, 'repeated hides do not advance the epoch');
  await h.reveal();
  assert.equal(h.store.currentParameterHideEpoch(), 1, 'revealing cannot erase a hide');
  await h.hide(otherWindow);
  assert.equal(h.store.currentParameterHideEpoch(), 2);
}
for (const otherWindow of [false, true]) for (const rejected of [false, true]) {
  const h = await privacyHarness(), write = deferred(), notices = [], transports = [];
  class Element {
    style = {};
    setAttribute() {}
    select() {}
    remove() {}
  }
  h.sandbox.HTMLElement = Element;
  Object.assign(h.sandbox.document, {
    body: { appendChild: node => notices.push(node) },
    createElement: () => new Element(),
    execCommand: () => { transports.push('fallback'); return true; },
  });
  h.sandbox.navigator = { clipboard: { writeText: text => { transports.push(text); return write.promise; } } };
  const copying = h.store.copyToClipboardResult('source /tmp/private.sql');
  assert.equal(transports.length, 1, 'the browser write starts before the hide');
  await h.hide(otherWindow);
  await h.reveal();
  if (rejected) write.reject(Error('clipboard denied')); else write.resolve();
  const result = await copying;
  assert.equal(result.ok, false, 'a completed write is not acknowledged after hiding');
  assert.equal(result.text, '', 'cancelled results do not retain revealed text');
  assert.equal(result.note, '');
  assert.equal(notices.length, 0, 'no late shared notice or fallback textarea');
  assert.equal(transports.length, 1, 'a rejected write cannot start a fallback after hiding');
}
// Execute both real kit callers with a deferred loader and deferred writer.
// Extraction keeps the module promise controllable without mocking privacy.
const kitTree = ts.createSourceFile('kit.tsx', readFileSync(new URL('../src/kit.tsx', import.meta.url), 'utf8'), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
function findKit(node, predicate) {
  if (predicate(node)) return node;
  return ts.forEachChild(node, child => findKit(child, predicate));
}
function kitCopy(name, env) {
  const node = findKit(kitTree, n => (ts.isFunctionDeclaration(n) && n.name?.text === name)
    || (ts.isVariableDeclaration(n) && n.name.getText(kitTree) === name));
  assert.ok(node, name);
  const expression = ts.isVariableDeclaration(node) ? node.initializer.getText(kitTree) : node.getText(kitTree).replace(/^export /, '');
  const code = ts.transpileModule(`(${expression})`, { compilerOptions: { target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.ESNext } }).outputText;
  return new Function(...Object.keys(env), `return ${code}`)(...Object.values(env));
}
for (const caller of ['copyToClipboard', 'copyWithFeedback']) for (const stage of ['load', 'write']) for (const otherWindow of [false, true]) {
  const h = await privacyHarness(), loader = deferred(), writer = deferred(), writes = [], toasts = [];
  const copy = text => { writes.push(text); return writer.promise; };
  const mod = { copyToClipboard: copy, copyToClipboardResult: copy, copyFeedback: () => 'Copied' };
  const copying = kitCopy(caller, {
    currentParameterHideEpoch: h.store.currentParameterHideEpoch,
    loadClip: () => loader.promise, setContextMenu() {}, showToast: text => toasts.push(text),
  })('private value');
  if (stage === 'write') { loader.resolve(mod); await tick(); }
  await h.hide(otherWindow);
  await h.reveal();
  loader.resolve(mod); writer.resolve(caller === 'copyToClipboard' ? true : { ok: true, removed: 0 });
  const result = await copying;
  assert.equal(writes.length, stage === 'load' ? 0 : 1, 'hiding during loading cancels the write');
  assert.equal(toasts.length, 0, 'neither caller publishes late feedback');
  if (caller === 'copyToClipboard') assert.equal(result, false);
}
console.log('Clipboard hide epochs: local and cross-window hides, delayed chunks, write completion and rejected-write fallback passed.');
