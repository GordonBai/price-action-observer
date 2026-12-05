import threading
import json
import unittest
from datetime import datetime
from email.message import Message
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError

from pa_lens.decision_packet import build_packet
from pa_lens.jev import TYPESAFE_URL, judge, typesafe_transport
from pa_lens.service import Journal
from tests.test_decision_packet import AS_OF, SOURCE, book, market, stream


def reply(request, selections=None, model='jev-pinned'):
    selections = selections or {}
    answers = {}
    for name, question in request['questions'].items():
        field = name.split('__', 1)[0]
        choice = selections.get(field, 'wait' if field == 'action' else '_none')
        answers[name] = dict(type='choice', choice=choice, confidence=.9,
                             probabilities={key: float(key == choice) for key in question['criteria']})
    return dict(model=model, answers=answers, usage={'input_tokens': 130, 'output_tokens': 5})


class JevTests(unittest.TestCase):
    def test_typed_payload_and_archive(self):
        packet = build_packet(stream(), [], None, as_of=AS_OF, mode='live')
        def transport(request):
            self.assertEqual(request['model'], 'jev-latest')
            self.assertEqual(request['state']['packet_id'], packet['packet_id'])
            self.assertTrue(all(q['type'] == 'choice' for q in request['questions'].values()))
            return reply(request)
        result = judge(packet, transport=transport, model='jev-latest')
        self.assertEqual(result['status'], 'live')
        self.assertEqual(result['selection']['packet_id'], packet['packet_id'])
        self.assertEqual(result['selection']['action'], 'wait')
        self.assertEqual(result['model'], 'jev-pinned')
        self.assertEqual(result['confidence'], .9)
        self.assertIsNone(result['win_probability'])

    def test_late_response_and_unknown_evidence_id(self):
        original = build_packet(stream(), [], None, as_of=AS_OF, mode='live')
        newer = build_packet(stream(), [], None, as_of='2026-12-04T15:06:00Z', mode='live')
        stale = []
        judge(original, transport=lambda request: stale.append(reply(request)) or stale[-1], model='jev-latest')
        self.assertEqual(judge(newer, transport=lambda _: stale[0], model='jev-latest')['status'], 'unavailable')
        def bad_reference(request):
            return reply(request, {'supporting_1': 'other-symbol-evidence'})
        rejected = judge(original, transport=bad_reference, model='jev-latest')
        self.assertEqual(rejected['status'], 'unavailable')
        self.assertNotIn('other-symbol-evidence', repr(rejected))

    def test_unconfigured_and_untrusted_issuer_are_offline(self):
        with patch('pa_lens.jev.build_opener') as opener:
            self.assertIsNone(typesafe_transport({'JEV_API_KEY': 'fake'}))
            self.assertIsNone(typesafe_transport({'JEV_PROVIDER': 'unknown', 'JEV_API_KEY': 'fake'}))
            self.assertIsNone(typesafe_transport({'JEV_PROVIDER': 'typesafe', 'JEV_API_KEY': 'fake',
                                                  'JEV_API_URL': 'https://other.example'}))
            opener.assert_not_called()

    def test_verified_host_auth_and_redirect_rejection(self):
        packet = build_packet(stream(), [], None, as_of=AS_OF, mode='live')
        env = {'JEV_PROVIDER': 'typesafe', 'JEV_API_KEY': 'test-key-only'}
        class Response(BytesIO):
            headers = Message()
            headers['Content-Type'] = 'application/json'
        def provider(request, timeout):
            self.assertEqual(request.full_url, TYPESAFE_URL)
            self.assertEqual(request.method, 'POST')
            self.assertEqual(request.get_header('Authorization'), 'Bearer test-key-only')
            self.assertNotIn(b'test-key-only', request.data)
            return Response(json.dumps(reply(json.loads(request.data))).encode())
        with patch('pa_lens.jev.build_opener') as opener:
            transport = typesafe_transport(env)
            opener.return_value.open.side_effect = provider
            result = judge(packet, transport=transport)
            self.assertEqual(result['status'], 'live')
            self.assertNotIn('test-key-only', repr(result))
            redirect = opener.call_args.args[1]
            self.assertIsNone(redirect.redirect_request(None, None, 302, '', {}, 'https://elsewhere.test'))
            opener.return_value.open.side_effect = HTTPError(TYPESAFE_URL, 302, 'redirect', {}, BytesIO())
            result = judge(packet, transport=transport)
            self.assertEqual(result['reason'], 'provider_redirect_rejected')

    def test_raw_response_capture_only_receives_valid_secret_free_json(self):
        env = {'JEV_PROVIDER': 'typesafe', 'JEV_API_KEY': 'test-key-only'}
        captured = []

        class Response(BytesIO):
            headers = Message()
            headers['Content-Type'] = 'application/json'

        body = b' { "model": "jev-pinned" }\n'
        with patch('pa_lens.jev.build_opener') as opener:
            transport = typesafe_transport(env, capture_response=captured.append)
            opener.return_value.open.return_value = Response(body)
            self.assertEqual({'model': 'jev-pinned'}, transport({'model': 'jev-latest'}))
            self.assertEqual([body], captured)
            opener.return_value.open.return_value = Response(b'{"authorization":"test-key-only"}')
            packet = build_packet(stream(), [], None, as_of=AS_OF, mode='live')
            self.assertEqual('invalid_provider_response', judge(packet, transport=transport)['reason'])
            self.assertEqual([body], captured)

    def test_replay_explicitly_recomputes_and_marks_the_result(self):
        journal = Journal(':memory:')
        self.addCleanup(journal.close)
        journal.configure_decisions(enabled=True, transport=reply)
        pending = journal.evaluate_decision(stream(), as_of=AS_OF, mode='replay')
        self.assertEqual(pending['jev']['status'], 'pending')
        journal.stop_decisions()
        cached = journal.evaluate_decision(stream(), as_of=AS_OF, mode='replay')
        self.assertEqual(cached['packet']['packet_id'], pending['packet']['packet_id'])
        self.assertEqual(cached['jev']['status'], 'cached')
        self.assertEqual(cached['jev']['recomputed_at'], cached['jev']['responded_at'])
        self.assertGreater(cached['jev']['recomputed_at'], cached['packet']['as_of'])

    def test_live_market_evidence_expires_at_actual_response_and_replay_uses_cutoff(self):
        levels = book([dict(price=99.99, quantity=2)], [dict(price=100.01, quantity=2)])
        quote = market('quote', dict(
            status='available', timestamp_basis='provider',
            raw={'quote': {'symbol': 'QQQ', 'venue_bid_time': '2026-12-04T15:04:23Z',
                           'venue_ask_time': '2026-12-04T15:05:05Z'}},
            quote_spread_telemetry={'bid': 99.99, 'ask': 100.01},
        ), id_=2)

        def cite(id_):
            return lambda request: reply(request, {'supporting_1': f'evidence:{id_}'})

        for receipt, id_, mode, expected in (
            ('2026-12-04T15:06:20Z', 1, 'live', 'market_evidence_expired'),
            ('2026-12-04T15:05:24Z', 2, 'live', 'market_evidence_expired'),
            ('2026-12-04T15:05:22Z', 2, 'live', None),
            ('2026-12-04T15:06:20Z', 1, 'replay', None),
        ):
            with self.subTest(id_=id_, mode=mode, receipt=receipt):
                packet = build_packet(stream(), [levels, quote], None, as_of=AS_OF, mode=mode)
                with patch('pa_lens.jev.datetime') as clock:
                    clock.now.return_value = datetime.fromisoformat(receipt)
                    result = judge(packet, transport=cite(id_))
                self.assertEqual(result['reason'], expected)
                self.assertEqual(result['market_freshness_policy'],
                                 'live_response_time' if mode == 'live' else 'frozen_cutoff')

    def test_legacy_model_hold_decoded_after_protective_stop(self):
        journal = Journal(':memory:')
        self.addCleanup(journal.close)
        row = stream()
        row['bars'][-1]['close'] = 98
        pos = dict(side='long', entry=100, protective_stop=98, target=104)
        result = journal.evaluate_decision(row, as_of=AS_OF, position=pos)
        packet = result['packet']
        packet['allowed_actions'].append('hold')
        packet['action_setups']['hold'] = []
        fake = dict(status='live', reason=None, responded_at=AS_OF, requested_at=AS_OF, elapsed_ms=0,
                    selection=dict(packet_id=packet['packet_id'], action='hold', setup_id=None,
                                   invalidation_id='invalidation:position', supporting_ids=['position'],
                                   opposing_ids=[]))
        with journal.conn:
            journal.conn.execute('UPDATE decision_packets SET packet=?, jev=? WHERE packet_id=?',
                                 (json.dumps(packet), json.dumps(fake), packet['packet_id']))
        legacy = journal.decision_for_packet(packet['packet_id'])
        self.assertEqual(legacy['packet']['fallback']['action'], 'review_stop')
        self.assertEqual(legacy['jev']['reason'], 'position_priority_mismatch')
        self.assertIsNone(legacy['jev']['selection'])

    def test_journal_offline_and_late_worker_use_exact_slots(self):
        with self.subTest('read-only default'):
            journal = Journal(':memory:')
            self.addCleanup(journal.close)
            output = journal.evaluate_decision(stream(), as_of=AS_OF, mode='replay')
            self.assertEqual(output['jev']['status'], 'unavailable')
            self.assertIsNone(journal.latest_decision((SOURCE, 'QQQ', '5'), mode='replay'))
            self.assertEqual(journal.conn.execute('SELECT COUNT(*) FROM decision_packets').fetchone()[0], 0)

        started, release = threading.Event(), threading.Event()
        calls = []
        def transport(request):
            calls.append(request)
            started.set()
            if len(calls) == 1:
                if not release.wait(5):
                    raise TimeoutError()
            return reply(request)

        journal = Journal(':memory:')
        self.addCleanup(journal.close)
        self.addCleanup(release.set)
        journal.configure_decisions(enabled=True, transport=transport, model='jev-latest')
        one = journal.evaluate_decision(stream(), as_of=AS_OF)
        self.assertEqual(one['jev']['status'], 'pending')
        self.assertTrue(started.wait(3))
        same = journal.evaluate_decision(stream(), as_of='2026-12-04T15:05:22Z')
        self.assertEqual(same['packet']['packet_id'], one['packet']['packet_id'])
        changed = stream()
        changed['bars'][-1]['time'] = '2026-12-04T15:10:00Z'
        two = journal.evaluate_decision(changed, as_of='2026-12-04T15:10:20Z')
        self.assertNotEqual(two['packet']['packet_id'], one['packet']['packet_id'])
        self.assertEqual(journal.latest_decision((SOURCE, 'QQQ', '5'))['packet']['packet_id'],
                         two['packet']['packet_id'])
        self.assertIsNone(journal.latest_decision((SOURCE, 'SPY', '5')))
        release.set()
        journal.stop_decisions()
        self.assertEqual(len(calls), 2)
        first = journal.latest_decision((SOURCE, 'QQQ', '5'), as_of=AS_OF)
        self.assertEqual(first['jev']['reason'], 'no_model_response_at_cutoff')
        archived = journal.decision_for_packet(one['packet']['packet_id'])
        self.assertEqual(archived['jev']['selection']['packet_id'], one['packet']['packet_id'])
        current = journal.latest_decision((SOURCE, 'QQQ', '5'))
        self.assertEqual(current['jev']['selection']['packet_id'], two['packet']['packet_id'])
