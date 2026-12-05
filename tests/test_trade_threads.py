import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from pa_lens.trade_threads import (append_thread_event, import_thread_events, price_basis_status,
                                   thread_at, threads_at)


OPEN = '2026-11-27T17:00:00Z'
FRIDAY = '2026-12-04T15:10:00Z'
BASIS = {'adjustment': 'none', 'version': 'synthetic-googl-pre-split'}


def plan(stop='95'):
    return {
        'thesis': '日线守住突破区就继续持有',
        'holding_horizon': 'weeks', 'decision_tf': '1D', 'observe_tf': '4h',
        'price_basis': BASIS,
        'hard_stop': {
            'id': 'protection', 'level_usd': stop, 'comparator': 'lte',
            'clock': {'kind': 'bar_close', 'timeframe': '5m'},
        },
    }


def event(operation_id, thread_id='A', kind='opened', at=OPEN, recorded=None, **values):
    return {
        'operation_id': operation_id, 'thread_id': thread_id, 'symbol': 'GOOGL',
        'source': 'synthetic_manual', 'mode': 'synthetic', 'type': kind,
        'effective_at': at, 'recorded_at': recorded or at, **values,
    }


def fill(fill_id, thread_id, at, side, shares, price, *, allocations=None, operation_id=None, **values):
    return event(
        operation_id or fill_id, thread_id, 'fill', at, fill_id=fill_id, side=side,
        shares=shares, price_usd=price, price_basis=BASIS, **values,
        allocations=allocations or [{'thread_id': thread_id, 'shares': shares}],
    )


