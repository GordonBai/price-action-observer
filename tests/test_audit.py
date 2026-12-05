import importlib.util
import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timedelta, timezone

from pa_lens.core import Bar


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
        import json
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
        json.dumps(edge_multi)
        agg = a.lookup_edge_baseline(edge_multi, 'double_bottom', 'confirmed', 'long', 'trend_up')
        self.assertIsNotNone(agg)
        self.assertEqual(agg['n'], 6)
        self.assertFalse(agg['low_sample_warning'])
        self.assertAlmostEqual(agg['target_before_stop_rate'], 3 / 5)
        hi_only = a.lookup_edge_baseline(edge_multi, 'double_bottom', 'confirmed', 'long', 'trend_up', volatility_regime='HIGH_VOLATILITY')
        self.assertEqual(hi_only['n'], 1)
        self.assertTrue(hi_only['low_sample_warning'])

        # Audit volatility_regime fallback stays causal and assigns NORMAL for constant range
        t0 = datetime.fromisoformat('2026-11-17T14:31:00+00:00')
        const_bars = [Bar('SOXL', '1', (t0 + timedelta(minutes=i)).isoformat(), 100, 102, 98, 100, 10, 'synthetic') for i in range(25)]
        self.assertEqual(a._causal_volatility_regime(const_bars, 5), 'unknown')
        self.assertEqual(a._causal_volatility_regime(const_bars, 20), 'NORMAL')
        spike_bars = list(const_bars) + [Bar('SOXL', '1', (t0 + timedelta(minutes=25)).isoformat(), 100, 115, 90, 110, 10, 'synthetic')]
        self.assertEqual(a._causal_volatility_regime(spike_bars, 25), 'HIGH_VOLATILITY')
        self.assertEqual(a._causal_volatility_regime(spike_bars, 20), 'NORMAL')


if __name__=='__main__':unittest.main()
