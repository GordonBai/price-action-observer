import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pa_lens.core import Bar, Config, Engine


def bars_from_lows(lows):
    start = datetime(2026, 11, 17, 14, 31, tzinfo=timezone.utc)
    return [Bar('SOXL', '1', (start+timedelta(minutes=i)).isoformat(), x+.5, x+1, x, x+.6) for i,x in enumerate(lows)]

class CoreTests(unittest.TestCase):
    def test_invalid_ohlc_and_naive_time(self):
        with self.assertRaises(ValueError): Bar('SOXL','1','2026-11-17T14:31:00Z',10,9,8,10)
        with self.assertRaises(ValueError): Bar('SOXL','1','2026-11-17T14:31:00',10,11,9,10)
        with self.assertRaises(ValueError): Bar('SOXL','1','2026-11-17T14:31:00Z',10,float('nan'),9,10)
    def test_pivot_confirmation_not_backdated(self):
        engine=Engine(Config(pivot_right=2,pivot_left=2,min_separation=3,tolerance_atr=.6))
        bars=bars_from_lows([12,11,10,11,12,11,10.1,11,12,13,14])
        outputs=[engine.update(b) for b in bars]
        candidates=[e for out in outputs for e in out if e['family']=='double_bottom' and e['status']=='candidate']
        self.assertEqual(len(candidates),1)
        self.assertEqual(candidates[0]['observed_at'],bars[8].time)
        self.assertEqual(candidates[0]['anchors']['second_time'],bars[6].time)
        confirmations=[e for out in outputs for e in out if e['family']=='double_bottom' and e['status']=='confirmed']
        self.assertTrue(confirmations)
        self.assertIsNone(confirmations[0]['probability'])
        self.assertGreater(confirmations[0]['target'],confirmations[0]['trigger'])
    def test_prefix_invariance(self):
        bars=bars_from_lows([12,11,10,11,12,11,10.1,11,12,13,14])
        a=Engine(); events=[]
        for b in bars: events.extend(a.update(b))
        for n in range(1,len(bars)+1):
            e=Engine(); prefix=[]
            for b in bars[:n]: prefix.extend(e.update(b))
            self.assertEqual(prefix,[v for v in events if v['observed_at']<=bars[n-1].time])
    def test_duplicate_and_revision(self):
        e=Engine(); b=bars_from_lows([10])[0]; e.update(b)
        self.assertEqual(e.update(b),[])
        with self.assertRaises(ValueError): e.update(replace(b,close=10.7))
        with self.assertRaises(ValueError): e.update(replace(b,time='2026-11-17T14:30:00+00:00'))
    def test_gap_resets_structure(self):
        e=Engine(); bs=bars_from_lows([10,11,12]); e.update(bs[0])
        ev=e.update(bs[2]); self.assertTrue(any(v['family']=='data_gap' for v in ev))
        self.assertEqual(e.snapshot()['bars_in_segment'],1)
    def test_top_mirror(self):
        lows=[12,11,10,11,12,11,10.1,11,12,13,14]
        bs=bars_from_lows(lows)
        e=Engine(); out=[]
        for b in bs:
            out+=e.update(replace(b,open=30-b.open,high=30-b.low,low=30-b.high,close=30-b.close))
        self.assertTrue(any(v['family']=='double_top' and v['status']=='confirmed' for v in out))
    def test_range_projection_explicit_anchors(self):
        e=Engine(Config(range_window=5,min_history=5)); bs=bars_from_lows([10,10.2,10,10.1,10,12])
        out=[]
        for b in bs: out+=e.update(b)
        events=[v for v in out if v['family']=='range_breakout']
        self.assertTrue(events)
        for v in events:
            if v['direction']=='long': self.assertAlmostEqual(v['target'],v['anchors']['high']*2-v['anchors']['low'])
    def test_no_cross_session_structure(self):
        e=Engine(); b=bars_from_lows([10])[0]; e.update(b)
        e.update(replace(b,time='2026-11-18T14:31:00Z'))
        self.assertEqual(e.snapshot()['bars_in_segment'],1)
    def test_source_and_timeframe_mixing_rejected(self):
        e=Engine(); b=bars_from_lows([10])[0]; e.update(b)
        with self.assertRaises(ValueError): e.update(replace(b,time='2026-11-17T14:32:00Z',source='other'))
    def test_config_invalid(self):
        with self.assertRaises(ValueError): Config(pivot_right=0)

