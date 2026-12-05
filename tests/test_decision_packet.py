import unittest
from datetime import datetime, timedelta, timezone

from pa_lens.decision_packet import build_packet
from pa_lens.service import Journal


AS_OF = '2026-12-04T15:05:20Z'
SOURCE = 'robinhood:5minute:regular:split'


def stream():
    end = datetime(2026, 12, 4, 15, 5, tzinfo=timezone.utc)
    return {'source': SOURCE, 'symbol': 'QQQ', 'timeframe': '5', 'ready': True,
            'received_at': '2026-12-04T15:05:05Z',
            'bars': [dict(symbol='QQQ', timeframe='5', source=SOURCE,
                          time=(end-timedelta(minutes=5*offset)).isoformat(), open=100,
                          high=101, low=99, close=100, volume=10) for offset in reversed(range(7))],
            'summary': {'decision_brief': {'stance': 'CANDIDATE_WATCH', 'setups_evaluated': [
                dict(id='setup-example', family='double_bottom', status='confirmed', direction='long',
                     observed_at='2026-12-04T15:05:00Z', geometry_reason=None,
                     scenario_levels={'trigger': 100, 'stop': 98, 'target': 104},
                     planned_rr=2, headroom_r=2, path_blocked=False, htf_alignment='ALIGNED')
            ]}}}


def market(kind, payload, *, id_=1, stamp='2026-12-04T15:05:10Z', symbol='QQQ'):
    return {'id': id_, 'symbol': symbol, 'scope': 'symbol', 'stream_key': (SOURCE, symbol, '5'),
            'source': 'robinhood', 'kind': kind, 'mode': 'live',
            'event_at': stamp, 'received_at': stamp, 'payload': payload}


def book(bids, asks, **fields):
    return market('level2', dict(status='available', timestamp_basis='provider', quantity_unit='shares',
                                snapshot_sha256='example-book',
                                raw={'symbol': 'QQQ', 'bids': bids, 'asks': asks}), **fields)


