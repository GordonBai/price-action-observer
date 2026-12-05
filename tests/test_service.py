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
from urllib.parse import urlencode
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

    def test_external_evidence_migrates_and_retains_versions(self):
        self.journal.ingest(sample())
        self.journal.close()
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("DROP TABLE evidence")
            conn.execute("UPDATE metadata SET value=? WHERE key='core_sha256'",
                         ('22377505f41ce532bdceb15dc2dd7e7d9efc069402744ff85aab77df6a6aa226',))
        self.journal = Journal(self.path)
        self.assertEqual(self.journal.snapshot()['streams'][0]['bar_count'], 1)
        key = ('robinhood:minute:regular:split', 'QQQ', '1')
        first = dict(kind='news', scope='symbol', symbol='QQQ', source='alpaca', original_id='news-1',
                     version=1, event_at='2026-11-17T08:30:00-05:00', received_at='2026-11-17T13:30:03Z',
                     mode='live', payload={'headline': 'first'})
        ids = []
        workers = [threading.Thread(target=lambda: ids.append(self.journal.append_evidence(first))) for _ in range(8)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        self.assertEqual(len(ids), 8)
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual(self.journal.append_evidence(dict(first, received_at='2026-11-17T14:00:00Z')), ids[0])
        self.assertEqual(self.journal.append_evidence(dict(first, received_at='2026-11-17T13:30:02.5Z')), ids[0])
        self.assertEqual(self.journal.evidence_at(key, '2026-11-17T13:30:02.4Z'), [])
        self.journal.append_evidence(dict(first, version=2, received_at='2026-11-17T13:40:00Z'))
        self.journal.append_evidence(dict(first, symbol='SPY', scope='symbol'))
        self.journal.append_evidence(dict(first, symbol=None, scope='shared', source='bls'))
        self.journal.append_evidence(dict(first, original_id='future', event_at='2026-11-17T14:00:00Z'))
        self.journal.close()
        self.journal = Journal(self.path)
        early = self.journal.evidence_at(key, '2026-11-17T13:30:02.5Z')
        self.assertEqual(len(early), 1)
        self.assertEqual(early[0]['event_at'], '2026-11-17T13:30:00.000000Z')
        self.assertEqual(early[0]['received_at'], '2026-11-17T13:30:02.500000Z')
        self.assertEqual([r['version'] for r in self.journal.evidence_at(key, '2026-11-17T13:50:00Z')], ['1', '2'])
        self.assertEqual(len(self.journal.evidence_at(key, '2026-11-17T13:50:00Z', include_shared=True)), 3)

    def test_evidence_receipt_payload_and_simulation_lanes(self):
        key = ('robinhood:minute:regular:split', 'QQQ', '1')
        event = '2026-11-17T13:30:00Z'
        later = '2026-11-17T13:40:00.000000Z'
        earlier = '2026-11-17T13:35:00.000000Z'
        simulated = '2026-11-17T13:31:00.000000Z'
        base = dict(kind='news', scope='symbol', symbol='QQQ', source='test', original_id='first',
                    version='1', event_at=event)
        def append(received_at, mode, headline='first'):
            return self.journal.append_evidence(dict(
                base, received_at=received_at, mode=mode,
                payload={'headline': headline, 'batch': {'received_at': received_at}, 'received_at': received_at},
            ))
        simulated_id = append(simulated, 'public_time_simulated', 'replay')
        real_id = append(later, 'backfill')
        self.assertNotEqual(simulated_id, real_id)
        self.assertEqual(append(earlier, 'live'), real_id)
        self.assertEqual(append(simulated, 'live', 'conflicting content'), real_id)
        self.assertEqual(append(simulated, 'public_time_simulated', 'replay'), simulated_id)
        self.assertEqual(self.journal.evidence_at(key, simulated), [])
        self.assertEqual(self.journal.evidence_at(key, later), [
            dict(base, id=real_id, event_at='2026-11-17T13:30:00.000000Z', received_at=earlier,
                 mode='live', stream_key=None,
                 payload={'headline': 'first', 'batch': {'received_at': earlier}, 'received_at': earlier}),
        ])
        simulated_rows = self.journal.evidence_at(key, later, lane='simulated')
        self.assertEqual(len(simulated_rows), 1)
        self.assertEqual(simulated_rows[0]['payload']['headline'], 'replay')
        self.assertEqual(simulated_rows[0]['received_at'], simulated)

    def test_previous_evidence_schema_migrates_existing_simulations(self):
        key = ('robinhood:minute:regular:split', 'QQQ', '1')
        event = '2026-11-17T13:30:00Z'
        simulation_id = self.journal.append_evidence(dict(
            kind='news', scope='symbol', symbol='QQQ', source='test', original_id='first',
            version='1', event_at=event, received_at=event, mode='public_time_simulated', payload={},
        ))
        self.journal.close()
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE evidence SET scope_key='symbol:QQQ' WHERE id=?", (simulation_id,))
            conn.execute("UPDATE metadata SET value=? WHERE key='core_sha256'",
                         ('917fba517d2cc4d1d34940f8835f033edc39d9fd111ed6ba92fff7e12e4ef8eb',))
        self.journal = Journal(self.path)
        self.assertEqual(self.journal.evidence_at(key, event), [])
        self.assertEqual(self.journal.evidence_at(key, event, lane='simulated')[0]['id'], simulation_id)

    def test_legacy_quote_telemetry_requires_unambiguous_stream(self):
        now = datetime.fromisoformat('2026-11-17T14:02:00+00:00')
        self.journal.ingest(sample())
        self.journal.record_quote_telemetry(
            {'SOXL': {'bid': 10, 'ask': 10.02, 'mid': 10.01, 'spread': .02, 'spread_bps': 19.98}},
            rtt_ms=1, checked_at=now,
        )
        self.assertIsNotNone(self.journal.snapshot(now)['streams'][0]['quote_telemetry'])
        self.journal.ingest(sample(source='other'))
        self.assertTrue(all(s['quote_telemetry'] is None for s in self.journal.snapshot(now)['streams']))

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
        self.assertIsNone(intraday['quote_telemetry'])
        health = self.journal.health(now)
        self.assertEqual(health['quotes_rtt_ms'], 12.5)
        self.assertEqual(health['quote_telemetry']['SOXL']['bid'], 36.8)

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
        self.server = self.start_server()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = 'http://127.0.0.1:' + str(self.server.server_address[1])

    def start_server(self):
        return make_server(self.journal, 'unit-test-secret', port=0)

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

    def test_live_decision_reads_latest_record_without_creating_packets(self):
        query = '/decision?' + urlencode(dict(symbol='SOXL', timeframe='1', source='test'))
        self.assertEqual(self.req(query, token='')[0], 401)
        self.journal.ingest(sample())
        status, body, _ = self.req(query)
        self.assertEqual(status, 200)
        self.assertIsNone(json.loads(body)['packet'])
        self.assertEqual(self.journal.conn.execute('SELECT COUNT(*) FROM decision_packets').fetchone()[0], 0)
        stream = self.journal.snapshot()['streams'][0]
        recorded = self.journal.evaluate_decision(stream, as_of=datetime.now(timezone.utc))
        status, body, _ = self.req(query)
        result = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(result['packet']['packet_id'], recorded['packet']['packet_id'])
        status, body, _ = self.req(query + '&known=' + result['version'])
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)['unchanged'])

    def test_live_packet_keeps_frozen_depth_but_exposes_expiration_and_news_disconnect(self):
        from unittest.mock import patch
        from tests.test_decision_packet import SOURCE, book, stream

        as_of = '2026-12-04T15:05:05Z'
        record = book([dict(price=99, quantity=2)], [dict(price=101, quantity=2)],
                      stamp='2026-12-04T15:04:10Z')
        self.journal.append_evidence(dict(record, original_id='expiring-book', version='1'))
        row = stream()
        for bar in row['bars']:
            self.journal.ingest(bar)
        self.journal.record_news_status({'connection':'live'})
        self.journal.evaluate_decision(row, as_of=as_of)
        query = '/decision?' + urlencode(dict(symbol='QQQ', timeframe='5', source=SOURCE))
        with patch('pa_lens.service._decision_clock', return_value=datetime.fromisoformat(as_of)):
            status, body, _ = self.req(query)
        before = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(before['packet']['level2']['status'], 'available')
        self.assertEqual(before['live_status']['level2']['status'], 'available')
        self.assertTrue(before['live_status']['level2']['matches_packet'])
        self.assertEqual(before['live_status']['news_connection'], 'live')
        self.assertEqual(before['live_status']['decision'], 'current')
        self.assertEqual(before['live_status']['as_of'], '2026-12-04T15:05:05.000000Z')
        with patch('pa_lens.service._decision_clock', return_value=datetime.fromisoformat('2026-12-04T15:05:08Z')):
            _, body, _ = self.req(query + '&known=' + before['version'])
        unchanged = json.loads(body)
        self.assertTrue(unchanged['unchanged'])
        self.assertEqual(unchanged['live_status']['as_of'], '2026-12-04T15:05:08.000000Z')
        self.journal.record_news_status({'connection':'disconnected'})
        with patch('pa_lens.service._decision_clock', return_value=datetime.fromisoformat('2026-12-04T15:05:20Z')):
            status, body, _ = self.req(query + '&known=' + before['version'])
        after = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(after['packet'], before['packet'])
        self.assertEqual(after['live_status']['level2']['status'], 'expired')
        self.assertEqual(after['live_status']['decision'], 'stale')
        self.assertEqual(after['live_status']['news_connection'], 'disconnected')
        self.journal.record_transport(SOURCE, 'QQQ', 'error', '2026-12-04T15:05:06Z', 0, timeframe='5')
        with patch('pa_lens.service._decision_clock', return_value=datetime.fromisoformat('2026-12-04T15:05:09Z')):
            _, body, _ = self.req(query)
        offline = json.loads(body)
        self.assertEqual(offline['packet'], before['packet'])
        self.assertEqual(offline['live_status']['level2']['status'], 'unavailable')
        self.assertEqual(offline['live_status']['level2']['reason'], 'transport_error')
        self.assertEqual(offline['live_status']['market_transport_checked_at'], '2026-12-04T15:05:06Z')

    def test_live_status_tracks_source_attempts_independently_of_the_frozen_packet(self):
        from unittest.mock import patch
        from tests.test_decision_packet import SOURCE, book, market, stream

        frozen_at = '2026-12-04T15:05:05Z'
        first = '2026-12-04T15:04:10Z'
        failed = '2026-12-04T15:05:06Z'
        updated = '2026-12-04T15:05:08Z'

        def quote(at, bid, ask):
            return market('quote', dict(status='available', timestamp_basis='provider',
                          raw=dict(quote=dict(symbol='QQQ', venue_bid_time=at, venue_ask_time=at)),
                          quote_spread_telemetry=dict(bid=bid, ask=ask)), stamp=at)

        frozen_book = book([dict(price=99.99, quantity=2)], [dict(price=100.01, quantity=2)], stamp=first)
        for record in (quote(first, 99.99, 100.01), frozen_book):
            self.journal.append_evidence(dict(record, original_id=f"frozen-{record['kind']}", version='1'))
        row = stream()
        for bar in row['bars']:
            self.journal.ingest(bar)
        frozen = self.journal.evaluate_decision(row, as_of=frozen_at)['packet']
        self.journal.record_transport(SOURCE, 'QQQ', 'success', failed, 7, timeframe='5')
        failure = market('level2', dict(status='unavailable', reason='provider_error'), stamp=failed)
        self.journal.append_evidence(dict(failure, original_id='failed-book', version='1'))
        self.journal.append_evidence(dict(quote(updated, 100, 100.03), original_id='new-quote', version='1'))

        query = '/decision?' + urlencode(dict(symbol='QQQ', timeframe='5', source=SOURCE))
        with patch('pa_lens.service._decision_clock', return_value=datetime.fromisoformat('2026-12-04T15:05:09Z')):
            status, body, _ = self.req(query)
        result = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(result['packet'], frozen)
        self.assertEqual(frozen['level2']['status'], 'available')
        live = result['live_status']
        self.assertEqual(live['market_transport'], 'success')
        self.assertEqual(live['decision'], 'stale')
        self.assertEqual(live['level2']['status'], 'unavailable')
        self.assertEqual(live['level2']['reason'], 'provider_error')
        self.assertEqual(live['level2']['received_at'], '2026-12-04T15:05:06.000000Z')
        self.assertEqual(live['quote']['status'], 'available')
        self.assertEqual(live['quote']['received_at'], '2026-12-04T15:05:08.000000Z')
        self.assertNotEqual(live['quote']['id'], frozen['quote']['id'])
        self.assertFalse(live['quote']['matches_packet'])

        retried = '2026-12-04T15:05:10Z'
        ident = self.journal.append_evidence(dict(frozen_book, original_id='frozen-level2', version='1', received_at=retried))
        self.assertEqual(f'evidence:{ident}', frozen['level2']['id'])
        with patch('pa_lens.service._decision_clock', return_value=datetime.fromisoformat(retried)):
            _, body, _ = self.req(query)
        recovery = json.loads(body)
        self.assertEqual(recovery['packet'], frozen)
        self.assertEqual(recovery['live_status']['level2']['status'], 'available')
        self.assertEqual(recovery['live_status']['level2']['received_at'], '2026-12-04T15:05:10.000000Z')
        self.assertTrue(recovery['live_status']['level2']['matches_packet'])

    def test_decision_query_is_strict(self):
        self.assertEqual(self.req('/decision')[0], 400)
        self.journal.ingest(sample())
        query = '/decision?symbol=SOXL&timeframe=1&source=test'
        for suffix in ('&position=secret', '&symbol=other', '&source=', '&depth=invalid',
                       '&as_of=2026-11-17T14:31:00Z', '&unexpected=x'):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.req(query + suffix)[0], 400)
        self.assertEqual(self.req('/decision?symbol=OTHER&timeframe=1&source=test')[0], 404)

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