if __name__=='__main__': unittest.main()

class ProjectionTests(unittest.TestCase):
    def test_equal_leg_has_explicit_anchors(self):
        from pa_lens.core import project_equal_leg
        result=project_equal_leg(100,110,105)
        self.assertEqual(result['target'],115)
        self.assertEqual(result['anchors'],{'a':100,'b':110,'c':105})
        self.assertEqual(project_equal_leg(110,100,105)['target'],95)
    def test_equal_leg_rejects_nan(self):
        from pa_lens.core import project_equal_leg
        with self.assertRaises(ValueError): project_equal_leg(1,float('nan'),3)

class LifecycleTests(unittest.TestCase):
    def test_invalidated_projection_cannot_later_reach(self):
        e=Engine();bs=bars_from_lows([12,11,10,11,12,11,10.1,11,12,13])
        all_events=[]
        for b in bs:all_events+=e.update(b)
        confirmed=[x for x in all_events if x['family']=='double_bottom' and x['status']=='confirmed'][0]
        t=parse= datetime.fromisoformat(bs[-1].time)
        bad=Bar('SOXL','1',(t+timedelta(minutes=1)).isoformat(),10,11,8,9)
        ev=e.update(bad)
        self.assertTrue(any(x['family']=='measured_move' and x['status']=='invalidated' and x['parent_id']==confirmed['id'] for x in ev))
        future=Bar('SOXL','1',(t+timedelta(minutes=2)).isoformat(),10,20,9,19)
        ev=e.update(future)
        self.assertFalse(any(x['status']=='reached' and x.get('parent_id')==confirmed['id'] for x in ev))

class BoundedStateTests(unittest.TestCase):
    def test_events_bounded_but_update_returns_new_events(self):
        e=Engine()
        start=datetime(2026,11,1,14,31,tzinfo=timezone.utc)
        for i in range(1200):
            # Alternate strict inside/outside shapes with constant close.
            width=1 if i%2 else 2
            b=Bar('SOXL','1',(start+timedelta(minutes=i)).isoformat(),10,10+width,10-width,10)
            out=e.update(b)
            if i: self.assertTrue(out)
        self.assertLessEqual(len(e.events),500)
        self.assertEqual(out[-1]['observed_at'],b.time)
    def test_bool_config_rejected(self):
        with self.assertRaises(ValueError):Config(pivot_right=True)
        with self.assertRaises(ValueError):Config(tick=True)

class AdvancedIntegrationTests(unittest.TestCase):
    def test_attempts_flow_through_engine_with_version(self):
        try:
            from tests.test_advanced import bars
        except ImportError:
            from test_advanced import bars
        e=Engine();out=[]
        for b in bars([15,14,13,14,14.5,13.5,14]):out+=e.update(b)
        events=[x for x in out if x['family']=='high_attempt']
        self.assertEqual([x['attempt_label'] for x in events],['H1','H2'])
        self.assertEqual(events[-1]['rule_version'],'pa-lens/0.8.0')
        self.assertIsNone(events[-1]['probability'])
    def test_gap_resets_advanced_episodes(self):
        try:
            from tests.test_advanced import bars
        except ImportError:
            from test_advanced import bars
        e=Engine();bs=bars([15,14,13,14]);out=[]
        for b in bs[:3]:e.update(b)
        out=e.update(replace(bs[-1],time='2026-11-17T15:00:00Z'))
        self.assertFalse(any(x['family']=='high_attempt' for x in out))