class DecisionPacketTests(unittest.TestCase):
    def test_missing_book_has_no_imbalance(self):
        for evidence in ([], [book([], [])]):
            packet = build_packet(stream(), evidence, None, as_of=AS_OF, mode='live')
            self.assertIsNone(packet['level2']['features']['imbalance_top2'])
            self.assertEqual(packet['level2']['status'], 'unavailable')

    def test_depth_sign_scope_age_and_one_share_cost(self):
        rows = lambda levels: [dict(price=price, quantity=size) for price, size in levels]
        two_sides = (rows([(99.99, 2), (99.98, 3)]), rows([(100.01, 1), (100.02, 2)]))
        packet = build_packet(stream(), [book(*two_sides)], None, as_of=AS_OF, mode='live')
        depth = packet['level2']
        self.assertEqual(depth['features']['imbalance_top2'], .25)
        self.assertEqual(depth['features']['within_bps']['5']['bid_quantity'], 5)
        self.assertAlmostEqual(depth['features']['sweep']['buy_bps'], 1)
        self.assertEqual(depth['received_levels'], [2, 2])
        self.assertEqual(depth['snapshot_ref']['evidence_id'], 1)
        for evidence in (book(*two_sides, stamp='2026-12-04T14:55:00Z'),
                         book(*two_sides, symbol='SPY'), book(two_sides[0], []),
                         book(two_sides[0], rows([(99.95, 3)]))):
            self.assertIsNone(build_packet(stream(), [evidence], None, as_of=AS_OF,
                                           mode='live')['level2']['features']['imbalance_top2'])
        thin = [book(rows([(99.99, .5)]), rows([(100.01, .6)]))]
        thin_depth = build_packet(stream(), thin, None, as_of=AS_OF, mode='live')['level2']
        self.assertIsNone(thin_depth['features']['sweep']['buy_bps'])
        self.assertEqual(thin_depth['features']['sweep']['buy_reason'], 'insufficient_depth')

    def test_flat_and_long_have_different_actions(self):
        row = stream()
        flat = build_packet(row, [], None, as_of=AS_OF, mode='live')
        long = build_packet(row, [], dict(symbol='QQQ', side='long', entry=100, target=104,
                                          protective_stop=98), as_of=AS_OF, mode='live')
        self.assertIn('conditional_long', flat['allowed_actions'])
        self.assertNotIn('conditional_long', long['allowed_actions'])
        self.assertIn('review_take_profit', long['allowed_actions'])
        self.assertNotIn('hold', flat['allowed_actions'])
        self.assertNotEqual(flat['packet_id'], long['packet_id'])
        self.assertEqual(flat['packet_id'], build_packet(row, [], None, as_of=AS_OF, mode='live')['packet_id'])
        incomplete = build_packet(row, [], {'side': 'long'}, as_of=AS_OF, mode='live')
        self.assertEqual(incomplete['fallback']['reason'], 'position_fields_required')
        self.assertEqual(incomplete['position']['missing'], ['entry', 'protective_stop', 'target'])
        with self.assertRaises(ValueError):
            build_packet(row, [], {'symbol': 'SPY', 'side': 'long'}, as_of=AS_OF, mode='live')

    def test_wait_fallback_uses_one_exact_setup(self):
        row = stream()
        brief = row['summary']['decision_brief']
        original = brief['setups_evaluated'][0]
        original.update(scenario_levels={'trigger': 100, 'stop': 95, 'target': 103}, planned_rr=.6)
        other = dict(original, id='other', scenario_levels={'trigger': 100, 'stop': 90, 'target': 104})
        brief['setups_evaluated'].append(other)
        packet = build_packet(row, [], None, as_of=AS_OF, mode='live')
        self.assertEqual(packet['fallback']['reason'], 'insufficient_reward_to_risk')
        self.assertEqual(packet['fallback']['setup_id'], original['id'])
        self.assertEqual(packet['fallback']['protective_stop'], 95)
        self.assertEqual(packet['fallback']['target'], 103)
        self.assertNotIn('conditional_long', packet['allowed_actions'])

    def test_only_complete_engine_five_minute_bar_is_projected(self):
        row = stream()
        row['timeframe'] = '1'
        row['bars'] = [dict(row['bars'][-1], timeframe='1')]
        closed = '2026-12-04T15:05:00Z'
        ohlcv = dict(open=100, high=102, low=98, close=100, volume=20)
        complete = dict(id='complete', family='higher_timeframe_bar', observed_at=closed,
                        anchors=dict(ohlcv, close_time=closed, first_component_close='2026-12-04T15:01:00Z'))
        future = dict(complete, id='future', observed_at='2026-12-04T15:10:00Z')
        row['events'] = [complete, future]
        tech = build_packet(row, [], None, as_of=AS_OF, mode='live')['technicals']
        self.assertEqual(tech['timeframe'], '1')
        self.assertEqual(tech['latest_complete_5m']['timeframe'], '5')
        self.assertEqual(tech['latest_complete_5m']['id'], 'complete')
        row['received_at'] = '2026-12-04T15:05:21Z'
        missing = build_packet(row, [], None, as_of=AS_OF, mode='live')['technicals']
        self.assertIsNone(missing['latest_complete_5m'])
        row['bar_visibility'] = 'historical_reconstruction'
        replay = build_packet(row, [], None, as_of=AS_OF, mode='replay')['technicals']
        self.assertEqual(replay['latest_complete_5m']['id'], 'complete')

    def test_rule_action_priority_after_position_boundaries(self):
        row = stream()
        position = dict(symbol='QQQ', side='long', entry=100, protective_stop=98, target=104)
        for last, priority in ((97, 'review_stop'), (98, 'review_stop'),
                               (104, 'review_take_profit'), (105, 'review_take_profit')):
            with self.subTest(last=last):
                row['bars'][-1]['close'] = last
                packet = build_packet(row, [], position, as_of=AS_OF, mode='live')
                self.assertEqual(packet['fallback']['action'], priority)
                self.assertEqual(set(packet['allowed_actions']), {priority, 'insufficient_evidence'})
        row['bars'][-1]['close'] = 100
        packet = build_packet(row, [], position, as_of=AS_OF, mode='live')
        self.assertIn('hold', packet['allowed_actions'])

    def test_rule_summary_and_packet_agree_on_quote_cutoff(self):
        journal = Journal(':memory:')
        self.addCleanup(journal.close)
        stream_key = (SOURCE, 'QQQ', '5')
        for row in stream()['bars']:
            journal.ingest(row)
        internal = journal.streams[('QQQ', '5', SOURCE)]
        internal['received_at'] = '2026-12-04T15:05:05Z'
        internal['events'].clear()
        internal['events'].append(dict(id='db', observed_at='2026-12-04T15:05:00Z',
                                       family='double_bottom', status='confirmed', direction='long',
                                       trigger=101, stop=98, target=105))
        from unittest.mock import patch
        engine_state = dict(context='trend_up', bars_in_segment=7)

        def add_quote(event, bid_time, ask_time, version):
            journal.append_evidence(dict(
                market('quote', {
                    'status': 'available', 'timestamp_basis': 'provider',
                    'raw': {'quote': {'symbol': 'QQQ', 'venue_bid_time': bid_time, 'venue_ask_time': ask_time}},
                    'quote_spread_telemetry': {'bid': 98, 'ask': 102, 'spread': 4, 'spread_bps': 400},
                }, stamp=event), original_id='wide-quote', version=version, stream_key=stream_key,
            ))

        old, recent = '2026-12-04T14:55:00Z', '2026-12-04T15:05:10Z'
        with patch.object(internal['engine'], 'snapshot', return_value=engine_state):
            add_quote(old, old, old, '1')
            stale = journal.snapshot(datetime.fromisoformat(AS_OF))['streams'][0]
            self.assertEqual(stale['summary']['decision_brief']['stance'], 'CANDIDATE_WATCH')
            self.assertEqual(stale['quote_telemetry']['spread'], 4)
            add_quote(recent, old, recent, '2')
            stale_venue = journal.snapshot(datetime.fromisoformat(AS_OF))['streams'][0]
            self.assertEqual(stale_venue['summary']['decision_brief']['stance'], 'CANDIDATE_WATCH')
            add_quote(recent, recent, recent, '3')
            fresh = journal.snapshot(datetime.fromisoformat(AS_OF))['streams'][0]
            self.assertEqual(fresh['summary']['decision_brief']['stance'], 'WAIT_NO_EDGE')
            wide = journal.evaluate_decision(fresh, as_of=AS_OF)['packet']
            self.assertEqual(wide['fallback']['reason'], 'spread_exceeds_target_budget')
            later = journal.evaluate_decision(fresh, as_of='2026-12-04T15:06:11Z')['packet']
            self.assertEqual(later['quote']['reason'], 'stale_market_evidence')
            self.assertIn('watch_retest', later['allowed_actions'])

    def test_book_missing_after_cutoff_and_missing_30m_gap(self):
        row = stream()
        self.assertEqual(build_packet(row, [], None, as_of=AS_OF, mode='live')['technicals']['return_30m'], 0)
        row['bars'].pop(3)
        self.assertIsNone(build_packet(row, [], None, as_of=AS_OF, mode='live')['technicals']['return_30m'])
        evidence = book([{'price': '99.99', 'quantity': 2}], [{'price': '100.01', 'quantity': 1}])
        evidence['received_at'] = '2026-12-04T15:05:21Z'
        self.assertIsNone(build_packet(row, [evidence], None, as_of=AS_OF, mode='replay')['level2']['id'])

    def test_news_version_and_public_time_are_explicit(self):
        def news(id_, version, event, received, mode='live', **payload):
            return dict(id=id_, symbol='QQQ', scope='symbol', source='demo', original_id='article',
                        event_at=event, received_at=received, version=version, kind='news', mode=mode,
                        payload={'headline': version, 'relevance': [{'basis': 'direct'}], **payload})
        one = news(1, '1', '2026-12-04T13:30:00Z', '2026-12-04T13:30:01Z')
        two = news(2, '2', '2026-12-04T15:00:00Z', '2026-12-04T16:00:00Z',
                   'public_time_simulated', assumed_visible_at='2026-12-04T15:00:01Z')
        actual = build_packet(stream(), [one, two], None, as_of=AS_OF, mode='live')
        self.assertEqual([i['version'] for i in actual['news']['items']], ['1'])
        replay = build_packet(stream(), [one, two], None, as_of=AS_OF, mode='replay')
        self.assertEqual([i['version'] for i in replay['news']['items']], ['2'])
        self.assertEqual(replay['news']['items'][0]['received_at'], two['received_at'])
        self.assertEqual(replay['news']['items'][0]['mode'], 'public_time_simulated')