class ReplayHttpTests(unittest.TestCase):
    req = HttpTests.req
    source = 'robinhood:5minute:regular:split'
    a = '2026-11-17T13:29:59Z'
    b = '2026-11-17T14:35:00Z'

    def setUp(self):
        self.journal = Journal(':memory:')
        self.addCleanup(self.journal.close)
        for when, close in [('2026-11-16T20:55:00Z', 98), ('2026-11-16T21:00:00Z', 100),
                            (self.b, 104), ('2026-11-17T14:40:00Z', 999),
                            ('2026-11-18T14:35:00Z', 888)]:
            self.journal.ingest(dict(symbol='QQQ', timeframe='5', source=self.source, time=when,
                                    open=close-1, high=close+1, low=close-2, close=close, volume=100), historical_import=True)
        self.journal.configure_decisions(position=dict(symbol='QQQ', side='long', entry=101,
                                                       protective_stop=97, target=110))
        self.journal.append_evidence(dict(kind='news', scope='symbol', symbol='QQQ', source='fixture',
            original_id='test-news', version='1', event_at='2026-11-17T13:30:00Z',
            received_at='2026-11-18T14:40:00Z', mode='public_time_simulated',
            payload=dict(headline='<img src=x onerror=alert(1)>', relevance=[{'kind':'symbol'}],
                         assumed_visible_at='2026-11-17T13:30:00Z')))
        self.journal.record_native(dict(slot_key='future', points=[], batches=[], received_at='2026-11-18T12:00:00Z'))
        self.server = make_server(self.journal, 'unit-test-secret', port=0, replay_session='2026-11-17')
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.thread.join, 3)
        self.addCleanup(self.server.shutdown)
        self.base = 'http://127.0.0.1:' + str(self.server.server_port)

    def decision(self, cutoff, position='flat', **extra):
        path = '/decision?' + urlencode(dict(symbol='QQQ', timeframe='5', source=self.source,
                                             as_of=cutoff, position=position, **extra))
        status, body, _ = self.req(path)
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def test_cutoffs_reconstruct_news_and_every_panel_from_only_visible_bars(self):
        early, later = self.decision(self.a), self.decision(self.b)
        self.assertEqual(early['packet']['news']['items'], [])
        packet = later['packet']
        self.assertEqual(packet['news']['items'][0]['headline'], '<img src=x onerror=alert(1)>')
        self.assertEqual(packet['news']['items'][0]['mode'], 'public_time_simulated')
        self.assertEqual(early['packet']['technicals']['close'], 100)
        self.assertEqual(packet['technicals']['close'], 104)
        self.assertEqual(packet['technicals']['received_at'], None)
        self.assertEqual(packet['technicals']['visibility'], 'historical_reconstruction')
        self.assertEqual(packet['level2']['status'], 'unavailable')
        self.assertEqual(later['jev']['status'], 'unavailable')
        self.assertTrue(later['recomputed_at'])
        self.assertEqual(self.decision(self.b)['recomputed_at'], later['recomputed_at'])
        self.assertEqual(self.journal.conn.execute('SELECT COUNT(*) FROM decision_packets').fetchone()[0], 0)
        status, body, _ = self.req('/snapshot?' + urlencode({'as_of':self.b}))
        self.assertEqual(status, 200)
        snapshot = json.loads(body)
        stream = snapshot['streams'][0]
        self.assertEqual(stream['bar_count'], 3)
        self.assertEqual(stream['bars'][-1]['close'], 104)
        self.assertEqual(stream['state']['recent_bars'][-1]['close'], 104)
        self.assertEqual(snapshot['native_indicators']['items'], [])
        self.assertFalse(snapshot['acquisitions'])
        self.assertFalse(snapshot['transport'])
        self.assertTrue(all(event['observed_at'] <= '2026-11-17T14:35:00+00:00' for event in stream['events']))

    def test_replay_selection_has_fixed_presets_and_protects_archived_depth(self):
        flat, sample = self.decision(self.b), self.decision(self.b, 'sample-long')
        self.assertEqual(flat['packet']['position']['side'], 'flat')
        self.assertEqual(sample['packet']['fallback']['action'], 'hold')
        self.assertEqual([sample['packet']['position'][field] for field in ('entry','protective_stop','target')],
                         [101, 97, 110])
        self.assertEqual(self.decision(self.b, depth=sample['packet']['packet_id'], position='sample-long')['depth'], None)
        base = '/decision?' + urlencode(dict(symbol='QQQ', timeframe='5', source=self.source))
        self.assertEqual(self.req(base + '&as_of=2026-11-18T14:35:00Z')[0], 400)
        self.assertEqual(self.req(base + '&as_of=2026-11-17T14:35:00')[0], 400)
        self.assertEqual(self.req(base + '&as_of=' + self.a + '&depth=' + sample['packet']['packet_id'])[0], 404)

    def test_exact_archive_with_different_evidence_is_not_visible(self):
        from tests.test_decision_packet import book

        stamp = '2026-11-17T14:35:00Z'
        bids = [dict(price=103-index/100, quantity=10) for index in range(27)]
        asks = [dict(price=104+index/100, quantity=8) for index in range(27)]
        self.journal.append_evidence(dict(book(bids, asks, stamp=stamp), original_id='book', version='1'))
        row = dict(self.journal.snapshot(include_native_context=False)['streams'][0],
                   bars=[dict(symbol='QQQ', timeframe='5', source=self.source, time=stamp,
                              open=103, high=105, low=102, close=104, volume=100)],
                   received_at=stamp, events=[], summary={}, native_interpretation={})
        saved = self.journal.evaluate_decision(row, as_of=stamp, position={'side':'flat'})
        self.assertNotEqual(self.decision(self.a)['packet']['packet_id'], saved['packet']['packet_id'])
        picked = self.decision(self.b)
        self.assertNotEqual(picked['packet']['packet_id'], saved['packet']['packet_id'])
        self.assertIn('recomputed_at', picked)
        self.assertEqual(picked['packet']['level2']['sent_levels'], [25, 25])
        full = self.decision(self.b, depth=picked['packet']['packet_id'])
        self.assertEqual(len(full['depth']['bids']), 27)
        self.assertEqual(full['depth']['asks'][-1]['price'], 104.26)
        url = '/decision?' + urlencode(dict(symbol='QQQ', timeframe='5', source=self.source,
                          as_of=self.b, depth=saved['packet']['packet_id']))
        self.assertEqual(self.req(url)[0], 404)

    def test_friday_cutoff_excludes_thursday_archive(self):
        from pa_lens.replay import DashboardReplay

        thursday, friday = '2026-12-03T21:00:00Z', '2026-12-04T14:35:00Z'
        key = (self.source, 'QQQ', '5')
        with closing(Journal(':memory:')) as journal:
            journal.configure_decisions(position=dict(symbol='QQQ', side='long', entry=101,
                                                       protective_stop=97, target=110))
            positions = journal.position_presets('QQQ')
            previous = dict(symbol='QQQ', timeframe='5', source=self.source, time=thursday,
                            open=99, high=101, low=98, close=100, volume=100)
            journal.ingest(previous, historical_import=True)
            journal.ingest(dict(previous, time=friday, close=104, high=105), historical_import=True)
            journal.evaluate_decision(dict(source=self.source, symbol='QQQ', timeframe='5',
                bars=[previous], received_at=thursday), as_of=thursday, position=positions['flat'])
            replay = DashboardReplay(journal, '2026-12-04')
            cutoff = datetime.fromisoformat(friday)
            flat = replay.decision(key, cutoff, positions['flat'])
            long_view = replay.decision(key, cutoff, positions['sample-long'])
        self.assertEqual(flat['packet']['as_of'], '2026-12-04T14:35:00.000000Z')
        self.assertEqual(flat['packet']['technicals']['last_closed_at'], long_view['packet']['technicals']['last_closed_at'])
        self.assertEqual(flat['packet']['technicals'], long_view['packet']['technicals'])
        self.assertEqual(flat['packet']['news'], long_view['packet']['news'])
        self.assertEqual(flat['packet']['technicals']['close'], 104)

    def test_exact_archive_with_the_same_observed_evidence_remains_visible(self):
        from unittest.mock import patch
        from pa_lens.replay import DashboardReplay

        cutoff = datetime.fromisoformat(self.b)
        key = ('manual-observed', 'QQQ', '5')

        class FixedClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromtimestamp(cutoff.timestamp(), tz)

        with closing(Journal(':memory:')) as journal:
            with patch('pa_lens.service.datetime', FixedClock):
                journal.ingest(dict(sample(source=key[0]), symbol='QQQ', timeframe='5', time=self.b))
            stream = journal.snapshot(now=cutoff, include_native_context=False)['streams'][0]
            position = journal.position_presets('QQQ')['flat']
            saved = journal.evaluate_decision(stream, as_of=cutoff, position=position)
            replay = DashboardReplay(journal, '2026-11-17')
            picked = replay.decision(key, cutoff, position)
            later = replay.decision(key, cutoff + timedelta(seconds=1), position)
        self.assertEqual(picked['packet'], saved['packet'])
        self.assertEqual(picked['jev']['reason'], 'no_model_response_at_cutoff')
        self.assertIn('recomputed_at', later)

    def test_live_observed_bar_and_events_wait_for_actual_receipt(self):
        from unittest.mock import patch
        from pa_lens.replay import DashboardReplay

        receipt = datetime.fromisoformat('2026-11-17T14:37:00Z')
        # A different stream proves the replay never borrows historical-import timing.
        source = 'live-observed'
        class FixedClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromtimestamp(receipt.timestamp(), tz)
        with patch('pa_lens.service.datetime', FixedClock):
            self.journal.ingest(dict(sample(source=source), symbol='QQQ', timeframe='5',
                                     time=self.b))
        replay = DashboardReplay(self.journal, '2026-11-17')
        key = (source, 'QQQ', '5')
        position = self.journal.position_presets('QQQ')['flat']
        early = datetime.fromisoformat('2026-11-17T14:36:00Z')
        before = replay.decision(key, early, position)['packet']
        after = replay.decision(key, receipt, position)['packet']
        self.assertEqual(before['technicals']['ohlcv'], [])
        self.assertIsNone(before['technicals']['last_closed_at'])
        self.assertEqual(after['technicals']['last_closed_at'], self.b)
        self.assertEqual(after['technicals']['received_at'], '2026-11-17T14:37:00Z')
        self.assertEqual(after['technicals']['visibility'], 'observed')
        stream = next(row for row in replay.snapshot(early)['streams'] if row['source']==source)
        self.assertFalse(stream['bars'])
        self.assertFalse(stream['events'])
        visible = next(row for row in replay.snapshot(receipt)['streams'] if row['source']==source)
        self.assertEqual(visible['bars'][-1]['time'], self.b)
        self.assertTrue(visible['events'])
        self.assertTrue(all(event['visible_at'] == receipt.isoformat() for event in visible['events']))

    def test_mixed_replay_events_wait_for_earlier_late_dependencies(self):
        from unittest.mock import patch
        from pa_lens.replay import DashboardReplay

        receipt = datetime.fromisoformat('2026-11-17T14:42:00Z')
        key = ('mixed-test', 'QQQ', '5')

        class FixedClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromtimestamp(receipt.timestamp(), tz)

        with closing(Journal(':memory:')) as journal:
            bar = dict(sample(source=key[0]), symbol='QQQ', timeframe='5', time=self.b,
                       open=100, high=101, low=99, close=100)
            with patch('pa_lens.service.datetime', FixedClock):
                journal.ingest(bar)
            journal.ingest(dict(bar, time='2026-11-17T14:40:00Z', open=110, high=112, low=109, close=111),
                           historical_import=True)

            update = journal._update_stream

            def emit_confirmation(stream, data):
                events = update(stream, data)
                if stream['bar_count'] == 2:
                    events.append(dict(id='late-confirmation', family='range_breakout', status='confirmed',
                                       direction='long', observed_at=data['time'], trigger=111, stop=109, target=115))
                return events

            with patch.object(journal, '_update_stream', side_effect=emit_confirmation):
                replay = DashboardReplay(journal, '2026-11-17')
                early = replay.snapshot(datetime.fromisoformat('2026-11-17T14:41:00Z'))['streams'][0]
                later = replay.snapshot(receipt)['streams'][0]
                flat = journal.position_presets('QQQ')['flat']
                packet = replay.decision(key, receipt, flat)['packet']
        relevant = {'gap_open', 'body_gap', 'range_breakout'}
        self.assertFalse(any(event['family'] in relevant for event in early['events']))
        self.assertEqual(early['bar_visibility'], 'historical_reconstruction')
        self.assertEqual(later['bar_visibility'], 'mixed')
        self.assertEqual(packet['technicals']['visibility'], 'mixed')
        late_events = [event for event in later['events'] if event['family'] in relevant]
        self.assertIn('body_gap', {event['family'] for event in late_events})
        self.assertTrue(all(event.get('visible_at') == receipt.isoformat() for event in late_events))
        anchor = next(item for item in replay.anchors if item['id'] == 'setup-change')
        self.assertEqual(anchor['as_of'], receipt.isoformat())

    def test_replay_dashboard_rejects_live_writes(self):
        self.assertEqual(self.req('/bar', json.dumps(sample()).encode())[0], 405)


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


