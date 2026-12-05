from datetime import datetime, timedelta
from pathlib import Path
import unittest
from unittest.mock import patch

from pa_lens.core import parse_time
from pa_lens.decision_packet import evaluate_thread_plan, thread_market_snapshot
from pa_lens.service import Journal
from pa_lens.timeframes import daily_close, frame_at, regular_session_bounds
from pa_lens.trade_threads import import_thread_events


BASIS = {'adjustment': 'none', 'version': 'synthetic-googl-2026-11-27'}
TAPE = 'synthetic-tape'
SOURCE_PROVENANCE = {TAPE: {'price_basis': BASIS}, 'rh:fixture': {'price_basis': BASIS}}
PROVENANCE = {'symbol': 'GOOGL', 'mode': 'replay', 'streams': SOURCE_PROVENANCE}


def bar(at, *, timeframe='1', source=TAPE, price=101, low=None, high=None, opened=None, **fields):
    return dict(symbol='GOOGL', source=source, timeframe=timeframe, time=at,
                open=opened if opened is not None else price,
                low=low if low is not None else price, high=high if high is not None else price,
                close=price, volume=1, visibility='synthetic', **fields)


def minute_rows(session, count=None, **kwargs):
    opened, closed = regular_session_bounds(daily_close(session))
    count = int((closed - opened).total_seconds() / 60) if count is None else count
    return [bar(opened + timedelta(minutes=offset), **kwargs) for offset in range(1, count + 1)]


def project(rows, timeframe, as_of, provenance=PROVENANCE):
    return frame_at(rows, timeframe=timeframe, as_of=as_of, calendar_name='XNYS', provenance=provenance)


def ingest_at(journal, row, receipt, *, historical=False):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat(parse_time(receipt).astimezone(tz).isoformat())
    row = {**row, 'time': parse_time(row['time']).isoformat()}
    with patch('pa_lens.service.datetime', Clock):
        journal.ingest(row, historical_import=historical)


class FrameTests(unittest.TestCase):
    def test_short_xnys_tail_is_observation_only(self):
        ordinary = project(minute_rows('2026-12-04'), '4h', '2026-12-04T21:00:00Z')
        first, tail = ordinary['bars']
        self.assertEqual(first['closed_at'], '2026-12-04T18:30:00Z')
        self.assertEqual((first['actual_minutes'], first['eligible_for_confirmation']), (240, True))
        self.assertEqual((tail['actual_minutes'], tail['eligible_for_confirmation']), (150, False))
        self.assertTrue(tail['complete'])
        half = minute_rows('2026-11-27')
        tail, = project(half, '240', '2026-11-27T18:00:00Z')['bars']
        self.assertEqual((tail['actual_minutes'], tail['eligible_for_confirmation']), (210, False))
        daily, = project(half, 'D', '2026-11-27T18:00:00Z')['bars']
        self.assertEqual((daily['actual_minutes'], daily['eligible_for_confirmation']), (210, True))

    def test_missing_minute_and_incomplete_day(self):
        rows = minute_rows('2026-12-04', 10)
        del rows[8]
        frame = project(rows, '5m', '2026-12-04T14:40:00Z')
        self.assertEqual(len(frame['bars']), 1)
        self.assertEqual(frame['gaps'][-1]['missing_input_closes'], ['2026-12-04T14:39:00Z'])
        day = project(rows, '1D', '2026-12-04T14:40:00Z')
        self.assertEqual(day['bars'], [])
        self.assertEqual(day['current_bucket']['closed_at'], '2026-12-04T21:00:00Z')

    def test_native_alignment_and_one_complete_base_stream(self):
        native = 'robinhood:4hour:regular:none'
        base = minute_rows('2026-12-04', 240)
        aligned = bar('2026-12-04T18:30:00Z', timeframe='240', source=native, price=102)
        off_grid = {**aligned, 'time': '2026-12-04T18:00:00Z'}
        now = '2026-12-04T18:30:00Z'
        frame = project(base + [aligned], '4h', now)
        self.assertEqual(frame['last_bar']['source'], native)
        frame = project(base + [off_grid], '4h', now)
        self.assertEqual(frame['last_bar']['source'], TAPE)
        self.assertEqual(frame['rejected'][0]['reason'], 'not_aligned_to_xnys_session')
        split = base[:120] + [{**row, 'source': 'other'} for row in base[120:]]
        self.assertEqual(project(split + [off_grid], '4h', now)['bars'], [])
        # Daylight saving changes UTC but preserves the regular local open.
        for day, utc_open in [('2026-03-06', '14:30'), ('2026-03-09', '13:30')]:
            opened, _ = regular_session_bounds(daily_close(day))
            result = project(minute_rows(day, 60), '1h', opened + timedelta(hours=1))
            self.assertEqual(result['last_bar']['opened_at'], f'{day}T{utc_open}:00Z')

    def test_pivot_requires_right_side_closes_and_receipts(self):
        pairs = [('2026-11-24', 97, 103), ('2026-11-25', 98, 104), ('2026-11-30', 96, 105),
                 ('2026-12-01', 99, 104), ('2026-12-02', 100, 103)]
        rows = [bar(f'{day}T18:30:00Z', timeframe='240', low=low, high=high)
                for day, low, high in pairs]
        rows[-1].update(visibility='observed', received_at='2026-12-02T18:30:20Z')
        before = project(rows, '4h', '2026-12-02T18:30:19Z')
        self.assertIsNone(before['last_confirmed_structure']['swing_low'])
        self.assertIsNone(before['last_confirmed_structure']['swing_high'])
        after = project(rows, '4h', '2026-12-02T18:30:20Z')
        low = after['last_confirmed_structure']['swing_low']
        self.assertEqual((low['price'], low['confirmed_at'], low['known_at']),
                         (96, '2026-12-02T18:30:00Z', '2026-12-02T18:30:20Z'))
        self.assertEqual(after['last_confirmed_structure']['swing_high']['price'], 105)
        self.assertIsNone(project(rows[:3] + rows[-1:], '4h', '2026-12-02T18:30:20Z')
                          ['last_confirmed_structure']['swing_low'])


