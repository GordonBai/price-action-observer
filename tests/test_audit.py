import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timedelta, timezone

from pa_lens.core import Bar, Engine


class AuditTests(unittest.TestCase):
    def api(self):
        self.assertIsNotNone(importlib.util.find_spec('pa_lens.audit'), 'audit module is not implemented')
        from pa_lens import audit
        return audit

    def bars(self, n=40, start='2026-11-17T14:31:00+00:00'):
        t=datetime.fromisoformat(start)
        return [Bar('SOXL','1',(t+timedelta(minutes=i)).isoformat(),100,102 if i%2==0 else 101,98 if i%2==0 else 99,100,10,'synthetic') for i in range(n)]

    def test_event_tape_preserves_closed_bar_and_excludes_future_evidence(self):
        result=self.api().audit_bars(self.bars(), horizon=5)
        self.assertTrue(result['events'])
        for row in result['events']:
            self.assertEqual(row['event']['observed_at'],row['observed_bar']['time'])
            self.assertTrue(all(b['time']<=row['event']['observed_at'] for b in row['evidence_bars']))
            self.assertTrue(row['posthoc_path']['not_available_at_observation'])
        self.assertIsNone(result['summary']['precision'])
        self.assertEqual(result['summary']['known_case_date'],'2026-11-17')

    def test_future_path_stops_at_gap_or_session_and_never_counts_current_bar(self):
        a=self.api();bs=self.bars(3)
        bs.append(Bar('SOXL','1','2026-11-17T14:40:00+00:00',100,200,1,150))
        p=a.future_path(bs,1,5)
        self.assertEqual(p['bars_observed'],1)
        self.assertEqual(p['maximum_high'],102)
        self.assertTrue(p['censored'])
        self.assertEqual(a.future_path(self.bars(1),0,5)['bars_observed'],0)

    def test_calendar_sample_is_fixed_weekday_rule_not_event_selected(self):
        a=self.api();bs=self.bars(1,'2026-08-17T14:31:00+00:00')+self.bars(1,'2026-08-18T14:31:00+00:00')+self.bars(1,'2026-08-24T14:31:00+00:00')
        self.assertEqual(a.calendar_sample(bs),['2026-08-17','2026-08-24'])

    def test_prefix_checks_match_and_annotation_stays_unreviewed(self):
        result=self.api().audit_bars(self.bars(), horizon=5)
        self.assertTrue(result['summary']['prefix_consistency']['passed'])
        self.assertGreater(result['summary']['prefix_consistency']['checks'],0)
        self.assertTrue(result['annotations'])
        self.assertTrue(all(x['review_label'] is None for x in result['annotations']))
        self.assertTrue(any(x['kind']=='fixed_time_window' for x in result['annotations']))

    def test_multiday_prefix_reset_and_future_session_boundary(self):
        a=self.api();bs=self.bars(40)+self.bars(40,'2026-11-18T14:31:00+00:00')
        result=a.audit_bars(bs)
        self.assertTrue(result['summary']['prefix_consistency']['passed'])
        self.assertEqual(a.future_path(bs,39,5)['bars_observed'],0)

    def test_reproducibility_hashes_and_no_trade_metrics(self):
        result=self.api().audit_bars(self.bars())
        self.assertIn('observer_code_sha256',result['summary'])
        self.assertEqual(len(result['summary']['observer_code_sha256']),64)
        self.assertEqual(len(result['summary']['knowledge_sha256']),64)
        self.assertNotIn('win_rate',result['summary'])
        self.assertNotIn('net_return',result['summary'])

    def test_display_projection_uses_observed_bar_hours_not_overnight_span(self):
        a=self.api();bs=self.bars(40)+self.bars(40,'2026-11-18T14:31:00+00:00')
        result=a.audit_bars(bs)
        self.assertIn('display_projection',result['summary'])
        d=result['summary']['display_projection']
        self.assertEqual(d['config'],{'min_priority':3,'cooldown_minutes':15})
        self.assertEqual(d['observed_hours'],80/60)
        self.assertEqual(d['groups_per_hour'],d['stats']['displayed_groups']/(80/60))
        self.assertEqual(d['groups_per_session'],d['stats']['displayed_groups']/2)
        self.assertEqual(sum(d['groups_by_session'].values()),d['stats']['displayed_groups'])
        self.assertNotIn('groups',d)
        self.assertLessEqual(len(result['display_examples']),10)
        self.assertEqual(len(result['events']),result['summary']['event_count'])

    def test_bad_horizon_and_empty_input(self):
        a=self.api()
        for value in [0,-1,True,1.5]:
            with self.assertRaises(ValueError):a.audit_bars(self.bars(),horizon=value)
        with self.assertRaises(ValueError):a.audit_bars([])

    def test_write_only_to_repository_local_data(self):
        a=self.api()
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):a.write_audit(a.audit_bars(self.bars()),Path(tmp))
        target=Path(a.__file__).resolve().parents[1]/'local_data'/'test-audit-output'
        try:
            a.write_audit(a.audit_bars(self.bars()),target)
            self.assertTrue((target/'summary.json').exists())
            self.assertTrue((target/'events.jsonl').exists())
        finally:
            import shutil
            if target.exists():shutil.rmtree(target)

    def test_future_path_atr_excursions_and_mfe_mae_are_causal(self):
        a = self.api()
        t = datetime.fromisoformat('2026-11-17T14:31:00+00:00')
        # Flat zero-range bars test 0.01 ATR floor
        flat = [Bar('SOXL', '1', (t + timedelta(minutes=i)).isoformat(), 100, 100, 100, 100, 10, 'synthetic') for i in range(3)]
        flat_path = a.future_path(flat, 0, 2, direction='long')
        self.assertEqual(flat_path['atr_at_observation'], 0.01)

        # Known range=2.0 bars -> ATR=2.0
        bs = [Bar('SOXL', '1', (t + timedelta(minutes=i)).isoformat(), 100, 101, 99, 100, 10, 'synthetic') for i in range(16)]
        bs.append(Bar('SOXL', '1', (t + timedelta(minutes=16)).isoformat(), 100, 106, 98, 104, 10, 'synthetic'))
        bs.append(Bar('SOXL', '1', (t + timedelta(minutes=17)).isoformat(), 104, 105, 97, 102, 10, 'synthetic'))
        long_p = a.future_path(bs, 15, 2, direction='long')
        self.assertAlmostEqual(long_p['atr_at_observation'], 2.0)
        self.assertAlmostEqual(long_p['up_excursion_atr'], 3.0)    # (106 - 100) / 2
        self.assertAlmostEqual(long_p['down_excursion_atr'], 1.5)  # (100 - 97) / 2
        self.assertAlmostEqual(long_p['end_return_atr'], 1.0)      # (102 - 100) / 2
        self.assertAlmostEqual(long_p['mfe_atr'], 3.0)
        self.assertAlmostEqual(long_p['mae_atr'], 1.5)

        short_p = a.future_path(bs, 15, 2, direction='short')
        self.assertAlmostEqual(short_p['mfe_atr'], 1.5)
        self.assertAlmostEqual(short_p['mae_atr'], 3.0)

        neutral_p = a.future_path(bs, 15, 2, direction='neutral')
        self.assertNotIn('mfe_atr', neutral_p)
        self.assertNotIn('mae_atr', neutral_p)

        # Causality check: changing future bar must not alter atr_at_observation
        bs_alt = list(bs)
        bs_alt[16] = Bar('SOXL', '1', bs[16].time, 100, 130, 80, 120, 10, 'synthetic')
        self.assertEqual(a.future_path(bs_alt, 15, 2)['atr_at_observation'], long_p['atr_at_observation'])

    def test_future_path_barrier_resolution_conservative_stop_first(self):
        a = self.api()
        t = datetime.fromisoformat('2026-11-17T14:31:00+00:00')
        obs = Bar('SOXL', '1', t.isoformat(), 99, 101, 98, 100, 10, 'synthetic')

        # 1) Trigger reached on bar 1, target reached on bar 2
        bars_win = [
            obs,
            Bar('SOXL', '1', (t + timedelta(minutes=1)).isoformat(), 100, 102.5, 99, 102, 10, 'synthetic'),
            Bar('SOXL', '1', (t + timedelta(minutes=2)).isoformat(), 102, 106, 101, 105.5, 10, 'synthetic'),
        ]
        p_win = a.future_path(bars_win, 0, 5, direction='long', trigger=101, stop=96, target=105)
        self.assertEqual(p_win['first_hit_outcome'], 'hit_target_first')
        self.assertEqual(p_win['bars_to_resolution'], 2)

        # 2) Stop hit before trigger
        bars_stop_pre = [
            obs,
            Bar('SOXL', '1', (t + timedelta(minutes=1)).isoformat(), 100, 100.5, 95, 96, 10, 'synthetic'),
            Bar('SOXL', '1', (t + timedelta(minutes=2)).isoformat(), 96, 106, 96, 105, 10, 'synthetic'),
        ]
        p_stop_pre = a.future_path(bars_stop_pre, 0, 5, direction='long', trigger=101, stop=96, target=105)
        self.assertEqual(p_stop_pre['first_hit_outcome'], 'hit_stop_first')
        self.assertEqual(p_stop_pre['bars_to_resolution'], 1)

        # 3) Ambiguous same bar when open is between stop and target
        bars_ambig = [
            obs,
            Bar('SOXL', '1', (t + timedelta(minutes=1)).isoformat(), 101.5, 106, 95, 102, 10, 'synthetic'),
        ]
        p_ambig = a.future_path(bars_ambig, 0, 5, direction='long', trigger=101, stop=96, target=105)
        self.assertEqual(p_ambig['first_hit_outcome'], 'ambiguous_same_bar')
        self.assertEqual(p_ambig['bars_to_resolution'], 1)

        # 4) Open past stop on bar 1 is unambiguous stop-first even if bar also touches target
        bars_open_stop = [
            obs,
            Bar('SOXL', '1', (t + timedelta(minutes=1)).isoformat(), 95, 106, 94, 105, 10, 'synthetic'),
        ]
        p_open_stop = a.future_path(bars_open_stop, 0, 5, direction='long', trigger=101, stop=96, target=105)
        self.assertEqual(p_open_stop['first_hit_outcome'], 'hit_stop_first')
        self.assertEqual(p_open_stop['bars_to_resolution'], 1)

        # 5) Neither within horizon
        bars_neither = [
            obs,
            Bar('SOXL', '1', (t + timedelta(minutes=1)).isoformat(), 100, 102, 99, 101, 10, 'synthetic'),
        ]
        p_neither = a.future_path(bars_neither, 0, 5, direction='long', trigger=101, stop=96, target=105)
        self.assertEqual(p_neither['first_hit_outcome'], 'neither')
        self.assertIsNone(p_neither['bars_to_resolution'])

        # 6) Short symmetry
        bars_short = [
            obs,
            Bar('SOXL', '1', (t + timedelta(minutes=1)).isoformat(), 100, 101, 98.5, 99, 10, 'synthetic'),
            Bar('SOXL', '1', (t + timedelta(minutes=2)).isoformat(), 99, 100, 94, 95, 10, 'synthetic'),
        ]
        p_short = a.future_path(bars_short, 0, 5, direction='short', trigger=99, stop=104, target=95)
        self.assertEqual(p_short['first_hit_outcome'], 'hit_target_first')
        self.assertEqual(p_short['bars_to_resolution'], 2)

    def test_trigger_path_order_for_long_and_short(self):
        audit = self.api()
        start = datetime.fromisoformat('2026-11-17T14:31:00+00:00')
        activation = (100, 102, 98, 101)
        quiet = (100, 100, 98, 99)
        cases = [
            ([(100, 100, 95, 97), activation], 2, 'invalidated_before_trigger', None, 1, 'hit_stop_first'),
            ([(96, 106, 95, 105)], 1, 'invalidated_before_trigger', None, 1, 'hit_stop_first'),
            ([(100, 102, 95, 97)], 1, 'ambiguous_trigger_stop_order', None, 1, 'hit_stop_first'),
            ([(100, 106, 95, 102)], 1, 'ambiguous_trigger_stop_order', None, 1, 'ambiguous_same_bar'),
            ([(101, 104, 95, 99)], 1, 'hit_stop_first', 1, 1, 'hit_stop_first'),
            ([(101, 106, 95, 102)], 1, 'ambiguous_same_bar', 1, 1, 'ambiguous_same_bar'),
            ([(100, 105, 98, 103)], 1, 'hit_target_first', 1, 1, 'hit_target_first'),
            ([(105, 106, 95, 103)], 1, 'opened_beyond_target', 1, 1, 'hit_target_first'),
            ([(106, 107, 95, 103)], 1, 'opened_beyond_target', 1, 1, 'hit_target_first'),
            ([activation, (106, 107, 95, 103)], 2, 'hit_target_first', 1, 2, 'hit_target_first'),
            ([activation, (95, 107, 94, 103)], 3, 'hit_stop_first', 1, 2, 'hit_stop_first'),
            ([quiet], 1, 'untriggered', None, None, 'neither'),
            ([], 1, 'censored_before_trigger', None, None, 'neither'),
            ([quiet], 2, 'censored_before_trigger', None, None, 'neither'),
            ([activation], 2, 'censored_after_trigger', 1, None, 'neither'),
            ([activation], 1, 'triggered_unresolved', 1, None, 'neither'),
        ]
        for direction in ('long', 'short'):
            for future, horizon, outcome, trigger_bar, resolution_bar, legacy in cases:
                with self.subTest(direction=direction, future=future, horizon=horizon):
                    prices = [(100, 101, 99, 100), *future]
                    trigger, stop, target = 101, 96, 105
                    if direction == 'short':
                        prices = [(200 - op, 200 - lo, 200 - hi, 200 - cl) for op, hi, lo, cl in prices]
                        trigger, stop, target = (200 - value for value in (trigger, stop, target))
                    bars = [Bar('SOXL', '1', (start + timedelta(minutes=i)).isoformat(), *ohlc)
                            for i, ohlc in enumerate(prices)]
                    path = audit.future_path(bars, 0, horizon, direction=direction,
                                             trigger=trigger, stop=stop, target=target)
                    self.assertEqual(path['trigger_path_outcome'], outcome)
                    self.assertEqual(path['bars_to_trigger'], trigger_bar)
                    self.assertEqual(path['bars_to_trigger_path_resolution'], resolution_bar)
                    self.assertEqual(path['first_hit_outcome'], legacy)

    def test_invalid_geometry_retains_observation_without_trigger_attribution(self):
        audit = self.api()
        start = datetime.fromisoformat('2026-11-17T14:31:00+00:00')
        for direction, trigger, stop, target, future, expected in (
            ('short', 29.81, 108.61, -27.42, (29.81, 30, 26, 28), 'invalid_geometry'),
            ('short', 29.81, 30.81, 26.81, (29.81, 30, 26, 28), 'hit_target_first'),
            ('long', 29.81, 28.81, 32.81, (29.81, 33, 29.62, 31.62), 'hit_target_first'),
        ):
            with self.subTest(direction=direction, target=target):
                bars = [Bar('SOXL', '1', start.isoformat(), 29.81, 30, 29.62, 29.81),
                        Bar('SOXL', '1', (start + timedelta(minutes=1)).isoformat(), *future)]
                event = dict(family='range_breakout', status='confirmed', direction=direction,
                             trigger=trigger, stop=stop, target=target)
                path = audit.future_path(bars, 0, 2, direction=direction,
                                         trigger=trigger, stop=stop, target=target)
                self.assertEqual(path['trigger_path_outcome'], expected)
                resolved = int(expected == 'hit_target_first')
                self.assertEqual(path['bars_to_trigger'], 1 if resolved else None)
                self.assertTrue(path['censored'])
                if not resolved:
                    self.assertNotIn('first_hit_outcome', path)
                summary = audit.summarize_conditional_edge([dict(event=event, posthoc_path=path)])
                self.assertEqual(summary['total_events'], 1)
                self.assertEqual(summary['groups'][0]['trigger_path_resolved_n'], resolved)

    def test_trigger_path_reports_no_trigger_and_invalid_geometry(self):
        audit = self.api()
        bars = self.bars(2)
        no_trigger = audit.future_path(bars, 0, 1, direction='long', stop=99, target=101)
        self.assertEqual(no_trigger['first_hit_outcome'], 'ambiguous_same_bar')
        self.assertEqual(no_trigger['trigger_path_outcome'], 'no_trigger')
        missing = audit.future_path(bars, 0, 1, trigger=100)
        self.assertEqual(missing['trigger_path_outcome'], 'missing_barriers')
        inferred = audit.future_path(bars, 0, 1, trigger=100, stop=99, target=101)
        self.assertEqual(inferred['trigger_path_outcome'], 'ambiguous_same_bar')
        for direction, trigger, stop, target in (
            ('long', 99, 99, 101), ('long', 101, 99, 101), ('long', 102, 99, 101),
            ('short', 100, 99, 101), ('short', 99, 101, 99),
            (None, 100, 100, 100), ('long', True, 98, 101),
            ('long', 100, 98, float('inf')), ('short', 100, 101, float('nan')),
            ('short', 100, 101, 0), ('neutral', 100, 98, 101),
        ):
            with self.subTest(direction=direction, trigger=trigger, stop=stop, target=target):
                path = audit.future_path(bars, 0, 1, direction=direction, trigger=trigger, stop=stop, target=target)
                self.assertEqual(path['trigger_path_outcome'], 'invalid_geometry')
                self.assertIsNone(path['bars_to_trigger'])
                self.assertIsNone(path['bars_to_trigger_path_resolution'])

    def test_summarize_conditional_edge_and_lookup_baseline(self):
        a = self.api()
        tape_from_audit = a.audit_bars(self.bars(), horizon=5)
        self.assertNotIn('win_rate', tape_from_audit['summary'])
        self.assertNotIn('net_return', tape_from_audit['summary'])
        edge_from_audit = a.summarize_conditional_edge(tape_from_audit['events'], min_samples=10)
        self.assertEqual(edge_from_audit['evidence_role'], 'in_sample_posthoc_baseline_not_live_probability')
        self.assertIsNone(edge_from_audit['probability'])
        self.assertGreater(edge_from_audit['group_count'], 0)

        # Synthetic deterministic percentile & conservative resolution rate check
        records = []
        outcomes = ['hit_target_first', 'hit_target_first', 'hit_stop_first', 'ambiguous_same_bar', 'neither']
        for idx, outcome in enumerate(outcomes):
            records.append({
                'event': {
                    'family': 'double_bottom',
                    'status': 'confirmed',
                    'direction': 'long',
                    'context': 'trend_up',
                    'volatility_regime': 'NORMAL',
                },
                'posthoc_path': {
                    'mfe_atr': float(idx + 1),       # [1, 2, 3, 4, 5] -> p25=2, p50=3, p75=4
                    'mae_atr': float((idx + 1) * 0.5),  # [0.5, 1.0, 1.5, 2.0, 2.5] -> p25=1.0, p50=1.5, p75=2.0
                    'end_return_atr': float(idx - 1),   # [-1, 0, 1, 2, 3] -> p50=1.0
                    'first_hit_outcome': outcome,
                },
            })
        edge = a.summarize_conditional_edge(records, min_samples=10)
        self.assertEqual(edge['group_count'], 1)
        g = a.lookup_edge_baseline(edge, 'double_bottom', 'confirmed', 'long', 'trend_up')
        self.assertIsNotNone(g)
        self.assertEqual(g['n'], 5)
        self.assertEqual(g['n_resolved'], 4)  # 'neither' excluded; ambiguous counted conservatively
        self.assertAlmostEqual(g['target_before_stop_rate'], 2 / 4)
        self.assertAlmostEqual(g['mfe_atr_p25'], 2.0)
        self.assertAlmostEqual(g['mfe_atr_p50'], 3.0)
        self.assertAlmostEqual(g['mfe_atr_p75'], 4.0)
        self.assertAlmostEqual(g['mae_atr_p25'], 1.0)
        self.assertAlmostEqual(g['mae_atr_p50'], 1.5)
        self.assertAlmostEqual(g['mae_atr_p75'], 2.0)
        self.assertAlmostEqual(g['end_return_atr_p50'], 1.0)
        self.assertTrue(g['low_sample_warning'])
        self.assertEqual(g['evidence_role'], 'in_sample_posthoc_baseline_not_live_probability')
        self.assertIsNone(a.lookup_edge_baseline(edge, 'double_top', 'confirmed', 'short', 'trend_down'))
        self.assertIsNone(a.lookup_edge_baseline(edge, 'double_bottom', 'confirmed', 'long', 'trend_up', volatility_regime='COMPRESSED'))

        # Verify JSON round-trip and multi-regime aggregate lookup
        multi = records + [{
            'event': {
                'family': 'double_bottom',
                'status': 'confirmed',
                'direction': 'long',
                'context': 'trend_up',
                'volatility_regime': 'HIGH_VOLATILITY',
            },
            'posthoc_path': {
                'mfe_atr': 6.0,
                'mae_atr': 0.2,
                'end_return_atr': 4.0,
                'first_hit_outcome': 'hit_target_first',
            },
        }]
        edge_multi = a.summarize_conditional_edge(multi, min_samples=6)
        edge_multi = json.loads(json.dumps(edge_multi))
        agg = a.lookup_edge_baseline(edge_multi, 'double_bottom', 'confirmed', 'long', 'trend_up')
        self.assertIsNotNone(agg)
        self.assertEqual(agg['n'], 6)
        self.assertFalse(agg['low_sample_warning'])
        self.assertAlmostEqual(agg['target_before_stop_rate'], 3 / 5)
        hi_only = a.lookup_edge_baseline(edge_multi, 'double_bottom', 'confirmed', 'long', 'trend_up', volatility_regime='HIGH_VOLATILITY')
        self.assertEqual(hi_only['n'], 1)
        self.assertTrue(hi_only['low_sample_warning'])

    def test_trigger_path_group_and_context_rates_exclude_non_resolutions_and_legacy(self):
        outcomes = {
            'hit_target_first': 2, 'hit_stop_first': 1, 'ambiguous_same_bar': 1,
            'ambiguous_trigger_stop_order': 1, 'opened_beyond_target': 1,
            'invalidated_before_trigger': 1, 'untriggered': 1, 'triggered_unresolved': 1,
            'censored_after_trigger': 1, 'censored_before_trigger': 1,
            'unreachable_geometry': 1, 'missing_barriers': 1, 'no_trigger': 1,
        }
        records = [
            {'volatility_regime': 'NORMAL', 'trigger_path_outcome': outcome}
            for outcome, count in outcomes.items() for _ in range(count)
        ]
        records.extend([
            {'volatility_regime': 'NORMAL', 'first_hit_outcome': 'hit_target_first'},
            {'volatility_regime': 'HIGH', 'first_hit_outcome': 'hit_stop_first'},
        ])
        result = self.api().summarize_conditional_edge(records)
        legacy, current = result['groups']
        self.assertEqual(legacy['trigger_path_counts'], {})
        self.assertEqual(legacy['trigger_path_missing_n'], 1)
        self.assertEqual(legacy['trigger_path_resolved_n'], 0)
        self.assertTrue(legacy['trigger_path_low_sample_warning'])
        self.assertIsNone(legacy['triggered_target_before_stop_rate'])
        self.assertEqual(legacy['target_before_stop_rate'], 0)
        for group, missing in ((current, 1), (result['context_aggregates'][0], 2)):
            self.assertEqual(group['trigger_path_counts'], outcomes)
            self.assertEqual(group['trigger_path_missing_n'], missing)
            self.assertEqual(group['trigger_path_resolved_n'], 3)
            self.assertEqual(group['triggered_target_before_stop_rate'], 2 / 3)
            self.assertFalse(group['low_sample_warning'])
            self.assertTrue(group['trigger_path_low_sample_warning'])
        at_threshold = self.api().summarize_conditional_edge(records, min_samples=3)['context_aggregates'][0]
        self.assertFalse(at_threshold['trigger_path_low_sample_warning'])

    def test_audit_edge_cli_json_has_distinct_trigger_path_counts(self):
        repo = Path(__file__).resolve().parents[1]
        run = subprocess.run(
            [sys.executable, '-m', 'pa_lens', 'audit-edge',
             str(repo / 'examples/pa/synthetic_double_bottom.jsonl'), '--horizon', '5'],
            cwd=repo, check=True, capture_output=True, text=True,
        )
        payload = json.loads(run.stdout)
        confirmed = next(group for group in payload['conditional_edge']['groups']
                         if group['family'] == 'double_bottom' and group['status'] == 'confirmed')
        self.assertEqual(confirmed['trigger_path_counts'], {'censored_after_trigger': 1})
        self.assertEqual(confirmed['trigger_path_missing_n'], 0)
        self.assertEqual(confirmed['trigger_path_resolved_n'], 0)
        self.assertTrue(confirmed['trigger_path_low_sample_warning'])
        self.assertIsNone(confirmed['triggered_target_before_stop_rate'])

    def test_edge_buckets_use_engine_regime_at_observation(self):
        bars = self.bars()
        engine = Engine()
        regimes = {}
        for bar in bars:
            engine.update(bar)
            regimes[bar.time] = engine.snapshot()['market_cycle']['volatility_regime'] or 'unknown'
        rows = self.api().audit_bars(bars, horizon=3)['events']
        self.assertTrue(any(row['volatility_regime'] != 'unknown' for row in rows))
        for row in rows:
            self.assertEqual(row['volatility_regime'], regimes[row['event']['observed_at']])


if __name__=='__main__':unittest.main()
