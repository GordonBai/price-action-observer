import math
import unittest
from datetime import datetime, timedelta, timezone

from pa_lens.core import Bar
from pa_lens.timeframes import calendar, daily_close
from pa_lens.portfolio_eval import (
    PortfolioConfig,
    block_bootstrap_ci,
    bsm_greeks,
    bsm_price,
    construct_bull_call_spread,
    evaluate_option_entry,
    evaluate_option_roll,
    evaluate_portfolio,
    estimate_option_slippage,
    implied_volatility,
    walk_forward_slices,
)


def _daily_bars(symbol, prices, start='2026-01-02', high_pad=1.0, low_pad=1.0):
    cal = calendar()
    sessions = [s.strftime('%Y-%m-%d') for s in cal.sessions_in_range(start, '2026-06-30')]
    out = []
    for idx, item in enumerate(prices):
        t = daily_close(sessions[idx]).isoformat()
        if isinstance(item, tuple):
            o, h, l, c = item
        else:
            o = c = float(item)
            h = c + high_pad
            l = max(0.01, c - low_pad)
        out.append(Bar(symbol, 'D', t, o, h, l, c, 1000, 'synthetic'))
    return out


class PortfolioEvalTests(unittest.TestCase):
    def test_invalid_geometry_is_rejected_and_mirrors_trade(self):
        for direction, trigger, stop, target, future, expected in (
            ('short', 29.81, 108.61, -27.42, (29.81, 30, 26, 28), 0),
            ('short', 29.81, 30.81, 26.81, (29.81, 30, 26, 28), 1),
            ('long', 29.81, 28.81, 32.81, (29.81, 33, 29.62, 31.62), 1),
        ):
            with self.subTest(direction=direction, target=target):
                bars = _daily_bars('XYZ', [(29.81, 30, 29.62, 29.81), future])
                signal = dict(id='setup', family='range_breakout', status='confirmed',
                              direction=direction, observed_at=bars[0].time,
                              trigger=trigger, stop=stop, target=target)
                result = evaluate_portfolio({'XYZ': bars}, events_by_symbol={'XYZ': [signal]})
                self.assertEqual(len(result['trades']), expected)
                self.assertEqual(result['rejected_orders'], [] if expected else [
                    dict(symbol='XYZ', event_id='setup', reason='invalid_geometry')])

    def test_shared_cash_pool_and_sector_gross_caps_and_long_short(self):
        # Two tech symbols + one energy symbol sharing one $100,000 pool
        # Day 0: setup confirmed on all 3. Day 1: triggers fill. Day 2: targets hit.
        nvda = _daily_bars('NVDA', [
            (100, 101, 99, 100),
            (100, 101, 99, 100),
            (100, 103, 100, 102),
            (102, 112, 101, 111),
        ])
        amd = _daily_bars('AMD', [
            (100, 101, 99, 100),
            (100, 101, 99, 100),
            (100, 103, 100, 102),
            (102, 112, 101, 111),
        ])
        xom = _daily_bars('XOM', [
            (100, 101, 99, 100),
            (100, 101, 99, 100),
            (100, 100, 97, 98),
            (98, 99, 88, 89),
        ])
        events = {
            'NVDA': [{
                'id': 'ev-nvda', 'family': 'double_bottom', 'status': 'confirmed',
                'direction': 'long', 'observed_at': nvda[1].time,
                'trigger': 101.0, 'stop': 99.0, 'target': 110.0,
            }],
            'AMD': [{
                'id': 'ev-amd', 'family': 'double_bottom', 'status': 'confirmed',
                'direction': 'long', 'observed_at': amd[1].time,
                'trigger': 101.0, 'stop': 99.0, 'target': 110.0,
            }],
            'XOM': [{
                'id': 'ev-xom', 'family': 'double_top', 'status': 'confirmed',
                'direction': 'short', 'observed_at': xom[1].time,
                'trigger': 99.0, 'stop': 101.0, 'target': 90.0,
            }],
        }
        cfg = PortfolioConfig(
            initial_capital=100_000.0,
            risk_budget_pct=0.05,         # large risk budget so weight/sector/gross caps bind
            gap_buffer_atr=0.5,
            max_position_weight=0.25,     # max $25,000 per ticker
            max_sector_exposure=0.35,     # max $35,000 per sector (AMD+NVDA capped at 35k!)
            max_gross_exposure=0.55,      # max $55,000 total gross across pool
            cost_bps=0.0,
        )
        res = evaluate_portfolio(
            {'NVDA': nvda, 'AMD': amd, 'XOM': xom},
            events_by_symbol=events,
            config=cfg,
            sector_map={'NVDA': 'semis', 'AMD': 'semis', 'XOM': 'energy'},
        )
        trades = {t['symbol']: t for t in res['trades']}
        self.assertEqual(set(trades), {'NVDA', 'AMD', 'XOM'})
        # Alphabetical deterministic fill: AMD fills 25k (247 shares * 101), NVDA gets remaining 10k sector headroom
        self.assertLessEqual(trades['AMD']['shares'] * 101.0, 25_000.0 + 1e-6)
        semis_notional = trades['AMD']['shares'] * 101.0 + trades['NVDA']['shares'] * 101.0
        self.assertLessEqual(semis_notional, 35_000.0 + 1e-6)
        self.assertGreater(trades['NVDA']['shares'], 0)
        self.assertLess(trades['NVDA']['shares'], trades['AMD']['shares'])
        # XOM short fills using remaining gross headroom (~20k) and makes profit as price drops 99->90
        self.assertEqual(trades['XOM']['direction'], 'short')
        self.assertGreater(trades['XOM']['net_pnl'], 0)
        self.assertEqual(res['summary']['long_trades'], 2)
        self.assertEqual(res['summary']['short_trades'], 1)
        self.assertGreater(res['summary']['final_equity'], 100_000.0)
        self.assertAlmostEqual(
            res['summary']['final_equity'],
            100_000.0 + sum(t['net_pnl'] for t in res['trades']),
            places=6,
        )
        self.assertLessEqual(res['summary']['peak_gross_exposure_pct'], 0.56)

    def test_overnight_gap_buffer_and_planned_vs_fill_rr(self):
        # Trigger=101, stop=99, target=107 -> planned_rr = 6/2 = 3.0
        # Next bar gaps open at 103 -> fill_rr = (107 - 103) / (103 - 99) = 4/4 = 1.0
        bars = _daily_bars('SPY', [
            (100, 102, 98, 100),   # TR = 4.0
            (100, 102, 98, 100),   # ATR = 4.0
            (103, 108, 102, 107.5),
        ])
        ev = [{
            'id': 'gap-1', 'family': 'range_breakout', 'status': 'confirmed',
            'direction': 'long', 'observed_at': bars[1].time,
            'trigger': 101.0, 'stop': 99.0, 'target': 107.0,
        }]
        res_no_buf = evaluate_portfolio(
            {'SPY': bars}, events_by_symbol={'SPY': ev},
            risk_budget_pct=0.01, gap_buffer_atr=0.0, max_position_weight=1.0, cost_bps=0.0,
        )
        res_with_buf = evaluate_portfolio(
            {'SPY': bars}, events_by_symbol={'SPY': ev},
            risk_budget_pct=0.01, gap_buffer_atr=0.5, max_position_weight=1.0, cost_bps=0.0,
        )
        t0 = res_no_buf['trades'][0]
        t1 = res_with_buf['trades'][0]
        self.assertAlmostEqual(t0['planned_rr'], 3.0)
        self.assertAlmostEqual(t0['fill_rr'], 1.0)
        self.assertAlmostEqual(t0['entry_gap_slippage_dollars'], 2.0)
        # With gap_buffer_atr=0.5 and atr=4.0: effective_risk_per_share = |103-99| + 0.5*4 = 6.0 vs 4.0
        self.assertAlmostEqual(t1['effective_risk_per_share'], 6.0)
        self.assertAlmostEqual(t0['effective_risk_per_share'], 4.0)
        self.assertLess(t1['shares'], t0['shares'])

    def test_bsm_pricing_greeks_and_implied_volatility_round_trip(self):
        s, k, t, r, q, vol = 120.0, 110.0, 2.0, 0.045, 0.01, 0.35
        c_g = bsm_greeks(s, k, t, r, vol, 'call', q)
        p_g = bsm_greeks(s, k, t, r, vol, 'put', q)
        # Put-Call Parity: C - P = S*e^(-qT) - K*e^(-rT)
        parity_lhs = c_g['price'] - p_g['price']
        parity_rhs = s * math.exp(-q * t) - k * math.exp(-r * t)
        self.assertAlmostEqual(parity_lhs, parity_rhs, places=8)

        # Intrinsic + extrinsic decomposition
        self.assertAlmostEqual(c_g['intrinsic_value'], 10.0)
        self.assertAlmostEqual(c_g['extrinsic_value'], c_g['price'] - 10.0)
        self.assertGreater(c_g['extrinsic_value_ratio'], 0.0)
        self.assertLess(c_g['extrinsic_value_ratio'], 1.0)

        # Analytical Greeks vs central finite differences
        eps = 1e-4
        fd_delta = (bsm_price(s + eps, k, t, r, vol, 'call', q) - bsm_price(s - eps, k, t, r, vol, 'call', q)) / (2 * eps)
        fd_vega = (bsm_price(s, k, t, r, vol + eps, 'call', q) - bsm_price(s, k, t, r, vol - eps, 'call', q)) / (2 * eps)
        fd_theta = (bsm_price(s, k, t - eps, r, vol, 'call', q) - bsm_price(s, k, t + eps, r, vol, 'call', q)) / (2 * eps)
        self.assertAlmostEqual(c_g['delta'], fd_delta, places=5)
        self.assertAlmostEqual(c_g['vega'], fd_vega, places=4)
        self.assertAlmostEqual(c_g['theta'], fd_theta, places=4)
        self.assertGreater(c_g['gamma'], 0.0)
        self.assertLess(c_g['theta'], 0.0)

        # Implied volatility solver round-trip across ITM, ATM, OTM
        for strike in (80.0, 120.0, 170.0):
            for kind in ('call', 'put'):
                px = bsm_price(s, strike, t, r, vol, kind, q)
                solved = implied_volatility(px, s, strike, t, r, kind, q)
                self.assertAlmostEqual(solved, vol, places=5)

    def test_liquidity_concentration_guard_and_bull_call_vertical_spread(self):
        # Account = $10,000, cap = 25% ($2,500).
        # Naked 100C costs ~$55/share ($5,500 = 55% of equity) -> exceeds cap!
        # Automatically builds Bull Call Vertical Spread (100C / 120C) costing ~$1,500 (15% <= 25%)!
        spot, t, r, iv = 140.0, 2.0, 0.04, 0.35
        c100 = bsm_price(spot, 100.0, t, r, iv, 'call')
        c120 = bsm_price(spot, 120.0, t, r, iv, 'call')
        c140 = bsm_price(spot, 140.0, t, r, iv, 'call')

        long_leg = {
            'strike': 100.0, 'expiry': '2028-01-21', 'spot': spot, 'time_to_expiry': t,
            'bid': c100 - 0.5, 'ask': c100 + 0.5, 'volume': 50,
        }
        chain = [
            {'strike': 120.0, 'expiry': '2028-01-21', 'spot': spot, 'time_to_expiry': t,
             'bid': c120 - 0.5, 'ask': c120 + 0.5, 'volume': 50},
            {'strike': 140.0, 'expiry': '2028-01-21', 'spot': spot, 'time_to_expiry': t,
             'bid': c140 - 0.5, 'ask': c140 + 0.5, 'volume': 50},
        ]
        res = evaluate_option_entry(10_000.0, long_leg, chain=chain, max_account_fraction=0.25)
        self.assertEqual(res['action'], 'RECOMMEND_BULL_CALL_SPREAD')
        self.assertEqual(res['structure'], 'bull_call_vertical_spread')
        self.assertLessEqual(res['account_fraction'], 0.25)
        self.assertGreater(res['capital_saved_dollars'], 0.0)
        self.assertGreater(res['max_profit_dollars'], 0.0)
        self.assertIsNotNone(res['greeks'])

        # Wide spread or low volume gets rejected
        wide = {**long_leg, 'bid': 10.0, 'ask': 20.0}
        self.assertEqual(evaluate_option_entry(100_000.0, wide)['action'], 'REJECTED')
        self.assertEqual(evaluate_option_entry(100_000.0, wide)['reason'], 'illiquid_wide_spread')
        thin = {**long_leg, 'volume': 2}
        self.assertEqual(evaluate_option_entry(100_000.0, thin)['reason'], 'illiquid_low_volume')

        # Spread-aware slippage scales with spread, moneyness, and low volume (not flat 1%)
        tight_atm = estimate_option_slippage(mid=20.0, bid=19.9, ask=20.1, spot=100.0, strike=100.0, volume=500)
        wide_otm_thin = estimate_option_slippage(mid=20.0, bid=19.0, ask=21.0, spot=100.0, strike=140.0, volume=5)
        self.assertLess(tight_atm['adverse_slippage_pct'], wide_otm_thin['adverse_slippage_pct'])
        self.assertNotAlmostEqual(tight_atm['adverse_slippage_pct'], 0.01)

    def test_option_roll_evaluator_extrinsic_and_delta_efficiency(self):
        # Held 50C when spot jumped to 150 -> tiny extrinsic_value_ratio, low delta_capital_efficiency
        spot, t, r, iv = 150.0, 1.5, 0.04, 0.35
        held_px = bsm_price(spot, 50.0, t, r, iv, 'call')
        cand_px = bsm_price(spot, 120.0, t, r, iv, 'call')
        atm_px = bsm_price(spot, 150.0, t, r, iv, 'call')

        held = {'strike': 50.0, 'bid': held_px - 0.3, 'ask': held_px + 0.3, 'volume': 100}
        cand = {'strike': 120.0, 'bid': cand_px - 0.3, 'ask': cand_px + 0.3, 'volume': 100}
        roll_res = evaluate_option_roll(held, cand, spot=spot, time_to_expiry=t, rate=r)
        self.assertEqual(roll_res['action'], 'ROLL')
        self.assertLess(roll_res['held_metrics']['extrinsic_value_ratio'], 0.15)
        self.assertGreater(roll_res['efficiency_gain'], 1.20)
        self.assertGreater(roll_res['net_credit_dollars'], 0.0)

        # Rolling an ATM option that still has lots of extrinsic value should HOLD
        held_atm = {'strike': 150.0, 'bid': atm_px - 0.3, 'ask': atm_px + 0.3, 'volume': 100}
        cand_otm = {'strike': 170.0, 'bid': bsm_price(spot, 170.0, t, r, iv, 'call') - 0.3,
                    'ask': bsm_price(spot, 170.0, t, r, iv, 'call') + 0.3, 'volume': 100}
        hold_res = evaluate_option_roll(held_atm, cand_otm, spot=spot, time_to_expiry=t, rate=r)
        self.assertEqual(hold_res['action'], 'HOLD')
        self.assertIn('held_extrinsic_still_high', hold_res['reasons'])

    def test_block_bootstrap_ci_and_walk_forward_slices(self):
        returns = [0.01, 0.015, -0.005, 0.02, 0.005, 0.012, -0.002, 0.018, 0.007, 0.011] * 4
        ci1 = block_bootstrap_ci(returns, block_size=5, iterations=500, seed=42)
        ci2 = block_bootstrap_ci(returns, block_size=5, iterations=500, seed=42)
        self.assertEqual(ci1, ci2)
        self.assertLessEqual(ci1['ci_low'], ci1['observed_mean'])
        self.assertLessEqual(ci1['observed_mean'], ci1['ci_high'])
        self.assertFalse(ci1['includes_zero'])
        self.assertEqual(ci1['confidence_level'], 0.95)

        bars = _daily_bars('SPY', [100 + i for i in range(20)])
        rolling = walk_forward_slices(bars, train_size=8, test_size=4, anchored=False)
        self.assertEqual(len(rolling), 3)
        for s in rolling:
            self.assertEqual(s['train_count'], 8)
            self.assertEqual(s['test_count'], 4)
            self.assertLessEqual(s['train_range'][1], s['test_range'][0])
            self.assertLess(s['train_end_time'], s['test_start_time'])

        anchored = walk_forward_slices(bars, train_size=8, test_size=4, anchored=True)
        self.assertEqual([s['train_count'] for s in anchored], [8, 12, 16])

    def test_shared_pool_blocks_over_allocation_and_reconciles_short_costs(self):
        # Single pool of $10,000, max_position_weight=1.0, max_gross_exposure=1.0
        # AAA enters long for ~$9,949.50 on day 2 (stays open); BBB tries to enter same day -> rejected for capacity!
        aaa = _daily_bars('AAA', [(100, 101, 99, 100), (100, 101, 99, 100), (100, 103, 99.8, 102), (102, 108, 101, 107)])
        bbb = _daily_bars('BBB', [(100, 101, 99, 100), (100, 101, 99, 100), (100, 100.2, 97, 98), (98, 99, 92, 93)])
        ev = {
            'AAA': [{'id': 'a1', 'family': 'double_bottom', 'status': 'confirmed', 'direction': 'long',
                     'observed_at': aaa[1].time, 'trigger': 100.5, 'stop': 99.5, 'target': 106.0}],
            'BBB': [{'id': 'b1', 'family': 'double_top', 'status': 'confirmed', 'direction': 'short',
                     'observed_at': bbb[1].time, 'trigger': 99.5, 'stop': 100.5, 'target': 94.0}],
        }
        res = evaluate_portfolio(
            {'AAA': aaa, 'BBB': bbb},
            events_by_symbol=ev,
            initial_capital=10_000.0,
            risk_budget_pct=0.25,
            gap_buffer_atr=0.0,
            max_position_weight=1.0,
            max_gross_exposure=1.0,
            cost_bps=5.0,
        )
        self.assertEqual([t['symbol'] for t in res['trades']], ['AAA'])
        self.assertTrue(any(r['symbol'] == 'BBB' and r['reason'] == 'rejected_capacity_or_budget' for r in res['rejected_orders']))
        self.assertAlmostEqual(
            res['summary']['final_equity'],
            10_000.0 + sum(t['net_pnl'] for t in res['trades']),
            places=6,
        )

        # Standalone short trade held across days verifies borrow cost & exact cash reconciliation
        short_res = evaluate_portfolio(
            {'BBB': bbb},
            events_by_symbol={'BBB': ev['BBB']},
            initial_capital=10_000.0,
            risk_budget_pct=0.05,
            gap_buffer_atr=0.0,
            max_position_weight=1.0,
            cost_bps=5.0,
            short_borrow_annual_rate=0.03,
        )
        short_trade = short_res['trades'][0]
        self.assertGreater(short_trade['borrow_cost'], 0.0)
        self.assertAlmostEqual(
            short_res['summary']['final_equity'],
            10_000.0 + short_trade['net_pnl'],
            places=6,
        )

    def test_same_close_mark_cannot_resize_opening_or_intrabar_entry(self):
        for opening_entry in (True, False):
            with self.subTest(opening_entry=opening_entry):
                b_open = 101 if opening_entry else 100
                bbb = _daily_bars('BBB', [100, 100, (b_open, 105, 100, 100)])
                events = {
                    'AAA': [{'id': 'a', 'status': 'confirmed', 'direction': 'long',
                             'observed_at': bbb[0].time, 'trigger': 101, 'stop': 95, 'target': 190}],
                    'BBB': [{'id': 'b', 'status': 'confirmed', 'direction': 'long',
                             'observed_at': bbb[1].time, 'trigger': 101, 'stop': 95, 'target': 120}],
                }

                def replay(a_close):
                    aaa = _daily_bars('AAA', [100, (100, 103, 100, 101), (101, 150, 100, a_close)])
                    return evaluate_portfolio(
                        {'AAA': aaa, 'BBB': bbb}, events_by_symbol=events, initial_capital=10_000,
                        risk_budget_pct=0.5, gap_buffer_atr=0, max_position_weight=0.5, cost_bps=0,
                    )

                low, high = replay(101), replay(150)
                low_b = next(trade for trade in low['trades'] if trade['symbol'] == 'BBB')
                high_b = next(trade for trade in high['trades'] if trade['symbol'] == 'BBB')
                self.assertEqual(low_b['shares'], 49)
                self.assertEqual(high_b['shares'], low_b['shares'])
                self.assertGreater(high['summary']['final_equity'], low['summary']['final_equity'])

    def test_exit_proceeds_only_fund_later_phases(self):
        # AAA uses the entire pool. BBB can enter only after a known opening
        # exit, or after the close of the bar that settled an intrabar/time exit.
        for exit_kind, a_last in (
            ('opening', (120, 121, 119, 120)),
            ('intrabar', (100, 121, 99, 120)),
            ('time', (100, 119, 99, 118)),
        ):
            for opening_entry in (True, False):
                with self.subTest(exit_kind=exit_kind, opening_entry=opening_entry):
                    aaa = _daily_bars('AAA', [98, (99, 101, 99, 100), a_last])
                    b_open = 100 if opening_entry else 99
                    bbb = _daily_bars('BBB', [98, 99, (b_open, 105, 98, 101)])
                    events = {
                        'AAA': [{'id': 'a', 'status': 'confirmed', 'direction': 'long',
                                 'observed_at': aaa[0].time, 'trigger': 100, 'stop': 97, 'target': 120}],
                        'BBB': [{'id': 'b', 'status': 'confirmed', 'direction': 'long',
                                 'observed_at': bbb[1].time, 'trigger': 100, 'stop': 97, 'target': 120}],
                    }
                    res = evaluate_portfolio(
                        {'AAA': aaa, 'BBB': bbb}, events_by_symbol=events, initial_capital=10_000,
                        risk_budget_pct=0.5, gap_buffer_atr=0, max_position_weight=1,
                        max_holding_bars=1, cost_bps=0,
                    )
                    expected = ['AAA', 'BBB'] if exit_kind == 'opening' and not opening_entry else ['AAA']
                    self.assertEqual([t['symbol'] for t in res['trades']], expected)
                    self.assertEqual(res['trades'][0]['exit_reason'], 'time_exit' if exit_kind == 'time' else 'target')
                    self.assertAlmostEqual(
                        res['summary']['final_equity'], 10_000 + sum(t['net_pnl'] for t in res['trades']),
                    )

    def test_concurrent_entry_reservations_and_phase_priority(self):
        def replay(a_open, reverse=False):
            aaa = _daily_bars('AAA', [99, (a_open, 121, 98, 119)])
            bbb = _daily_bars('BBB', [99, (99, 105, 98, 100)])
            streams = [('AAA', aaa), ('BBB', bbb)]
            events = {
                sym: [{'id': sym, 'status': 'confirmed', 'direction': 'long',
                       'observed_at': bars[0].time, 'trigger': 100, 'stop': 97, 'target': 120}]
                for sym, bars in streams
            }
            return evaluate_portfolio(
                dict(reversed(streams) if reverse else streams), events_by_symbol=events,
                initial_capital=10_000, risk_budget_pct=0.5, gap_buffer_atr=0,
                max_position_weight=1, max_gross_exposure=1, cost_bps=500,
                allow_fractional_shares=True, sector_map={'AAA': 'shared', 'BBB': 'shared'},
            )

        for a_open in (99, 100):
            with self.subTest(a_open=a_open):
                res = replay(a_open)
                self.assertEqual(res, replay(a_open, reverse=True))
                self.assertEqual([t['symbol'] for t in res['trades']], ['AAA'])
                self.assertAlmostEqual(res['trades'][0]['cost_adjusted_entry'] * res['trades'][0]['shares'], 10_000)
                self.assertTrue(any(r['symbol'] == 'BBB' and r['reason'] == 'rejected_capacity_or_budget'
                                    for r in res['rejected_orders']))

        # Opening fills take priority over an alphabetically earlier intrabar fill.
        aaa = _daily_bars('AAA', [99, (99, 104, 98, 103)])
        bbb = _daily_bars('BBB', [99, (100, 104, 98, 103)])
        bars = {'AAA': aaa, 'BBB': bbb}
        events = {
            sym: [{'id': sym, 'status': 'confirmed', 'direction': 'long',
                   'observed_at': stream[0].time, 'trigger': 100, 'stop': 97, 'target': 120}]
            for sym, stream in bars.items()
        }
        res = evaluate_portfolio(
            bars, events_by_symbol=events, initial_capital=10_000, risk_budget_pct=0.5,
            gap_buffer_atr=0, max_position_weight=1, max_gross_exposure=1, cost_bps=0,
        )
        self.assertEqual([t['symbol'] for t in res['trades']], ['BBB'])

    def test_shared_clock_rejects_overlapping_unaligned_bars(self):
        def intraday(symbol, timeframe, hour, minute):
            stamp = datetime(2026, 1, 2, hour, minute, tzinfo=timezone.utc)
            return Bar(symbol, timeframe, stamp.isoformat(), 100, 101, 99, 100)

        daily = _daily_bars('AAA', [100])
        for first, second in (
            (daily[0], intraday('BBB', '1', 15, 30)),
            (daily[0], intraday('BBB', '1', 21, 0)),
            (intraday('AAA', '5', 15, 31), intraday('BBB', '5', 15, 32)),
        ):
            with self.subTest(first=first, second=second):
                with self.assertRaisesRegex(ValueError, 'identical or non-overlapping'):
                    evaluate_portfolio({'AAA': [first], 'BBB': [second]}, events_by_symbol={'AAA': [], 'BBB': []})

        # Staggered starts and missing intervals on one grid stay valid.
        aaa = [intraday('AAA', '5', 15, 30), intraday('AAA', '5', 15, 40)]
        bbb = [intraday('BBB', '5', 15, 35), intraday('BBB', '5', 15, 40)]
        res = evaluate_portfolio({'AAA': aaa, 'BBB': bbb}, events_by_symbol={'AAA': [], 'BBB': []})
        self.assertEqual(len(res['equity_curve']), 3)
        # Different resolutions can abut without overlapping.
        after_close = intraday('BBB', '1', 21, 1)
        res = evaluate_portfolio({'AAA': daily, 'BBB': [after_close]}, events_by_symbol={'AAA': [], 'BBB': []})
        self.assertEqual(len(res['equity_curve']), 2)

    def test_canonical_and_legacy_daily_bars_share_a_batch(self):
        aaa = _daily_bars('AAA', [100, 101])
        bbb = [
            Bar('BBB', 'D', (datetime.fromisoformat(bar.time) + timedelta(days=1))
                .replace(hour=0, minute=0).isoformat(), bar.open, bar.high, bar.low, bar.close)
            for bar in aaa
        ]
        events = {
            'AAA': [],
            'BBB': [{'id': 'b', 'status': 'confirmed', 'direction': 'long',
                     'observed_at': bbb[0].time, 'trigger': 101, 'stop': 95, 'target': 120}],
        }
        res = evaluate_portfolio({'AAA': aaa, 'BBB': bbb}, events_by_symbol=events)
        self.assertEqual([point['time'] for point in res['equity_curve']], [bar.time for bar in aaa])
        self.assertEqual(res['trades'][0]['signal_available_at'], bbb[0].time)
        self.assertEqual(res['trades'][0]['entry_bar_close'], bbb[1].time)

    def test_final_mark_includes_cost_in_drawdown_and_exposure_samples(self):
        bars = _daily_bars('AAA', [100, (100, 101, 99, 100)])
        events = {'AAA': [{'id': 'a', 'status': 'confirmed', 'direction': 'long',
                           'observed_at': bars[0].time, 'trigger': 100, 'stop': 95, 'target': 120}]}
        res = evaluate_portfolio(
            {'AAA': bars}, events_by_symbol=events, initial_capital=10_000,
            risk_budget_pct=0.5, gap_buffer_atr=0, max_position_weight=1, cost_bps=500,
        )
        trade = res['trades'][0]
        summary = res['summary']
        curve = res['equity_curve']
        self.assertEqual(trade['exit_reason'], 'end_of_data_mark_not_fill')
        self.assertAlmostEqual(summary['final_equity'], 10_000 + trade['net_pnl'])
        self.assertAlmostEqual(curve[-1]['equity'], summary['final_equity'])
        self.assertAlmostEqual(curve[-1]['drawdown'], 1 - curve[-1]['equity'] / 10_000)
        self.assertEqual(summary['max_drawdown'], curve[-1]['drawdown'])
        self.assertEqual(summary['peak_gross_exposure_pct'], max(p['gross_exposure_pct'] for p in curve))

    def test_stop_on_opening_entry_is_ordered_when_target_is_untouched(self):
        for opening, high, ambiguous in ((100, 105, False), (100, 120, True), (99, 105, True)):
            with self.subTest(opening=opening, high=high):
                bars = _daily_bars('AAA', [99, (opening, high, 96, 98)])
                events = {'AAA': [{'id': 'a', 'status': 'confirmed', 'direction': 'long',
                                   'observed_at': bars[0].time, 'trigger': 100, 'stop': 97, 'target': 120}]}
                res = evaluate_portfolio({'AAA': bars}, events_by_symbol=events)
                self.assertEqual(res['trades'][0]['exit_reason'], 'stop')
                self.assertEqual(res['trades'][0]['ambiguous'], ambiguous)

    def test_configured_leverage_and_short_sale_proceeds(self):
        aaa = _daily_bars('AAA', [100, (100, 101, 99, 100), (100, 101, 99, 100), 100])
        bbb = _daily_bars('BBB', [100, (100, 101, 99, 100), (100, 101, 99, 100), 100])
        events = {
            'AAA': [{'id': 'a', 'status': 'confirmed', 'direction': 'short',
                     'observed_at': aaa[0].time, 'trigger': 100, 'stop': 102, 'target': 90}],
            'BBB': [{'id': 'b', 'status': 'confirmed', 'direction': 'long',
                     'observed_at': bbb[1].time, 'trigger': 100, 'stop': 98, 'target': 110}],
        }
        res = evaluate_portfolio(
            {'AAA': aaa, 'BBB': bbb}, events_by_symbol=events, initial_capital=10_000,
            risk_budget_pct=0.5, gap_buffer_atr=0, max_position_weight=1, max_gross_exposure=1.5,
            cost_bps=500, allow_fractional_shares=True,
        )
        trades = {trade['symbol']: trade for trade in res['trades']}
        self.assertEqual(set(trades), {'AAA', 'BBB'})
        # Each share costs $5 at entry. Size the short against its own cap
        # and the long against remaining gross capacity net of both fees.
        short_shares = 10_000 / 105
        equity_before_long = 10_000 - 5 * short_shares
        long_shares = (1.5 * equity_before_long - 100 * short_shares) / 107.5
        self.assertAlmostEqual(trades['AAA']['shares'], short_shares)
        self.assertAlmostEqual(trades['BBB']['shares'], long_shares)
        held = res['equity_curve'][2]
        self.assertEqual(held['open_positions'], 2)
        self.assertAlmostEqual(held['gross_exposure'], 100 * (short_shares + long_shares))
        self.assertAlmostEqual(held['net_exposure'], 100 * (long_shares - short_shares))
        self.assertAlmostEqual(held['gross_exposure_pct'], 1.5)
        self.assertAlmostEqual(res['summary']['peak_gross_exposure_pct'], 1.5)
        self.assertAlmostEqual(
            res['summary']['final_equity'], 10_000 + sum(trade['net_pnl'] for trade in trades.values()),
        )
        unlevered = evaluate_portfolio(
            {'AAA': aaa, 'BBB': bbb}, events_by_symbol=events, initial_capital=10_000,
            risk_budget_pct=0.5, gap_buffer_atr=0, max_position_weight=1, max_gross_exposure=1,
            cost_bps=500, allow_fractional_shares=True,
        )
        self.assertEqual([trade['symbol'] for trade in unlevered['trades']], ['AAA'])

    def test_theoretical_vertical_spread_without_chain_and_auto_replay_intraday(self):
        spot, t, r, iv = 140.0, 2.0, 0.04, 0.35
        c100 = bsm_price(spot, 100.0, t, r, iv, 'call')
        long_leg = {
            'strike': 100.0, 'expiry': '2028-01-21', 'spot': spot, 'time_to_expiry': t,
            'bid': c100 - 0.4, 'ask': c100 + 0.4, 'volume': 80,
        }
        rec = evaluate_option_entry(10_000.0, long_leg, chain=None, max_account_fraction=0.25)
        self.assertEqual(rec['action'], 'RECOMMEND_BULL_CALL_SPREAD')
        self.assertTrue(rec['synthetic_short_leg'])
        self.assertLessEqual(rec['account_fraction'], 0.25)

        # Auto run_replay mode (events_by_symbol=None) with intraday bars
        base = datetime(2026, 11, 17, 14, 31, tzinfo=timezone.utc)
        bars_1m = [
            Bar('SOXL', '1', (base + timedelta(minutes=i)).isoformat(), 100, 102 if i % 2 == 0 else 101,
                98 if i % 2 == 0 else 99, 100, 100, 'synthetic')
            for i in range(30)
        ]
        auto_res = evaluate_portfolio({'SOXL': bars_1m}, initial_capital=50_000.0)
        self.assertEqual(auto_res['summary']['symbols'], ['SOXL'])
        self.assertEqual(len(auto_res['equity_curve']), 30)

    def test_portfolio_short_disabled_time_exit_and_bsm_edge_cases(self):
        bars = _daily_bars('QQQ', [
            (100, 101, 99, 100),
            (100, 101, 99, 100),
            (100, 100, 97, 98),
            (98, 99, 97, 98.5),
            (98.5, 99, 98, 98.5),
        ])
        short_ev = [{'id': 's1', 'family': 'double_top', 'status': 'confirmed', 'direction': 'short',
                     'observed_at': bars[1].time, 'trigger': 99.0, 'stop': 102.0, 'target': 90.0}]
        no_short = evaluate_portfolio({'QQQ': bars}, events_by_symbol={'QQQ': short_ev}, allow_short=False)
        self.assertEqual(no_short['trades'], [])
        self.assertTrue(any(r['reason'] == 'short_disabled' for r in no_short['rejected_orders']))

        time_exit_res = evaluate_portfolio(
            {'QQQ': bars}, events_by_symbol={'QQQ': short_ev},
            allow_short=True, max_holding_bars=2, cost_bps=0.0,
        )
        self.assertEqual(time_exit_res['trades'][0]['exit_reason'], 'time_exit')
        self.assertEqual(time_exit_res['trades'][0]['holding_bars'], 2)

        # BSM at expiry (T=0) and block_bootstrap_ci when len(returns) < block_size
        exp_call = bsm_greeks(105.0, 100.0, 0.0, 0.04, 0.30, 'call')
        self.assertAlmostEqual(exp_call['price'], 5.0)
        self.assertAlmostEqual(exp_call['extrinsic_value'], 0.0)
        self.assertEqual(exp_call['delta'], 1.0)
        with self.assertRaises(ValueError):
            implied_volatility(101.0, 100.0, 100.0, 1.0, 0.04, 'call')  # above spot upper bound

        small_ci = block_bootstrap_ci([0.01, -0.005, 0.02], block_size=10, iterations=200, seed=7)
        self.assertEqual(small_ci['effective_block_size'], 3)
        self.assertEqual(walk_forward_slices([1.0]), [])


if __name__ == '__main__':
    unittest.main()
