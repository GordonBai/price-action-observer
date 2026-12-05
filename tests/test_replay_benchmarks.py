from contextlib import closing
from datetime import datetime, timedelta, timezone
from itertools import combinations, product
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from pa_lens.core import Bar
from pa_lens.replay_benchmarks import (
    ReplayDecision, ReplaySignal, _normalize_archive_row, _recheck_archive_open, benchmark_replay,
    hindsight_upper_bound, read_benchmark_archive,
)


START = '2026-12-04T14:30:00Z'
END = '2026-12-04T14:45:00Z'


def tape():
    return [Bar('QQQ', '5', f'2026-12-04T14:{minute}:00Z', start, max(start, close),
                min(start, close), close, volume=1)
            for minute, start, close in [(35, 100, 125), (40, 120, 100), (45, 105, 110)]]


def indicator_tape(opens_and_closes):
    start = datetime(2026, 12, 4, 14, 30, tzinfo=timezone.utc)
    return [
        Bar('SOXL', '1', (start + timedelta(minutes=index)).isoformat(),
            opening, max(opening, close), min(opening, close), close, volume=1)
        for index, (opening, close) in enumerate(opens_and_closes, start=1)
    ]


class ReplayBenchmarksTests(unittest.TestCase):
    def test_oracle_single_trip(self):
        self.assertEqual(hindsight_upper_bound([100, 80, 120], cost_bps=0, max_round_trips=1), .5)
        self.assertEqual(hindsight_upper_bound([100, 100], cost_bps=10, max_round_trips=1), 0)

    def test_oracle_matches_exhaustive_disjoint_buy_and_sell_pairs(self):
        for prices in product((80, 100, 120), repeat=4):
            for cost in (0, 10, 25):
                friction = cost / 10000
                for budget in range(3):
                    eligible = [1.0]
                    for trips in range(1, budget + 1):
                        for points in combinations(range(len(prices)), r=2 * trips):
                            value = 1.0
                            for start, end in zip(points[::2], points[1::2]):
                                value *= prices[end] * (1 - friction) / (prices[start] * (1 + friction))
                            eligible.append(value)
                    actual = hindsight_upper_bound(prices, cost_bps=cost, max_round_trips=budget)
                    self.assertAlmostEqual(actual, max(eligible) - 1)

    def test_no_same_bar_fill(self):
        hold0 = ReplaySignal('maintain', START)
        enter = ReplaySignal('enter_long', '2026-12-04T14:35:00Z')
        leave = ReplaySignal('exit_long', '2026-12-04T14:40:00Z')
        decisions = [ReplayDecision(START, hold0, hold0),
                     ReplayDecision(enter.available_at, enter, enter),
                     ReplayDecision(leave.available_at, leave, leave)]
        report = benchmark_replay(tape(), start=START, end=END, cost_bps=0, decisions=decisions)
        pair = report['primary']['paired_policies']['archived_live']
        self.assertEqual(report['coverage']['archived_live']['common_covered_opens'], 3)
        self.assertAlmostEqual(pair['jev']['net_return'], 105 / 120 - 1)
        self.assertEqual(pair['jev']['round_trips'], 1)
        self.assertAlmostEqual(pair['jev']['exposure'], 1 / 3)

    def test_macd_waits_for_warmup_and_fills_signal_line_changes_at_next_open(self):
        bars = indicator_tape([(100, 100)] * 32 + [
            (100, 120), (110, 120), (115, 30), (35, 45), (180, 500),
        ])
        report = benchmark_replay(bars, start=bars[32].time, end=bars[35].time, cost_bps=10)
        result = report['primary']['price_strategies']['macd_12_26_9']
        self.assertEqual(result['round_trips'], 1)
        self.assertAlmostEqual(result['exposure'], 1 / 3)
        self.assertAlmostEqual(result['net_return'], (35 * .999) / (115 * 1.001) - 1)

        warmed = benchmark_replay(bars, start=bars[33].time, end=bars[34].time, cost_bps=25)
        result = warmed['primary']['price_strategies']['macd_12_26_9']
        self.assertEqual(result['round_trips'], 1)
        self.assertEqual(result['exposure'], 1)
        self.assertAlmostEqual(result['net_return'], (30 * .9975) / (115 * 1.0025) - 1)

    def test_wilder_rsi_enters_from_warmup_and_holds_between_thresholds(self):
        bars = indicator_tape([(100, close) for close in range(100, 85, -1)] + [
            (87, 90), (91, 100), (101, 115), (117, 116), (180, 500),
        ])
        report = benchmark_replay(bars, start=bars[14].time, end=bars[18].time, cost_bps=0)
        result = report['primary']['price_strategies']['rsi_14_30_70']
        self.assertEqual(result['round_trips'], 1)
        self.assertAlmostEqual(result['exposure'], 3 / 4)
        self.assertAlmostEqual(result['net_return'], 117 / 87 - 1)

        cold = benchmark_replay(bars[:15], start=START, end=bars[14].time, cost_bps=0)
        result = cold['primary']['price_strategies']['rsi_14_30_70']
        self.assertEqual(result['round_trips'], 0)
        self.assertEqual(result['exposure'], 0)

    def test_recomputed_rule_awaits_trigger_close_then_fills_at_next_open(self):
        confirmations = [dict(family='double_bottom', status='confirmed', direction='long',
                              trigger=126, stop=90, target=160)]
        bars = [tape()[0], Bar('QQQ', '5', '2026-12-04T14:40:00Z', 120, 130, 118, 128, volume=1),
                tape()[-1]]
        with patch('pa_lens.replay_benchmarks.Engine') as engine:
            engine.return_value.config = SimpleNamespace(setup_expiry=20)
            engine.return_value.config_hash = 'frozen-config'
            engine.return_value.update.side_effect = [confirmations, [], []]
            report = benchmark_replay(bars, start=START, end=END, cost_bps=0)
        price_rule = report['primary']['recomputed_price_rule']
        self.assertAlmostEqual(price_rule['net_return'], 110 / 105 - 1)
        self.assertEqual(report['recomputed_price_rule']['armed_plans'], 1)
        self.assertEqual(report['recomputed_price_rule']['entry_signals'], 1)

    def test_missing_or_late_decisions_never_get_a_cash_return(self):
        later = ReplaySignal('enter_long', '2026-12-04T14:30:00.001Z')
        enter = ReplaySignal('enter_long', START)
        decisions = [ReplayDecision(START, enter, later)]
        report = benchmark_replay(tape(), start=START, end=END, cost_bps=10, decisions=decisions)
        self.assertIsNone(report['primary']['paired_policies']['archived_live']['jev']['net_return'])
        self.assertEqual(report['coverage']['archived_live']['arms']['jev']['missing_reasons'], {
            'unavailable_at_execution_cutoff': 1, 'no_archived_decision': 2,
        })
        self.assertEqual(report['primary']['price_strategies']['cash']['net_return'], 0)

    def test_versioned_archive_checks_receipt_stream_and_staleness(self):
        stream = dict(symbol='QQQ', timeframe='5', source='manual')
        cutoff = '2026-12-04T14:35:00Z'
        row = dict(thread_id='B', stream=stream, plan_revision=4, question_version='v2',
                   state_id='state', market_snapshot_id='markets', packet_id='packet', mode='live',
                   as_of=cutoff, available_at='2026-12-04T14:35:00.020Z',
                   provenance=dict(rule='observed', jev='recorded'),
                   rule=dict(benchmark_intent='maintain', benchmark_eligible=False),
                   jev=dict(status='selected', responded_at='2026-12-04T14:35:01Z',
                            available_at='2026-12-04T14:35:02Z',
                            selection=dict(benchmark_intent='enter_long', benchmark_eligible=True,
                                           valid_until='2026-12-04T14:36:00Z')))
        decision, reason = _normalize_archive_row(row, thread_id='B', stream=stream)
        self.assertIsNone(reason)
        self.assertEqual(decision.rule.intent, 'maintain')
        self.assertEqual(decision.jev.available_at, '2026-12-04T14:35:02+00:00')
        self.assertEqual(_normalize_archive_row(row, thread_id='A', stream=stream),
                         (None, 'stream_or_thread_mismatch'))
        report = benchmark_replay(tape(), start=START, end=END, cost_bps=10, decisions=[decision])
        diag = report['coverage']['archived_live']
        self.assertEqual(diag['matched_opens'], 1)
        self.assertEqual(diag['arms']['rule']['covered_opens'], 1)
        self.assertEqual(diag['arms']['jev']['missing_reasons']['market_evidence_expired'], 1)

    def test_partial_coverage_marks_only_the_causal_prefix_without_liquidating(self):
        bars = [*tape(), Bar('QQQ', '5', '2026-12-04T14:50:00Z', 113, 115, 110, 115, volume=1)]
        maintain = ReplaySignal('maintain', START)
        enter = ReplaySignal('enter_long', '2026-12-04T14:35:00Z')
        later = ReplaySignal('exit_long', '2026-12-04T14:45:00Z')
        decisions = [ReplayDecision(START, maintain, maintain),
                     ReplayDecision(enter.available_at, enter, enter),
                     ReplayDecision(later.available_at, later, later)]
        report = benchmark_replay(bars, start=START, end=bars[-1].time, cost_bps=0, decisions=decisions)
        result = report['primary']
        self.assertIsNone(result['paired_policies']['archived_live']['jev']['net_return'])
        coverage = report['coverage']['archived_live']
        self.assertEqual((coverage['common_covered_opens'], coverage['isolated_common_opens']), (3, 1))
        fragments = result['covered_segments']['archived_live']
        self.assertEqual([part['bars'] for part in fragments['segments']], [2, 1])
        sample = fragments['causal_prefix_mark']
        self.assertEqual(sample['status'], 'descriptive_mark_without_liquidation')
        self.assertEqual(sample['arms']['jev']['completed_round_trips'], 0)
        self.assertTrue(sample['arms']['jev']['position_open'])
        self.assertAlmostEqual(sample['arms']['jev']['marked_equity_change'], 100 / 120 - 1)

    def test_recheck_masks_only_arm_with_replaced_evidence_at_open(self):
        opening = '2026-12-04T14:40:00Z'
        signal = ReplaySignal('enter_long', START)
        decision = ReplayDecision(START, signal, signal)
        row = dict(thread_id='A', state_id='same-ledger')
        latest = [{'id': 'newer-causal-depth'}]
        with (patch('pa_lens.trade_threads.thread_at', return_value={'state_id': 'same-ledger'}),
              patch('pa_lens.replay_benchmarks._opening_snapshot', return_value=({}, {}, latest)) as snapshot,
              patch('pa_lens.thread_decisions.cited_fact_status', create=True,
                    side_effect=[None, 'cited_fact_replaced']) as revalidate):
            verified, reasons = _recheck_archive_open(None, row, decision, opening, market_schema=True)
        snapshot.assert_called_once_with(None, row, opening)
        self.assertEqual(revalidate.call_args.kwargs['market_observations'], latest)
        self.assertEqual(verified.rule.intent, 'enter_long')
        self.assertIsNone(verified.jev.intent)
        self.assertEqual(verified.jev.missing_reason, 'cited_fact_replaced')
        self.assertEqual(reasons, ['cited_fact_replaced'])

    def test_full_shared_protection_coverage_does_not_publish_jev_return_without_inference(self):
        hard = ReplayDecision(START, ReplaySignal('exit_long', START),
                              ReplaySignal(None, None, 'hard_rule_priority'), shared_protection=True)
        report = benchmark_replay(tape()[:1], start=START, end='2026-12-04T14:35:00Z',
                                  cost_bps=10, decisions=[hard])
        lane = report['coverage']['archived_live']
        self.assertEqual(lane['common_covered_opens'], 1)
        self.assertEqual(lane['common_inference_covered_opens'], 0)
        self.assertEqual(lane['shared_protection_opens'], 1)
        paired = report['primary']['paired_policies']['archived_live']
        self.assertEqual(paired['rule']['net_return'], 0)
        self.assertIsNone(paired['jev']['net_return'])
        self.assertEqual(paired['jev']['reason'], 'no_independent_model_judgment')
        self.assertEqual(report['primary']['covered_segments']['archived_live']['status'],
                         'rule_only_full_window')

    def test_archived_hard_stop_governs_both_arms_with_inference_missing(self):
        stream = dict(symbol='QQQ', timeframe='5', source='manual')
        opening = '2026-12-04T14:40:00Z'
        hard, _ = _normalize_archive_row(dict(
            thread_id='B', stream=stream, plan_revision=4, question_version='v2',
            state_id='state', market_snapshot_id='markets', packet_id='packet', mode='live',
            as_of=opening, available_at=opening, provenance=dict(rule='observed', jev='unavailable'),
            rule=dict(action='review_hard_stop', benchmark_intent='exit_long', benchmark_eligible=True),
            jev=dict(status='unavailable', reason='hard_rule_priority')), thread_id='B', stream=stream)
        enter = ReplaySignal('enter_long', START)
        maintain = ReplaySignal('maintain', '2026-12-04T14:35:00Z')
        decisions = [ReplayDecision(START, enter, enter),
                     ReplayDecision(maintain.available_at, maintain, maintain), hard]
        report = benchmark_replay(tape(), start=START, end=END, cost_bps=10, decisions=decisions)
        lane = report['coverage']['archived_live']
        self.assertEqual(lane['shared_protection_opens'], 1)
        self.assertEqual(lane['common_inference_covered_opens'], 2)
        self.assertEqual(lane['common_covered_opens'], 3)
        self.assertEqual(lane['arms']['jev']['missing_reasons'], {'hard_rule_priority': 1})
        pair = report['primary']['paired_policies']['archived_live']
        self.assertEqual(pair['jev']['round_trips'], 1)
        self.assertAlmostEqual(pair['jev']['net_return'], 105 * .999 / (100 * 1.001) - 1)

    def test_read_only_archive_reprojects_a_new_unarchived_hard_boundary(self):
        from examples.pa.thread_demo import seed
        from examples.pa.thread_demo_tape import PRICE_BASIS, SOURCE, minute_bars
        from pa_lens.service import Journal
        from pa_lens.thread_decisions import record_thread_decision

        window = dict(start='2026-12-04T15:14:00Z', end='2026-12-04T15:17:00Z')
        source_provenance = {SOURCE: {'price_basis': PRICE_BASIS}}
        bars = list(map(Bar.from_dict, minute_bars()))
        with TemporaryDirectory() as tmp:
            db = seed(Path(tmp))['database']
            with closing(Journal(db)) as journal:
                before = journal.build_thread_packet_at('A', as_of='2026-12-04T15:14:59Z', mode='synthetic',
                                                        source_provenance=source_provenance)
                after = journal.build_thread_packet_at('A', as_of='2026-12-04T15:15:20Z', mode='synthetic',
                                                       source_provenance=source_provenance)
                self.assertEqual(before['state_id'], after['state_id'])
                self.assertEqual(before['rule']['action'], 'continue_plan')
                self.assertEqual(after['rule']['action'], 'review_hard_stop')
                with journal.conn:
                    record_thread_decision(journal.conn, before, available_at='2026-12-04T15:15:00.050Z',
                                           reason='rule_only')
                (obsolete,), audit = read_benchmark_archive(db, thread_id='A', bars=bars, **window)
                self.assertEqual(audit['excluded_rows_by_reason'], {'hard_rule_priority': 1})
                self.assertIsNone(obsolete.rule.intent)
                with journal.conn:
                    record_thread_decision(journal.conn, after, available_at='2026-12-04T15:15:20.050Z',
                                           reason='hard_rule_priority')
                decisions, _ = read_benchmark_archive(db, thread_id='A', bars=bars, **window)
        result = benchmark_replay(bars, cost_bps=10, decisions=decisions, **window)
        self.assertEqual(result['coverage']['synthetic']['shared_protection_opens'], 1)
        self.assertEqual(result['coverage']['synthetic']['arms']['jev']['covered_opens'], 0)
        self.assertIsNone(result['primary']['paired_policies']['synthetic']['jev']['net_return'])

    def test_open_window_does_not_count_warmup_trade_or_end_open(self):
        report = benchmark_replay(tape(), start='2026-12-04T14:35:00Z',
                                  end='2026-12-04T14:40:00Z', cost_bps=25)
        self.assertEqual(report['window']['warmup_bars'], 1)
        self.assertEqual(report['window']['measured_bars'], 1)
        self.assertEqual(report['primary']['price_strategies']['ema_20_50']['round_trips'], 0)
        self.assertAlmostEqual(report['primary']['price_strategies']['buy_hold']['net_return'],
                               100 * (1 - .0025) / (120 * (1 + .0025)) - 1)
        self.assertIsNone(report['primary']['paired_policies']['archived_live']['rule']['net_return'])


if __name__ == '__main__':
    unittest.main()
