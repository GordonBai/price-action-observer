import json
from contextlib import closing
from dataclasses import asdict
import tempfile
import shutil
import subprocess
import threading
import sqlite3
import sys
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from pa_lens.service import Journal, make_server
from pa_lens.core import Config


def sample(minute=1, source='test'):
    return dict(symbol='SOXL', timeframe='1', time=f'2026-11-17T14:{minute:02d}:00Z', open=10.0,
                high=11.0, low=9.0, close=10.5, volume=100, source=source)


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'bars.sqlite'
        self.journal = Journal(self.path)

    def tearDown(self):
        self.journal.close()
        self.tmp.cleanup()

    def test_duplicate_is_idempotent_and_restart_rebuilds(self):
        a = self.journal.ingest(sample())
        self.assertFalse(a['duplicate'])
        self.assertTrue(self.journal.ingest(sample())['duplicate'])
        before = self.journal.snapshot()['streams'][0]
        self.assertEqual(before['bar_count'], 1)
        self.journal.close()
        self.journal = Journal(self.path)
        after = self.journal.snapshot()['streams'][0]
        self.assertEqual(before['state'], after['state'])
        self.assertEqual(after['bar_count'], 1)

    def test_restart_with_changed_rules_is_rejected(self):
        self.journal.ingest(sample())
        self.journal.close()
        with self.assertRaises(ValueError):
            Journal(self.path, Config(pivot_left=3))
        # A failed constructor must release its file lock.
        self.journal = Journal(self.path)

    def test_code_and_version_metadata_match_on_restart(self):
        self.journal.ingest(sample())
        for key in ('engine_version', 'core_sha256'):
            rows = dict(self.journal.conn.execute('SELECT key,value FROM metadata'))
            self.assertIn(key, rows)
            original = rows[key]
            self.journal.conn.execute('UPDATE metadata SET value=? WHERE key=?', ('changed', key))
            self.journal.conn.commit()
            self.journal.close()
            with self.assertRaisesRegex(ValueError, 'new database'):
                Journal(self.path)
            with closing(sqlite3.connect(str(self.path))) as conn:
                with conn:
                    conn.execute('UPDATE metadata SET value=? WHERE key=?', (original, key))
            self.journal = Journal(self.path)

    def test_legacy_journal_without_code_identity_fails_closed(self):
        self.journal.ingest(sample())
        self.journal.conn.execute("DELETE FROM metadata WHERE key != 'config_hash'")
        self.journal.conn.commit()
        self.journal.close()
        with self.assertRaisesRegex(ValueError, 'new database'):
            Journal(self.path)

    def test_second_instance_cannot_diverge_and_close_allows_reopen(self):
        self.journal.ingest(sample())
        with self.assertRaisesRegex(RuntimeError, 'already in use'):
            Journal(self.path)
        self.journal.close()
        self.journal = Journal(self.path)
        self.journal.ingest(sample(2))
        self.assertEqual(self.journal.snapshot()['streams'][0]['bar_count'], 2)

    def test_another_process_cannot_open_active_journal(self):
        code = "from pa_lens.service import Journal; import sys; Journal(sys.argv[1])"
        result = subprocess.run([sys.executable, '-c', code, str(self.path)],
                                cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('already in use', result.stderr)

    def test_memory_journals_are_independent_and_close_idempotent(self):
        a, b = Journal(':memory:'), Journal(':memory:')
        try:
            a.ingest(sample())
            self.assertEqual(b.snapshot()['streams'], [])
        finally:
            a.close()
            a.close()
            b.close()

    def test_snapshot_readiness_separates_warmup_stale_and_ready(self):
        self.assertFalse(self.journal.snapshot()['ready'])
        self.assertEqual(self.journal.snapshot()['readiness'], 'WAITING_FOR_DATA')
        self.journal.ingest(sample())
        now = datetime(2026,11,17,14,1,tzinfo=timezone.utc)
        self.assertEqual(self.journal.snapshot(now)['streams'][0]['readiness'], 'WARMUP')
        for minute in range(2, 7):
            self.journal.ingest(sample(minute))
        ready = self.journal.snapshot(datetime(2026,11,17,14,6,tzinfo=timezone.utc))
        self.assertTrue(ready['ready'])
        self.assertEqual(ready['readiness'], 'READY_FOR_RESEARCH')
        self.assertFalse(self.journal.snapshot(datetime(2026,11,18,14,6,tzinfo=timezone.utc))['ready'])
        self.assertFalse(ready['live_verified'])

    def test_revision_and_out_of_order_do_not_corrupt_journal(self):
        self.journal.ingest(sample(2))
        changed = sample(2)
        changed['close'] = 10.7
        with self.assertRaises(ValueError):
            self.journal.ingest(changed)
        with self.assertRaises(ValueError):
            self.journal.ingest(sample(1))
        self.assertEqual(self.journal.snapshot()['streams'][0]['bar_count'], 1)

    def test_invalid_or_nonfinal_bar_rejected(self):
        for key, value in [('high', 8), ('close', float('nan')), ('bar_closed', False), ('final', False)]:
            bar = sample()
            bar[key] = value
            with self.assertRaises(ValueError):
                self.journal.ingest(bar)
        self.assertEqual(self.journal.snapshot()['streams'], [])

    def test_future_bar_rejected_without_state_mutation(self):
        bar = sample()
        bar['time'] = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        with self.assertRaises(ValueError):
            self.journal.ingest(bar)
        self.assertEqual(self.journal.snapshot()['streams'], [])

    def test_streams_are_separate(self):
        self.journal.ingest(sample(source='one'))
        self.journal.ingest(sample(source='two'))
        self.assertEqual(len(self.journal.snapshot()['streams']), 2)

    def test_stream_limit_rejects_new_symbols_but_accepts_existing(self):
        for i in range(64):
            self.journal.ingest(sample(source=f'feed-{i}'))
        with self.assertRaisesRegex(ValueError, 'stream limit'):
            self.journal.ingest(sample(source='feed-65'))
        self.assertTrue(self.journal.ingest(sample(source='feed-0'))['duplicate'])

    def test_webhook_maps_candle_and_close_time(self):
        bar = sample()
        packet = dict(schema='ai-agent-lens/v1', symbol='SOXL', timeframe='1', time=bar['time'],
                      candle={k: bar[k] for k in ('open','high','low','close','volume')})
        self.journal.ingest(packet, webhook=True)
        row = self.journal.snapshot()['streams'][0]
        self.assertEqual(row['bars'][0]['time'], bar['time'])
        self.assertEqual(row['source'], 'tradingview')
        with self.assertRaises(ValueError):
            self.journal.ingest(dict(packet, schema='other'), webhook=True)

    def test_stale_is_visible_without_calling_service_live(self):
        self.journal.ingest(sample())
        health = self.journal.health(datetime(2026,11,18,14,0,tzinfo=timezone.utc))
        self.assertEqual(health['status'], 'STALE')
        self.assertGreater(health['streams'][0]['age_seconds'], 3600)
        self.assertFalse(health['live_verified'])

    def test_daily_snapshot_uses_calendar_freshness_and_retains_300_bars(self):
        from pa_lens.timeframes import daily_close
        for d in ('2026-11-09', '2026-11-10', '2026-11-11', '2026-11-12', '2026-11-13'):
            self.journal.ingest(dict(symbol='SOXL', timeframe='D', time=daily_close(d).isoformat(),
                                     open=10.0, high=11.0, low=9.0, close=10.5, volume=100, source='test'))
        sunday = self.journal.snapshot(datetime(2026, 11, 16, 1, 0, tzinfo=timezone.utc))
        self.assertEqual(sunday['streams'][0]['freshness'], 'RECENT')
        self.assertTrue(sunday['ready'])
        monday_late = self.journal.snapshot(datetime(2026, 11, 16, 23, 30, tzinfo=timezone.utc))
        self.assertEqual(monday_late['streams'][0]['freshness'], 'STALE')
        self.assertFalse(monday_late['ready'])
        self.assertEqual(self.journal.streams[('SOXL', 'D', 'test')]['bars'].maxlen, 300)
        self.assertEqual(self.journal.streams[('SOXL', 'D', 'test')]['events'].maxlen, 500)

    def test_audit_edge_payload_reaches_journal_decision_brief(self):
        from pa_lens.audit import audit_bars, summarize_conditional_edge
        from pa_lens.replay import load_bars

        fixture = Path(__file__).resolve().parents[1] / 'examples/pa/synthetic_double_bottom.jsonl'
        bars = load_bars(fixture)
        rows = audit_bars(bars)['events']
        baseline = {'schema': 'pa-lens/audit-edge-v1',
                    'conditional_edge': summarize_conditional_edge(rows)}
        confirmation = next(row['event'] for row in rows if row['event']['family'] == 'double_bottom'
                            and row['event']['status'] == 'confirmed')
        for bar in bars:
            self.journal.ingest(asdict(bar))
            if bar.time == confirmation['observed_at']:
                break
        summary = self.journal.snapshot(edge_baseline=baseline)['streams'][0]['summary']
        setup = next(s for s in summary['decision_brief']['setups_evaluated'] if s['family'] == 'double_bottom')
        historical = setup['empirical_baseline']
        self.assertGreaterEqual(historical['n'], 1)
        self.assertEqual(historical['context'], confirmation['context'])
        self.assertEqual(historical['volatility_regime'], confirmation['volatility_regime'])
        self.assertIsNone(historical['probability'])

    def test_htf_stream_lookup_prefers_compatible_daily_and_clamps_future(self):
        from pa_lens.timeframes import calendar, daily_close
        sessions = [str(d.date()) for d in calendar().sessions_in_range('2026-11-02', '2026-11-17')][-8:]
        # Upward daily trend across first 7 sessions, plus one later session ahead of intraday
        for idx, day_str in enumerate(sessions[:-1]):
            px = 20.0 + idx * 2.0
            self.journal.ingest(dict(symbol='SOXL', timeframe='D', time=daily_close(day_str).isoformat(),
                                     open=px, high=px + 1.5, low=px - 0.5, close=px + 1.2, volume=1000,
                                     source='robinhood:day:regular:split'))
        # Alternate incompatible daily stream (downward) should lose to compatible robinhood:day
        for idx, day_str in enumerate(sessions[:-1]):
            px = 50.0 - idx * 2.0
            self.journal.ingest(dict(symbol='SOXL', timeframe='D', time=daily_close(day_str).isoformat(),
                                     open=px, high=px + 0.5, low=px - 1.5, close=px - 1.2, volume=1000,
                                     source='manual'))
        # Hourly stream also present, should lose to 'D'
        self.journal.ingest(dict(symbol='SOXL', timeframe='60', time=f'{sessions[-2]}T15:30:00Z',
                                 open=30.0, high=31.0, low=29.5, close=30.5, volume=500,
                                 source='robinhood:hour:regular:split'))
        # Intraday 5m bars on the final session
        t0 = datetime.fromisoformat(f'{sessions[-1]}T14:35:00+00:00')
        for m in range(6):
            px = 34.0 + m * 0.5
            self.journal.ingest(dict(symbol='SOXL', timeframe='5', time=(t0 + timedelta(minutes=m * 5)).isoformat(),
                                     open=px, high=px + 0.4, low=px - 0.1, close=px + 0.35, volume=200,
                                     source='robinhood:5minute:regular:split'))
        # Also ingest a future daily bar on sessions[-1] (closes at 21:00Z, AFTER 15:00Z intraday)
        self.journal.ingest(dict(symbol='SOXL', timeframe='D', time=daily_close(sessions[-1]).isoformat(),
                                 open=35.0, high=99.0, low=5.0, close=10.0, volume=9999,
                                 source='robinhood:day:regular:split'))
        self.journal.record_quote_telemetry(
            {'SOXL': {'bid': 36.8, 'ask': 36.85, 'mid': 36.825, 'spread': 0.05, 'spread_bps': 13.5777}},
            rtt_ms=12.5, checked_at=f'{sessions[-1]}T15:00:00Z',
        )
        now = datetime.fromisoformat(f'{sessions[-1]}T15:05:00+00:00')
        snap = self.journal.snapshot(now)
        intraday = next(s for s in snap['streams'] if s['timeframe'] == '5')
        htf = intraday['summary']['htf_alignment']
        self.assertIsNotNone(htf)
        self.assertEqual(htf['htf_timeframe'], 'D')
        self.assertEqual(htf['htf_source'], 'robinhood:day:regular:split')
        self.assertEqual(htf['htf_context'], 'trend_up')
        self.assertEqual(htf['alignment'], 'ALIGNED')
        self.assertIn(htf['htf_freshness'], ('RECENT', 'STALE'))
        self.assertEqual(htf['htf_readiness'], 'READY_FOR_RESEARCH')
        # Future daily close (high=99, low=5) MUST NOT leak into HTF levels
        self.assertFalse(any(lvl['price'] == 99.0 or lvl['price'] == 5.0 for lvl in htf['htf_levels_near_price']))
        self.assertEqual(intraday['quote_telemetry']['spread_bps'], 13.5777)
        health = self.journal.health(now)
        self.assertEqual(health['quotes_rtt_ms'], 12.5)
        self.assertEqual(health['streams'][0]['quote_telemetry']['bid'], 36.8)

    def test_htf_falls_back_to_coarsest_intraday_when_no_daily(self):
        for i in range(6):
            px = 100.0 + i * 1.5
            self.journal.ingest(dict(symbol='NVDA', timeframe='60', time=f'2026-11-17T{15 + i:02d}:30:00Z',
                                     open=px, high=px + 1.0, low=px - 0.2, close=px + 0.9, volume=500, source='manual'))
        t0 = datetime(2026, 11, 17, 20, 35, tzinfo=timezone.utc)
        for i in range(6):
            px = 108.0 + i * 0.2
            self.journal.ingest(dict(symbol='NVDA', timeframe='5', time=(t0 + timedelta(minutes=i * 5)).isoformat(),
                                     open=px, high=px + 0.3, low=px - 0.1, close=px + 0.2, volume=100, source='other'))
        snap = self.journal.snapshot(datetime(2026, 11, 17, 21, 5, tzinfo=timezone.utc))
        s5 = next(s for s in snap['streams'] if s['timeframe'] == '5')
        self.assertEqual(s5['summary']['htf_alignment']['htf_timeframe'], '60')
        self.assertEqual(s5['summary']['htf_alignment']['htf_source'], 'manual')
        self.assertEqual(s5['summary']['htf_alignment']['alignment'], 'ALIGNED')

        # A preferred daily feed with only a later bar cannot displace the usable hourly prefix.
        self.journal.ingest(dict(symbol='NVDA', timeframe='D', time='2026-11-18T21:00:00Z',
                                 open=90, high=99, low=89, close=98, source='other'))
        snap = self.journal.snapshot(datetime(2026, 11, 17, 21, 5, tzinfo=timezone.utc))
        s5 = next(s for s in snap['streams'] if s['timeframe'] == '5')
        self.assertEqual(s5['summary']['htf_alignment']['htf_timeframe'], '60')

    def test_journal_quality_reaches_decision_even_with_unresolved_setup(self):
        fixture = Path(__file__).resolve().parents[1] / 'examples/pa/synthetic_double_bottom.jsonl'
        history = [json.loads(line) for line in fixture.read_text().splitlines()]
        for row in history[:9]:
            self.journal.ingest(row)
        last = history[8]
        now = datetime.fromisoformat(last['time'])
        def stream(at):
            return self.journal.snapshot(at)['streams'][0]
        for at, expected in [(now + timedelta(days=1), 'STALE'), (now - timedelta(hours=1), 'FUTURE')]:
            item = stream(at)
            self.assertEqual(item['readiness'], expected)
            brief = item['summary']['decision_brief']
            self.assertTrue(any(s['family'] == 'double_bottom' for s in brief['setups_evaluated']))
            self.assertEqual(brief['stance'], 'OBSERVATION_ONLY')
            self.assertIn(expected, brief['con_reasons'][0])
        self.journal.ingest_observation(dict(last, volume=last['volume']+1))
        item = stream(now)
        self.assertEqual(item['readiness'], 'DATA_REVIEW_REQUIRED')
        self.assertEqual(item['summary']['decision_brief']['stance'], 'OBSERVATION_ONLY')
        self.assertIn('DATA_REVIEW_REQUIRED', item['summary']['decision_brief']['con_reasons'][0])


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.journal = Journal(Path(self.tmp.name) / 'bars.sqlite')
        self.server = make_server(self.journal, 'unit-test-secret', port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = 'http://127.0.0.1:' + str(self.server.server_address[1])

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.journal.close()
        self.tmp.cleanup()

    def req(self, path, data=None, token='unit-test-secret'):
        headers = {'Authorization': 'Bearer ' + token} if token else {}
        if data is not None:
            headers['Content-Type'] = 'application/json'
        request = Request(self.base + path, data=data, headers=headers)
        try:
            with urlopen(request, timeout=3) as resp:
                return resp.status, resp.read(), resp.headers
        except HTTPError as exc:
            return exc.code, exc.read(), exc.headers

    def test_auth_required_for_data_and_write(self):
        self.assertEqual(self.req('/health', token='')[0], 401)
        self.assertEqual(self.req('/snapshot', token='bad')[0], 401)
        self.assertEqual(self.req('/bar', json.dumps(sample()).encode(), token='bad')[0], 401)
        self.assertEqual(self.req('/bar', json.dumps(sample()).encode())[0], 200)
        self.assertEqual(self.req('/snapshot')[0], 200)
        self.assertEqual(self.req('/health?token=unit-test-secret', token='')[0], 401)

    def test_malformed_and_large_body_are_rejected(self):
        self.assertEqual(self.req('/bar', b'{')[0], 400)
        self.assertEqual(self.req('/bar', b'x' * (65536 + 1))[0], 413)
        self.assertEqual(self.req('/bar', b'[]')[0], 400)
        self.assertEqual(self.req('/bar', b'{"close":NaN}')[0], 400)

    def test_dashboard_safe_shell_has_no_private_data_or_html_injection_sink(self):
        code, body, headers = self.req('/', token='')
        self.assertEqual(code, 200)
        self.assertNotIn(b'unit-test-secret', body)
        self.assertNotIn(b'innerHTML', body)
        self.assertIn(b'textContent', body)
        self.assertIn('Content-Security-Policy', headers)

    def test_tv_route_disabled_by_default(self):
        if type(self) is HttpTests:
            self.assertEqual(self.req('/tradingview?token=unit-test-secret', b'{}', token='')[0], 404)

    def test_empty_token_fails_closed(self):
        with self.assertRaises(ValueError):
            make_server(self.journal, '')


class TradingViewHttpTests(HttpTests):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.journal = Journal(Path(self.tmp.name) / 'bars.sqlite')
        self.server = make_server(self.journal, 'unit-test-secret', port=0, tv_token='separate-tv-secret')
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = 'http://127.0.0.1:' + str(self.server.server_address[1])

    def packet(self):
        bar = sample()
        return json.dumps(dict(schema='ai-agent-lens/v1', symbol='SOXL', timeframe='1', time=bar['time'],
                       candle={k: bar[k] for k in ('open','high','low','close','volume')})).encode()

    def test_tv_token_scope_and_duplicate(self):
        body = self.packet()
        self.assertEqual(self.req('/tradingview?token=wrong', body, token='')[0], 401)
        self.assertEqual(self.req('/tradingview?token=unit-test-secret', body, token='')[0], 401)
        self.assertEqual(self.req('/tradingview', body)[0], 401)
        self.assertEqual(self.req('/bar?token=separate-tv-secret', json.dumps(sample()).encode(), token='')[0], 401)
        self.assertEqual(self.req('/tradingview?token=separate-tv-secret&token=wrong', body, token='')[0], 401)
        code, first, _ = self.req('/tradingview?token=separate-tv-secret', body, token='')
        self.assertEqual(code, 200)
        self.assertFalse(json.loads(first)['duplicate'])
        self.assertTrue(json.loads(self.req('/tradingview?token=separate-tv-secret', body, token='')[1])['duplicate'])
        self.assertEqual(self.req('/tradingview?token=separate-tv-secret', b'x' * 65537, token='')[0], 413)
        self.assertNotIn(b'separate-tv-secret', self.req('/snapshot')[1])

    def test_tv_future_rejected(self):
        packet = json.loads(self.packet())
        packet['time'] = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        self.assertEqual(self.req('/tradingview?token=separate-tv-secret', json.dumps(packet).encode(), token='')[0], 400)

    def test_tv_must_have_a_distinct_nonempty_token(self):
        for value in ('', 'unit-test-secret', 'bad\ntoken'):
            with self.assertRaises(ValueError):
                make_server(self.journal, 'unit-test-secret', tv_token=value)


class DashboardDomTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node required for isolated DOM behavior test')
    def test_context_is_bounded_and_event_levels_are_rendered(self):
        html = Path(__file__).resolve().parents[1] / 'pa_lens' / 'dashboard.html'
        script = html.read_text().split('<script>')[1].split('</script>')[0]
        harness = r"""
const vm = require('vm');
class Element {
 constructor(tag='div'){this.tag=tag;this.children=[];this.textContent='';this.value='0';this.checked=false;}
 append(...children){this.children.push(...children);}
 replaceChildren(...children){this.children=children;}
 setAttribute(){}
 addEventListener(){}
}
const elements={};
const document={getElementById(id){return elements[id]||(elements[id]=new Element());},createElement(tag){return new Element(tag)},createElementNS(ns,tag){return new Element(tag)}};
const ctx={document,setInterval(){}};vm.createContext(ctx);
vm.runInContext(SCRIPT,ctx);
vm.runInContext(`snapshot={streams:[{symbol:'SOXL',timeframe:'1',source:'test',bar_count:1,bars:[],events:[{id:'fixture-event',family:'double_bottom',status:'candidate',direction:'long',observed_at:'2026-11-17T14:31:00Z',explanation:'text',trigger:11,stop:9,target:13,anchors:{neckline:10}}],state:{context:'range',bars_in_segment:10,gap_count:0,config_hash:'abc',mode:'research_only',coverage:'partial',recent_bars:[{private_large_marker:'SHOULD_NOT_RENDER'}],events:[{secret_marker:'SHOULD_NOT_RENDER'}]}}]};render();`,ctx);
function allText(el){return el.textContent+el.children.map(allText).join('\n')}
console.log(JSON.stringify({context:elements.context.textContent,events:allText(elements.events)}));
"""
        result = subprocess.run(['node', '-e', harness.replace('SCRIPT', json.dumps(script))], capture_output=True, text=True, check=True)
        data = json.loads(result.stdout)
        self.assertNotIn('SHOULD_NOT_RENDER', data['context'])
        self.assertIn('range', data['context'])
        for value in ('trigger', '11', 'stop', '9', 'target', '13', 'anchors', 'neckline'):
            self.assertIn(value, data['events'])

    @unittest.skipUnless(shutil.which('node'), 'Node required for isolated DOM behavior test')
    def test_copilot_decision_brief_renders_safely_in_dom(self):
        html = Path(__file__).resolve().parents[1] / 'pa_lens' / 'dashboard.html'
        script = html.read_text().split('<script>')[1].split('</script>')[0]
        harness = r"""
const vm = require('vm');
class Element {
 constructor(tag='div'){this.tag=tag;this.children=[];this.textContent='';this.value='0';this.checked=false;}
 append(...children){this.children.push(...children);}
 replaceChildren(...children){this.children=children;}
 setAttribute(){}
 addEventListener(){}
}
const elements={};
const document={getElementById(id){return elements[id]||(elements[id]=new Element());},createElement(tag){return new Element(tag)},createElementNS(ns,tag){return new Element(tag)}};
const ctx={document,setInterval(){}};vm.createContext(ctx);
vm.runInContext(SCRIPT,ctx);
vm.runInContext(`snapshot={streams:[{symbol:'SOXL',timeframe:'5',source:'robinhood:5minute:regular:split',bar_count:25,bars:[{time:'2026-11-17T14:35:00Z',open:10,high:11,low:9.5,close:10.8,volume:100}],events:[],transport_rtt_ms:14.2,quote_telemetry:{bid:10.79,ask:10.81,mid:10.80,spread:0.02,spread_bps:18.5},state:{context:'range_or_transition'},summary:{decision_brief:{stance:'WAIT_NO_EDGE',order_environment:'LIMIT_BLSH_FAVORED',market_cycle_read:{context:'range_or_transition',phase:'tight_range',efficiency_20:0.25,range_location_pct:0.5,volatility_regime:'NORMAL',rvol_20:1.1},htf_context:{htf_timeframe:'D',htf_source:'robinhood:day:regular:split',htf_context:'trend_up',htf_ema20_relation:'above',alignment:'COUNTER_HTF',htf_freshness:'RECENT',htf_readiness:'READY_FOR_RESEARCH',htf_levels_near_price:[{label:'HTF SwHi',price:11.5}]},setups_evaluated:[{family:'double_bottom',status:'confirmed',direction:'long',planned_rr:0.8,current_close_rr:0.7,early_rr:1.4,breakout_bar_rr:1.2,rr_warning:'NEGATIVE_EX_ANTE_RR',path_blocked:true,blocking_levels:[{label:'PDH',price:11.0,headroom_r:0.4}],quote_feasibility:{spread_bps:18.5,spread_to_target_ratio:0.2,cost_warning:true},empirical_baseline:{n:8,target_before_stop_rate:0.5,trigger_path_resolved_n:3,trigger_path_low_sample_warning:true,triggered_target_before_stop_rate:0.667,low_sample_warning:true,probability:null}}],pro_reasons:['Early entry <img src=x> improves R:R'],con_reasons:['Path blocked by PDH'],invalidation_playbook:['IF price <= 9.5 THEN exit']}}}]};render();`,ctx);
function allText(el){return el.textContent+el.children.map(allText).join('\n')}
function hasTag(el,t){return el.tag===t||el.children.some(c=>hasTag(c,t))}
console.log(JSON.stringify({stance:elements['copilot-stance'].textContent,env:elements['copilot-env'].textContent,body:allText(elements['copilot-body']),meta:elements.meta.textContent,hasImg:hasTag(elements['copilot-body'],'img')}));
"""
        result = subprocess.run(['node', '-e', harness.replace('SCRIPT', json.dumps(script))], capture_output=True, text=True, check=True)
        data = json.loads(result.stdout)
        self.assertEqual(data['stance'], 'WAIT_NO_EDGE')
        self.assertEqual(data['env'], 'LIMIT_BLSH_FAVORED')
        self.assertFalse(data['hasImg'])
        for token in ('PATH BLOCKED', 'COST WARNING', 'NEGATIVE_EX_ANTE_RR', 'PDH', '<img src=x>', 'IF price <= 9.5 THEN exit', '18.5 bps'):
            self.assertIn(token, data['body'])
        self.assertIn('14.2', data['meta'])
        self.assertIn('触发后可判定 3 例', data['body'])
        self.assertIn('先达目标 66.7%', data['body'])
        self.assertIn('触发后样本偏少', data['body'])


if __name__ == '__main__':
    unittest.main()

class DisplayProjectionTests(unittest.TestCase):
    def test_display_is_separate_and_restores_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'display.sqlite'
            j=Journal(path)
            j.ingest(sample())
            before=j.snapshot()['streams'][0]
            self.assertIn('display',before)
            self.assertEqual(before['display']['stats']['raw_events'],len(before['events']))
            j.close();j=Journal(path)
            self.assertEqual(before['display'],j.snapshot()['streams'][0]['display'])
            j.close()
    def test_display_config_mismatch_requires_new_journal(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'display.sqlite'
            j=Journal(path,display_config={'min_priority':2,'cooldown_minutes':15});j.close()
            with self.assertRaisesRegex(ValueError,'new database'):
                Journal(path,display_config={'min_priority':1,'cooldown_minutes':0})