class ThreadClockTests(unittest.TestCase):
    def setUp(self):
        self.journal = Journal(':memory:')
        self.addCleanup(self.journal.close)
        import_thread_events(self.journal.conn,
                             Path(__file__).resolve().parents[1] / 'examples/pa/synthetic_thread_ledger.jsonl')

    def market(self, at, **kwargs):
        return self.journal.thread_market_at('GOOGL', as_of=at, source_provenance=SOURCE_PROVENANCE, **kwargs)

    def decision(self, thread, market):
        return evaluate_thread_plan(self.journal.thread_at(thread, as_of=market['as_of']), market)

    def test_independent_clocks_receipt_gap_and_unchanged_position(self):
        ingest_at(self.journal, bar('2026-12-03T21:00:00Z', timeframe='D', price=103),
                  '2026-12-03T21:00:02Z')
        rows = minute_rows('2026-12-04', 50)
        rows[29].update(close=102.2, high=102.2)
        rows[34].update(close=98.8, low=98.8)
        rows[39].update(close=97.0, low=94.5)
        for row in rows[40:45]:
            row.update(open=93, low=93, high=94, close=93.5)
        for index, row in enumerate(rows):
            receipt = parse_time(row['time']) + timedelta(seconds=20 if index in (34, 44) else 0)
            ingest_at(self.journal, row, receipt)
        before = self.market('2026-12-04T15:05:19Z')
        self.assertEqual(self.decision('B', before)['rule_signal'], 'setup_confirmed')
        after = self.market('2026-12-04T15:05:20Z')
        a, b = self.decision('A', after), self.decision('B', after)
        self.assertEqual((a['rule_signal'], b['rule_signal']), ('continue_plan', 'setup_invalidated'))
        self.assertEqual((a['snapshot_id'], b['snapshot_id']), (after['snapshot_id'], after['snapshot_id']))
        self.assertEqual(a['conditions']['structural_invalidation']['observed']['value_usd'], '103')
        self.assertEqual(b['allocated_shares'], 20)
        wick = self.decision('A', self.market('2026-12-04T15:10:00Z'))
        self.assertEqual(wick['conditions']['hard_stop']['status'], 'clear')
        self.assertTrue(wick['conditions']['hard_stop']['range_crossed'])
        gap = self.decision('A', self.market('2026-12-04T15:15:20Z'))
        self.assertEqual(gap['rule_signal'], 'review_hard_stop')
        self.assertEqual(gap['barriers'][-1]['gap_across_level'], True)
        self.assertEqual(gap['allocated_shares'], 100)
        recovered = self.decision('A', self.market('2026-12-04T15:20:00Z'))
        self.assertEqual(recovered['conditions']['hard_stop']['status'], 'clear')
        self.assertEqual(recovered['rule_signal'], 'review_hard_stop')
        self.assertEqual(recovered['barriers'], gap['barriers'])

    def test_overdue_condition_clock_preserves_prior_barrier_and_recovers(self):
        ingest_at(self.journal, bar('2026-12-03T21:00:00Z', timeframe='D', price=103),
                  '2026-12-03T21:00:02Z')
        rows = minute_rows('2026-12-04', 50)
        rows[29].update(close=102.2, high=102.2)
        rows[39].update(close=94.0, low=94.0)
        for index, row in enumerate(rows, 1):
            if index not in (34, 44):
                ingest_at(self.journal, row, parse_time(row['time']))
        before = self.market('2026-12-04T15:05:19Z')
        self.assertEqual('setup_confirmed', self.decision('B', before)['rule_signal'])
        self.assertEqual('clear', self.decision('A', before)['conditions']['hard_stop']['status'])
        overdue = self.market('2026-12-04T15:05:20Z')
        swing, day = [self.decision(name, overdue) for name in ('A', 'B')]
        self.assertEqual('wait_for_evidence', day['rule_signal'])
        self.assertEqual('continue_plan', swing['rule_signal'])
        self.assertEqual('clear', swing['conditions']['structural_invalidation']['status'])
        for condition in (swing['conditions']['hard_stop'], day['conditions']['entry_confirmation'],
                          day['conditions']['structural_invalidation']):
            self.assertEqual('overdue_closed_bar', condition['reason'])
            self.assertIsNone(condition['observed'])
            self.assertEqual('2026-12-04T15:00:00Z', condition['last_eligible_observation']['event_at'])
        breach = self.decision('A', self.market('2026-12-04T15:10:00Z'))
        self.assertEqual('review_hard_stop', breach['rule_signal'])
        late = self.decision('A', self.market('2026-12-04T15:15:20Z'))
        self.assertEqual('unavailable', late['conditions']['hard_stop']['status'])
        self.assertEqual('review_hard_stop', late['rule_signal'])
        self.assertEqual(breach['barriers'], late['barriers'])
        recovered = self.decision('A', self.market('2026-12-04T15:20:00Z'))
        self.assertEqual('clear', recovered['conditions']['hard_stop']['status'])
        self.assertEqual(breach['barriers'], recovered['barriers'])

    def test_replay_respects_declared_receipt_timing(self):
        rows = minute_rows('2026-12-04', 35)
        rows[29].update(close=102.2, high=102.2)
        rows.pop(33)
        for aware in (True, False):
            tape = [row | {'assumed_visible_at': row['time']} for row in rows] if aware else rows
            for cutoff, expected in [('15:05:00', 'setup_confirmed' if aware else 'wait_for_evidence'),
                                     ('15:05:20', 'wait_for_evidence')]:
                market = thread_market_snapshot('GOOGL', tape, (), as_of=f'2026-12-04T{cutoff}Z',
                    mode='replay', streams=SOURCE_PROVENANCE, timeframes=['5m'])
                self.assertEqual(expected, self.decision('B', market)['rule_signal'])

    def test_short_tail_requires_explicit_clock_permission(self):
        now = '2026-12-04T21:00:00Z'
        rows = minute_rows('2026-12-04', 240) + minute_rows('2026-12-04', price=98)[240:]
        market = thread_market_snapshot('GOOGL', rows, (), as_of=now, mode='replay',
                                        streams=SOURCE_PROVENANCE, timeframes=['4h'])
        thread = self.journal.thread_at('A', as_of=now)
        condition = thread['plan']['structural_invalidation']
        condition['clock']['timeframe'] = '4h'
        closed_only = evaluate_thread_plan(thread, market)['conditions']['structural_invalidation']
        self.assertEqual(closed_only['status'], 'clear')
        condition['clock']['allow_short_tail'] = True
        with_tail = evaluate_thread_plan(thread, market)['conditions']['structural_invalidation']
        self.assertEqual(with_tail['status'], 'met')
        self.assertEqual(with_tail['observed']['actual_minutes'], 150)

    def test_missing_short_tail_and_daily_close_use_clock_specific_eligibility(self):
        now = '2026-12-04T21:00:00Z'
        prior = bar('2026-12-03T21:00:00Z', timeframe='D', price=103)
        rows = [prior, *minute_rows('2026-12-04')[:-1]]
        market = thread_market_snapshot('GOOGL', rows, (), as_of=now, mode='replay',
                                        streams=SOURCE_PROVENANCE, timeframes=['4h', '1D'])
        thread = self.journal.thread_at('A', as_of=now)
        condition = thread['plan']['structural_invalidation']
        daily = evaluate_thread_plan(thread, market)['conditions']['structural_invalidation']
        self.assertEqual('overdue_closed_bar', daily['reason'])
        condition['clock']['timeframe'] = '4h'
        self.assertEqual('clear', evaluate_thread_plan(thread, market)['conditions']['structural_invalidation']['status'])
        condition['clock']['allow_short_tail'] = True
        self.assertEqual('overdue_closed_bar',
                         evaluate_thread_plan(thread, market)['conditions']['structural_invalidation']['reason'])

    def test_newer_position_cannot_enter_an_earlier_market_cutoff(self):
        market = self.market('2026-12-04T15:01:59Z')
        with_fill = self.journal.thread_at('B', as_of='2026-12-04T15:02:00Z')
        before_fill = self.journal.thread_at('B', as_of=market['as_of'])
        self.assertEqual(with_fill['plan_revision'], before_fill['plan_revision'])
        self.assertEqual(with_fill['allocated_shares'], 20)
        with self.assertRaisesRegex(ValueError, 'thread state is not visible'):
            evaluate_thread_plan(with_fill, market)

    def test_reconstruction_and_price_basis_guard(self):
        for row in minute_rows('2026-12-04', 5, price=94):
            ingest_at(self.journal, row, '2026-12-05T19:00:00Z', historical=True)
        at = '2026-12-04T14:35:00Z'
        self.assertIsNone(self.market(at)['frames']['5m']['last_bar'])
        market = self.market(at, mode='replay')
        self.assertEqual(market['frames']['5m']['last_bar']['visibility'], ['synthetic'])
        self.assertEqual(self.decision('A', market)['rule_signal'], 'review_hard_stop')
        split = 'synthetic-post-split'
        ingest_at(self.journal, bar('2026-12-07T14:31:00Z', source=split, price=50),
                  '2026-12-07T14:31:00Z')
        market = self.journal.thread_market_at('GOOGL', as_of='2026-12-07T14:31:00Z',
            source_provenance={**SOURCE_PROVENANCE, split: {'price_basis': {**BASIS, 'version': 'post-split'}}})
        decision = self.decision('A', market)
        self.assertEqual(decision['price_basis']['status'], 'needs_reconciliation')
        self.assertEqual(decision['conditions']['hard_stop']['status'], 'unavailable')
        self.assertEqual(decision['active_stop_usd'], 95)
        self.assertEqual(decision['allocated_shares'], 100)

    def test_proposal_uses_confirmed_swing_on_observation_clock(self):
        for day, low in [('2026-11-24', 97), ('2026-11-25', 98), ('2026-11-30', 96),
                         ('2026-12-01', 99), ('2026-12-02', 100)]:
            at = day + 'T18:30:00Z'
            ingest_at(self.journal, bar(at, timeframe='240', low=low), at)
        before = self.decision('A', self.market('2026-12-02T18:29:59Z'))
        self.assertIsNone(before['proposed_stop'])
        after = self.decision('A', self.market('2026-12-02T18:30:00Z'))
        self.assertEqual(after['proposed_stop']['level_usd'], '96')
        self.assertEqual(after['active_stop_usd'], 95)
        self.assertEqual(after['proposed_stop']['swing']['confirmed_at'], '2026-12-02T18:30:00Z')
        self.assertEqual(self.journal.thread_at('A', as_of='2026-12-02T18:30:00Z')['active_stop_usd'], 95)
        market = self.market('2026-12-02T18:30:00Z')
        unchanged = self.journal.thread_at('A', as_of=market['as_of'])
        unchanged['plan']['hard_stop']['level_usd'] = '96'
        self.assertIsNone(evaluate_thread_plan(unchanged, market)['proposed_stop'])

    def test_quote_requires_exact_source_side_age_and_actual_receipt(self):
        opened = '2026-12-04T14:30:00Z'
        thread = self.journal.thread_at('A', as_of=opened)
        plan = {**thread['plan'], 'hard_stop': {**thread['plan']['hard_stop'],
                    'clock': dict(kind='quote', side='bid', source='rh:fixture', max_age_seconds=15)}}
        self.journal.append_thread_event(dict(type='plan_confirmed', thread_id='A', symbol='GOOGL',
             source='synthetic_manual', mode='synthetic', operation_id='quote-plan',
             effective_at=opened, recorded_at=opened, plan=plan), expected_revision=2)
        when = '2026-12-04T14:30:10Z'
        receipt = '2026-12-04T14:30:12Z'
        self.journal.append_evidence(dict(kind='quote', scope='symbol', symbol='GOOGL', source='rh',
            stream_key=('rh:fixture', 'GOOGL', '1'), original_id='one', version=1, event_at=when,
            received_at=receipt, mode='synthetic',
            payload=dict(status='available', timestamp_basis='provider',
                quote_spread_telemetry={'bid': 94, 'ask': 96},
                raw={'quote': dict(symbol='GOOGL', venue_bid_time=when, venue_ask_time=when)})))
        before = self.decision('A', self.market('2026-12-04T14:30:11Z', mode='replay'))
        self.assertEqual(before['conditions']['hard_stop']['status'], 'unavailable')
        market = self.market(receipt, mode='replay')
        current = self.decision('A', market)
        self.assertEqual(current['conditions']['hard_stop']['observed']['field'], 'bid')
        self.assertEqual(current['rule_signal'], 'review_hard_stop')
        ask = self.journal.thread_at('A', as_of=receipt)
        ask['plan']['hard_stop']['clock']['side'] = 'ask'
        self.assertEqual(evaluate_thread_plan(ask, market)['conditions']['hard_stop']['status'], 'clear')
        ask['plan']['hard_stop']['clock']['source'] = 'other'
        self.assertEqual(evaluate_thread_plan(ask, market)['conditions']['hard_stop']['status'], 'unavailable')
        stale = self.decision('A', self.market('2026-12-04T14:30:26Z', mode='replay'))
        self.assertEqual(stale['conditions']['hard_stop']['reason'], 'stale_quote')
        bid_only = '2026-12-04T14:30:31Z'
        self.journal.append_evidence(dict(kind='quote', scope='symbol', symbol='GOOGL', source='rh',
            stream_key=('rh:fixture', 'GOOGL', '1'), original_id='two', version=1, event_at=bid_only,
            received_at=bid_only, mode='synthetic',
            payload=dict(status='unavailable', reason='invalid_or_absent_bid_ask', timestamp_basis='provider',
                raw={'quote': dict(symbol='GOOGL', venue_bid_time=bid_only, bid_price='94.999999999')})))
        check = self.decision('A', self.market(bid_only, mode='replay'))['conditions']['hard_stop']
        self.assertEqual(check['status'], 'met')
        self.assertEqual(check['observed']['value_usd'], '94.999999999')


if __name__ == '__main__':
    unittest.main()