class TradeThreadTests(unittest.TestCase):
    def setUp(self):
        self.conn = self.enterContext(closing(sqlite3.connect(':memory:')))
        append_thread_event(self.conn, event('open-a', plan=plan()), expected_revision=0)

    def state(self, thread_id='A', as_of=FRIDAY):
        return thread_at(self.conn, thread_id, as_of=as_of)

    def test_same_symbol_disjoint_allocations(self):
        append_thread_event(self.conn, event('open-b', 'B', at='2026-12-04T14:30:00Z',
                                             plan=plan()), expected_revision=0)
        append_thread_event(self.conn, fill('buy-a', 'A', OPEN, 'buy', 100, 100),
                            expected_revision=1)
        intraday_buy = fill('buy-b', 'B', '2026-12-04T15:02:00Z', 'buy', 20, '102.25')
        self.assertEqual(append_thread_event(self.conn, intraday_buy, expected_revision=1), 2)
        self.assertEqual((self.state()['allocated_shares'], self.state('B')['allocated_shares']),
                         (100, 20))
        self.assertEqual(append_thread_event(self.conn, intraday_buy, expected_revision=1), 2)
        resend = {**intraday_buy, 'operation_id': 'new-copy-of-buy-b'}
        self.assertEqual(append_thread_event(self.conn, resend, expected_revision=1), 2)
        with self.assertRaisesRegex(ValueError, 'fill ID'):
            append_thread_event(self.conn, {**intraday_buy, 'operation_id': 'conflict',
                                            'price_usd': 104}, expected_revision=2)
        with self.assertRaisesRegex(ValueError, 'operation ID'):
            append_thread_event(self.conn, {**resend, 'price_usd': 105}, expected_revision=2)
        append_thread_event(self.conn, fill('sell-b', 'B', '2026-12-04T15:08:00Z',
                                            'sell', 20, '98.60'), expected_revision=2)
        a, b = self.state(), self.state('B')
        self.assertEqual((a['allocated_shares'], b['allocated_shares']), (100, 0))
        self.assertEqual((a['plan_revision'], b['plan_revision']), (1, 1))
        self.assertEqual((a['position_revision'], b['position_revision']), (2, 3))
        self.assertEqual((b['side'], b['average_cost_usd'], b['price_basis']), ('flat', None, None))

    def test_one_execution_multi_thread_allocations_are_atomic(self):
        append_thread_event(self.conn, event('open-b', 'B', plan=plan()), expected_revision=0)
        buy = fill('split-buy', 'A', OPEN, 'buy', '0.3', '100.25', allocations=[
            {'thread_id': 'A', 'shares': '0.1'}, {'thread_id': 'B', 'shares': '0.2'},
        ])
        bad = {**buy, 'shares': '0.3001'}
        with self.assertRaisesRegex(ValueError, 'sum'):
            append_thread_event(self.conn, bad, expected_revision={'A': 1, 'B': 1})
        with self.assertRaisesRegex(ValueError, 'revision'):
            append_thread_event(self.conn, buy, expected_revision={'A': 1, 'B': 2})
        self.assertEqual((self.state()['allocated_shares'], self.state('B')['allocated_shares']), (0, 0))
        self.assertEqual(append_thread_event(self.conn, buy, expected_revision={'A': 1, 'B': 1}), 2)
        reversed_details = {**buy, 'allocations': list(reversed(buy['allocations']))}
        self.assertEqual(append_thread_event(self.conn, reversed_details,
                                             expected_revision={'A': 1, 'B': 1}), 2)
        self.assertEqual((self.state()['allocated_shares'], self.state('B')['allocated_shares']),
                         ('0.1', '0.2'))
        sell = fill('split-sell', 'A', FRIDAY, 'sell', '.25', 95, allocations=[
            {'thread_id': 'A', 'shares': '0.05'}, {'thread_id': 'B', 'shares': '0.20'},
        ])
        self.assertEqual(append_thread_event(self.conn, sell, expected_revision={'A': 2, 'B': 2}), 3)
        with self.assertRaisesRegex(ValueError, 'allocated shares'):
            append_thread_event(self.conn, {**sell, 'operation_id': 'bad-sell', 'fill_id': 'bad-sell',
                                             'shares': '.1', 'allocations': [
                                                 {'thread_id': 'A', 'shares': '.03'},
                                                 {'thread_id': 'B', 'shares': '.07'},
                                             ]}, expected_revision={'A': 3, 'B': 3})
        self.assertEqual((self.state()['allocated_shares'], self.state('B')['allocated_shares']),
                         ('0.05', 0))

    def test_weighted_cost_and_close(self):
        for rev, (side, size, price) in enumerate([
            ('buy', '0.1', 100), ('buy', '0.2', 130), ('sell', '0.1', 140),
        ], 1):
            append_thread_event(self.conn, fill(f'f{rev}', 'A', OPEN, side, size, price),
                                expected_revision=rev)
        self.assertEqual((self.state()['allocated_shares'], self.state()['average_cost_usd']),
                         ('0.2', 120))
        with self.assertRaisesRegex(ValueError, 'flat'):
            append_thread_event(self.conn, event('close-a', kind='closed', at=FRIDAY),
                                expected_revision=4)
        append_thread_event(self.conn, fill('exit', 'A', FRIDAY, 'sell', '0.2', 140),
                            expected_revision=4)
        append_thread_event(self.conn, event('close-a', kind='closed', at=FRIDAY),
                            expected_revision=5)
        self.assertEqual(self.state()['status'], 'closed')
        with self.assertRaisesRegex(ValueError, 'closed'):
            append_thread_event(self.conn, fill('new-buy', 'A', FRIDAY, 'buy', 1, 100),
                                expected_revision=6)

    def test_backdated_confirmation_requires_both_clocks(self):
        amendment = event('amend-a', kind='plan_confirmed', at='2026-12-03T15:00:00-05:00',
                          recorded='2026-12-03T20:05:00Z', plan=plan('96'))
        append_thread_event(self.conn, amendment, expected_revision=1)
        for cutoff in ('2026-12-02T21:00:00Z', '2026-12-03T20:04:59.999999Z'):
            with self.subTest(cutoff=cutoff):
                self.assertEqual(self.state(as_of=cutoff)['active_stop_usd'], 95)
                self.assertEqual(self.state(as_of=cutoff)['plan_revision'], 1)
        self.assertEqual(self.state(as_of='2026-12-03T20:05:00Z')['active_stop_usd'], 96)
        self.assertEqual(self.state()['plan_revision'], 2)
        self.assertIsNone(self.state(as_of='2026-11-27T16:59:59Z'))
        self.assertEqual(threads_at(self.conn, as_of='2026-11-27T16:59:59Z'), [])
        self.assertEqual([row['thread_id'] for row in threads_at(self.conn, as_of=FRIDAY)], ['A'])

    def test_manual_confirmation_receipt_comes_from_local_clock(self):
        class Clock(datetime):
            current = '2026-12-05T16:00:00Z'

            @classmethod
            def now(cls, tz=None):
                return cls.fromisoformat(cls.current).astimezone(tz)

        amendment = event('manual-amend-a', kind='plan_confirmed', at='2026-12-03T20:00:00Z',
                          recorded='2026-12-03T20:05:00Z', plan=plan('96'))
        del amendment['mode']  # The default ingress mode is manual.
        with patch('pa_lens.trade_threads.datetime', Clock):
            with self.assertRaisesRegex(ValueError, 'manual.*recorded_at'):
                append_thread_event(self.conn, amendment, expected_revision=1)
            del amendment['recorded_at']
            self.assertEqual(append_thread_event(self.conn, amendment, expected_revision=1), 2)
            Clock.current = '2026-12-05T16:30:00Z'
            self.assertEqual(append_thread_event(self.conn, amendment, expected_revision=1), 2)

        self.assertEqual(self.state()['active_stop_usd'], 95)
        self.assertEqual(self.state(as_of='2026-12-05T15:59:59.999999Z')['active_stop_usd'], 95)
        state = self.state(as_of='2026-12-05T16:00:00Z')
        self.assertEqual(state['active_stop_usd'], 96)
        self.assertEqual(state['confirmed']['recorded_at'], '2026-12-05T16:00:00.000000Z')

    def test_explicit_receipt_conflicts_are_rejected_for_both_identities(self):
        execution = fill('imported-fill', 'A', OPEN, 'buy', 10, 100, mode='historical_import')
        self.assertEqual(append_thread_event(self.conn, execution, expected_revision=1), 2)
        other_receipt = {**execution, 'recorded_at': '2026-11-27T17:01:00Z'}
        with self.assertRaisesRegex(ValueError, 'operation ID.*recorded_at'):
            append_thread_event(self.conn, other_receipt, expected_revision=1)
        alias = {**other_receipt, 'operation_id': 'different-import-operation'}
        with self.assertRaisesRegex(ValueError, 'fill ID.*recorded_at'):
            append_thread_event(self.conn, alias, expected_revision=1)

        with_equivalent_receipt = {**alias, 'recorded_at': '2026-11-27T12:00:00-05:00'}
        self.assertEqual(append_thread_event(self.conn, with_equivalent_receipt, expected_revision=1), 2)
        with self.assertRaisesRegex(ValueError, 'operation ID.*recorded_at'):
            append_thread_event(self.conn, alias, expected_revision=1)
        replay_without_receipt = {**execution}
        del replay_without_receipt['recorded_at']
        self.assertEqual(append_thread_event(self.conn, replay_without_receipt, expected_revision=1), 2)
        self.assertEqual(self.state(as_of=OPEN)['allocated_shares'], 10)
        self.assertEqual(self.state()['revision'], 2)

    def test_known_manual_row_with_explicit_receipt_is_only_an_exact_replay(self):
        execution = fill('legacy-manual-fill', 'A', OPEN, 'buy', 10, 100, mode='manual')
        del execution['recorded_at']
        self.assertEqual(append_thread_event(self.conn, execution, expected_revision=1), 2)
        stored = self.conn.execute('SELECT recorded_at FROM trade_thread_events WHERE operation_id=?',
                                   (execution['operation_id'],)).fetchone()[0]
        folder = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(folder) / 'legacy.jsonl'
        legacy = {**execution, 'recorded_at': stored, 'expected_revision': 1}
        path.write_text(json.dumps(legacy) + '\n', encoding='utf-8')
        for _ in range(2):
            result = import_thread_events(self.conn, path)
            self.assertEqual(result, {'new_events': 0, 'replayed_events': 1, 'thread_revisions': {'A': 2}})

        for changes, reason in (({'operation_id': 'new-manual-alias'}, 'manual.*recorded_at'),
                                ({'recorded_at': '1900-01-01T00:00:00Z'}, 'operation ID.*recorded_at'),
                                ({'price_usd': '102'}, 'operation ID.*existing event')):
            with self.subTest(changes=changes):
                path.write_text(json.dumps({**legacy, **changes}) + '\n', encoding='utf-8')
                with self.assertRaisesRegex(ValueError, reason):
                    import_thread_events(self.conn, path)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM trade_thread_operation_ids').fetchone()[0], 2)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM trade_thread_events').fetchone()[0], 2)

    def test_backdated_fill_must_be_valid_at_every_visible_cutoff(self):
        append_thread_event(self.conn, fill('a-start', 'A', OPEN, 'buy', 100, 100),
                            expected_revision=1)
        append_thread_event(self.conn, fill('scheduled-sale', 'A', '2026-12-03T20:00:00Z',
                                            'sell', 100, 100), expected_revision=2)
        append_thread_event(self.conn, fill('later-buy', 'A', '2026-12-04T15:00:00Z',
                                            'buy', 100, 100), expected_revision=3)
        with self.assertRaisesRegex(ValueError, 'allocated shares'):
            append_thread_event(self.conn, fill('late-sale', 'A', '2026-12-02T20:00:00Z',
                                                'sell', 1, 100, recorded='2026-12-03T15:00:00Z'),
                                expected_revision=4)
        self.assertEqual(self.state()['allocated_shares'], 100)

    def test_effective_order_beats_revision_order(self):
        append_thread_event(self.conn, event('late-effective', kind='plan_confirmed',
                                             at=FRIDAY, plan=plan('97')), expected_revision=1)
        append_thread_event(self.conn, event('earlier-effective', kind='plan_confirmed',
                                             at='2026-12-02T20:00:00Z', recorded=FRIDAY,
                                             plan=plan('96')), expected_revision=2)
        state = self.state()
        self.assertEqual((state['revision'], state['plan_revision'], state['active_stop_usd']),
                         (3, 2, 97))

    def test_state_id_changes_when_an_older_revision_becomes_visible(self):
        append_thread_event(self.conn, fill('later-buy', 'A', '2026-12-04T15:05:00Z',
                                            'buy', 20, 101), expected_revision=1)
        append_thread_event(self.conn, fill('backfilled-buy', 'A', '2026-12-04T15:00:00Z',
                                            'buy', 10, 100), expected_revision=2)
        earlier = self.state(as_of='2026-12-04T15:00:00Z')
        still_earlier = self.state(as_of='2026-12-04T15:04:59.999999Z')
        later = self.state(as_of='2026-12-04T15:05:00Z')
        self.assertEqual((earlier['allocated_shares'], later['allocated_shares']), (10, 30))
        self.assertEqual((earlier['revision'], earlier['position_revision']), (3, 3))
        self.assertEqual((later['revision'], later['position_revision']), (3, 3))
        self.assertEqual(earlier['state_id'], still_earlier['state_id'])
        self.assertEqual(later['state_id'], threads_at(self.conn, as_of=FRIDAY)[0]['state_id'])
        self.assertNotEqual(earlier['state_id'], later['state_id'])

    def test_plan_only_basis_change_does_not_reconcile_held_shares(self):
        append_thread_event(self.conn, fill('buy', 'A', OPEN, 'buy', 100, 100),
                            expected_revision=1)
        self.assertTrue(price_basis_status(self.state(), BASIS)['numeric_comparisons_allowed'])
        self.assertFalse(price_basis_status(self.state(), None)['numeric_comparisons_allowed'])
        post_split = {'adjustment': 'none', 'version': 'synthetic-googl-post-split'}
        result = price_basis_status(self.state(), post_split)
        self.assertEqual(result['status'], 'needs_reconciliation')
        self.assertFalse(result['numeric_comparisons_allowed'])
        append_thread_event(self.conn, event('reprice-stop', kind='plan_confirmed', at=FRIDAY,
                                             plan={**plan('47.5'), 'price_basis': post_split}),
                            expected_revision=2)
        result = price_basis_status(self.state(), post_split)
        self.assertEqual(result['reason'], 'position_price_basis_mismatch')
        self.assertFalse(result['numeric_comparisons_allowed'])
        self.assertEqual(self.state()['allocated_shares'], 100)

    def test_shared_lock_only_one_matching_revision_writes(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(folder) / 'threads.sqlite'
        with closing(sqlite3.connect(path)) as conn:
            append_thread_event(conn, event('open-a', plan=plan()), expected_revision=0)
        barrier = Barrier(2)

        def append(i):
            with closing(sqlite3.connect(path)) as conn:
                barrier.wait(timeout=5)
                try:
                    return append_thread_event(
                        conn, event(f'amend-{i}', kind='plan_confirmed', at=FRIDAY,
                                    plan=plan(str(i))), expected_revision=1)
                except ValueError as exc:
                    return str(exc)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(append, [96, 97]))
        self.assertEqual(results.count(2), 1)
        self.assertIn('revision', next(result for result in results if isinstance(result, str)))