def store_dashboard_test_choices(journal):
    """Give B one contemporaneous synthetic result and one retrospective result."""
    from pa_lens.thread_decisions import build_thread_request, finish_thread_decision, record_thread_decision, resolve_thread_choice
    from pa_lens.thread_recompute import SYNTHETIC_PROBE
    from tests.test_thread_decisions import provider

    for cutoff, receipt, work_id in (
        ('2026-12-04T15:01:03Z', '2026-12-04T15:01:04Z', 'dashboard-fixture'),
        ('2026-12-04T15:01:05Z', '2026-12-07T19:30:00Z', SYNTHETIC_PROBE),
    ):
        thread = journal.thread_at('B', as_of=cutoff)
        packet = journal.build_thread_packet_at('B', as_of=cutoff, mode='synthetic')
        request = build_thread_request(packet, thread, packet['candidates'], model='jev-fixture')
        response = provider(request, action='setup_confirmed')
        verdict = resolve_thread_choice(response, request, current_revision=thread, now=receipt)
        available_at = receipt if work_id == SYNTHETIC_PROBE else cutoff
        with journal.conn:
            record_thread_decision(journal.conn, packet, available_at=available_at, request=request, work_id=work_id)
            finish_thread_decision(journal.conn, packet, verdict, available_at=receipt, response=response)


class ThreadDashboardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from examples.pa.thread_demo import seed

        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.demo = seed(Path(directory.name))
        cls.replay_provenance = json.loads(Path(cls.demo['provenance']).read_text())

    def test_thread_switch_keeps_market_cutoff(self):
        from unittest.mock import patch

        cutoff = '2026-12-04T15:05:20Z'
        query = dict(as_of=cutoff)
        token = 'synthetic test token'
        with closing(Journal(self.demo['database'])) as journal:
            journal.configure_thread_monitor(source_provenance=self.replay_provenance)
            with make_server(journal, token, port=0, replay_session='2026-12-04') as server:
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()

                def get(path, *, bearer=True, **fields):
                    url = f'http://127.0.0.1:{server.server_port}/{path}?{urlencode(fields)}'
                    headers = {'Authorization': f'Bearer {token}'} if bearer else {}
                    with urlopen(Request(url, headers=headers), timeout=5) as response:
                        return json.load(response)

                try:
                    for path in ('threads', 'thread-decision'):
                        with self.assertRaises(HTTPError) as denied:
                            get(path, bearer=False, **query)
                        self.assertEqual(denied.exception.code, 401)
                    with patch.object(journal, 'thread_market_at', wraps=journal.thread_market_at) as project:
                        paired = get('threads', **query)
                        a = get('thread-decision', thread_id='A', **query)
                        b = get('thread-decision', thread_id='B', **query)
                        minute = get('threads', timeframe='1m', **query)
                    self.assertEqual(project.call_count, 1)
                    self.assertTrue(a['market_snapshot_id'] == b['market_snapshot_id'] and
                                    a['thread_id'] != b['thread_id'])
                    self.assertEqual(paired['market_snapshot_id'], minute['market_snapshot_id'])
                    self.assertEqual([row['allocated_shares'] for row in paired['threads']], [100, 20])
                    self.assertEqual([row['plan']['decision_tf'] for row in minute['threads']], ['1D', '5m'])
                    self.assertEqual((a['rule'], b['rule']), ('continue_plan', 'setup_invalidated'))
                    self.assertEqual(dict((item['kind'], float(item['price'])) for item in a['levels']),
                                     {'active_stop': 95, 'candidate_stop': 96})
                    close = paired['chart']['bars'][-1]
                    self.assertEqual(close['close'], 98.8)
                    self.assertEqual(close['known_at'], cutoff)
                    self.assertGreater(datetime.fromisoformat(close['received_at']), datetime.fromisoformat(cutoff))
                    self.assertEqual(paired['market']['level2']['status'], 'expired')
                    self.assertIn(close['id'], {ref['id'] for ref in b['evidence'] if 'risk' in ref['groups']})
                    before = get('threads', as_of='2026-12-04T15:05:19Z')
                    self.assertEqual(before['chart']['bars'][-1]['time'], '2026-12-04T15:00:00Z')
                    self.assertEqual(before['threads'][1]['rule'], 'setup_confirmed')
                    news_at = get('threads', as_of='2026-12-04T15:01:05Z')
                    self.assertEqual([row['urgency'] for row in news_at['threads']], ['background', 'now'])
                    self.assertEqual(news_at['market']['level2']['status'], 'available')
                    risk = get('threads', as_of='2026-12-04T15:15:20Z')
                    self.assertTrue(risk['threads'][0]['hard_boundary']['gap_across_level'])
                    self.assertEqual([row['allocated_shares'] for row in risk['threads']], [100, 0])
                    rollback = get('threads', as_of='2026-12-04T14:35:00Z')
                    self.assertEqual(rollback['threads'][1]['rule'], 'wait_for_setup')
                    self.assertEqual(rollback['threads'][1]['allocated_shares'], 0)
                finally:
                    server.shutdown()
                    worker.join()

    def test_reopened_replay_reads_news_correction_and_original_version(self):
        from unittest.mock import patch

        from pa_lens.replay import DashboardReplay
        from pa_lens.thread_dashboard import ThreadDashboard

        def view(journal, session, cutoff):
            now = datetime.fromisoformat('2026-12-08T00:00:00Z')
            with patch('pa_lens.replay._utc_now', return_value=now):
                reader = ThreadDashboard(journal, DashboardReplay(journal, session))
            return reader.read(as_of=datetime.fromisoformat(cutoff), now=now)['threads'][0]

        def notice(thread):
            return next(ref for ref in thread['evidence']
                        if ref['kind'] == 'news' and ref['publisher'] == 'Synthetic issuer'
                        and ref['family_id'] == 'demo-service-incident')

        friday = '2026-12-04T15:26:00Z'
        with closing(Journal(self.demo['database'])) as journal:
            journal.configure_thread_monitor(source_provenance=self.replay_provenance)
            original = view(journal, '2026-12-04', friday)
            self.assertEqual(notice(original)['thesis_effect'], 'challenges')
            self.assertEqual(notice(original)['version_rank'], 1)
        with closing(Journal(self.demo['database'])) as journal:
            # A new process reopens the same explicit price-basis configuration.
            journal.configure_thread_monitor(source_provenance=self.replay_provenance)
            monday = '2026-12-07'
            before = view(journal, monday, '2026-12-07T14:35:04Z')
            after = view(journal, monday, '2026-12-07T14:35:05Z')
            self.assertEqual(notice(before)['id'], notice(original)['id'])
            self.assertEqual(notice(after)['thesis_effect'], 'unchanged')
            self.assertEqual(notice(after)['version_rank'], 2)
            correction = notice(after)
            self.assertEqual(correction['created_at'], '2026-12-04T15:23:50Z')
            self.assertEqual(correction['updated_at'], '2026-12-07T14:35:00Z')
            self.assertEqual(correction['known_at'], '2026-12-07T14:35:05.000000Z')
            self.assertNotEqual(correction['received_at'], correction['known_at'])
            receipt = journal.conn.execute('SELECT received_at FROM evidence WHERE id=?',
                                           (correction['evidence_id'],)).fetchone()[0]
            self.assertEqual(correction['received_at'], receipt)
            self.assertEqual(notice(after)['supersedes'][0]['headline'], notice(original)['headline'])
            self.assertTrue(any(ref.get('publisher') == 'Synthetic independent monitor' for ref in after['evidence']))
            rolled_back = view(journal, '2026-12-04', friday)
            self.assertEqual(rolled_back['market_snapshot_id'], original['market_snapshot_id'])
            self.assertEqual(rolled_back['state_id'], original['state_id'])
            self.assertEqual(notice(rolled_back)['id'], notice(original)['id'])
        with closing(Journal(self.demo['database'])) as journal:
            unknown = view(journal, '2026-12-04', friday)
            self.assertEqual(unknown['rule'], 'needs_reconciliation')
            self.assertFalse(unknown['levels'])
            observed = journal.thread_market_at('GOOGL', as_of=friday, mode='observed')
            self.assertFalse(observed['frames']['5m']['bars'])

    def test_observed_replay_preserves_receipts_and_old_protection_in_mixed_journal(self):
        from unittest.mock import patch

        from pa_lens.news import normalize_news
        from tests.test_thread_frames import bar, ingest_at

        old_open = '2026-11-04T14:31:00Z'
        old_at = '2026-11-04T14:35:00Z'
        old_receipt = '2026-11-04T14:35:05Z'
        source = 'z-observed'
        synthetic_source = 'synthetic-mixed'
        basis = {'adjustment': 'none', 'version': 'distinct-basis'}
        provenance = {key: {'price_basis': basis} for key in (source, synthetic_source, 'a-import')}
        plan = dict(thesis='Observed fixture', holding_horizon='weeks', decision_tf='1D', observe_tf='5m',
                    interruption_policy={'thesis_event_kinds': ['customer_outage']}, price_basis=basis,
                    hard_stop=dict(id='stop', level_usd='95', comparator='lte',
                                   clock={'kind':'bar_close', 'timeframe':'5m'}))

        class FixedReceipt(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromisoformat(old_open).astimezone(tz)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'mixed.sqlite3'
            with closing(Journal(path)) as journal:
                journal.configure_thread_monitor(source_provenance=provenance)
                with patch('pa_lens.trade_threads.datetime', FixedReceipt):
                    for thread_id in ('real', 'real-flat', 'simulated'):
                        timestamps = {'mode':'synthetic', 'recorded_at':old_open} if thread_id == 'simulated' else {}
                        journal.append_thread_event(dict(type='opened', operation_id='open-'+thread_id,
                            thread_id=thread_id, symbol='GOOGL', effective_at=old_open, source='fixture',
                            plan=plan, **timestamps), expected_revision=0)
                    journal.append_thread_event(dict(type='fill', operation_id='real-purchase',
                        thread_id='real', symbol='GOOGL', effective_at=old_open, source='fixture',
                        fill_id='real-purchase', side='buy', shares=20, price_usd=100, price_basis=basis,
                        allocations=[{'thread_id':'real', 'shares':20}]), expected_revision=1)
                ingest_at(journal, bar(old_at, timeframe='5', source=source, price=94), old_receipt)
                while journal.drain_thread_monitor(as_of=old_receipt):
                    pass
                before = journal.thread_signals_at('real', as_of='2026-11-04T14:35:04Z', mode='replay')
                old = journal.thread_signals_at('real', as_of=old_receipt)
                self.assertIsNone(before['hard_boundary'])
                self.assertEqual('observed', old['availability_mode'])
                self.assertEqual('review_hard_stop', old['rule_signal'])
                hard = old['hard_boundary']

                recent = '2026-12-04T15:00:00Z'
                ingest_at(journal, bar(recent, timeframe='5', source=source, price=101), '2026-12-04T15:00:01Z')
                ingest_at(journal, bar(recent, timeframe='5', source=synthetic_source, price=55),
                          '2026-12-04T15:00:01Z', historical=True)
                ingest_at(journal, bar(recent, timeframe='5', source='a-import', price=60),
                          '2026-12-04T15:00:01Z', historical=True)
                initial = dict(id='release', source='issuer', headline='Customer outage',
                    symbols=['GOOGL'], created_at='2026-12-04T15:01:00Z', event_kind='customer_outage',
                    source_role='primary', thesis_effect='challenges')
                revision = dict(initial, headline='Issuer corrected the scope', correction=True,
                                updated_at='2026-12-04T15:02:00Z', thesis_effect='unchanged')
                for message, mode, receipt in (
                        (initial, 'live', '2026-12-04T15:01:05Z'),
                        (revision, 'backfill', '2026-12-04T15:02:05Z'),
                        (dict(initial, id='fabricated', headline='Synthetic headline'),
                         'synthetic', '2026-12-05T20:00:00Z'),
                        (dict(initial, id='public-only', headline='Public-time headline'),
                         'public_time_simulated', '2026-12-05T20:00:00Z')):
                    journal.append_evidence(normalize_news(message, source='feed', symbol='GOOGL',
                                                           mode=mode, received_at=receipt))

            with closing(Journal(path)) as reopened:
                reopened.configure_thread_monitor(source_provenance=provenance)
                future = datetime.fromisoformat('2026-12-08T00:00:00Z')
                with patch('pa_lens.replay._utc_now', return_value=future):
                    server = make_server(reopened, 'observed test token', port=0, replay_session='2026-12-04')
                with server:
                    worker = threading.Thread(target=server.serve_forever, daemon=True)
                    worker.start()

                    def get(path, **fields):
                        url = f'http://127.0.0.1:{server.server_port}/{path}?{urlencode(fields)}'
                        with urlopen(Request(url, headers={'Authorization':'Bearer observed test token'}),
                                     timeout=5) as response:
                            return json.load(response)

                    def notices(card):
                        return [ref for ref in card['evidence'] if ref['kind'] == 'news']

                    try:
                        changes = reopened.conn.total_changes
                        earlier = get('thread-decision', thread_id='real', as_of='2026-12-04T15:01:04Z')
                        self.assertEqual([], notices(earlier))
                        initial_at = get('thread-decision', thread_id='real', as_of='2026-12-04T15:01:05Z')
                        original, = notices(initial_at)
                        self.assertEqual('challenges', original['thesis_effect'])
                        self.assertEqual('live', original['mode'])
                        self.assertEqual(original['received_at'], original['known_at'])
                        pre_edit = get('thread-decision', thread_id='real', as_of='2026-12-04T15:02:04Z')
                        self.assertEqual(original['id'], notices(pre_edit)[0]['id'])
                        cutoff = '2026-12-04T15:02:05Z'
                        observed = get('threads', selected_thread='real', as_of=cutoff)
                        cards = {card['thread_id']: card for card in observed['threads']}
                        amended, = notices(cards['real'])
                        self.assertEqual('backfill', amended['mode'])
                        self.assertEqual('unchanged', amended['thesis_effect'])
                        self.assertEqual(original['id'], amended['supersedes'][0]['id'])
                        self.assertEqual(hard, cards['real']['hard_boundary'])
                        self.assertEqual('review_hard_stop', cards['real']['rule'])
                        self.assertEqual(20, cards['real']['allocated_shares'])
                        self.assertEqual('observed', cards['real']['availability_mode'])
                        self.assertEqual(basis, observed['market']['price_basis'])
                        self.assertEqual(source, observed['chart']['source'])
                        self.assertEqual(101, observed['chart']['bars'][-1]['close'])
                        self.assertNotIn(hard['evidence']['id'], {row['id'] for row in observed['chart']['bars']})
                        self.assertEqual(cards['real']['market_snapshot_id'], cards['real-flat']['market_snapshot_id'])
                        self.assertNotEqual(cards['real']['market_snapshot_id'], cards['simulated']['market_snapshot_id'])
                        invented = get('threads', selected_thread='simulated', as_of=cutoff)
                        self.assertEqual(55, invented['chart']['bars'][-1]['close'])
                        self.assertEqual('Synthetic headline', notices(invented['threads'][2])[0]['headline'])
                        self.assertEqual('replay', invented['threads'][2]['availability_mode'])
                        self.assertIsNone(invented['threads'][2]['hard_boundary'])
                        signal = reopened.thread_signals_at('real', as_of=cutoff, mode='replay')
                        self.assertEqual(hard, signal['hard_boundary'])

                        from pa_lens.replay_benchmarks import _opening_snapshot

                        archive = dict(mode='replay', thread_id='real', source_provenance=provenance,
                                       stream={'source':source, 'symbol':'GOOGL', 'timeframe':'5m'})
                        market, projected, _ = _opening_snapshot(reopened.conn, archive, cutoff)
                        self.assertEqual(observed['market_snapshot_id'], market['snapshot_id'])
                        self.assertEqual(hard, projected['hard_boundary'])
                        self.assertEqual(signal['active_news'], projected['active_news'])
                        self.assertEqual(changes, reopened.conn.total_changes)
                    finally:
                        server.shutdown()
                        worker.join()

    def test_jev_panels_expose_only_selected_frozen_citations(self):
        from pa_lens.replay import DashboardReplay
        from pa_lens.thread_dashboard import ThreadDashboard

        with closing(Journal(self.demo['database'])) as journal:
            journal.configure_thread_monitor(source_provenance=self.replay_provenance)
            store_dashboard_test_choices(journal)
            reader = ThreadDashboard(journal, DashboardReplay(journal, '2026-12-04'))
            now = datetime.now(timezone.utc)

            def read(cutoff, *, thread_id='B', timeframe='1D'):
                return reader.read(as_of=datetime.fromisoformat(f'2026-12-04T{cutoff}Z'), now=now,
                                   thread_id=thread_id, timeframe=timeframe)

            before = read('15:01:03')
            self.assertFalse(before['jev']['cited_evidence'])
            self.assertIsNone(before['recomputed_jev'])
            recorded = read('15:01:04')['jev']
            replay = read('15:01:05')
            retro = replay['recomputed_jev']
            self.assertEqual(replay['chart']['timeframe'], '1D')
            self.assertNotEqual(replay['jev']['status'], 'selected')
            self.assertFalse(replay['jev']['cited_evidence'])
            self.assertEqual(retro['source'], 'synthetic_offline_recomputed')
            self.assertEqual(retro['recomputed_at'], '2026-12-07T19:30:00.000000Z')
            for model in (recorded, retro):
                self.assertEqual(model['status'], 'selected')
                cited = model['cited_evidence']
                self.assertEqual({row['id'] for row in cited}, set(model['selection']['supporting_ids']))
                self.assertTrue(all(row['side'] == 'supporting' for row in cited))
                quote = next(row for row in cited if row['kind'] == 'quote')
                depth = next(row for row in cited if row['kind'] == 'level2')
                self.assertEqual((quote['bid'], quote['ask'], quote['bid_size'], quote['ask_size']),
                                 (101.90, 102.30, 90, 60))
                self.assertEqual(quote['source'], 'synthetic_demo_quote')
                self.assertEqual(quote['stream_timeframe'], '1')
                self.assertEqual(quote['received_at'], '2026-12-04T15:00:57.000000Z')
                self.assertEqual(depth['source'], 'synthetic_demo_depth')
                self.assertEqual(depth['sent_levels'], [5, 5])
                self.assertEqual(depth['received_levels'], [7, 7])
                self.assertEqual((len(depth['bids']), len(depth['asks'])), (5, 5))
                self.assertEqual(depth['coverage']['highest_ask'], 102.36)
                self.assertNotIn('payload', depth)
                self.assertNotIn('microstructure', model)
            other = read('15:01:05', thread_id='A')
            self.assertFalse(other['jev'].get('cited_evidence'))
            self.assertIsNone(other['recomputed_jev'])
            later = read('15:01:06')
            self.assertFalse(later['jev']['cited_evidence'])
            self.assertIsNone(later['recomputed_jev'])
