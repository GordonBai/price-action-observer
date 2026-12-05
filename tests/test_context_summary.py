import copy
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import math
from pathlib import Path
import random
from tempfile import TemporaryDirectory
import unittest

from pa_lens.__main__ import main
from pa_lens.context_summary import summarize_stream
from pa_lens.service import Journal
from pa_lens.timeframes import calendar


def bars(count, timeframe='D'):
    if timeframe == 'D':
        sessions = calendar().sessions_in_range('2026-10-05', '2026-11-17')[:count]
        closes = (calendar().session_close(session) for session in sessions)
    else:
        start = datetime(2026, 10, 5, 20, tzinfo=timezone.utc)
        step = timedelta(minutes=int(timeframe))
        closes = (start + i * step for i in range(count))
    return [
        dict(symbol='XYZ', timeframe=timeframe, time=closed.isoformat(),
             open=100, high=101, low=99, close=100, source='test')
        for closed in closes
    ]


def intraday_session(label, timeframe='5'):
    schedule = calendar()
    opened, closed = schedule.session_open(label), schedule.session_close(label)
    period = timedelta(minutes=int(timeframe))
    return [
        dict(symbol='XYZ', timeframe=timeframe, time=(opened + i * period).isoformat(),
             open=100, high=101, low=99, close=100, source='test')
        for i in range(1, (closed - opened) // period + 1)
    ]


def prior_levels(tape):
    result = summarize_stream(tape, [], {'bars_in_segment': 1})
    return {row['label']: row['price'] for row in result['key_levels']
            if row['label'] in {'PDH', 'PDL', 'PrevDayHi', 'PrevDayLo'}}


def event(id_, bar, family, status='candidate', **fields):
    return dict(id=id_, observed_at=bar['time'].replace('+00:00', 'Z'), family=family,
                status=status, direction='long', explanation='结构观察', **fields)


class StreamSummaryTests(unittest.TestCase):
    def test_double_bottom_target_resolution_uses_confirmation_id(self):
        tape = bars(10)
        candidate = event('root', tape[0], 'double_bottom', anchors={'neckline': 101})
        confirmed = event('confirmation', tape[1], 'double_bottom', 'confirmed',
                          parent_id='root', trigger=102, stop=99, target=104)
        self.assertEqual(
            summarize_stream(tape[:1], [candidate], {})['active_structures']['live_setups'][0]['levels'],
            {'neckline': 101},
        )
        live = summarize_stream(tape[:2], [candidate, confirmed], {})['active_structures']['live_setups']
        self.assertEqual([(row['id'], row['status']) for row in live], [('root', 'confirmed')])
        self.assertEqual(live[0]['levels'], {'neckline': 101, 'trigger': 102, 'stop': 99, 'target': 104})
        for status in ('invalidated', 'reached'):
            with self.subTest(status=status):
                child = event('target', tape[3], 'measured_move', status, parent_id='confirmation')
                events = [candidate, confirmed, child]
                active = summarize_stream(tape[:4], events, {})['active_structures']
                self.assertEqual(active['live_setups'], [])
                resolved, = active['recent_resolved']
                self.assertEqual((resolved['family'], resolved['status'], resolved['target_state']),
                                 ('double_bottom', status, status))
                self.assertEqual(resolved['observed_at'], child['observed_at'])
                self.assertEqual(resolved['levels'], live[0]['levels'])
                self.assertEqual(summarize_stream(tape, events, {})['active_structures']['recent_resolved'], [])

    def test_already_touched_range_breakout_resolves_on_creation(self):
        tape = bars(1)
        breakout = event('break', tape[0], 'range_breakout', 'confirmed',
                         anchors={'high': 101, 'low': 99}, target=103,
                         target_state_at_creation='already_touched')
        active = summarize_stream(tape, [breakout], {})['active_structures']
        self.assertEqual(active['live_setups'], [])
        resolved, = active['recent_resolved']
        self.assertEqual((resolved['status'], resolved['target_state']), ('reached', 'reached'))
        self.assertEqual(resolved['levels'], {'range_high': 101, 'range_low': 99, 'target': 103})

    def test_target_closure_survives_bounded_tapes_journal_rebuild_and_swing_focus(self):
        schedule = calendar()
        sessions = schedule.sessions_in_range('2025-01-01', '2026-11-17')[-330:]
        random_values = random.Random(1)
        tape = []
        for i, session in enumerate(sessions):
            if i < 25:
                opened, close, high, low = 99.95, 100 + (i % 3) * .01, 101, 99
            elif i == 25:
                opened, close, high, low = 101.2, 101.5, 102, 101
            elif i == len(sessions) - 1:
                opened, close, high, low = 102, 102.8, 103.1, 101.8
            else:
                opened, close = (101.1 + random_values.random() * 1.5 for _ in range(2))
                high, low = max(opened, close) + .1, min(opened, close) - .1
            tape.append(dict(symbol='XYZ', timeframe='D', source='test', open=opened, high=high,
                             low=low, close=close, time=schedule.session_close(session).isoformat()))

        def check_closure(summary, focus):
            self.assertEqual(summary['regime']['focus_window_bars'], focus)
            structures = summary['active_structures']
            self.assertFalse(any(row['id'] == parent['id'] for row in structures['live_setups']))
            resolved, = [row for row in structures['recent_resolved'] if row['id'] == parent['id']]
            self.assertEqual((resolved['family'], resolved['status'], resolved['target_state'],
                              resolved['direction'], resolved['observed_at']),
                             ('range_breakout', 'reached', 'reached', parent['direction'], child['observed_at']))
            self.assertEqual(resolved['levels'], {
                'range_high': parent['anchors']['high'], 'range_low': parent['anchors']['low'],
                **{key: parent[key] for key in ('trigger', 'stop', 'target')},
            })

        with TemporaryDirectory() as temp:
            db = Path(temp) / 'journal.db'
            latest = datetime.fromisoformat(tape[-1]['time'])
            with closing(Journal(db)) as journal:
                for i, bar in enumerate(tape):
                    result = journal.ingest(bar)
                    if i == 25:
                        parent, = [row for row in result['events'] if row['family'] == 'range_breakout']
                self.assertEqual(parent['target'], 103)
                child, = [row for row in result['events'] if row.get('parent_id') == parent['id']]
                self.assertEqual((child['family'], child['status']), ('measured_move', 'reached'))
                stream, = journal.snapshot(latest)['streams']
                self.assertEqual((len(stream['bars']), len(stream['events'])), (300, 500))
                self.assertIn(child, stream['events'])
                self.assertNotIn(parent, stream['events'])
                with self.subTest(path='live journal'):
                    check_closure(stream['summary'], 30)

            with closing(Journal(db)) as reopened, self.subTest(path='rebuilt journal'):
                stream, = reopened.snapshot(latest)['streams']
                check_closure(stream['summary'], 30)

            path = Path(temp) / 'daily.jsonl'
            path.write_text('\n'.join(map(json.dumps, tape)))
            out = io.StringIO()
            with self.subTest(path='offline swing with focus override'):
                with redirect_stdout(out):
                    self.assertEqual(main(['swing', '--input', str(path), '--db', str(db),
                                           '--focus-bars', '10', '--output', 'jsonl']), 0)
                summary = json.loads(out.getvalue())['summary']
                check_closure(summary, 10)
                self.assertEqual(summary['native_summary']['status'], 'NOT_REQUESTED')

    def test_final_flag_fanout_preserves_one_episode(self):
        tape = bars(3)
        stages = ('late_consolidation', 'continuation_breakout', 'breakout_failed')
        events = [
            event(str(i), bar, 'final_flag_development', anchors={'stage': stage, 'high': 101, 'low': 99},
                  **({'parent_id': '0'} if i else {}))
            for i, (bar, stage) in enumerate(zip(tape, stages))
        ]
        final, = summarize_stream(tape, events, {})['active_structures']['live_setups']
        self.assertEqual((final['id'], final['status'], final['stage']), ('0', 'candidate', 'breakout_failed'))
        self.assertEqual(final['levels'], {'range_high': 101, 'range_low': 99})

    def test_matching_failed_breakout_retires_only_its_original_observation(self):
        tape = bars(7)
        frozen = dict(breakout_time=tape[2]['time'], range_high=101, range_low=99, level=101)
        unrelated_time = event('earlier', tape[1], 'breakout_observation', 'confirmed',
                               anchors=dict(frozen, breakout_time=tape[1]['time']))
        original = event('original', tape[2], 'breakout_observation', 'confirmed', anchors=frozen)
        unrelated_range = event('other-range', tape[2], 'breakout_observation', 'confirmed',
                                anchors=dict(frozen, range_low=98))
        unrelated_direction = dict(event('other-direction', tape[2], 'breakout_observation', 'confirmed',
                                         anchors=frozen), direction='short')
        failure = event('failure', tape[4], 'failed_breakout', 'confirmed', anchors=dict(frozen, tested=True))
        unlinked_failure = event('unlinked', tape[6], 'failed_breakout', 'confirmed', anchors={})
        events = [unrelated_time, original, unrelated_range, unrelated_direction, failure, unlinked_failure]
        before = summarize_stream(tape[:4], events, {})['active_structures']
        self.assertIn('original', {row['id'] for row in before['live_setups']})
        after = summarize_stream(tape, events, {})['active_structures']
        self.assertEqual({(row['id'], row['status']) for row in after['live_setups']},
                         {(row['id'], 'confirmed') for row in events if row is not original})
        retired, = after['recent_resolved']
        self.assertEqual((retired['id'], retired['status'], retired['observed_at']),
                         ('original', 'invalidated', failure['observed_at']))

    def test_mtr_retest_and_attempts_are_observed_in_the_focus_window(self):
        tape = bars(4)
        events = [
            event('mtr', tape[0], 'mtr_development', anchors={'stage': 'trend_line_broken', 'line_value': 103}),
            event('test', tape[2], 'trend_line_retest', 'observed', parent_id='mtr', anchors={'line_value': 102}),
            event('attempt', tape[3], 'high_attempt', 'observed', attempt_label='H2',
                  anchors={'signal_bar_extreme': 101}),
        ]
        attempt, retest = summarize_stream(tape, events, {}, focus_bars=2)['active_structures']['live_setups']
        self.assertEqual((attempt['stage'], attempt['levels']), ('H2', {'signal_bar_extreme': 101}))
        self.assertEqual((retest['id'], retest['family'], retest['status'], retest['stage']),
                         ('mtr', 'mtr_development', 'observed', 'trend_line_retest'))
        self.assertEqual(retest['levels'], {'line_value': 102})

    def test_key_levels_and_reference_atr(self):
        tape = bars(22)
        tape[-5].update(high=108, low=94)
        tape[-2].update(high=110, low=92)
        setup = event('db', tape[-1], 'double_bottom', 'confirmed', anchors={'neckline': 103},
                      trigger=104, stop=95, target=109)
        duplicate = dict(setup, id='db2', target=109.00001)
        available = 'AVAILABLE_SOURCE_UNKNOWN'
        native = {
            'status': 'PARTIAL_NATIVE_CONTEXT',
            'ema20': dict(status=available, value='99.25', relation='above', distance='0.75', atr_multiple='0.38'),
            'atr14': dict(status=available, value='2'),
            'pivot_points': dict(status=available, value='100', values={'pivot': '100', 'r1': '105', 's1': '95'}),
        }
        result = summarize_stream(tape, [setup, duplicate], {
            'context': 'range_or_transition', 'total_bars': 500,
            'local_indicators': {'atr_engine': {'value': 1}},
        }, native)
        levels = result['key_levels']
        self.assertEqual([row['price'] for row in levels], sorted((row['price'] for row in levels), reverse=True))
        prices = {row['label']: row['price'] for row in levels}
        self.assertEqual(prices, {'SwHi': 108, 'SwLo': 94, 'PrevDayHi': 110, 'PrevDayLo': 92,
                                 '20B Hi': 110, '20B Lo': 92, 'Neckline': 103, 'Trig': 104,
                                 'Stop': 95, 'MM': 109.00001, 'EMA20': 99.25, 'Pivot P': 100, 'R1': 105, 'S1': 95})
        self.assertEqual(len(levels), len(prices))
        self.assertTrue(all(math.isfinite(row['distance']) and math.isfinite(row['atr_multiple']) for row in levels))
        self.assertEqual(next(row['atr_multiple'] for row in levels if row['label'] == 'EMA20'), .38)
        regime = result['regime']
        self.assertEqual((regime['bars_total'], regime['reference_atr'], regime['atr_origin']),
                         (500, 2, 'robinhood_native_atr14'))
        self.assertEqual([row['key'] for row in result['native_summary']['items']], ['ema20', 'atr14', 'pivot_points'])

    def test_segment_reset_clears_old_structures_and_technical_windows(self):
        tape = bars(22, '1')
        tape[-4].update(high=106, low=90)
        tape[-2]['time'] = '2026-10-06T13:31:00+00:00'
        tape[-1]['time'] = '2026-10-06T13:32:00+00:00'
        tape[-2]['close'] = 99
        events = [event('old', tape[-3], 'double_top'), event('new', tape[-2], 'double_bottom')]
        result = summarize_stream(tape, events, {'bars_in_segment': 2, 'context': 'warmup'})
        self.assertEqual(result['regime']['efficiency_20'], 1)
        self.assertEqual(result['regime']['focus_window_bars'], 22)
        self.assertEqual([row['id'] for row in result['active_structures']['live_setups']], ['new'])
        self.assertEqual(result['key_levels'], [])

    def test_intraday_prior_levels_require_the_actual_complete_regular_session(self):
        friday = intraday_session('2026-11-13')
        friday[0].update(high=110, low=90)
        premarket = dict(friday[0], time='2026-11-13T14:30:00Z', high=120, low=80)
        afterhours = dict(friday[-1], time='2026-11-13T21:05:00Z', high=115, low=85)
        monday = intraday_session('2026-11-16')[:1]
        tuesday = intraday_session('2026-11-17')[:1]
        with self.subTest(label='regular prices exclude extended hours'):
            self.assertEqual(prior_levels([premarket, *friday, afterhours, *monday]), {'PDH': 110, 'PDL': 90})
        for label, prior, current in (
            ('missing session', friday, tuesday),
            ('truncated head', friday[1:], monday),
            ('truncated tail', friday[:-1], monday),
            ('missing internal bar', friday[:12] + friday[13:], monday),
        ):
            with self.subTest(label=label):
                self.assertEqual(prior_levels(prior + current), {})

    def test_intraday_early_close_and_holiday_use_the_exchange_calendar(self):
        prior = intraday_session('2025-07-03', '1')
        current = intraday_session('2025-07-07', '1')[:1]
        prior[6].update(high=113, low=88)
        self.assertEqual(len(prior), 210)
        self.assertEqual(prior_levels(prior + current), {'PDH': 113, 'PDL': 88})

    def test_daily_prior_levels_require_adjacent_sessions_with_legacy_timestamps(self):
        friday, monday, tuesday = bars(3)
        friday.update(time='2026-11-14T00:00:00Z', high=107, low=96)
        monday.update(time='2026-11-16T21:00:00Z')
        tuesday.update(time='2026-11-18T00:00:00Z')
        self.assertEqual(prior_levels([friday, monday]), {'PrevDayHi': 107, 'PrevDayLo': 96})
        self.assertEqual(prior_levels([friday, tuesday]), {})

    def test_manual_intraday_tape_outside_calendar_still_projects(self):
        for previous, current in (
            ('1999-11-12T21:00:00Z', '1999-11-15T14:31:00Z'),
            ('1500-11-12T21:00:00Z', '1500-11-15T14:31:00Z'),
            ('2026-11-13T21:00:00Z', '2026-11-15T14:31:00Z'),
        ):
            with self.subTest(current=current):
                tape = bars(2, '1')
                tape[0]['time'], tape[1]['time'] = previous, current
                self.assertEqual(prior_levels(tape), {})

    def test_prefix_is_deterministic_and_inputs_are_detached(self):
        tape = bars(5)
        events = [event('candidate', tape[1], 'opening_reversal', anchors={'opening_range': {'high': 101}}),
                  event('invalid', tape[3], 'opening_reversal', 'invalidated', parent_id='candidate')]
        native = {'status': 'UNAVAILABLE', 'ema20': {'status': 'UNAVAILABLE', 'reason': 'absent'}}
        before = copy.deepcopy((tape, events, native))
        state = {'local_indicators': {'atr_engine': {'value': 2}}}
        prefix = summarize_stream(tape[:3], events[:1], state, native)
        self.assertEqual(prefix, summarize_stream(tape[:3], events, state, native))
        self.assertIsNone(prefix['htf_alignment'])
        self.assertEqual(prefix['regime']['atr_origin'], 'local_engine_atr15')
        json.dumps(prefix, allow_nan=False)
        prefix['active_structures']['live_setups'][0]['levels']['range_high'] = -1
        prefix['native_summary']['items'][0]['reason'] = ''
        self.assertEqual((tape, events, native), before)

    def test_journal_snapshot_attaches_summary_to_every_stream(self):
        with closing(Journal(':memory:')) as journal:
            bar, = bars(1, '1')
            journal.ingest(bar)
            journal.ingest(dict(bar, symbol='ABC'))
            snapshot = journal.snapshot(datetime.fromisoformat(bar['time']))
        self.assertEqual(len(snapshot['streams']), 2)
        for stream in snapshot['streams']:
            self.assertEqual(stream['summary']['regime']['bars_total'], 1)
            self.assertEqual(stream['summary']['regime']['context'], stream['state']['context'])
            self.assertEqual(stream['summary']['native_summary']['status'], stream['native_interpretation']['status'])

    def test_copilot_rr_blocking_levels_quote_feasibility_and_decision_brief(self):
        tape = bars(22)
        tape[-5].update(high=108.0, low=94.0)
        tape[-2].update(high=110.0, low=92.0)
        tape[-1].update(open=102.0, high=103.99, low=102.0, close=103.5, volume=2000)
        for b in tape[:-1]:
            b['volume'] = 1000
        # Confirmed double bottom with negative ex-ante R:R (risk=9, reward=5 => planned_rr=0.556)
        # while breakout_bar_stop=101.99 gives breakout_bar_rr=2.488; R1=105 blocks path (dist=1, risk=9 => headroom_r=0.111 < 1)
        setup = event(
            'db', tape[-1], 'double_bottom', 'confirmed',
            anchors={'neckline': 103.0}, trigger=104.0, stop=95.0, target=109.0,
            early_entry_scenario={'trigger': 101.0, 'stop': 95.0, 'target_neckline': 103.0, 'target_mm': 109.0, 'rr_mm': 1.333},
            pro_evidence=['Double bottom held higher low'], con_evidence=['Overhead resistance near R1'],
        )
        available = 'AVAILABLE_SOURCE_UNKNOWN'
        native = {
            'status': available,
            'ema20': dict(status=available, value='99.25', relation='above', distance='4.25', atr_multiple='2.12'),
            'atr14': dict(status=available, value='2.0'),
            'pivot_points': dict(status=available, value='100', values={'pivot': '100', 'r1': '105', 's1': '95'}),
        }
        htf_bars = bars(6, 'D')
        for idx, b in enumerate(htf_bars):
            b.update(time=f'2026-10-{5 + idx:02d}T21:00:00Z', open=95 + idx, high=97 + idx, low=94 + idx, close=96.5 + idx)
        htf_stream = {
            'timeframe': 'D',
            'source': 'robinhood:day:regular:split',
            'freshness': 'RECENT',
            'readiness': 'READY_FOR_RESEARCH',
            'bars': htf_bars,
            'state': {
                'context': 'trend_up',
                'market_cycle': {'phase': 'strong_trend_up', 'always_in_lean': 'bull'},
                'local_indicators': {'ema20': {'value': 98.0, 'ready': True}},
            },
        }
        state = {
            'context': 'trend_up',
            'total_bars': 22,
            'local_indicators': {'atr_engine': {'value': 2.0}},
            'market_cycle': {
                'phase': 'broad_channel_up',
                'always_in_lean': 'bull',
                'range_location_pct': 0.64,
                'volatility_regime': 'NORMAL',
                'rvol_20': 2.0,
                'overnight_gap_atr': 0.4,
            },
        }
        # Spread = 1.0 over target distance 5.0 -> 20% > 15% => cost_warning=True
        quote = {'XYZ': {'bid': 103.0, 'ask': 104.0, 'mid': 103.5, 'spread': 1.0, 'spread_bps': 96.62}}
        edge_summary = {
            'schema': 'pa-lens/conditional-edge-v1',
            'groups': [{
                'family': 'double_bottom', 'status': 'confirmed', 'direction': 'long',
                'context': 'trend_up', 'volatility_regime': 'NORMAL',
                'n': 14, 'mfe_atr_p50': 1.8, 'mae_atr_p50': 0.7,
                'target_before_stop_rate': 0.57, 'low_sample_warning': False,
            }],
        }
        summary = summarize_stream(
            tape, [setup], state, native,
            htf_stream=htf_stream, quote_telemetry=quote, edge_baseline=edge_summary,
        )
        htf = summary['htf_alignment']
        self.assertEqual(htf['alignment'], 'ALIGNED')
        self.assertEqual(htf['htf_ema20_relation'], 'above')
        self.assertEqual(htf['htf_timeframe'], 'D')
        self.assertTrue(htf['htf_levels_near_price'])

        live, = summary['active_structures']['live_setups']
        self.assertAlmostEqual(live['planned_rr'], 5.0 / 9.0, places=3)
        self.assertAlmostEqual(live['current_close_rr'], 5.5 / 8.5, places=3)
        self.assertEqual(live['early_rr'], 1.333)
        self.assertAlmostEqual(live['breakout_bar_rr'], (109.0 - 104.0) / (104.0 - 101.99), places=2)
        self.assertEqual(live['rr_warning'], 'NEGATIVE_EX_ANTE_RR')
        self.assertTrue(live['path_blocked'])
        self.assertEqual(live['blocking_levels'][0]['label'], 'R1')
        self.assertAlmostEqual(live['headroom_r'], 1.0 / 9.0, places=3)
        self.assertTrue(live['quote_feasibility']['cost_warning'])
        self.assertAlmostEqual(live['quote_feasibility']['spread_to_target_ratio'], 0.2, places=3)
        self.assertEqual(live['empirical_baseline']['n'], 14)
        self.assertIsNone(live['empirical_baseline']['probability'])

        brief = summary['decision_brief']
        self.assertEqual(brief['stance'], 'WAIT_NO_EDGE')
        self.assertEqual(brief['order_environment'], 'STOP_ORDER_FAVORED')
        self.assertEqual(brief['market_cycle_read']['volatility_regime'], 'NORMAL')
        self.assertEqual(brief['market_cycle_read']['rvol_20'], 2.0)
        self.assertEqual(brief['market_cycle_read']['overnight_gap_atr'], 0.4)
        self.assertIsNone(brief['probability'])
        self.assertTrue(brief['pro_reasons'])
        self.assertTrue(brief['con_reasons'])
        self.assertTrue(any('IF ' in step and 'THEN ' in step for step in brief['invalidation_playbook']))

        # Verify prefix invariance & no input mutation even with HTF + edge_baseline
        snap2 = summarize_stream(
            tape, [setup, event('future', dict(tape[-1], time='2026-12-01T21:00:00Z'), 'double_top')],
            state, native, htf_stream=htf_stream, quote_telemetry=quote, edge_baseline=edge_summary,
        )
        self.assertEqual(summary, snap2)
        json.dumps(summary, allow_nan=False)

    def test_invalid_geometry_is_retained_but_does_not_count_as_viable(self):
        for direction, trigger, stop, target, expected in (
            ('short', 29.81, 108.61, -27.42, 0),
            ('short', 29.81, 30.81, 26.81, 1),
            ('long', 29.81, 28.81, 32.81, 1),
        ):
            with self.subTest(direction=direction, target=target):
                tape = bars(22)
                sign = 1 if direction == 'long' else -1
                for idx, bar in enumerate(tape):
                    close = trigger - sign * (22 - idx) * 0.25
                    bar.update(open=close, high=close + 0.1, low=close - 0.1, close=close)
                setup = event('setup', tape[-1], 'double_bottom' if sign > 0 else 'double_top',
                              'confirmed', trigger=trigger, stop=stop, target=target)
                setup['direction'] = direction
                state = dict(context='trend_up' if sign > 0 else 'trend_down', total_bars=22)
                summary = summarize_stream(tape, [setup], state)
                live, = summary['active_structures']['live_setups']
                self.assertEqual(live['levels']['target'], target)
                brief = summary['decision_brief']
                self.assertEqual(brief['stance'], 'CANDIDATE_WATCH' if expected else 'WAIT_NO_EDGE')
                self.assertEqual(brief['viable_setup_count'], expected)
                if not expected:
                    self.assertTrue(any('invalid_geometry' in reason for reason in brief['con_reasons']))

    def test_inherited_early_levels_cannot_complete_the_confirmed_plan(self):
        tape = bars(22)
        for idx, bar in enumerate(tape):
            close = 98 - (21 - idx) * 0.2
            bar.update(open=close, high=close + 0.1, low=close - 0.1, close=close)
        state = dict(context='trend_up', total_bars=22)
        quote = {'spread': 0.05, 'spread_bps': 5}
        early = event('early', tape[-2], 'double_bottom', early_entry_scenario={
            'trigger': 100, 'stop': 95, 'target_mm': 115,
        })
        candidate = summarize_stream(tape, [early], state, quote_telemetry=quote)['decision_brief']
        self.assertEqual(candidate['viable_setup_count'], 1)
        self.assertEqual(candidate['setups_evaluated'][0]['quote_feasibility']['target_distance'], 15)
        self.assertIn('structural stop 95', candidate['invalidation_playbook'][0])

        for levels, reason in (
            ({'stop': 110}, 'missing_levels'),
            ({'stop': float('nan'), 'target': 120}, 'invalid_geometry'),
            ({'stop': 96, 'target': float('inf')}, 'invalid_geometry'),
        ):
            with self.subTest(levels=levels):
                confirmed = event('confirmed', tape[-1], 'double_bottom', 'confirmed',
                                  parent_id='early', trigger=100, **levels)
                summary = summarize_stream(tape, [early, confirmed], state, quote_telemetry=quote)
                live, = summary['active_structures']['live_setups']
                self.assertEqual(live['early_entry_scenario'], early['early_entry_scenario'])
                self.assertEqual(live['geometry_reason'], reason)
                self.assertIsNone(live['quote_feasibility']['target_distance'])
                brief = summary['decision_brief']
                self.assertEqual(brief['viable_setup_count'], 0)
                self.assertFalse(any('structural stop' in step for step in brief['invalidation_playbook']))
                json.dumps(summary, allow_nan=False)

        confirmed = event('confirmed', tape[-1], 'double_bottom', 'confirmed',
                          parent_id='early', trigger=100, stop=96, target=120)
        brief = summarize_stream(tape, [early, confirmed], state, quote_telemetry=quote)['decision_brief']
        self.assertEqual(brief['viable_setup_count'], 1)
        self.assertEqual(brief['setups_evaluated'][0]['quote_feasibility']['target_distance'], 20)
        self.assertIn('structural stop 96', brief['invalidation_playbook'][0])

    def test_copilot_candidate_watch_short_unblocked_and_chop_avoidance(self):
        tape = bars(22)
        for idx, b in enumerate(tape):
            b.update(open=120.0 - idx * 0.5, high=120.5 - idx * 0.5, low=119.5 - idx * 0.5, close=119.7 - idx * 0.5)
        # Clear unblocked short setup with good R:R (risk=2, reward=6 => 3.0R), tight quote spread, aligned bear HTF
        short_setup = event(
            'dt', tape[-1], 'double_top', 'confirmed',
            anchors={'neckline': 108.0}, trigger=107.0, stop=109.0, target=101.0,
        )
        short_setup['direction'] = 'short'
        htf = {
            'timeframe': '60', 'source': 'test', 'freshness': 'RECENT', 'readiness': 'READY_FOR_RESEARCH',
            'bars': [dict(tape[0], high=130.0, low=115.0, close=118.0)],
            'state': {'context': 'trend_down', 'local_indicators': {'ema20': {'value': 125.0, 'ready': True}}},
        }
        state = {'context': 'trend_down', 'total_bars': 22, 'local_indicators': {'atr_engine': {'value': 1.0}}}
        tight_quote = {'XYZ': {'bid': 106.99, 'ask': 107.01, 'mid': 107.0, 'spread': 0.02, 'spread_bps': 1.87}}
        summary = summarize_stream(tape, [short_setup], state, htf_stream=htf, quote_telemetry=tight_quote)
        live, = summary['active_structures']['live_setups']
        self.assertEqual(live['planned_rr'], 3.0)
        self.assertFalse(live['path_blocked'])
        self.assertFalse(live['quote_feasibility']['cost_warning'])
        self.assertEqual(live['htf_alignment'], 'ALIGNED')
        self.assertEqual(summary['decision_brief']['stance'], 'CANDIDATE_WATCH')
        self.assertEqual(summary['decision_brief']['order_environment'], 'STOP_ORDER_FAVORED')

        # Barbwire / tight range forces AVOID_CHOP + WAIT_NO_EDGE even with a setup
        bw = event('bw', tape[-1], 'barbwire', 'candidate')
        bw['direction'] = 'neutral'
        chop_summary = summarize_stream(
            tape, [short_setup, bw], {'context': 'range_or_transition', 'total_bars': 22},
            htf_stream=htf, quote_telemetry=tight_quote,
        )
        self.assertEqual(chop_summary['decision_brief']['order_environment'], 'AVOID_CHOP')
        self.assertEqual(chop_summary['decision_brief']['stance'], 'WAIT_NO_EDGE')

        # Counter-HTF scenario when local is bull and HTF is bear
        bull_setup = event('db', tape[-1], 'double_bottom', 'confirmed', trigger=110.0, stop=108.0, target=116.0)
        counter = summarize_stream(tape, [bull_setup], {'context': 'trend_up', 'total_bars': 22}, htf_stream=htf)
        self.assertEqual(counter['htf_alignment']['alignment'], 'COUNTER_HTF')
        self.assertEqual(counter['decision_brief']['stance'], 'WAIT_NO_EDGE')

        # Warmup -> OBSERVATION_ONLY
        warmup = summarize_stream(tape[:2], [], {'context': 'warmup', 'bars_in_segment': 2})
        self.assertEqual(warmup['decision_brief']['stance'], 'OBSERVATION_ONLY')

    def test_explicit_main_readiness_limits_stance_and_preserves_setups(self):
        tape = bars(24)
        setup = event('db', tape[-1], 'double_bottom', 'confirmed', trigger=102, stop=100, target=108)
        state = {'context': 'trend_up'}
        legacy = summarize_stream(tape, [setup], state)
        healthy = summarize_stream(tape, [setup], state, stream_readiness='READY_FOR_RESEARCH')
        self.assertEqual(healthy, legacy)
        self.assertEqual(healthy['decision_brief']['stance'], 'CANDIDATE_WATCH')
        for readiness in ('STALE', 'FUTURE', 'WARMUP', 'TRANSPORT_ERROR', 'DATA_REVIEW_REQUIRED',
                          'DATA_QUALITY_UNKNOWN', 'PARTIAL_DATA', 'NO_USABLE_BARS', 'NOT_READY'):
            with self.subTest(readiness=readiness):
                limited = summarize_stream(tape, [setup], state, stream_readiness=readiness)
                self.assertEqual(limited['decision_brief']['stance'], 'OBSERVATION_ONLY')
                self.assertIn(readiness, limited['decision_brief']['con_reasons'][0])
                self.assertEqual(limited['active_structures'], healthy['active_structures'])
                self.assertEqual(limited['decision_brief']['setups_evaluated'],
                                 healthy['decision_brief']['setups_evaluated'])

    def test_htf_limitations_exclude_direction_ema_and_level_evidence(self):
        tape = bars(24)
        long = event('db', tape[-1], 'double_bottom', 'confirmed', trigger=102, stop=100, target=108)
        short = event('dt', tape[-1], 'double_top', 'confirmed', trigger=98, stop=100, target=92)
        short['direction'] = 'short'
        state = {'context': 'trend_up'}
        higher = {
            'timeframe': 'D', 'source': 'test', 'freshness': 'RECENT',
            'readiness': 'READY_FOR_RESEARCH', 'ready': True,
            'data_quality': {'status': 'NO_QUARANTINED_OBSERVATIONS', 'quarantined_count': 0},
            'bars': [dict(tape[0], high=103)],
            'state': {'context': 'trend_down', 'market_cycle': {'always_in_lean': 'bear'},
                      'local_indicators': {'ema20': {'value': 103.5}}},
        }
        healthy = summarize_stream(tape, [long, short], state, htf_stream=higher)
        evaluated = {row['id']: row for row in healthy['decision_brief']['setups_evaluated']}
        self.assertEqual(evaluated['db']['htf_alignment'], 'COUNTER_HTF')
        self.assertEqual(evaluated['dt']['htf_alignment'], 'ALIGNED')
        self.assertTrue(evaluated['db']['path_blocked'])
        self.assertEqual(evaluated['db']['blocking_levels'][0]['source'], 'htf')
        self.assertEqual(healthy['htf_alignment']['htf_ema20_value'], 103.5)
        unrestricted = summarize_stream(tape, [long, short], state)
        for changes, reason in (
            ({'freshness': 'STALE'}, 'STALE'),
            ({'freshness': 'FUTURE'}, 'FUTURE'),
            ({'readiness': 'DATA_REVIEW_REQUIRED'}, 'DATA_REVIEW_REQUIRED'),
            ({'readiness': 'TRANSPORT_ERROR'}, 'TRANSPORT_ERROR'),
            ({'readiness': 'PARTIAL_DATA'}, 'PARTIAL_DATA'),
            ({'readiness': 'WARMUP'}, 'WARMUP'),
            ({'ready': False}, 'NOT_READY'),
            ({'data_quality': {'quarantined_count': 1}}, 'DATA_REVIEW_REQUIRED'),
            ({'data_quality_flags': ['DATA_QUALITY_UNKNOWN']}, 'DATA_QUALITY_UNKNOWN'),
            ({'data_quality': {'acquisition_status': 'NO_USABLE_BARS'}}, 'NO_USABLE_BARS'),
            ({'state': dict(higher['state'], data_quality='DATA_QUALITY_UNKNOWN')}, 'DATA_QUALITY_UNKNOWN'),
        ):
            with self.subTest(changes=changes):
                limited = summarize_stream(tape, [long, short], state, htf_stream={**higher, **changes})
                htf = limited['htf_alignment']
                self.assertEqual(htf['alignment'], 'UNAVAILABLE')
                self.assertEqual(htf['htf_market_cycle'], {})
                self.assertNotEqual(htf['htf_context'], 'trend_down')
                self.assertIsNone(htf['htf_ema20_value'])
                self.assertEqual(htf['htf_levels_near_price'], [])
                self.assertEqual(limited['key_levels'], unrestricted['key_levels'])
                brief = limited['decision_brief']
                self.assertEqual(brief['stance'], 'CANDIDATE_WATCH')
                self.assertEqual(brief['setups_evaluated'], unrestricted['decision_brief']['setups_evaluated'])
                self.assertTrue(any(reason in item for item in brief['con_reasons']))
                self.assertFalse(any('HTF' in item for item in brief['pro_reasons'] + brief['invalidation_playbook']))

    def test_brief_baseline_rate_is_conditioned_on_resolved_post_trigger_paths(self):
        tape = bars(24)
        setup = event('db', tape[-1], 'double_bottom', 'confirmed', trigger=102, stop=100, target=108)
        state = {'context': 'trend_up'}
        baseline = {'n': 20, 'target_before_stop_rate': 0.9}
        for fields, bucket, expected in (
            ({}, 'pro_reasons', 'legacy barrier rate=90.0%'),
            ({'trigger_path_resolved_n': 12, 'triggered_target_before_stop_rate': 0.25},
             'pro_reasons', '12 resolved post-trigger paths, target before stop among those paths=25.0%'),
            ({'trigger_path_resolved_n': 4, 'triggered_target_before_stop_rate': 0.25,
              'trigger_path_low_sample_warning': True},
             'con_reasons', '4 resolved post-trigger paths, target before stop among those paths=25.0%'),
            ({'trigger_path_resolved_n': 0, 'triggered_target_before_stop_rate': None},
             'con_reasons', '0 resolved post-trigger paths, probability=None'),
        ):
            with self.subTest(fields=fields):
                summary = summarize_stream(tape, [setup], state, edge_baseline={**baseline, **fields})
                brief = summary['decision_brief']
                reason, = [item for item in brief[bucket] if 'post-hoc baseline' in item]
                self.assertIn(expected, reason)
                if fields:
                    self.assertNotIn('90.0%', reason)
                if bucket == 'con_reasons':
                    self.assertFalse(any('post-hoc baseline' in item for item in brief['pro_reasons']))

    def test_later_htf_snapshot_cannot_change_prefix_levels_or_direction(self):
        from pa_lens.core import Bar, Engine

        tape = bars(24)
        higher = bars(25)
        for i, bar in enumerate(higher):
            bar.update(open=90+i, high=92+i, low=89+i, close=91+i)
        engine = Engine()
        for bar in higher[:-1]:
            engine.update(Bar.from_dict(bar))
        prefix = {'timeframe': 'D', 'source': 'test', 'bars': higher[:-1], 'state': engine.snapshot()}
        local = {'context': 'trend_up'}
        expected = summarize_stream(tape, [], local, htf_stream=prefix)['htf_alignment']
        later = dict(prefix, bars=higher, state={'context': 'trend_down'},
                     native_interpretation={'ema20': {'status': 'AVAILABLE_SOURCE_UNKNOWN', 'value': 900}},
                     key_levels=[{'label': 'future pivot', 'price': 100}])
        actual = summarize_stream(tape, [], local, htf_stream=later)['htf_alignment']
        for key in ('alignment', 'htf_context', 'htf_ema20_value', 'htf_levels_near_price'):
            self.assertEqual(actual[key], expected[key], key)
        self.assertEqual(actual['alignment'], 'ALIGNED')
        for flags in ({'freshness': 'FUTURE'}, {'readiness': 'DATA_REVIEW_REQUIRED'},
                      {'data_quality': {'acquisition_status': 'PARTIAL_DATA'}}):
            with self.subTest(flags=flags):
                restricted = summarize_stream(tape, [], local, htf_stream={**later, **flags})
                htf = restricted['htf_alignment']
                self.assertEqual(htf['alignment'], 'UNAVAILABLE')
                self.assertIsNone(htf['htf_ema20_value'])
                self.assertEqual(htf['htf_levels_near_price'], [])
                self.assertFalse(any(row['source'] == 'htf' for row in restricted['key_levels']))
        state_only = dict(prefix, bars=[], state={'context': 'trend_down', 'last_bar': higher[-1]})
        stale = summarize_stream(tape, [], local, htf_stream=state_only)['htf_alignment']
        self.assertEqual(stale['alignment'], 'UNAVAILABLE')
        self.assertIsNone(stale['htf_ema20_value'])


    def test_copilot_engine_extensions_context_aggregates_and_causal_htf(self):
        tape = bars(22)
        spike = event(
            'sc', tape[-1], 'spike_and_channel', 'candidate',
            pro_evidence=['Spike advanced > 2.5 ATR'],
            con_evidence=['Channel slope slowed with overlapping pullbacks'],
            order_environment='LIMIT_BLSH_FAVORED',
        )
        disappoint = event('dis', tape[-1], 'disappointment_follow_through', 'observed')
        future_htf = {
            'timeframe': 'D',
            'source': 'robinhood:day:regular:split',
            'freshness': 'RECENT',
            'readiness': 'READY_FOR_RESEARCH',
            'bars': [dict(tape[-1], time='2026-12-30T21:00:00Z')],
            'state': {'context': 'trend_up', 'market_cycle': {'phase': 'strong_trend_up', 'always_in_lean': 'bull'}},
        }
        edge_summary = {
            'schema': 'pa-lens/conditional-edge-v1',
            'groups': [{
                'family': 'spike_and_channel', 'status': 'candidate', 'direction': 'long',
                'context': 'trend_up', 'volatility_regime': 'COMPRESSED', 'n': 3,
                'mfe_atr_p50': 1.1, 'mae_atr_p50': 0.5, 'target_before_stop_rate': 0.5,
                'low_sample_warning': True,
            }],
            'context_aggregates': [{
                'family': 'spike_and_channel', 'status': 'candidate', 'direction': 'long',
                'context': 'trend_up', 'volatility_regime': 'ALL', 'n': 15,
                'mfe_atr_p50': 1.5, 'mae_atr_p50': 0.6, 'target_before_stop_rate': 0.6,
                'low_sample_warning': False,
            }],
        }
        state = {
            'context': 'trend_up',
            'total_bars': 22,
            'market_cycle': {'phase': 'broad_channel_up', 'volatility_regime': 'NORMAL', 'order_environment': 'LIMIT_BLSH_FAVORED'},
        }
        summary = summarize_stream(tape, [spike, disappoint], state, htf_stream=future_htf, edge_baseline=edge_summary)
        self.assertEqual(summary['htf_alignment']['alignment'], 'UNAVAILABLE')
        self.assertEqual(summary['htf_alignment']['htf_context'], 'warmup')
        live, = summary['active_structures']['live_setups']
        self.assertEqual(live['family'], 'spike_and_channel')
        self.assertEqual(live['empirical_baseline']['n'], 15)
        self.assertIsNone(live['empirical_baseline']['probability'])
        brief = summary['decision_brief']
        self.assertEqual(brief['order_environment'], 'LIMIT_BLSH_FAVORED')
        self.assertTrue(any('disappointment' in item.lower() for item in brief['con_reasons']))
