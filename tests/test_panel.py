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
