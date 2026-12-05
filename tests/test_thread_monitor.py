from tempfile import TemporaryDirectory
import unittest
from pathlib import Path

from pa_lens.news import normalize_news
from pa_lens.service import Journal
from pa_lens.thread_monitor import dispatch_event, route_event, signals_at


FRIDAY = '2026-12-04T'
MONDAY = '2026-12-07T'
BASIS = {'adjustment': 'none', 'version': 'fixture'}


def stamp(time, day=FRIDAY):
    return f'{day}{time}Z'


def open_thread(journal, name, horizon, policy, *, symbol='GOOGL'):
    journal.append_thread_event(dict(type='opened', thread_id=name, operation_id=f'open-{name}',
        source='fixture', mode='synthetic', symbol=symbol, effective_at=stamp('14:30:00'),
        recorded_at=stamp('14:30:00'), plan=dict(thesis='Fixture thesis', holding_horizon=horizon,
            decision_tf='5m' if horizon == 'intraday' else '1D', observe_tf='1m',
            interruption_policy=policy, price_basis=BASIS)), expected_revision=0)


def market_at(symbol, *, as_of):
    return dict(symbol=symbol, snapshot_id='fixture-market', quotes={'broker': {'latest': {
        'id': 'quote-1', 'known_at': stamp('15:01:00'), 'event_at': stamp('15:01:00'),
        'sides': {'bid': {'value_usd': '101.90', 'event_at': stamp('15:01:00')},
                  'ask': {'value_usd': '102.30', 'event_at': stamp('15:01:00')}}}}})


def article(ident='rates', *, event_at=None, receipt=None, **fields):
    event_at = event_at or stamp('15:01:00')
    body = dict(id=ident, headline='Federal Reserve raises rates', source='release',
                symbols=['GOOGL'], created_at=event_at, event_family='rate-2026-12-04',
                origin_id='release:rate-2026-12-04', source_role='primary', **fields)
    return normalize_news(body, source='test-feed', symbol='GOOGL', mode='live',
                          received_at=receipt or stamp('15:01:05'))


class ThreadMonitorTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'journal.db'
        self.journal = Journal(self.path)
        self.addCleanup(self.journal.close)
        open_thread(self.journal, 'day', 'intraday', dict(event_kinds=['macro'],
                    spread_threshold_bps='20', max_event_age_seconds=120))
        open_thread(self.journal, 'swing', 'weeks', dict(thesis_event_kinds=['customer_outage']))

    def route(self, event, thread, as_of):
        return route_event(event, self.journal.thread_at(thread, as_of=as_of),
                           market=market_at('GOOGL', as_of=as_of), as_of=as_of)

    def dispatch(self, event):
        event = event | {'id': self.journal.append_evidence(event)}
        return dispatch_event(self.journal.conn, event, as_of=event['received_at'], market_at=market_at)

    def test_shared_event_different_thread_urgency(self):
        event = article()
        day = self.route(event, 'day', stamp('15:01:05'))
        swing = self.route(event, 'swing', stamp('15:01:05'))
        self.assertEqual(('now', 'background'), (day['urgency'], swing['urgency']))
        self.assertEqual('unchanged', swing['thesis_effect'])
        self.assertEqual('background', self.route(event, 'day', stamp('15:05:05'))['urgency'])
        self.assertEqual('none', self.route(event, 'day', stamp('15:01:04'))['urgency'])

    def test_syndication_correction_and_restart(self):
        initial = article()
        initial['payload']['macro'] = dict(actual=0.25, consensus=0, surprise=0.25,
                                           consensus_source='invented consensus', unit='pct')
        self.assertEqual(2, len(self.dispatch(initial)))
        for index in range(10):
            reprint = article(ident=f'reprint-{index}', event_at=stamp('15:01:03'))
            reprint['payload'].update(publisher=f'Republisher {index}', source_role='syndicated')
            self.assertEqual([], self.dispatch(reprint))
        outage = article('outage', event_kind='customer_outage', thesis_effect='challenges',
                         strength='material', updated_at=stamp('15:23:50'),
                         receipt=stamp('15:24:00'))
        outage['payload'].update(event_family='incident-42', origin_id='issuer:incident-42')
        self.dispatch(outage)
        probe_time = stamp('15:25:50')
        probes = normalize_news(dict(id='probes', source='monitor', headline='Cluster errors observed',
            symbols=['GOOGL'], created_at=probe_time, event_family='incident-42',
            origin_id='monitor:incident-42', source_role='independent', event_kind='customer_outage',
            claim_id='cluster-probes', strength='observed'), source='independent-feed', symbol='GOOGL',
            mode='live', received_at=stamp('15:26:00'))
        self.dispatch(probes)
        self.journal.close()
        self.journal = Journal(self.path)
        self.addCleanup(self.journal.close)
        before = signals_at(self.journal.conn, 'swing', as_of=stamp('14:34:59', MONDAY),
                            market_at=market_at)
        self.assertEqual('challenges', before['active_news'][0]['thesis_effect'])
        self.assertEqual({'release', 'monitor'}, {version['evidence']['publisher']
                         for version in before['active_news'][0]['versions']})
        self.assertEqual([], before['active_news'][0]['corroborated_claim_ids'])

        correction = article('outage', event_kind='customer_outage', thesis_effect='unchanged',
                             strength='material', updated_at=stamp('14:35:00', MONDAY),
                             receipt=stamp('14:35:05', MONDAY), correction=True)
        correction['payload'].update(event_family='incident-42', origin_id='issuer:incident-42')
        dispatched = self.dispatch(correction)
        self.assertEqual(['swing'], [item['thread_id'] for item in dispatched])
        after = signals_at(self.journal.conn, 'swing', as_of=stamp('14:35:05', MONDAY),
                           market_at=market_at)
        self.assertEqual('unchanged', after['active_news'][0]['thesis_effect'])
        self.assertEqual(outage['version'], dispatched[0]['news']['supersedes'][0]['version'])
        observed = next(version for version in after['active_news'][0]['versions']
                        if version['evidence']['publisher'] == 'monitor')
        self.assertEqual('unknown', observed['thesis_effect'])
        self.assertIsNone(observed['expectation'])

    def test_replay_file_withdrawal_keeps_received_and_actual_new_tags(self):
        import json
        from unittest.mock import patch

        from pa_lens.news import load_news_file
        from datetime import datetime

        open_thread(self.journal, 'class-c', 'weeks', dict(thesis_event_kinds=['customer_outage']),
                    symbol='GOOG')
        news_path = self.path.with_suffix('.jsonl')
        initial = dict(id='an-outage', source='release', via='alpaca', headline='Issuer outage',
                       symbols=['GOOGL'], mode='synthetic', created_at=stamp('15:23:50'),
                       assumed_visible_at=stamp('15:24:00'), event_family='scoped-outage',
                       event_kind='customer_outage', source_role='primary', thesis_effect='challenges')

        def import_release(item):
            news_path.write_text(json.dumps(item) + '\n')
            imported_at = datetime.fromisoformat('2026-12-08T20:00:00Z')
            with patch('pa_lens.news._now', return_value=imported_at):
                return load_news_file(news_path, self.journal.append_evidence,
                    symbols=('GOOG', 'GOOGL'), prior_records=self.journal.news_prior_versions)

        self.assertEqual(1, import_release(initial))
        self.journal.close()
        self.journal = Journal(self.path)
        self.addCleanup(self.journal.close)
        next_publication = dict(id=initial['id'], source='release', via='alpaca',
            headline='Issuer corrected equity tag', symbols=['GOOG'], mode='synthetic',
            created_at=initial['created_at'], updated_at=stamp('14:35:00', MONDAY),
            assumed_visible_at=stamp('14:35:05', MONDAY))
        self.assertEqual(2, import_release(next_publication))
        before = self.journal.thread_signals_at('swing', as_of=stamp('14:35:04', MONDAY), mode='replay')
        after = self.journal.thread_signals_at('swing', as_of=stamp('14:35:05', MONDAY), mode='replay')
        self.assertEqual('challenges', before['active_news'][0]['thesis_effect'])
        self.assertEqual('unchanged', after['active_news'][0]['thesis_effect'])
        version, = after['active_news'][0]['versions']
        self.assertTrue(version['scope_withdrawn'])
        self.assertEqual([], version['exposure'])
        self.assertEqual('2026-12-08T20:00:00.000000Z', version['evidence']['received_at'])
        self.assertEqual(before['active_news'][0]['versions'][0]['evidence'], version['supersedes'][0])
        rows = self.journal.replay_news_at(('test', 'GOOGL', '1'), stamp('14:35:05', MONDAY))
        self.assertEqual(['GOOG'], rows[1]['payload']['symbols'])
        self.assertEqual([], rows[1]['payload']['relevance'])
        self.assertEqual(['GOOG'], rows[1]['payload']['raw']['symbols'])
        revised = self.journal.thread_signals_at('class-c', as_of=stamp('14:35:05', MONDAY), mode='replay')
        self.assertEqual('background', revised['urgency'])
        self.assertFalse(self.journal.thread_work_items())

    def test_websocket_and_rest_apply_withdrawal_after_reopening(self):
        from datetime import datetime
        import json
        from threading import Event
        from unittest.mock import Mock, patch

        import websocket
        from pa_lens.news import run_news_stream

        open_thread(self.journal, 'class-c', 'weeks', dict(event_kinds=['customer_outage'],
                    thesis_event_kinds=['customer_outage']), symbol='GOOG')
        cutoff = stamp('14:35:05', MONDAY)
        received = datetime.fromisoformat(cutoff)
        for via in ('stream', 'backfill'):
            with self.subTest(via=via):
                initial = dict(id=f'outage-{via}', source='release', headline='Issuer outage', symbols=['GOOGL'],
                               created_at=stamp('15:23:50'), event_kind='customer_outage', source_role='primary',
                               thesis_effect='challenges')
                prior = normalize_news(initial, mode='live', symbol='GOOGL', source='alpaca',
                                       received_at=stamp('15:24:00'))
                self.journal.append_evidence(prior)
                self.journal.drain_thread_monitor(as_of=stamp('15:24:00'))
                self.journal.close()
                self.journal = Journal(self.path)
                self.addCleanup(self.journal.close)
                corrected = dict(initial, headline='Issuer corrects the listing tag', symbols=['GOOG'],
                                 updated_at=stamp('14:35:00', MONDAY))
                stop = Event()
                statuses = []
                first = Mock()
                reconnect = Mock()

                def text(message):
                    return websocket.ABNF.OPCODE_TEXT, json.dumps([message]).encode()

                handshake = [text({'T': 'success', 'msg': 'authenticated'}),
                             text({'T': 'subscription', 'news': ['*']})]
                if via == 'stream':
                    first.recv_data.side_effect = [*handshake, text(dict(corrected, T='n'))]
                else:
                    first.recv_data.side_effect = [*handshake, (websocket.ABNF.OPCODE_CLOSE, b'')]
                    remaining = iter(handshake)
                    reconnect.recv_data.side_effect = lambda **kwargs: next(remaining, (None, None))

                def stored(record):
                    self.journal.append_evidence(record)
                    if via == 'stream' and record['symbol'] == 'GOOGL':
                        stop.set()

                def status(event):
                    statuses.append(event)
                    if event['status_event'] == 'backfill':
                        stop.set()

                with (patch.dict('os.environ', {'APCA_API_KEY_ID': 'fake-key', 'APCA_API_SECRET_KEY': 'fake-secret'}),
                      patch('pa_lens.news._now', return_value=received),
                      patch('pa_lens.news._rest_page', return_value=([corrected], None, received)),
                      patch.object(stop, 'wait', return_value=False),
                      patch('websocket.create_connection', side_effect=[first, reconnect])):
                    run_news_stream(stored, status, stop, symbols=('GOOG',),
                                    prior_records=self.journal.news_prior_versions)
                if via == 'backfill':
                    self.assertTrue(any(event.get('backfill_state') == 'complete' for event in statuses))
                self.journal.drain_thread_monitor(as_of=cutoff)
                swing = self.journal.thread_signals_at('swing', as_of=cutoff)
                version, = [version for family in swing['active_news'] for version in family['versions']
                            if version['evidence']['original_id'] == initial['id']]
                self.assertEqual('unchanged', version['thesis_effect'])
                self.assertEqual('backfill' if via == 'backfill' else 'live', version['evidence']['mode'])
                self.assertEqual('listing_scope_withdrawn', version['reason'])

        corrections = [item for item in self.journal.thread_work_items()
                       if item['signal'].get('news', {}).get('scope_withdrawn')]
        self.assertEqual(['swing', 'swing'], [item['signal']['thread_id'] for item in corrections])
        class_c = self.journal.thread_signals_at('class-c', as_of=cutoff)
        self.assertEqual('background', class_c['urgency'])
        self.assertEqual([], self.journal.thread_work_items(thread_id='class-c'))

    def test_correction_supersedes_deferred_work_and_preserves_hard_retries(self):
        from pa_lens.thread_monitor import record_market_rules

        initial = article()
        signals = self.dispatch(initial)
        leased = self.journal.claim_thread_work(as_of=stamp('15:01:06'), thread_ids=('day',))
        self.assertEqual(signals[0]['signal_id'], leased['work_id'])
        self.assertTrue(self.journal.finish_thread_work(leased['work_id'], leased['claim_token'],
            as_of=stamp('15:01:07'), retry_at=stamp('15:10:00')))
        boundary = dict(id='hard-stop', kind='hard_stop', known_at=stamp('15:01:08'),
                        effective_at=stamp('15:01:08'), evidence={'id': 'bar-40'})

        def stop_market(symbol, *, as_of):
            return dict(market_at(symbol, as_of=as_of), rule_plan=dict(
                rule_signal='review_hard_stop', conditions={}, proposed_stop=None, barriers=[boundary]))

        record_market_rules(self.journal.conn, as_of=stamp('15:01:08'), market_at=stop_market)
        hard = self.journal.claim_thread_work(as_of=stamp('15:01:09'), thread_ids=('day',))
        self.assertTrue(hard['hard'])
        self.assertTrue(self.journal.finish_thread_work(hard['work_id'], hard['claim_token'],
            as_of=stamp('15:01:10'), retry_at=stamp('15:10:00')))
        correction = article(updated_at=stamp('15:02:00'), receipt=stamp('15:02:01'), correction=True)
        self.dispatch(correction)
        revised = self.journal.claim_thread_work(as_of=stamp('15:02:02'), thread_ids=('day',))
        self.assertNotEqual(leased['work_id'], revised['work_id'])
        self.assertFalse(self.journal.finish_thread_work(leased['work_id'], leased['claim_token'],
                         as_of=stamp('15:02:02')))
        self.assertTrue(self.journal.finish_thread_work(revised['work_id'], revised['claim_token'],
                        as_of=stamp('15:02:03')))
        retried = self.journal.claim_thread_work(as_of=stamp('15:10:00'), thread_ids=('day',))
        self.assertEqual(hard['work_id'], retried['work_id'])
        self.assertIsNone(self.journal.claim_thread_work(as_of=stamp('15:10:01'), thread_ids=('day',)))
        old, = [item for item in self.journal.thread_work_items(thread_id='day')
                if item['work_id'] == leased['work_id']]
        self.assertEqual('superseded', old['status'])

    def test_market_boundary_is_durable_and_work_leases_survive_restart(self):
        from pa_lens.thread_monitor import claim_work, finish_work, record_market_rules, work_items

        self.dispatch(article())
        boundary = dict(id='hard-1', kind='hard_stop', known_at=stamp('15:10:00'),
                        effective_at=stamp('15:10:00'), evidence={'id': 'bar-40'})
        structural = dict(boundary, id='structure-1', kind='structural_invalidation')

        def stop_market(symbol, *, as_of):
            return dict(market_at(symbol, as_of=as_of), rule_plan=dict(
                rule_signal='review_hard_stop', conditions={}, proposed_stop=None, barriers=[boundary, structural]))

        record_market_rules(self.journal.conn, as_of=stamp('15:10:00'), market_at=stop_market)
        record_market_rules(self.journal.conn, as_of=stamp('15:10:01'), market_at=stop_market)
        items = work_items(self.journal.conn)
        self.assertEqual(2, sum(item['hard'] for item in items))
        first = claim_work(self.journal.conn, as_of=stamp('15:10:02'), lease_seconds=5)
        self.assertTrue(first['hard'])
        self.journal.close()
        self.journal = Journal(self.path)
        self.addCleanup(self.journal.close)
        claim = claim_work(self.journal.conn, as_of=stamp('15:10:08'))
        self.assertEqual(first['work_id'], claim['work_id'])
        self.assertEqual(2, claim['attempts'])
        self.assertFalse(finish_work(self.journal.conn, claim['work_id'],
                                     first['claim_token'], as_of=stamp('15:10:08')))
        self.assertTrue(finish_work(self.journal.conn, claim['work_id'],
                                    claim['claim_token'], as_of=stamp('15:10:08')))
        projected = signals_at(self.journal.conn, 'swing', as_of=stamp('15:10:09'), market_at=market_at)
        self.assertEqual(['hard-1'], [item['id'] for item in projected['prior_hard_boundaries']])

    def test_after_hours_reports_manual_followup_and_keeps_shares(self):
        from pa_lens.thread_monitor import record_market_rules, work_items

        purchase = dict(type='fill', thread_id='day', operation_id='trade-day-1', symbol='GOOGL',
                        source='fixture', mode='synthetic', effective_at=stamp('15:09:00'),
                        recorded_at=stamp('15:09:00'), fill_id='purchase', side='buy', shares='20',
                        price_usd='102', price_basis=BASIS, allocations=[dict(thread_id='day', shares='20')])
        self.journal.append_thread_event(purchase, expected_revision=1)
        after_close = article('after-hours', event_at=stamp('21:10:00'), receipt=stamp('21:10:02'))
        self.assertEqual('background', self.route(after_close, 'day', stamp('21:10:02'))['urgency'])
        record_market_rules(self.journal.conn, as_of=stamp('21:10:02'), market_at=market_at)
        projected = signals_at(self.journal.conn, 'day', as_of=stamp('21:10:02'), market_at=market_at)
        self.assertEqual('intraday_position_at_close', projected['rule_signal'])
        self.assertTrue(projected['manual_follow_up'])
        self.assertEqual(20, projected['expiry']['allocated_shares'])
        self.assertEqual(20, self.journal.thread_at('day', as_of=stamp('21:10:02'))['allocated_shares'])
        self.assertTrue(work_items(self.journal.conn, thread_id='day')[0]['hard'])

    def test_work_identity_changes_when_lower_revision_first_becomes_visible(self):
        event = article()
        plan = self.journal.thread_at('day', as_of=stamp('15:00:00'))['plan']
        for revision, effective, received in [(1, '15:02:00', '14:40:00'), (2, '14:50:00', '14:50:00')]:
            operation_id = f'plan-{revision}'
            self.journal.append_thread_event(dict(type='plan_confirmed', operation_id=operation_id,
                mode='synthetic', source='fixture', thread_id='day', symbol='GOOGL',
                effective_at=stamp(effective), recorded_at=stamp(received),
                plan=plan | {'thesis': operation_id}), expected_revision=revision)
        first = self.dispatch(event)
        later = dispatch_event(self.journal.conn, event | {'id': self.journal.append_evidence(event)},
                               as_of=stamp('15:02:01'), market_at=market_at)
        self.assertEqual(1, len(later))
        self.assertEqual(first[0]['revision'], later[0]['revision'])
        self.assertNotEqual(first[0]['state_id'], later[0]['state_id'])
        self.assertNotEqual(first[0]['signal_id'], later[0]['signal_id'])

    def test_receipts_drive_journal_after_restart_and_replay_reads_do_not_write(self):
        from tests.test_thread_frames import ingest_at, bar

        tape = 'fixture-broker'
        self.journal.configure_thread_monitor(source_provenance={tape: {'price_basis': BASIS}})
        plan = self.journal.thread_at('swing', as_of=stamp('15:00:00'))['plan']
        self.journal.append_thread_event(dict(type='plan_confirmed', operation_id='stop-plan', mode='synthetic',
            source='fixture', thread_id='swing', symbol='GOOGL', effective_at=stamp('14:31:00'),
            recorded_at=stamp('14:31:00'), plan=dict(plan, hard_stop=dict(id='close-protection',
                comparator='lte', level_usd='95', clock={'kind': 'bar_close', 'timeframe': '5m'}))),
            expected_revision=1)
        self.journal.append_thread_event(dict(type='fill', thread_id='swing', operation_id='trade-swing',
            symbol='GOOGL', source='fixture', mode='synthetic', effective_at=stamp('14:31:01'),
            recorded_at=stamp('14:31:01'), fill_id='swing-purchase', side='buy', shares='100',
            price_usd='102', price_basis=BASIS, allocations=[dict(thread_id='swing', shares='100')]),
            expected_revision=2)
        quote_time = stamp('15:01:00')
        self.journal.append_evidence(dict(kind='quote', scope='symbol', symbol='GOOGL', source='provider',
            stream_key=(tape,'GOOGL','1'), original_id='bbo', version='1', mode='live',
            event_at=quote_time, received_at=quote_time,
            payload=dict(status='available', timestamp_basis='provider',
                         raw=dict(quote=dict(symbol='GOOGL', venue_bid_time=quote_time,
                                             venue_ask_time=quote_time)),
                         quote_spread_telemetry={'bid':101.9, 'ask':102.3})))
        rates = article()
        self.journal.append_evidence(rates)
        self.journal.append_evidence(rates | {'received_at': stamp('15:05:06'), 'mode': 'backfill'})
        for minute in range(1, 6):
            ingest_at(self.journal, bar(stamp(f'15:0{minute}:00'), source=tape,
                                       price=93.5 if minute == 5 else 101.0), stamp(f'15:0{minute}:20'))
        self.journal.close()

        self.journal = Journal(self.path)
        self.addCleanup(self.journal.close)
        self.journal.configure_thread_monitor(source_provenance={tape: {'price_basis': BASIS}})
        before = self.journal.thread_signals_at('swing', as_of=stamp('15:05:19'))
        self.assertIsNone(before['hard_boundary'])
        self.assertEqual([], self.journal.thread_work_items())
        drained = 0
        while count := self.journal.drain_thread_monitor(as_of=stamp('15:05:22')):
            drained += count
        self.assertEqual(7, drained)
        rates_work = [item['signal']['news'] for item in self.journal.thread_work_items(thread_id='day')
                      if item['signal']['kind'] == 'news']
        self.assertEqual(['now'], [item['urgency'] for item in rates_work])
        after = self.journal.thread_signals_at('swing', as_of=stamp('15:05:22'))
        self.assertEqual('review_hard_stop', after['rule_signal'])
        self.assertEqual('93.5', after['hard_boundary']['evidence']['value_usd'])
        self.assertTrue(after['manual_follow_up'])
        self.assertEqual(100, self.journal.thread_at('swing', as_of=stamp('15:05:22'))['allocated_shares'])

        simulated_at = stamp('15:06:00')
        sim = normalize_news(dict(id='synthetic', headline='GOOGL synthetic release', symbols=['GOOGL'],
                                  source='fixture', created_at=simulated_at, assumed_visible_at=simulated_at),
                             symbol='GOOGL', source='fixture', received_at=stamp('15:09:00'), mode='synthetic')
        self.journal.append_evidence(sim)
        changes = self.journal.conn.total_changes
        replay = self.journal.thread_signals_at('swing', as_of=simulated_at, mode='replay')
        self.assertEqual(changes, self.journal.conn.total_changes)
        self.assertEqual(['synthetic'], [row['versions'][0]['evidence']['original_id']
                                         for row in replay['active_news']])
        self.assertEqual(stamp('15:09:00').replace('Z', '.000000Z'),
                         replay['active_news'][0]['versions'][0]['evidence']['received_at'])
        observed = self.journal.thread_signals_at('swing', as_of=stamp('15:11:00'))
        self.assertEqual(['rates'], [row['versions'][0]['evidence']['original_id']
                                     for row in observed['active_news']])