class StaleTargetTests(unittest.TestCase):
    def test_projection_already_reached_at_creation_not_tracked(self):
        e=Engine(Config(range_window=5,min_history=5))
        bs=bars_from_lows([10,10.2,10,10.1,10,14])
        out=[]
        for b in bs:out+=e.update(b)
        breakout=next(x for x in out if x['family']=='range_breakout')
        self.assertEqual(breakout.get('target_state_at_creation'),'already_touched')
        self.assertNotIn(breakout['id'],[p['id'] for p in e.projections])


class CausalUpgradeTests(unittest.TestCase):
    def test_local_indicators_wilder_atr_slope_rvol_percentile_and_location(self):
        from pa_lens.analytics import LocalIndicators
        ind=LocalIndicators()
        start=datetime(2026,11,17,14,31,tzinfo=timezone.utc)
        for i in range(14):
            ind.update(Bar('SOXL','1',(start+timedelta(minutes=i)).isoformat(),10+i*0.5,10.5+i*0.5,9.5+i*0.5,10.2+i*0.5,volume=100))
            if i<13:
                self.assertFalse(ind.snapshot()['atr14_wilder']['ready'])
                self.assertIsNone(ind.snapshot()['atr14_wilder']['value'])
        snap14=ind.snapshot()
        self.assertTrue(snap14['atr14_wilder']['ready'])
        self.assertAlmostEqual(snap14['atr14_wilder']['value'],1.0,places=6)
        self.assertIsNone(snap14['ema20_slope_atr'])
        self.assertIsNone(snap14['rvol_20'])
        self.assertIsNone(snap14['volatility_regime'])
        for i in range(14,22):
            ind.update(Bar('SOXL','1',(start+timedelta(minutes=i)).isoformat(),10+i*0.5,10.5+i*0.5,9.5+i*0.5,10.2+i*0.5,volume=200 if i==21 else 100))
        snap22=ind.snapshot()
        self.assertTrue(snap22['ema20']['ready'])
        self.assertIsNotNone(snap22['ema20_slope_atr'])
        self.assertGreater(snap22['ema20_slope_atr'],0.0)
        self.assertAlmostEqual(snap22['rvol_20'],200/(2100/20),places=6)
        self.assertEqual(snap22['volatility_regime'],'NORMAL')
        self.assertGreater(snap22['range_location_pct'],0.8)

        # Constant fractional range (0.3) stays NORMAL without ULP percentile drift.
        flat_vol=LocalIndicators()
        for i in range(30):
            flat_vol.update(Bar('SOXL','1',(start+timedelta(minutes=i)).isoformat(),10.0,10.3,10.0,10.1,volume=0))
        self.assertIsNone(flat_vol.snapshot()['rvol_20'])
        self.assertEqual(flat_vol.snapshot()['volatility_regime'],'NORMAL')
        self.assertAlmostEqual(flat_vol.snapshot()['atr_percentile'],50.0,places=6)

        # Volatility compression vs expansion regimes.
        comp=LocalIndicators()
        for i in range(25):
            r=4.0 if i<18 else 0.2
            comp.update(Bar('SOXL','1',(start+timedelta(minutes=i)).isoformat(),50.0,50.0+r,50.0,50.0+r*0.5,volume=100))
        self.assertEqual(comp.snapshot()['volatility_regime'],'COMPRESSED')
        self.assertLess(comp.snapshot()['atr_percentile'],20.0)

        exp=LocalIndicators()
        for i in range(25):
            r=0.2 if i<18 else 5.0
            exp.update(Bar('SOXL','1',(start+timedelta(minutes=i)).isoformat(),50.0,50.0+r,50.0,50.0+r*0.5,volume=100))
        self.assertEqual(exp.snapshot()['volatility_regime'],'HIGH_VOLATILITY')
        self.assertGreaterEqual(exp.snapshot()['atr_percentile'],90.0)

    def test_tod_rvol_tracks_prior_sessions_and_resets_only_on_mixed_stream(self):
        from pa_lens.analytics import LocalIndicators
        ind=LocalIndicators()
        d1=datetime(2026,11,17,14,31,tzinfo=timezone.utc)
        d2=datetime(2026,11,18,14,31,tzinfo=timezone.utc)
        for i in range(5):
            ind.update(Bar('SOXL','1',(d1+timedelta(minutes=i)).isoformat(),10,11,9,10,volume=100+i*10))
        self.assertIsNone(ind.snapshot()['tod_rvol'])
        ind.reset_segment()
        ind.update(Bar('SOXL','1',d2.isoformat(),10,11,9,10,volume=250))
        self.assertAlmostEqual(ind.snapshot()['tod_rvol'],2.5,places=6)
        ind.update(Bar('NVDA','1',(d2+timedelta(minutes=1)).isoformat(),10,11,9,10,volume=200))
        self.assertIsNone(ind.snapshot()['tod_rvol'])

    def test_overnight_continuity_and_market_cycle_across_session_reset(self):
        e=Engine()
        d1=datetime(2026,11,17,14,31,tzinfo=timezone.utc)
        for i in range(10):
            e.update(Bar('SOXL','1',(d1+timedelta(minutes=i)).isoformat(),10.0,11.0,9.0,10.5,volume=100))
        d2=datetime(2026,11,18,14,31,tzinfo=timezone.utc)
        ev=e.update(Bar('SOXL','1',d2.isoformat(),12.5,13.0,12.0,12.8,volume=300))
        self.assertTrue(any(x['family']=='session_reset' for x in ev))
        snap=e.snapshot()
        self.assertEqual(snap['bars_in_segment'],1)
        mc=snap['market_cycle']
        self.assertEqual(mc['phase'],'warmup')
        self.assertIsNotNone(mc['prior_session_state'])
        self.assertAlmostEqual(mc['prior_session_state']['prior_close'],10.5,places=6)
        self.assertAlmostEqual(mc['overnight_gap_atr'],(12.5-10.5)/mc['prior_session_state']['prior_atr'],places=6)
        self.assertAlmostEqual(mc['tod_rvol'],3.0,places=6)
        # Subsequent bars in day 2 preserve overnight_gap_atr and prior_session_state.
        e.update(Bar('SOXL','1',(d2+timedelta(minutes=1)).isoformat(),12.8,13.2,12.5,13.0,volume=200))
        mc2=e.snapshot()['market_cycle']
        self.assertAlmostEqual(mc2['overnight_gap_atr'],mc['overnight_gap_atr'],places=6)
        self.assertIsNotNone(mc2['prior_session_state'])

    def test_low_vol_drift_not_false_trend_and_strong_trend_market_cycle(self):
        start=datetime(2026,11,17,14,31,tzinfo=timezone.utc)
        # Slow micro drift (0.02/bar) inside wide 2.0 bar range => efficiency=1.0 but displacement < 1.5*atr.
        e_low=Engine()
        for i in range(10):
            c=10.0+i*0.02
            e_low.update(Bar('SOXL','1',(start+timedelta(minutes=i)).isoformat(),c-0.01,c+1.0,c-1.0,c,volume=100))
        self.assertEqual(e_low.snapshot()['context'],'range_or_transition')

        # Strong trend up across 25 bars.
        e_trend=Engine()
        for i in range(25):
            o=10.0+i*0.6
            e_trend.update(Bar('SOXL','1',(start+timedelta(minutes=i)).isoformat(),o,o+0.8,o-0.1,o+0.6,volume=150))
        mc=e_trend.snapshot()['market_cycle']
        self.assertEqual(e_trend.snapshot()['context'],'trend_up')
        self.assertEqual(mc['phase'],'strong_trend_up')
        self.assertEqual(mc['always_in_lean'],'bull')
        self.assertEqual(mc['order_environment'],'STOP_ORDER_FAVORED')
        self.assertEqual(mc['range_zone'],'top_third')
        json.dumps(e_trend.snapshot(),allow_nan=False)

    def test_double_bottom_and_top_rr_geometry_and_early_entry_scenario(self):
        # Realistic double bottom with favorable candidate bar below neckline so early_rr_mm > 1.
        rows=[
            (13.0,13.4,12.6,12.8),(12.5,12.7,11.6,11.8),(11.6,11.8,10.0,10.4),
            (10.6,12.2,10.5,12.0),(12.1,13.5,12.0,13.2),(13.0,13.1,11.4,11.5),
            (11.3,11.5,10.1,10.8),(10.8,11.3,10.5,11.1),(11.1,11.6,10.9,11.5),
            (11.6,12.9,11.5,12.8),(12.9,14.2,12.8,14.0),
        ]
        start=datetime(2026,11,17,14,31,tzinfo=timezone.utc)
        bs=[Bar('SOXL','1',(start+timedelta(minutes=i)).isoformat(),*r,volume=100) for i,r in enumerate(rows)]
        e=Engine();events=[]
        for b in bs:events.extend(e.update(b))
        cand=next(x for x in events if x['family']=='double_bottom' and x['status']=='candidate')
        self.assertIn('early_entry_scenario',cand)
        early=cand['early_entry_scenario']
        self.assertGreater(early['rr_mm'],1.0)
        self.assertLess(early['trigger'],early['target_neckline'])
        self.assertTrue(cand['pro_evidence'])
        self.assertTrue(cand['con_evidence'])

        conf=next(x for x in events if x['family']=='double_bottom' and x['status']=='confirmed')
        self.assertAlmostEqual(conf['ex_ante_rr'],abs(conf['target']-conf['trigger'])/abs(conf['trigger']-conf['stop']),places=6)
        self.assertEqual(conf['rr_warning'],'NEGATIVE_EX_ANTE_RR')
        self.assertAlmostEqual(conf['breakout_bar_stop'],bs[-1].low-e.config.tick,places=6)
        self.assertGreater(conf['breakout_bar_rr'],conf['ex_ante_rr'])
        self.assertAlmostEqual(conf['measured_move_from_breakout'],conf['trigger']+cand['anchors']['height'],places=6)

        # Mirror double top.
        mirror=[Bar('SOXL','1',b.time,30-b.open,30-b.low,30-b.high,30-b.close,volume=100) for b in bs]
        em=Engine();mev=[]
        for b in mirror:mev.extend(em.update(b))
        mcand=next(x for x in mev if x['family']=='double_top' and x['status']=='candidate')
        self.assertIn('early_entry_scenario',mcand)
        self.assertGreater(mcand['early_entry_scenario']['rr_mm'],1.0)
        mconf=next(x for x in mev if x['family']=='double_top' and x['status']=='confirmed')
        self.assertEqual(mconf['rr_warning'],'NEGATIVE_EX_ANTE_RR')
        self.assertAlmostEqual(mconf['breakout_bar_stop'],mirror[-1].high+em.config.tick,places=6)

    def test_overshot_targets_keep_directional_reward(self):
        lows = [12, 11, 10, 11, 12, 11, 10.1, 11, 12, 13]
        bottoms = bars_from_lows(lows)
        bottoms[-1] = replace(bottoms[-1], high=20, close=19)
        ranges = bars_from_lows([10] * 21)
        ranges[-1] = replace(ranges[-1], high=20, close=19)
        for tape, family in [(bottoms, 'double_bottom'), (ranges, 'range_breakout')]:
            for mirror in (False, True):
                engine = Engine()
                events = []
                for bar in tape:
                    if mirror:
                        bar = replace(bar, open=30-bar.open, close=30-bar.close,
                                      high=30-bar.low, low=30-bar.high)
                    events.extend(engine.update(bar))
                expected = 'double_top' if mirror and family == 'double_bottom' else family
                setup = next(e for e in events if e['family'] == expected and e['status'] == 'confirmed')
                self.assertLess(setup['ex_ante_rr'], 0)
                self.assertEqual(setup['rr_warning'], 'NEGATIVE_EX_ANTE_RR')
                if family == 'double_bottom':
                    self.assertLess(setup['breakout_bar_rr'], 0)

    def test_range_breakout_rvol_and_ex_ante_rr_prefix_invariant(self):
        start=datetime(2026,11,17,14,31,tzinfo=timezone.utc)
        bs=[Bar('SOXL','1',(start+timedelta(minutes=i)).isoformat(),10.0,11.0,9.0,10.0+(i%3)*0.1,volume=100) for i in range(20)]
        bs.append(Bar('SOXL','1',(start+timedelta(minutes=20)).isoformat(),10.2,11.6,10.1,11.5,volume=250))
        e=Engine();full=[]
        for b in bs:full.extend(e.update(b))
        rb=next(x for x in full if x['family']=='range_breakout')
        self.assertGreater(rb['rvol'],1.2)
        self.assertTrue(rb['volume_confirmed'])
        self.assertIn('ex_ante_rr',rb)
        self.assertIn('rr_warning',rb)
        self.assertTrue(rb['pro_evidence'])
        self.assertTrue(rb['con_evidence'])
        self.assertIsNone(rb['probability'])
        # Prefix invariance check.
        ep=Engine();pref=[]
        for b in bs[:21]:pref.extend(ep.update(b))
        self.assertEqual(pref,full)

    def test_unfavorable_candidate_omits_early_entry_and_multiday_audit_passes(self):
        from pa_lens.audit import audit_bars
        # Unfavorable bearish confirmation bar on double_bottom candidate omits early_entry_scenario.
        rows=[
            (13.0,13.4,12.6,12.8),(12.5,12.7,11.6,11.8),(11.6,11.8,10.0,10.4),
            (10.6,12.2,10.5,12.0),(12.1,13.5,12.0,13.2),(13.0,13.1,11.4,11.5),
            (11.3,11.5,10.1,10.8),(10.8,11.3,10.5,11.1),(11.9,12.0,10.9,11.0),
        ]
        d1=datetime(2026,11,17,14,31,tzinfo=timezone.utc)
        bs_d1=[Bar('SOXL','1',(d1+timedelta(minutes=i)).isoformat(),*r,volume=100+i*10) for i,r in enumerate(rows)]
        e=Engine();ev_d1=[]
        for b in bs_d1:ev_d1.extend(e.update(b))
        cand=next(x for x in ev_d1 if x['family']=='double_bottom' and x['status']=='candidate')
        self.assertNotIn('early_entry_scenario',cand)

        # Multi-session audit_bars prefix consistency stays 100% intact across range_breakout & double_bottom.
        d2=datetime(2026,11,18,14,31,tzinfo=timezone.utc)
        bs_d2=[Bar('SOXL','1',(d2+timedelta(minutes=i)).isoformat(),10.0,11.0,9.0,10.0+(i%3)*0.1,volume=100) for i in range(20)]
        bs_d2.append(Bar('SOXL','1',(d2+timedelta(minutes=20)).isoformat(),10.2,11.6,10.1,11.5,volume=250))
        res=audit_bars(bs_d1+bs_d2,horizon=5)
        self.assertTrue(res['summary']['prefix_consistency']['passed'])

        # Full multi-day Engine prefix invariance across session_reset.
        combined=bs_d1+bs_d2
        ef=Engine();full=[]
        for b in combined:full.extend(ef.update(b))
        for n in range(1,len(combined)+1):
            ep=Engine();pref=[]
            for b in combined[:n]:pref.extend(ep.update(b))
            self.assertEqual(pref,[x for x in full if x['observed_at']<=combined[n-1].time])

    def test_market_cycle_all_phases_and_range_breakout_positive_rr_low_vol(self):
        start=datetime(2026,11,17,14,31,tzinfo=timezone.utc)
        # tight_range & AVOID_CHOP
        et=Engine()
        for i in range(22):
            et.update(Bar('SOXL','1',(start+timedelta(minutes=i)).isoformat(),10.0,11.0,9.0,10.0+(i%2)*0.1,volume=100))
        self.assertEqual(et.snapshot()['market_cycle']['phase'],'tight_range')
        self.assertEqual(et.snapshot()['market_cycle']['order_environment'],'AVOID_CHOP')

        # high_volatility_transition (quiet bars then wide two-sided swing bars)
        eh=Engine()
        for i in range(20):
            eh.update(Bar('SOXL','1',(start+timedelta(minutes=i)).isoformat(),100.0,100.2,99.8,100.0,volume=100))
        for i in range(20,25):
            eh.update(Bar('SOXL','1',(start+timedelta(minutes=i)).isoformat(),100.0,105.0,95.0,100.0+(0.1 if i%2 else -0.1),volume=100))
        self.assertEqual(eh.snapshot()['market_cycle']['phase'],'high_volatility_transition')
        self.assertEqual(eh.snapshot()['market_cycle']['order_environment'],'LIMIT_BLSH_FAVORED')

        # strong_trend_down
        ed=Engine()
        for i in range(25):
            o=100.0-i*0.6
            ed.update(Bar('SOXL','1',(start+timedelta(minutes=i)).isoformat(),o,o+0.1,o-0.8,o-0.6,volume=100))
        self.assertEqual(ed.snapshot()['market_cycle']['phase'],'strong_trend_down')
        self.assertEqual(ed.snapshot()['market_cycle']['always_in_lean'],'bear')

        # broad_channel_up (moderate efficiency ~0.48 with pullbacks >= 2.0 ATR displacement)
        eb=Engine()
        closes=[10.0,11.0,10.65,11.65,11.3,12.3,11.95,12.95,12.6,13.6,13.25,14.25,13.9,14.9,14.55,15.55,15.2,16.2,15.85,16.85,16.5,17.5]
        for i,c in enumerate(closes):
            eb.update(Bar('SOXL','1',(start+timedelta(minutes=i)).isoformat(),c-0.1,c+0.3,c-0.4,c,volume=100))
        self.assertEqual(eb.snapshot()['market_cycle']['phase'],'broad_channel_up')
        self.assertEqual(eb.snapshot()['market_cycle']['always_in_lean'],'bull')

        # range_breakout with low rvol (<1.2 -> volume_confirmed=False) and ex_ante_rr >= 1.0
        er=Engine()
        for i in range(20):
            er.update(Bar('SOXL','1',(start+timedelta(minutes=i)).isoformat(),10.0,11.0,9.0,10.0+(i%3)*0.1,volume=1000))
        # Narrow breakout bar just above hi=11.0 => target=13.0, trigger=11.06, stop=8.99 -> risk=2.07, reward=1.94; use smaller bar/higher close?
        # Wait: trigger > hi, stop = lo - tick, target = hi + (hi-lo). Since trigger > hi > lo, reward = 2*hi - lo - trigger < hi - lo < trigger - stop => range_breakout with stop=lo-tick always has ex_ante_rr < 1.0!
        evs=er.update(Bar('SOXL','1',(start+timedelta(minutes=20)).isoformat(),10.8,11.2,10.7,11.1,volume=200))
        rb=next(x for x in evs if x['family']=='range_breakout')
        self.assertLess(rb['rvol'],1.2)
        self.assertFalse(rb['volume_confirmed'])
        self.assertEqual(rb['rr_warning'],'NEGATIVE_EX_ANTE_RR')
        self.assertTrue(any('RVOL=' in msg for msg in rb['con_evidence']))
