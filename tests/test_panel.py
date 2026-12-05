"""Real Chromium DOM checks; skipped if optional Playwright/Chromium is absent."""
import json
import shutil
import subprocess
import threading
import unittest
from pathlib import Path

from pa_lens.service import make_server

ROOT = Path(__file__).resolve().parents[1]

class PanelTests(unittest.TestCase):
    def test_native_context_precedes_chart_and_local_diagnostics_are_last(self):
        html=(ROOT/'pa_lens/dashboard.html').read_text()
        self.assertLess(html.index('id="native-context"'),html.index('id="chart"'))
        self.assertGreater(html.index('id="local-indicators"'),html.index('id="events"'))
        self.assertIn('id="native-context-evidence"',html)

    def test_candles_filters_causal_focus_and_safe_sources(self):
        node = shutil.which('node')
        browser = next((path for path in (
            shutil.which('chromium'), shutil.which('google-chrome'),
            '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
        ) if path and Path(path).is_file()), None)
        if not node or not browser:self.skipTest('optional Node/Chromium unavailable')
        probe=subprocess.run([node,'-e',"require('playwright')"],capture_output=True)
        if probe.returncode:self.skipTest('optional Playwright unavailable')
        script=r'''
const {chromium}=require('playwright');
(async()=>{
 const browser=await chromium.launch({headless:true,executablePath:process.argv[1],args:['--no-sandbox']});
 try {
 const page=await browser.newPage();
 const bars=[0,1,2].map((n)=>({time:`2026-11-17T14:3${n+1}:00+00:00`,open:10+n,high:12+n,low:9+n,close:11+n}));
 const events=[{id:'a',observed_at:bars[1].time,family:'inside_bar',status:'observed',direction:'neutral',explanation:'安全文字 <script>window.pwned=true</script>',anchors:{first_time:bars[0].time,level:10},knowledge_version:'abc',uncertainty:'不确定性',knowledge_references:[{title:'内包',summary:'知识',counterexample:'反例',source_urls:['https://example.com/source','javascript:alert(1)']}]},{id:'b',observed_at:bars[2].time,family:'double_bottom',status:'candidate',direction:'long',explanation:'双底候选'}];
 const stream={symbol:'T',timeframe:'1',source:'fixture',bar_count:3,last_bar_close:bars[2].time,age_seconds:100,freshness:'RECENT',readiness:'DATA_REVIEW_REQUIRED',data_quality:{quarantined_count:1},bars,events,state:{knowledge_version:'abc'},native_interpretation:{atr14:{status:'UNAVAILABLE',reason:'原生有效值已过期'}}};
 const empty={...stream,symbol:'U',events:[],bars:[]};
 let calls=0, fail=false, streams=[stream,empty];
 await page.route('**/snapshot',route=>{
  calls++;
  if(route.request().headers().authorization!=='Bearer not-a-real-secret'||fail) return route.fulfill({status:401});
  return route.fulfill({json:{streams,notice:'测试快照'}});
 });
 await page.goto(process.argv[2]);
 const denied = await page.request.get(new URL('/snapshot', process.argv[2]).href);
 if(denied.status()!==401)throw Error('snapshot endpoint must require bearer auth');
 await page.locator('#token').fill('not-a-real-secret');await page.locator('#connect').click();
 await page.waitForFunction(()=>document.querySelectorAll('.candle-body').length===3);
 if(await page.locator('.candle-wick').count()!==3)throw Error('OHLC wicks absent');
 if(await page.locator('#hero-close').innerText()!=='13.00')throw Error('latest close missing');
 if(await page.locator('.price-tick').count()<3)throw Error('price scale missing');
 if(!(await page.locator('#quality-warning').innerText()).includes('隔离'))throw Error('missing quarantine');
 if(!(await page.locator('#native-context').innerText()).includes('已过期'))throw Error('missing age warning');
 await page.setViewportSize({width:390,height:844});
 if(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth))throw Error('mobile page overflowed');
 await page.locator('.bar-hit-target').first().focus();
 if(!(await page.locator('#chart-tooltip').innerText()).includes('O 10'))throw Error('keyboard OHLC missing');
 await page.selectOption('#family-filter','inside_bar');
 if(await page.locator('#events tr').count()!==1)throw Error('family filter failed');
 await page.locator('#events details > summary').first().click();
 await page.locator('#events details details > summary').first().click();
 await page.locator('#events tr').first().evaluate(row => { row.dataset.beforeRefresh = 'true'; });
 await page.locator('#connect').click();
 await page.waitForFunction(() => !document.querySelector('#events tr[data-before-refresh]'));
 if(await page.locator('#events details[open] details[open] a:visible').count()!==1)throw Error('refresh closed the expanded evidence');
 await page.setViewportSize({width:390,height:400});
 for(const selector of ['#events button','#events details > summary','#events details details > summary','#events a']) {
  const control=page.locator(selector).first();
  await control.focus();
  await page.evaluate(()=>scrollTo(0,0));
  if(!(await control.evaluate(el=>el.getBoundingClientRect().top>=innerHeight)))throw Error('scroll fixture must place the focused control off-screen');
  const scroll=await page.evaluate(()=>scrollY);
  await page.evaluate(()=>refresh());
  if(!(await control.evaluate(el=>el===document.activeElement)))throw Error('poll lost focus on '+selector);
  if(await page.evaluate(()=>scrollY)!==scroll)throw Error('poll scrolled the active control '+selector);
 }
 await page.setViewportSize({width:390,height:844});
 await page.locator('#events button').first().click();
 if(await page.locator('.candle-body').count()!==2)throw Error('event focus leaked future bars');
 if(await page.locator('#hero-close').innerText()!=='12.00')throw Error('event focus leaked latest close');
 if((await page.locator('#hero-time').innerText()).includes('09:33'))throw Error('event focus leaked latest time');
 if(await page.locator('.time-tick[data-time*="14:33"]').count())throw Error('event focus leaked a future time tick');
 if(await page.locator('#events button[aria-pressed=true]:focus').count()!==1)throw Error('historical event lost keyboard focus');
 if(!(await page.locator('#focus-info').innerText()).includes('14:32'))throw Error('focus time absent');
 if(await page.locator('#events a[href^="javascript:"]').count())throw Error('unsafe source URL');
 if(await page.locator('#events script').count())throw Error('explanation was rendered as HTML');
 if(await page.evaluate(()=>window.pwned))throw Error('unsafe text');
 await page.locator('#clear-focus').click();
 if(await page.locator('.candle-body').count()!==3)throw Error('clear focus failed');
 fail=true;await page.locator('#connect').click();
 await page.waitForFunction(()=>document.querySelector('#status').textContent.includes('已断开'));
 if(!(await page.locator('#native-context').innerText()).includes('已断开'))throw Error('disconnect retained native interpretation');
 fail=false;await page.locator('#connect').click();
 await page.waitForFunction(()=>!document.querySelector('#status').textContent.includes('已断开'));
 await page.selectOption('#family-filter','');await page.selectOption('#status-filter','candidate');
 if(await page.locator('#events tr').count()!==1)throw Error('status filter failed');
 await page.selectOption('#streams','1');
 if(await page.locator('.candle-body').count())throw Error('stream change retained chart');
 if(await page.locator('#hero-close').innerText()!=='—')throw Error('empty stream retained close');
 await page.locator('#connect').click();await page.waitForFunction(()=>document.querySelector('#hero-symbol').textContent==='U');
 if(await page.inputValue('#streams')!=='1')throw Error('refresh lost stream identity');
 streams=[];
 await page.evaluate(()=>refresh());
 if(!(await page.locator('#streams').isDisabled()))throw Error('empty stream selector is enabled');
 if(await page.locator('#streams option:checked').textContent({timeout:1000})!=='暂无行情流')throw Error('empty stream placeholder is not selected');
 console.log(JSON.stringify({ok:true,calls}));
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exit(1)});
'''
        with make_server(object(), 'unused-test-token', port=0) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f'http://127.0.0.1:{server.server_port}/'
                p = subprocess.run([node, '-e', script, browser, url],
                                   capture_output=True, text=True, timeout=40)
            finally:
                server.shutdown()
                thread.join()
        if p.returncode and 'socket() failed: Operation not permitted' in p.stderr:
            self.skipTest('Chromium blocked by environment socket policy')
        self.assertEqual(p.returncode,0,p.stderr)
        self.assertTrue(json.loads(p.stdout)['ok'])

    def test_replay_decision_ignores_late_panel_responses_and_renders_plain_text(self):
        node = shutil.which('node')
        browser = next((path for path in (
            shutil.which('chromium'), shutil.which('google-chrome'),
            '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
        ) if path and Path(path).is_file()), None)
        if not node or not browser:
            self.skipTest('optional Node/Chromium unavailable')
        if subprocess.run([node, '-e', "require('playwright')"], capture_output=True).returncode:
            self.skipTest('optional Playwright unavailable')
        script = r"""
const assert=require('node:assert/strict');
const {chromium}=require('playwright');
(async()=>{
 const browser=await chromium.launch({headless:true,executablePath:process.argv[1],args:['--no-sandbox','--no-proxy-server']});
 try {
 const page=await browser.newPage();
 page.setDefaultTimeout(5000);
 const a='2026-11-17T13:29:59Z', b='2026-11-17T14:35:00Z', c='2026-11-17T16:20:00Z',
       late='2026-11-17T14:42:00Z';
 const picks=[{id:'premarket',label:'盘前事件',as_of:a},{id:'first-close',label:'首根常规 5m',as_of:b},
              {id:'setup-change',label:'剧本变化',as_of:c}];
 const title='<img src=x onerror=window.pwned=true> Test headline';
 const source='fixture';
 const mkBar=(time,close)=>({time,open:close-1,high:close+1,low:close-2,close});
 const quote={id:'quote:frozen',status:'available',spread_bps:21,bid:100,ask:101};
 const empty={status:'unavailable',reason:'not_recorded'};
 function fixture(cutoff, position) {
  return {
   packet:{as_of:cutoff,mode:'replay',packet_id:cutoff===a?'a'.repeat(64):'b'.repeat(64),
    instrument:{symbol:'QQQ',source,timeframe:'5'},quote,level2:empty,
    technicals:{visibility:'historical_reconstruction',last_closed_at:cutoff},
    position:position==='sample-long'?{side:'long',entry:105,protective_stop:100,target:115}:{side:'flat'},
    pa:{rule_brief:{stance:'CANDIDATE_WATCH'},setups:[]},
    news:{items:cutoff===a?[]:[{headline:title,source:'fixture-news',mode:'public_time_simulated',
          event_at:'2026-11-17T13:30:00Z',received_at:'2026-11-18T13:30:00Z'}]},
    fallback:position==='sample-long'?{action:'hold',reason:'closed_price_within_position_plan',trigger:105,protective_stop:100,target:115}:
          {action:'wait',reason:'spread_exceeds_target_budget',trigger:104,protective_stop:99,target:111}
   },jev:{status:'unavailable',reason:'no_cached_model_decision'},version:cutoff+position
  };
 }
 const lateEvent={id:'late-gap',family:'range_breakout',status:'confirmed',direction:'long',
                  observed_at:b,visible_at:late,explanation:'测试迟到证据'};
 const snapshotFor=cutoff=>({mode:'replay',as_of:cutoff,replay:{session:'2026-11-17',anchors:picks},
  streams:[{symbol:'QQQ',timeframe:'5',source,bars:cutoff===a?[mkBar('2026-11-16T21:00:00Z',100)]:
    [mkBar('2026-11-16T21:00:00Z',100),mkBar(b,111)],events:[late,c].includes(cutoff)?[lateEvent]:[],
    bar_visibility:cutoff===b?'observed':cutoff===a?'unavailable':'mixed',state:{},positions:['flat','sample-long']}]});
 let blocked=false, depthRequests=0;
 const releases={};
 const pause = name => new Promise(resolve => {releases[name]=resolve;});
 await page.route('**/snapshot*',async route=>{
  const cutoff=new URL(route.request().url()).searchParams.get('as_of') || c;
  if(blocked && cutoff===b)await pause('snapshot');
  await route.fulfill({json:snapshotFor(cutoff)});
 });
 await page.route('**/decision*',async route=>{
  const params=new URL(route.request().url()).searchParams;
  const cutoff=params.get('as_of') || c;
  if(params.has('depth')){
   depthRequests++;
   return route.fulfill({json:{packet_id:params.get('depth'),depth:null}});
  }
  if(blocked && cutoff===b)await pause('decision');
  await route.fulfill({json:fixture(cutoff,params.get('position'))});
 });
 await page.goto(process.argv[2]);
 await page.locator('#token').fill('not-a-real-secret');
 await page.locator('#connect').click();
 await page.waitForFunction(()=>document.querySelector('#decision-news')?.textContent.includes('Test headline'), null, {timeout:3000});
 assert.match(await page.locator('#decision-news').textContent(), /<img src=x/);
 assert.equal(await page.locator('#decision-news img').count(),0);
 assert.equal(await page.evaluate(()=>window.pwned),undefined);
 assert.equal(await page.locator('#copilot-stance').innerText(),'等待');
 assert.match(await page.locator('#decision-reason').innerText(),/点差超过剩余目标空间/);
 assert.match(await page.locator('#decision-state').innerText(),/Jev 不可用.*采用规则/);
 assert.equal(depthRequests,0);
 await page.locator('#decision-evidence > summary').click();
 await page.waitForFunction(()=>document.querySelector('#decision-evidence').open);
 await page.waitForFunction(()=>document.querySelector('#decision-depth').textContent.includes('没有') ||
   document.querySelector('#decision-depth').textContent.includes('未记录'));
 assert.equal(depthRequests,1);
 blocked=true;
 await page.locator('[data-replay-anchor="first-close"]').click();
 for (let attempt=0; attempt<100 && Object.keys(releases).length<2; attempt++) await page.waitForTimeout(10);
 assert.deepEqual(Object.keys(releases).sort(),['decision','snapshot'],'later cutoff must be in flight');
 await page.locator('[data-replay-anchor="premarket"]').click();
 await page.waitForFunction(()=>document.querySelector('#hero-close').textContent==='100.00' &&
   document.querySelector('#decision-news') && !document.querySelector('#decision-news').textContent.includes('Test headline'));
 for(const release of Object.values(releases))release();
 await page.waitForTimeout(200);
 assert.equal(await page.locator('#hero-close').innerText(),'100.00');
 assert.equal(await page.locator('.candle-body').count(),1);
 assert.doesNotMatch(await page.locator('#decision-news').textContent(),/Test headline/);
 assert.match(await page.locator('#hero-scope').innerText(),/来源未知/);
 blocked=false;
 await page.locator('[data-replay-anchor="first-close"]').click();
 await page.waitForFunction(()=>document.querySelector('#decision-news')?.textContent.includes('Test headline'));
 await page.selectOption('#decision-position','sample-long');
 await page.waitForFunction(()=>document.querySelector('#copilot-stance').textContent==='持有');
 assert.match(await page.locator('#decision-change').innerText(),/100.00.*115.00/);
 assert.equal(await page.locator('#hero-close').innerText(),'111.00');
 assert.match(await page.locator('#hero-scope').innerText(),/实际接收/);
 await page.locator('[data-replay-anchor="setup-change"]').click();
 await page.waitForFunction(()=>document.querySelector('#events button')?.textContent.includes('09:42:00'));
 assert.match(await page.locator('#hero-scope').innerText(),/实际接收.*历史重建/);
 const lateSnapshot=page.waitForResponse(response=>response.url().includes('/snapshot?') &&
   new URL(response.url()).searchParams.get('as_of')===late && response.ok());
 await page.locator('#events button').first().click();
 await lateSnapshot;
 await page.waitForFunction(()=>document.querySelector('#events .focus-row button[aria-pressed="true"]'));
 assert.match(await page.locator('#focus-info').innerText(),/09:42:00/);
 await page.locator('.pa-event-marker').first().hover();
 assert.match(await page.locator('#chart-tooltip').innerText(),/可知时刻 .*14:42:00/);
 // Reload the same dashboard as a live service and hold one lightweight read open.
 await page.unroute('**/snapshot*');
 await page.unroute('**/decision*');
 let requests=0, active=0, maxActive=0, latestModel=false, releaseLive, releaseLong;
 let liveVersion='rule', expired=false, newerQuote=false;
 const receivedAt=()=>new Date().toISOString();
 let liveReceived;
 await page.route('**/snapshot*',route=>{
  const data=snapshotFor(c);
  delete data.replay;
  delete data.as_of;
  data.dashboard_mode='live';
  data.streams[0].summary={decision_brief:{stance:'OLD_POSITION_AGNOSTIC_BRIEF'}};
  return route.fulfill({json:data});
 });
 await page.route('**/decision*',async route=>{
  const selection=new URL(route.request().url()).searchParams;
  const number=++requests;
  maxActive=Math.max(maxActive,++active);
  try {
   if(number===2)await new Promise(resolve=>{releaseLive=resolve;});
   if(selection.get('position')==='sample-long'){
    await new Promise(resolve=>{releaseLong=resolve;});
    return await route.fulfill({json:{packet:null,jev:null,version:'empty-long'}});
   }
   const data=fixture(c,selection.get('position'));
   data.packet.mode='live';
   data.packet.packet_id=(liveVersion==='backfill'?'e':'d').repeat(64);
   liveReceived ||= receivedAt();
   Object.assign(data.packet.news.items[0],{id:liveVersion==='backfill'?'news:backfill':'news:live',
    mode:liveVersion==='backfill'?'backfill':'live',received_at:liveReceived});
   data.packet.level2={status:'available',id:'level2:fixture',received_at:liveReceived};
   data.live_status={as_of:receivedAt(),decision:expired?'stale':'current',
    news_connection:expired?'disconnected':'live',quote:{status:expired?'expired':'available',
     id:newerQuote?'quote:new':'quote:frozen',matches_packet:!expired&&!newerQuote},
    level2:{status:expired?'expired':'available'}};
   data.version=liveVersion+(latestModel?'-model':'')+(expired?'-expired':'')+(newerQuote?'-new-quote':'');
   if(latestModel){
    data.packet.allowed_actions=['wait','watch_retest'];
    data.packet.action_setups={watch_retest:['jev-only']};
    data.packet.pa.setups=[{id:'jev-only',family:'double_bottom',
     scenario_levels:{trigger:123,stop:121,target:130}}];
    data.jev={status:'live',responded_at:new Date().toISOString(),selection:{packet_id:data.packet.packet_id,action:'watch_retest',
     setup_id:'jev-only',invalidation_id:'invalidation:jev-only'}};
   }
   await route.fulfill({json:selection.get('known')===data.version?{unchanged:true,version:data.version}:data});
  } finally {
   active--;
  }
 });
 await page.reload();
 await page.locator('#token').fill('not-a-real-secret');
 await page.locator('#connect').click();
 await page.waitForFunction(()=>document.querySelector('#copilot-body').hasAttribute('data-browser-render-ms'));
 assert.ok(await page.locator('#copilot-body').getAttribute('data-receipt-to-render-ms'));
 const manualRequests=requests;
 await page.waitForTimeout(550);
 assert.equal(requests,manualRequests,'short poll must respect auto-refresh');
 await page.locator('#auto').check();
 for (let attempt=0; attempt<100 && !releaseLive; attempt++) await page.waitForTimeout(10);
 assert.ok(releaseLive,'live short poll did not run');
 await page.waitForTimeout(550);
 assert.equal(requests,2,'short poll overlapped an outstanding read');
 latestModel=true;
 releaseLive();
 await page.waitForFunction(()=>document.querySelector('#decision-evidence').textContent.includes('Jev · live'));
 assert.match(await page.locator('#decision-state').innerText(),/规则.*等待.*Jev 实时.*观察回测/);
 assert.match(await page.locator('#decision-change').innerText(),/规则[\s\S]*99.00[\s\S]*Jev.*123.00.*121.00.*130.00/);
 await page.waitForFunction(()=>document.querySelector('#copilot-body').hasAttribute('data-model-to-render-ms'));
 assert.equal(maxActive,1);
 await page.locator('#auto').uncheck();
 const pausedRequests=requests;
 await page.waitForTimeout(550);
 assert.equal(requests,pausedRequests,'short poll continued after auto-refresh was turned off');
 assert.match(await page.locator('#decision-reason').innerText(),/点差 21/);
 newerQuote=true;
 await page.evaluate(async()=>await requestDecision());
 assert.match(await page.locator('#decision-live-status').innerText(),/报价 可用/);
 assert.doesNotMatch(await page.locator('#decision-reason').innerText(),/点差 21/);
 expired=true;
 await page.evaluate(async()=>await requestDecision());
 assert.match(await page.locator('#decision-live-status').innerText(),/盘口.*已过期.*新闻.*已断开/);
 assert.doesNotMatch(await page.locator('#decision-reason').innerText(),/点差 21/);
 assert.equal(await page.locator('#copilot-body').getAttribute('data-receipt-to-render-ms'),null);
 await page.selectOption('#decision-position','sample-long');
 assert.equal(await page.locator('#copilot-stance').innerText(),'等待决策包');
 assert.doesNotMatch(await page.locator('#copilot-section').innerText(),/OLD_POSITION_AGNOSTIC_BRIEF/);
 for (let attempt=0; attempt<100 && !releaseLong; attempt++) await page.waitForTimeout(10);
 assert.ok(releaseLong,'long role decision request did not arrive');
 releaseLong();
 await page.waitForFunction(()=>document.querySelector('#copilot-body').textContent.includes('暂无'));
 assert.match(await page.locator('#copilot-body').innerText(),/示例多仓/);
 assert.doesNotMatch(await page.locator('#copilot-section').innerText(),/OLD_POSITION_AGNOSTIC_BRIEF/);
 liveVersion='backfill';
 await page.selectOption('#decision-position','flat');
 await page.waitForFunction(()=>document.querySelector('#decision-news'));
 await page.waitForTimeout(60);
 assert.equal(await page.locator('#copilot-body').getAttribute('data-receipt-to-render-ms'),null,'backfill reported live rendering latency');
 liveVersion='rule';
 await page.evaluate(async()=>await requestDecision());
 await page.waitForTimeout(60);
 assert.equal(await page.locator('#copilot-body').getAttribute('data-receipt-to-render-ms'),null,'a previously rendered live version reported latency again');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exit(1)});
"""
        with make_server(object(), 'unused-test-token', port=0) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f'http://127.0.0.1:{server.server_port}/'
                result = subprocess.run([node, '-e', script, browser, url],
                                        capture_output=True, text=True, timeout=30)
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_render_logic_with_dom_fixture(self):
        node=shutil.which('node')
        if not node:self.skipTest('Node unavailable')
        script=r"""
const fs=require('fs'),vm=require('vm'),assert=require('assert');
class Element {
 constructor(tag){this.tagName=tag;this.children=[];this.attrs={};this.value='';this.textContent='';this.listeners={};}
 setAttribute(k,v){this.attrs[k]=v;}
 append(...xs){this.children.push(...xs);}
 replaceChildren(...xs){this.children=xs;}
 addEventListener(k,v){this.listeners[k]=v;}
}
const elements={};
const document={getElementById:id=>elements[id]||(elements[id]=new Element('div')),createElement:t=>new Element(t),createElementNS:(_,t)=>new Element(t)};
const html=fs.readFileSync(process.argv[1],'utf8'),code=html.match(/<script>([\s\S]*)<\/script>/)[1];
const ctx={document,URL,console,setInterval:()=>0,fetch:()=>{throw Error('not called')}};vm.createContext(ctx);vm.runInContext(code,ctx);
const bars=[0,1,2].map(n=>({time:`2026-11-17T14:3${n+1}:00Z`,open:10+n,high:12+n,low:9+n,close:11+n}));
const events=[{id:'a',observed_at:bars[1].time,family:'inside_bar',status:'observed',anchors:{level:10},explanation:'<img src=x>',knowledge_references:[{title:'test',summary:'summary',counterexample:'counter',source_urls:['https://example.com','javascript:alert(1)'],sources:[{review_method:'sampled_frames',locator:'page 3',limitations:'audio not heard'}]}],uncertainty:'uncertain'},{id:'b',observed_at:bars[2].time,family:'double_bottom',status:'candidate'}];
ctx.fixture={native_indicators:{slot_count:2,items:[{symbol:'T',indicator_type:'macd',requested:{interval:'5minute',parameters:{}},returned_params:{fast_period:12},status:'AVAILABLE_SOURCE_UNKNOWN',latest:{time:'2026-11-17T14:35:00Z',values:{macd:'-1.2',signal:'0',histogram:null}},received_at:'2026-11-17T14:36:00Z',source_quality:'unknown',warmup:'unknown',points:[]},{symbol:'T',indicator_type:'supertrend',requested:{interval:'5minute',parameters:{}},status:'ERROR',latest:null,received_at:'2026-11-17T14:36:00Z',source_quality:'unknown',warmup:'unknown',points:[]}]},streams:[{symbol:'T',timeframe:'1',source:'fixture',bars,events,state:{},native_interpretation:{status:'AVAILABLE_SOURCE_UNKNOWN',source_quality:'unknown',ema20:{status:'AVAILABLE_SOURCE_UNKNOWN',value:'48.55',relation:'below'},rsi14:{status:'AVAILABLE_SOURCE_UNKNOWN',value:'40.82',explanation:'原生 RSI14 为40.82；仅描述数值。'},generated_at:'2026-11-17T14:36:00Z'}}]};
Object.assign(ctx.fixture.streams[0].native_interpretation,{
 vwap:{status:'AVAILABLE_SOURCE_UNKNOWN',value:'49.22'},
 atr14:{status:'UNAVAILABLE'},
 pivot_points:{status:'AVAILABLE_SOURCE_UNKNOWN',value:'50',values:{pivot:'50',r1:'52.75',s1:'47.25'}}
});
vm.runInContext('snapshot=fixture;render()',ctx);
function all(el,p){return [ ...(p(el)?[el]:[]), ...el.children.flatMap(x=>all(x,p)) ];}
function text(el){return [el.textContent,...el.children.map(text)].join(' ')}
function nativeText(){return text(elements['native-context'])}
function countCandles(){return all(elements.chart,x=>x.attrs.class?.split(' ').includes('candle-body')).length}
assert.equal(countCandles(),3,'need OHLC candles');
const hits=all(elements.chart,x=>x.attrs.class==='bar-hit-target');
assert.equal(hits.length,3,'exact per-bar hit targets');
hits[0].listeners.mouseenter();assert(elements['chart-tooltip'].textContent.includes('O 10'),'hover OHLC from exact bar');
assert(elements['chart-tooltip'].textContent.includes('纽约时间'),'explicit time zone');
assert.equal(hits[0].attrs.tabindex,'0','keyboard access');
hits[1].listeners.focus();assert(elements['chart-tooltip'].textContent.includes('14:32'),'focus exact timestamp');
hits[0].listeners.click();assert(elements['chart-tooltip'].textContent.includes('O 10'),'touch/click exact bar');
hits[0].listeners.keydown({key:'Escape'});assert(elements['chart-tooltip'].textContent.includes('已关闭'),'escape dismiss');
const markers=all(elements.chart,x=>x.attrs.class==='pa-event-marker');
assert.equal(markers.length,2,'observed events have markers');
assert.equal(markers[0].attrs['data-observed-at'],bars[1].time,'marker must not backpaint anchor');
markers[0].listeners.focus();assert(elements['chart-tooltip'].textContent.includes('inside_bar'),'marker exposes saved pattern');
assert(elements['chart-tooltip'].textContent.includes('<img src=x>'),'explanation must retain original plain text');
assert.equal(all(elements['chart-tooltip'],x=>x.tagName==='img').length,0,'tooltip text must not become HTML');

assert(nativeText().includes('48.55'),'primary summary missing EMA value');
assert(nativeText().includes('低于'),'primary summary needs Chinese relation');
for(const token of ['VWAP','49.22','ATR14','52.75','47.25']){
 assert(nativeText().includes(token),'intraday summary missing '+token);
}
assert(!nativeText().includes('MACD'),'absent pack key should not render');
assert(elements['native-context-evidence'].textContent.includes('generated_at'),'provenance must remain expandable');
assert(JSON.stringify(elements['native-indicators']).includes('histogram'), 'native multi-fields missing');
assert(JSON.stringify(elements['native-indicators']).includes('null'), 'null must not become zero');
assert(JSON.stringify(elements['native-indicators']).includes('ERROR'), 'failed request hidden');
ctx.fixture.streams[0].events.push({id:'basic',observed_at:bars[2].time,family:'trend_bar',status:'observed'});
vm.runInContext('render()',ctx);assert.equal(elements.events.children.length,2,'basic features should hide by default');
elements['show-basic'].checked=true;vm.runInContext('render()',ctx);assert.equal(elements.events.children.length,3,'all features toggle');elements['show-basic'].checked=false;
elements['family-filter'].value='inside_bar';vm.runInContext('render()',ctx);assert.equal(elements.events.children.length,1);
all(elements.events,x=>x.tagName==='button')[0].listeners.click();assert.equal(countCandles(),2,'future bars must hide at event focus');
assert(elements['focus-info'].textContent.includes('14:32'));
assert.equal(elements['native-indicators'].children.length,0,'historical focus leaked later native values');
assert(elements['native-notice'].textContent.includes('历史定位隐藏原生快照'));
assert(nativeText().includes('禁止后来快照回填'),'historical native primary context must hide');
assert(all(elements.chart,x=>x.attrs.class==='pa-event-marker').every(x=>Date.parse(x.attrs['data-observed-at'])<=Date.parse(bars[1].time)),'future marker leaked');
assert(!elements['native-context-evidence'].textContent.includes('48.55'),'historical focus leaked provenance values');
assert.equal(all(elements.events,x=>x.tagName==='a').length,1,'reject unsafe source URL');
assert(elements.context.textContent.includes('事件未保存语境'),'must not backfill latest context');
assert(elements['local-indicators'].textContent.includes('隐藏最新计算值'),'must not backfill local indicators');
assert(all(elements.events,x=>x.textContent==='反例 / 边界：counter').length===1,'source counterexample absent');
assert(all(elements.events,x=>x.tagName==='pre'&&x.textContent.includes('audio not heard')).length===1,'source review boundary absent');
assert(all(elements.events,x=>x.tagName==='img').length===0,'text must not become markup');
elements['clear-focus'].listeners.click();assert.equal(countCandles(),3);assert(elements['native-indicators'].children.length>0,'native values not restored');
elements['family-filter'].value='';elements['status-filter'].value='candidate';vm.runInContext('render()',ctx);assert.equal(elements.events.children.length,1);
// Default grouped mode combines multiple events at the same observed bar.
elements['family-filter'].value='';elements['status-filter'].value='';
ctx.fixture.streams[0].display={groups:[{observed_at:bars[1].time,events:[events[0],{...events[0],id:'a2',family:'ii'}],event_ids:['a','a2'],priority:2,contexts:[],context_note:'frozen'}],stats:{raw_events:3,displayed_events:2,displayed_groups:1,hidden_by_priority:1,hidden_by_cooldown:0,hidden_duplicate_ids:0,hidden_events:1,retained_groups:1},config:{min_priority:2,cooldown_minutes:15},presentation_version:'test'};
document.getElementById('event-mode').value='grouped';vm.runInContext('render()',ctx);assert.equal(elements.events.children.length,1,'same-bar group must be one row');
assert(elements['display-stats'].textContent.includes('hidden_by_priority'),'show display filtering stats');
all(elements.events,x=>x.tagName==='button')[0].listeners.click();assert.equal(countCandles(),2,'group focus must hide future bars');
elements['clear-focus'].listeners.click();
elements['event-mode'].value='raw';elements['show-basic'].checked=false;vm.runInContext('render()',ctx);assert.equal(elements.events.children.length,3,'raw mode retains original events');
ctx.fixture.streams.push({symbol:'U',timeframe:'1',source:'fixture',bars:[],events:[],state:{}});
elements.streams.value='1';elements.streams.listeners.change();assert.equal(countCandles(),0,'stream must clear old chart');assert.equal(elements.events.children.length,0);
vm.runInContext("renderChart([{time:'2026-11-18T00:00:00Z',open:10,high:12,low:9,close:11}],{symbol:'SOXL',timeframe:'D'},[])",ctx);
all(elements.chart,x=>x.attrs.class==='bar-hit-target')[0].listeners.focus();
assert(elements['chart-tooltip'].textContent.includes('交易日 2026-11-17'),'daily label must not shift to availability day');
assert(elements['chart-tooltip'].textContent.includes('日线'),'daily chart must identify the timeframe');
assert(elements['chart-tooltip'].textContent.includes('保守可知时间'),'daily availability distinct');
vm.runInContext("renderChart([{time:'2026-11-18T21:00:00+00:00',open:10,high:12,low:9,close:11}],{symbol:'SOXL',timeframe:'D'},[])",ctx);
all(elements.chart,x=>x.attrs.class==='bar-hit-target')[0].listeners.focus();
assert(elements['chart-tooltip'].textContent.includes('交易日 2026-11-18'),'canonical daily close uses NY session date');
vm.runInContext("renderNativeContext({native_interpretation:{macd:{status:'AVAILABLE_SOURCE_UNKNOWN',value:'0.3',values:{macd:'0.8',signal:'0.5',histogram:'0.3'},histogram_delta:'0.5'}}})",ctx);
for(const token of ['MACD','0.80','0.50','0.30']){
 assert(nativeText().includes(token),'daily summary missing '+token);
}
assert(!nativeText().includes('undefined'),'native fields should display without undefined');
assert.equal(vm.runInContext("displayNumber('-0.00001234')",ctx),'-0.0000123','tiny values must not display as zero');
// Python accepts consecutive bars within one millisecond. Event offsets may differ from the bar's offset.
const early='2026-11-17T14:31:00.000001Z', late='2026-11-17T14:31:00.000002Z';
const microBars=[{...bars[0],time:early},{...bars[1],time:late}];
const microEvents=[
 {...events[0],observed_at:'2026-11-17T09:31:00.000001-05:00',explanation:'early evidence'},
 {...events[1],observed_at:late,explanation:'late evidence'}
];
ctx.microFixture={streams:[{...ctx.fixture.streams[0],bars:microBars,events:microEvents,display:null}]};
elements.streams.value='0';
vm.runInContext('snapshot=microFixture;render()',ctx);
const microMarkers=all(elements.chart,x=>x.attrs.class==='pa-event-marker');
assert.equal(microMarkers.length,2,'both event timestamps must align to their individual bars');
microMarkers[0].listeners.focus();
assert(elements['chart-tooltip'].textContent.includes('early evidence'),'equivalent offset should match its bar');
assert(!elements['chart-tooltip'].textContent.includes('late evidence'),'later event evidence collided with early marker');
microMarkers[1].listeners.focus();
assert(!elements['chart-tooltip'].textContent.includes('early evidence'),'early event evidence collided with later marker');
all(elements.events,x=>x.tagName==='button').at(-1).listeners.click();
assert.equal(countCandles(),1,'historical cutoff leaked a bar one microsecond in the future');
assert.equal(elements['hero-close'].textContent,'11.00','historical cutoff leaked the latest headline close');
assert.equal(elements['hero-time'].attrs.datetime,early,'historical quote used the later bar time');
assert.equal(elements.events.children.length,1,'historical cutoff leaked an event one microsecond in the future');
assert.equal(all(elements.events,x=>x.attrs.class==='focus-row').length,1,'historical rows collided within a millisecond');
assert.equal(all(elements.chart,x=>x.attrs.class==='focus-line').length,1,'historical chart focus collided within a millisecond');
assert.equal(all(elements.chart,x=>x.attrs.class==='time-tick')[0].attrs['data-time'],early,'time axis used the later bar');
elements['clear-focus'].listeners.click();
vm.runInContext("renderChart([{time:'2026-11-17T14:31:00Z',open:1e9,high:1e9+.13,low:1e9-.15,close:1e9+.10}], {symbol:'T',timeframe:'1'})",ctx);
const prices=all(elements.chart,x=>x.attrs.class==='price-tick').map(x=>x.textContent);
assert(prices.length>2,'large-price axis missing grid lines');
assert.equal(new Set(prices).size,prices.length,'large prices collapsed into duplicate tick labels');
(async()=>{
 let resolves=[];ctx.fetch=()=>new Promise(r=>resolves.push(r));
 const first=vm.runInContext('refresh()',ctx),second=vm.runInContext('refresh()',ctx);
 const newer={streams:[{symbol:'U',timeframe:'1',source:'fixture',bars:[],events:[],state:{},freshness:'NEW'}]};
 resolves[1]({ok:true,json:async()=>newer});await second;
 resolves[0]({ok:true,json:async()=>ctx.fixture});await first;
 assert(elements.status.textContent.startsWith('NEW'),'stale response replaced newer snapshot');
 ctx.fetch=async()=>({ok:false,status:401});await vm.runInContext('refresh()',ctx);
 assert(elements.status.textContent.startsWith('已断开'),'failure must mark stale display');
 assert(elements['native-notice'].textContent.startsWith('已断开'),'native failure must explicitly mark stale');
 assert(nativeText().trim().startsWith('已断开'),'primary native context must clear on fetch failure');
assert(!elements['native-context-evidence'].textContent.includes('48.55'),'disconnect leaked provenance values');
 assert.equal(elements['native-indicators'].children.length,0,'stale native values must hide');
 assert(!JSON.stringify(elements).includes('not-a-real-secret'),'credential rendered in output');
 ctx.copilotFixture={streams:[{symbol:'SOXL',timeframe:'5',source:'robinhood:5minute:regular:split',bars,events,transport_rtt_ms:9.5,quote_telemetry:{bid:12.99,ask:13.01,mid:13.0,spread:0.02,spread_bps:15.38},state:{context:'trend_up'},native_interpretation:{status:'UNAVAILABLE'},summary:{decision_brief:{stance:'CANDIDATE_WATCH',order_environment:'STOP_ORDER_FAVORED',market_cycle_read:{context:'trend_up',phase:'strong_trend_up',efficiency_20:0.78,range_location_pct:0.85,volatility_regime:'NORMAL',rvol_20:1.4,overnight_gap_atr:0.3},htf_context:{htf_timeframe:'D',htf_source:'robinhood:day:regular:split',htf_context:'trend_up',htf_ema20_relation:'above',alignment:'ALIGNED',htf_freshness:'RECENT',htf_readiness:'READY_FOR_RESEARCH',htf_levels_near_price:[{label:'HTF SwHi',price:14.2}]},setups_evaluated:[{family:'double_bottom',status:'confirmed',direction:'long',planned_rr:1.6,current_close_rr:1.5,early_rr:2.0,breakout_bar_rr:2.2,path_blocked:true,blocking_levels:[{label:'R1',price:13.4,headroom_r:0.4}],quote_feasibility:{spread_bps:15.38,spread_to_target_ratio:0.18,cost_warning:true},empirical_baseline:{n:12,target_before_stop_rate:0.58,low_sample_warning:false,probability:null}}],pro_reasons:['Aligned with HTF <script>bad</script>'],con_reasons:['Path blocked at R1'],invalidation_playbook:['IF close <= 11.5 THEN exit']}}}]};
 elements.streams.value='0';
 vm.runInContext('snapshot=copilotFixture;nativeStale=false;focusEvent=null;render()',ctx);
 assert.equal(elements['copilot-stance'].textContent,'CANDIDATE_WATCH');
 assert.equal(elements['copilot-env'].textContent,'STOP_ORDER_FAVORED');
 const copilotText=text(elements['copilot-body']);
 for(const tok of ['PATH BLOCKED','COST WARNING','HTF SwHi','14.20','15.4 bps','9.5 ms','Aligned with HTF <script>bad</script>','IF close <= 11.5 THEN exit','probability=None']){
  assert(copilotText.includes(tok),'decision brief missing '+tok);
 }
 assert.equal(all(elements['copilot-body'],x=>x.tagName==='script').length,0,'script tag injected in decision brief');
 all(elements.events,x=>x.tagName==='button')[0].listeners.click();
 assert(text(elements['copilot-body']).includes('历史定位隐藏最新决策简报'),'historical focus leaked latest decision brief');
 assert(!text(elements['copilot-body']).includes('PATH BLOCKED'),'historical focus leaked latest blocking status');
 elements['clear-focus'].listeners.click();
 assert(text(elements['copilot-body']).includes('PATH BLOCKED'),'clear focus did not restore decision brief');
 ctx.fetch=async()=>({ok:false,status:401});await vm.runInContext('refresh()',ctx);
 assert.equal(elements['copilot-stance'].textContent,'已断开','disconnect must mark decision brief stale');
 assert(text(elements['copilot-body']).includes('已断开'),'disconnect must hide decision brief');
 console.log('ok');
})().catch(e=>{console.error(e);process.exit(1)});
"""
        p=subprocess.run([node,'-e',script,str(ROOT/'pa_lens/dashboard.html')],capture_output=True,text=True,timeout=10)
        self.assertEqual(p.returncode,0,p.stderr)

    def test_thread_panel_freezes_market_and_ignores_late_response(self):
        from contextlib import closing
        from datetime import datetime
        import tempfile
        from unittest.mock import patch

        from examples.pa.thread_demo import seed
        from pa_lens.service import Journal
        from tests.test_service import store_dashboard_test_choices

        class LocalImportClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromisoformat('2026-12-05T18:45:02Z').astimezone(tz)

        node = shutil.which('node')
        browser = next((path for path in (
            shutil.which('chromium'), shutil.which('google-chrome'),
            '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
        ) if path and Path(path).is_file()), None)
        if not node or not browser:
            self.skipTest('optional Node/Chromium unavailable')
        if subprocess.run([node, '-e', "require('playwright')"], capture_output=True).returncode:
            self.skipTest('optional Playwright unavailable')

        script = r"""
const {chromium}=require('playwright');
const assert=require('node:assert/strict');
(async()=>{
 const browser=await chromium.launch({headless:true,executablePath:process.argv[1],
  args:['--no-sandbox','--no-proxy-server']});
 try {
  const page=await browser.newPage({viewport:{width:390,height:844}});
  page.setDefaultTimeout(8000);
  const a='2026-12-04T15:05:20Z', b='2026-12-04T15:15:20Z', c='2026-12-04T15:01:05Z';
  let held, release;
  await page.route('**/threads?*', async route=>{
   const result=await route.fetch();
   const query=new URL(route.request().url()).searchParams;
   const date=Date.parse(query.get('as_of'));
   const json=await result.json();
   if (date===Date.parse(b)) {
    held=true;
    await new Promise(done=>{release=done;});
   }
   if (date===Date.parse(c)) {
    for (const thread of json.threads) {
     thread.evidence.find(ref=>ref.kind==='news').headline='<img src=x onerror=window.pwned=true> News version';
    }
   }
   await route.fulfill({json});
  });
  await page.goto(process.argv[2]+'/?as_of='+encodeURIComponent(a)+'&thread_id=B');
  await page.locator('#token').fill('local synthetic panel token');
  await page.locator('#connect').click();
  await page.waitForFunction(()=>document.querySelector('[data-thread-id=B]')?.textContent.includes('20 股'));
  assert.equal(await page.locator('html').getAttribute('lang'),'zh-CN');
  const english=await browser.newPage({viewport:{width:390,height:844}});
  const englishUrl=new URL(page.url());
  englishUrl.searchParams.set('lang','en');
  await english.goto(englishUrl.href);
  assert.equal(await english.locator('html').getAttribute('lang'),'en');
  assert.equal(await english.locator('#connect').innerText(),'Load / refresh');
  await english.locator('#token').fill('local synthetic panel token');
  await english.locator('#connect').click();
  const shortPlan=english.locator('[data-thread-id=B]');
  await shortPlan.waitFor();
  assert.match(await shortPlan.innerText(),/20 shares.*Breakout invalidated/s);
  assert.equal(await english.locator('#chart-heading').innerText(),'Price chart');
  assert.equal(await english.locator('#copilot-heading').innerText(),'Thread details');
  assert.equal(await english.locator('#thread-timeline-heading').innerText(),'Decision timeline');
  assert.match(await english.locator('[data-replay-anchor=opening]').innerText(),/First 5m close/);
  assert.equal(await english.evaluate(()=>document.documentElement.scrollWidth),390);
  await english.locator('#workbench-toggle').click();
  await english.locator('#decision-state').waitFor();
  assert.equal(await english.locator('#copilot-heading').innerText(),'Decision Brief');
  assert.equal(await english.locator('#chart').getAttribute('aria-label'),'Closed OHLC candlestick chart');
  await english.locator('#language').selectOption('zh-CN');
  await english.waitForFunction(()=>document.documentElement.lang==='zh-CN');
  assert.equal(new URL(english.url()).searchParams.get('as_of'),a);
  assert.equal(new URL(english.url()).searchParams.get('thread_id'),'B');
  assert.equal(await english.locator('#connect').innerText(),'读取 / 刷新');
  await english.close();
  const clock=await page.locator('#hero-time').innerText();
  assert.match(clock,/10:05:20/);
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth),390);
  assert.equal(await page.locator('#auto-control').isVisible(),false);
  const plan=id=>page.locator('[data-thread-id="'+id+'"]');
  assert.match(await plan('A').innerText(),/100 股.*1D.*继续持有/s);
  assert.match(await plan('B').innerText(),/20 股.*5m.*突破失效/s);
  assert.equal(await page.locator('.workbench-guide[data-price="95"]').count(),1);
  assert.equal(await page.locator('.workbench-guide[data-price="96"]').count(),1);
  await page.locator('.thread-evidence-row').filter({hasText:'$98.80'}).first().click();
  assert.match(await page.locator('#focus-info').innerText(),/10:05:00/);
  assert.match(await page.locator('#chart-tooltip').innerText(),/C 98.80/);
  for (const id of ['A','B','A']) {
   await plan(id).click();
   assert.equal(await page.locator('#hero-time').innerText(),clock);
   assert.equal(await plan(id).getAttribute('aria-pressed'),'true');
  }
  await page.locator('[data-chart-period="1m"]').click();
  await page.waitForFunction(()=>document.querySelector('[data-chart-period="1m"]').getAttribute('aria-pressed')==='true');
  assert.equal(await page.locator('#hero-time').innerText(),clock);
  assert.match(await plan('A').innerText(),/确认 1D/);
  const anchor=id=>page.locator('#thread-navigation [data-replay-anchor="'+id+'"]');
  await anchor('protection').click();
  for (let i=0;i<80 && !held;i++) await page.waitForTimeout(25);
  assert.ok(held,'later cutoff must be in flight');
  await anchor('news').click();
  await page.waitForFunction(()=>document.querySelector('#hero-time').textContent.includes('10:01:05'));
  release();
  await page.waitForTimeout(200);
  assert.match(await page.locator('#hero-time').innerText(),/10:01:05/);
  assert.match(await plan('A').innerText(),/背景观察/);
  assert.match(await plan('B').innerText(),/立即关注/);
  await plan('B').click();
  await page.locator('.thread-evidence-row').filter({hasText:'News version'}).first().click();
  const evidence=page.locator('#thread-evidence-inspector');
  assert.match(await evidence.innerText(),/<img src=x.*News version/);
  assert.match(await evidence.innerText(),/10:01:00.*10:01:05/s);
  assert.equal(await evidence.locator('img').count(),0);
  assert.equal(await page.evaluate(()=>window.pwned),undefined);
  const checkCitations=async title=>{
   const model=page.locator('.thread-model').filter({has:page.locator('summary', {hasText:title})});
   await model.locator('summary').first().click();
   const quote=model.locator('[data-cited-id][data-citation-side=supporting]').filter({hasText:'BBO'});
   await quote.locator('summary').click();
   assert.match(await quote.innerText(),/evidence:1.*synthetic_demo_quote.*10:00:57.*\$101\.90 × 90 股.*\$102\.30 × 60 股/s);
   const depth=model.locator('[data-cited-id]').filter({hasText:'L2'});
   await depth.locator('summary').click();
   assert.match(await depth.innerText(),/evidence:6.*synthetic_demo_depth.*\$101\.84.*\$102\.36.*5 \/ 5.*7 \/ 7/s);
  };
  await page.locator('[data-chart-period="1D"]').click();
  await page.waitForFunction(()=>document.querySelector('[data-chart-period="1D"]').getAttribute('aria-pressed')==='true');
  await checkCitations('事后模拟复算');
  await plan('A').click();
  assert.equal(await page.locator('[data-cited-id]').count(),0);
  await plan('B').click();
  await anchor('before-news').click();
  await page.waitForFunction(()=>document.querySelector('#hero-time').textContent.includes('10:01:04'));
  await checkCitations('模拟模型');
  await anchor('opening').click();
  await page.waitForFunction(()=>document.querySelector('#hero-time').textContent.includes('09:35:00'));
  assert.equal(await page.locator('[data-cited-id]').count(),0);

  const monday=await browser.newPage({viewport:{width:390,height:844}});
  monday.setDefaultTimeout(8000);
  await monday.goto(process.argv[3]+'/?as_of='+encodeURIComponent('2026-12-07T14:35:05Z')+'&thread_id=A');
  await monday.locator('#token').fill('local synthetic panel token');
  await monday.locator('#connect').click();
  await monday.locator('.thread-evidence-row').filter({hasText:'模拟更正'}).first().click();
  const correction=monday.locator('#thread-evidence-inspector');
  const timestamp=label=>correction.locator('dt').filter({hasText:label}).first()
   .evaluate(dt=>dt.nextElementSibling.textContent);
  assert.equal(await timestamp('原始发布时间'),'12-04 10:23:50 ET');
  assert.equal(await timestamp('来源更新时间'),'12-07 09:35:00 ET');
  assert.equal(await timestamp('模拟可见时间'),'12-07 09:35:05 ET');
  assert.equal(await timestamp('本地导入时间'),'12-05 13:45:02 ET');
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exit(1)});
"""
        with tempfile.TemporaryDirectory() as directory:
            with patch('examples.pa.thread_demo.datetime', LocalImportClock):
                demo = seed(Path(directory))
            provenance = json.loads(Path(demo['provenance']).read_text())
            anchors = json.loads(Path(demo['replay_anchors']['2026-12-04']).read_text())
            with closing(Journal(demo['database'])) as journal:
                journal.configure_thread_monitor(source_provenance=provenance)
                store_dashboard_test_choices(journal)
                with patch('pa_lens.replay._utc_now', return_value=datetime.fromisoformat('2026-12-08T00:00:00Z')):
                    monday = make_server(journal, 'local synthetic panel token', port=0, replay_session='2026-12-07')
                with make_server(journal, 'local synthetic panel token', port=0, replay_session='2026-12-04',
                                 thread_replay_anchors=anchors) as server, monday:
                    worker = threading.Thread(target=server.serve_forever, daemon=True)
                    worker.start()
                    monday_worker = threading.Thread(target=monday.serve_forever, daemon=True)
                    monday_worker.start()
                    try:
                        address = f'http://127.0.0.1:{server.server_port}/'
                        monday_address = f'http://127.0.0.1:{monday.server_port}/'
                        result = subprocess.run([node, '-e', script, browser, address, monday_address],
                                                capture_output=True, text=True, timeout=60)
                    finally:
                        server.shutdown()
                        monday.shutdown()
                        worker.join()
                        monday_worker.join()
        if result.returncode and 'socket() failed: Operation not permitted' in result.stderr:
            self.skipTest('Chromium blocked by environment socket policy')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_thread_panel_calls_out_open_intraday_allocation_at_session_close(self):
        from contextlib import closing
        from datetime import datetime
        import tempfile
        from unittest.mock import patch

        from pa_lens.service import Journal
        from tests.test_thread_frames import bar, ingest_at

        node = shutil.which('node')
        browser = next((path for path in (
            shutil.which('chromium'), shutil.which('google-chrome'),
            '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
        ) if path and Path(path).is_file()), None)
        if not node or not browser:
            self.skipTest('optional Node/Chromium unavailable')
        if subprocess.run([node, '-e', "require('playwright')"], capture_output=True).returncode:
            self.skipTest('optional Playwright unavailable')

        opening = '2026-12-04T14:30:00Z'
        close = '2026-12-04T21:00:00Z'
        basis = {'adjustment':'none', 'version':'closing-test'}

        class FixedReceipt(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromisoformat(opening).astimezone(tz)

        script = r"""
const {chromium}=require('playwright');
const assert=require('node:assert/strict');
(async()=>{
 const browser=await chromium.launch({headless:true,executablePath:process.argv[1],
  args:['--no-sandbox','--no-proxy-server']});
 try {
  const page=await browser.newPage();
  const url=new URL(process.argv[2]);
  url.searchParams.set('as_of','2026-12-04T21:00:00Z');
  url.searchParams.set('thread_id','B');
  await page.goto(url.href);
  await page.locator('#token').fill('test close token');
  await page.locator('#connect').click();
  const row=page.locator('[data-thread-id=B]');
  const state=row.locator('.thread-plan-state');
  const stops=target=>target.locator('#thread-chart-levels [data-level-kind=active_stop]').allTextContents();
  const guides=target=>target.locator('.workbench-guide[data-level-kind=active_stop]')
   .evaluateAll(lines=>lines.map(line=>Number(line.dataset.price)));
  await state.waitFor();
  assert.match(await row.innerText(),/20 股.*到期，需人工复核/s);
  assert.equal(await state.getAttribute('data-tone'),'warning');
  assert.match(await page.locator('.thread-action.caution').innerText(),/收盘仍持有 20 股.*需要人工复核/);
  assert.match(await page.locator('#hero-close').innerText(),/101/);
  assert.deepEqual(await stops(page),['B 已生效保护$95.00']);
  assert.deepEqual(await guides(page),[95]);
  await page.locator('[data-thread-id=S]').click();
  await page.waitForFunction(()=>document.querySelector('#status')?.textContent === '合成回放');
  assert.match(await page.locator('#hero-close').innerText(),/108/);
  assert.deepEqual(await stops(page),['S 已生效保护$105.00']);
  assert.deepEqual(await guides(page),[105]);
  await row.click();
  await page.waitForFunction(()=>document.querySelector('#status')?.textContent === '历史回放');
  assert.match(await row.innerText(),/20 股.*到期，需人工复核/s);
  assert.match(await page.locator('#hero-close').innerText(),/101/);
  assert.deepEqual(await guides(page),[95]);

  const live=await browser.newPage();
  const liveUrl=new URL(process.argv[3]);
  liveUrl.searchParams.set('as_of','2026-12-04T14:30:00Z');
  liveUrl.searchParams.set('thread_id','B');
  let latestQuery;
  live.on('request', req=>{
   const next=new URL(req.url());
   if (next.pathname === '/threads') latestQuery=next.searchParams;
  });
  await live.goto(liveUrl.href);
  await live.locator('#token').fill('test close token');
  const loaded=live.waitForResponse(response=>new URL(response.url()).pathname === '/threads');
  await live.locator('#connect').click();
  const empty=await (await loaded).json();
  assert.equal(empty.chart.bars.length,0);
  assert.equal(empty.threads[0].market_snapshot_id,empty.threads[1].market_snapshot_id);
  assert.notEqual(empty.threads[0].market_tape,empty.threads[1].market_tape);
  await live.locator('[data-thread-id=B]').waitFor();
  const clock=await live.locator('#hero-time').getAttribute('datetime');
  assert.match(clock,/2026-12-04T14:30:00/);
  assert.deepEqual(await stops(live),['B 已生效保护$95.00']);
  await live.locator('[data-thread-id=S]').click();
  await live.waitForFunction(()=>document.querySelector('[data-thread-id=S]')?.getAttribute('aria-pressed') === 'true');
  assert.equal(latestQuery.get('as_of'),clock);
  assert.equal(await live.locator('#hero-time').getAttribute('datetime'),clock);
  assert.deepEqual(await stops(live),['S 已生效保护$105.00']);
  await live.locator('[data-thread-id=B]').click();
  await live.waitForFunction(()=>document.querySelector('[data-thread-id=B]')?.getAttribute('aria-pressed') === 'true');
  assert.equal(latestQuery.get('as_of'),clock);
  assert.deepEqual(await stops(live),['B 已生效保护$95.00']);
 } finally { await browser.close(); }
})().catch(error=>{ console.error(error); process.exitCode=1; });
"""
        with tempfile.TemporaryDirectory() as directory, closing(Journal(Path(directory) / 'close.sqlite3')) as journal:
            journal.configure_thread_monitor(source_provenance={
                source: {'price_basis':basis} for source in ('z-observed-tape', 'synthetic-tape')})
            plan = dict(thesis='Closing fixture', holding_horizon='intraday',
                        decision_tf='5m', observe_tf='5m', price_basis=basis,
                        hard_stop={'id':'stop','comparator':'lte','level_usd':95,
                                   'clock':{'kind':'bar_close','timeframe':'5m'}})
            with patch('pa_lens.trade_threads.datetime', FixedReceipt):
                journal.append_thread_event(dict(type='opened', operation_id='open-b', thread_id='B',
                    symbol='GOOGL', source='fixture', effective_at=opening, plan=plan),
                    expected_revision=0)
                journal.append_thread_event(dict(type='fill', operation_id='buy-b', thread_id='B',
                    symbol='GOOGL', source='fixture', effective_at=opening, fill_id='buy-b', side='buy',
                    price_usd=101, shares=20, price_basis=basis, allocations=[{'thread_id':'B','shares':20}]),
                    expected_revision=1)
            journal.append_thread_event(dict(type='opened', operation_id='open-s', thread_id='S',
                symbol='GOOGL', source='fixture', effective_at=opening, mode='synthetic',
                recorded_at=opening, plan=plan | {'hard_stop':plan['hard_stop'] | {'level_usd':105}}),
                expected_revision=0)
            journal.append_thread_event(dict(type='fill', operation_id='buy-s', thread_id='S',
                symbol='GOOGL', source='fixture', effective_at=opening, mode='synthetic', recorded_at=opening,
                fill_id='buy-s', side='buy', price_usd=108, shares=10, price_basis=basis,
                allocations=[{'thread_id':'S','shares':10}]), expected_revision=1)
            ingest_at(journal, bar(close, timeframe='5', price=101, source='z-observed-tape'), close)
            ingest_at(journal, bar(close, timeframe='5', price=108, source='synthetic-tape'), close, historical=True)
            future = datetime.fromisoformat('2026-12-08T00:00:00Z')
            with patch('pa_lens.replay._utc_now', return_value=future):
                server = make_server(journal, 'test close token', port=0, replay_session='2026-12-04')
            with server, make_server(journal, 'test close token', port=0) as live:
                workers = [threading.Thread(target=item.serve_forever, daemon=True) for item in (server, live)]
                for worker in workers:
                    worker.start()
                try:
                    addresses = [f'http://127.0.0.1:{item.server_port}/' for item in (server, live)]
                    with patch('pa_lens.service._decision_clock', return_value=future):
                        result = subprocess.run([node, '-e', script, browser, *addresses],
                                                capture_output=True, text=True, timeout=35)
                finally:
                    server.shutdown()
                    live.shutdown()
                    for worker in workers:
                        worker.join()
            self.assertEqual(20, journal.thread_at('B', as_of=close)['allocated_shares'])
        if result.returncode and 'socket() failed: Operation not permitted' in result.stderr:
            self.skipTest('Chromium blocked by environment socket policy')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
