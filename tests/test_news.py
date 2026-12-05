from threading import Event
import unittest
from unittest.mock import patch

from pa_lens.news import normalize_news, run_news_stream
from pa_lens.service import Journal


KEY = ('robinhood', 'QQQ', '5')


def stamp(time):
    return f'2026-12-04T{time}Z'


def article(updated='13:30:00', **fields):
    return dict(id=1, headline='November jobs', created_at=stamp('13:30:00'),
                updated_at=stamp(updated), source='Benzinga', symbols=['QQQ']) | fields


class NewsTest(unittest.TestCase):
    def setUp(self):
        self.journal = Journal(':memory:')
        self.addCleanup(self.journal.close)

    def add(self, message, received, mode='live', source='alpaca'):
        return self.journal.append_evidence(normalize_news(
            message, source=source, received_at=stamp(received), mode=mode))

    def test_late_revision_never_enters_prior_view(self):
        first = self.add(article(), '13:30:03')
        revision = self.add(article('13:40:00'), '13:40:02')
        for cutoff, ids in [('13:30:02', []), ('13:35:00', [first]), ('13:41:00', [first, revision])]:
            self.assertEqual(ids, [r['id'] for r in self.journal.evidence_at(KEY, stamp(cutoff))])

    def test_disconnect_backfill_is_not_live_latency(self):
        message = article()
        first = self.add(message, '13:40:00', 'backfill')
        self.assertEqual(first, self.add(message, '13:40:03'))
        rows = self.journal.evidence_at(KEY, stamp('13:45:00'))
        self.assertEqual([first], [row['id'] for row in rows])
        self.assertEqual('backfill', rows[0]['mode'])
        self.assertIsNone(rows[0]['payload']['created_to_received_ms'])

    def test_unmarked_macro_and_same_title_from_different_sources(self):
        message = article(headline='U.S. nonfarm payrolls decline', symbols=[])
        ids = [self.add(message, '13:30:03', source=source) for source in ('alpaca', 'bls')]
        rows = self.journal.evidence_at(KEY, stamp('13:30:04'))
        self.assertEqual(ids, [row['id'] for row in rows])
        self.assertEqual(['us_macro', 'us_macro'], [r['payload']['relevance'][0]['basis'] for r in rows])
        holdings = normalize_news(article(symbols=['NVDA']), source='alpaca',
                                  mode='live', received_at=stamp('13:30:03'))
        self.assertEqual('constituent', holdings['payload']['relevance'][0]['basis'])

    def test_import_uses_actual_import_time_and_assumed_revision_visibility(self):
        from datetime import datetime
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from pa_lens.news import load_news_file

        actual = datetime.fromisoformat('2026-12-05T17:00:00+00:00')
        messages = [article(assumed_visible_at=stamp('13:30:03')),
                    article('13:40:00', assumed_visible_at=stamp('13:40:04'))]
        with TemporaryDirectory() as directory, patch('pa_lens.news._now', return_value=actual):
            path = Path(directory) / 'news.jsonl'
            path.write_text(''.join(json.dumps(message) + '\n' for message in messages))
            self.assertEqual(2, load_news_file(path, self.journal.append_evidence))
            self.assertEqual(2, load_news_file(path, self.journal.append_evidence))
        self.assertEqual([], self.journal.evidence_at(KEY, actual))
        self.assertEqual([], self.journal.evidence_at(KEY, stamp('13:45:00'), lane='simulated'))
        for cutoff, number in [('13:30:02', 0), ('13:35:00', 1), ('13:40:03', 1), ('13:41:00', 2)]:
            results = self.journal.replay_news_at(KEY, stamp(cutoff))
            self.assertEqual(number, len(results))
            for result in results:
                self.assertEqual('2026-12-05T17:00:00.000000Z', result['received_at'])
                self.assertEqual('public_time_simulated', result['mode'])
                self.assertIsNone(result['payload']['created_to_received_ms'])

    @patch.dict('os.environ', {'APCA_API_KEY_ID': 'test-key', 'APCA_API_SECRET_KEY': 'test-secret'})
    def test_websocket_401_is_reported_without_credential_or_body(self):
        import websocket

        statuses = []
        with patch('websocket.create_connection', side_effect=websocket.WebSocketBadStatusException(
                'test-secret', 401, 'unauthorized', {}, b'test-key')):
            run_news_stream(self.fail, statuses.append, Event())
        self.assertEqual('unavailable', statuses[-1]['connection'])
        self.assertEqual('authentication_failed', statuses[-1]['reason'])
        self.assertNotIn('test-secret', str(statuses))
        self.assertNotIn('test-key', str(statuses))

    @patch.dict('os.environ', {'APCA_API_KEY_ID': 'test-key', 'APCA_API_SECRET_KEY': 'test-secret'})
    def test_subscription_required_before_receiving_articles(self):
        import json
        from unittest.mock import Mock

        import websocket

        stop = Event()
        statuses = []
        records = []
        client = Mock()
        client.recv_data.side_effect = [(websocket.ABNF.OPCODE_TEXT, json.dumps(batch).encode()) for batch in (
            [{'T': 'success', 'msg': 'connected'}], [article(T='n')],
            [{'T': 'success', 'msg': 'authenticated'}],
            [{'T': 'subscription', 'news': ['*']}],
            [None, article(T='n', version=None), article(T='n', score=float('nan')), article(T='n')],
        )]

        def record(item):
            records.append(item)
            stop.set()

        with patch('websocket.create_connection', return_value=client):
            run_news_stream(record, statuses.append, stop)
        self.assertEqual({'action': 'subscribe', 'news': ['*']}, json.loads(client.send.call_args.args[0]))
        self.assertEqual(1, len(records))
        self.assertEqual(['connecting', 'subscribed', 'invalid_article', 'first_message',
                          'invalid_article', 'message', 'invalid_article', 'message', 'message', 'stopped'],
                         [item['status_event'] for item in statuses])
        client.shutdown.assert_called_once_with()

    def test_rest_401_has_independent_backfill_status(self):
        from datetime import datetime
        from unittest.mock import Mock

        from pa_lens.news import _backfill

        client = Mock()
        client.getresponse.return_value.status = 401
        report = Mock()
        when = datetime.fromisoformat(stamp('13:30:00'))
        with patch('pa_lens.news.HTTPSConnection', return_value=client):
            _backfill(when, when, {}, self.fail, report, Event())
        self.assertEqual(('backfill',), report.call_args.args)
        self.assertEqual('authentication_failed', report.call_args.kwargs['backfill_reason'])
        self.assertEqual('partial', report.call_args.kwargs['backfill_state'])
        client.close.assert_called_once_with()

    @patch.dict('os.environ', {'APCA_API_KEY_ID': 'test-key', 'APCA_API_SECRET_KEY': 'test-secret'})
    def test_reconnect_fetches_gap_and_deduplicates_streamed_version(self):
        import json
        from unittest.mock import Mock

        import websocket

        statuses = []
        stop = Event()

        def status(event):
            statuses.append(event)
            if event['status_event'] == 'backfill':
                stop.set()

        def text(message):
            return websocket.ABNF.OPCODE_TEXT, json.dumps([message]).encode()

        auth = text({'T': 'success', 'msg': 'authenticated'})
        ack = text({'T': 'subscription', 'news': ['*']})
        news = text(article(T='n'))
        disconnected = Mock()
        disconnected.recv_data.side_effect = [auth, ack, news, (websocket.ABNF.OPCODE_CLOSE, b'')]
        resumed = Mock()
        frames = iter([auth, ack])
        resumed.recv_data.side_effect = lambda **kwargs: next(frames, (None, None))
        rest = Mock()
        rest.getresponse.return_value.status = 200
        rest.getresponse.return_value.read.return_value = json.dumps(
            {'news': [article(), article('13:40:00')], 'next_page_token': None}).encode()
        with (patch.object(stop, 'wait', return_value=False),
              patch('websocket.create_connection', side_effect=[disconnected, resumed]),
              patch('pa_lens.news.HTTPSConnection', return_value=rest)):
            run_news_stream(self.journal.append_evidence, status, stop)
        from datetime import datetime, timezone
        rows = self.journal.evidence_at(KEY, datetime.now(timezone.utc))
        self.assertEqual(['live', 'backfill'], [row['mode'] for row in rows])
        self.assertIsNone(rows[1]['payload']['created_to_received_ms'])
        self.assertEqual(1, sum(event['status_event'] == 'disconnected' for event in statuses))
        recovered = next(event for event in statuses if event['status_event'] == 'backfill')
        self.assertEqual('complete', recovered['backfill_state'])
        self.assertEqual(2, recovered['backfill_records_received'])

    def test_alpaca_version_identity_uses_exact_normalized_utc_time(self):
        initial = article(updated_at=stamp('13:30:00.000000100'), created_at=stamp('13:30:00.0000001'))
        same = initial | {'updated_at': '2026-12-04T08:30:00.0000001000-05:00'}
        change = initial | {'updated_at': stamp('13:30:00.0000002')}
        first = self.add(initial, '13:30:03')
        self.assertEqual(first, self.add(same, '13:30:04'))
        self.assertNotEqual(first, self.add(change, '13:30:05'))
        rows = self.journal.evidence_at(KEY, stamp('13:30:06'))
        self.assertEqual(2, len(rows))
        self.assertAlmostEqual(2999.9999, rows[0]['payload']['created_to_received_ms'])
        self.assertIsNone(rows[1]['payload']['created_to_received_ms'])

    def test_contains_nonfinite_payload_and_invalid_version(self):
        for fields in ({'version': None}, {'version': True}, {'version': ''}, {'score': float('nan')}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.add(article(**fields), '13:30:03')

    def test_configured_holdings_have_effective_dates_and_explicit_coverage(self):
        from pa_lens.news import parse_holdings

        holdings = parse_holdings([{'symbols': ['AMD'], 'effective_from': '2026-12-01',
                                     'effective_through': '2026-12-04', 'coverage': 'partial',
                                     'source': 'https://example.com/official-dec-1-holdings'}])
        amd = article(symbols=['AMD'])
        record = normalize_news(amd, source='alpaca', mode='live', received_at=stamp('13:30:03'),
                                holdings=holdings)
        self.assertEqual('partial', record['payload']['holdings_coverage']['coverage'])
        later = amd | dict(created_at='2026-12-05T13:30:00Z', updated_at='2026-12-05T13:30:00Z')
        self.assertIsNone(normalize_news(later, source='alpaca', mode='live',
                                         received_at='2026-12-05T13:30:03Z', holdings=holdings))
        with self.assertRaises(ValueError):
            parse_holdings([{'symbols': ['AMD'], 'effective_from': '2026-12-01',
                             'effective_through': '2026-12-04', 'source': 'example'}])

    def test_backfill_retries_same_page_then_reports_malformed_articles(self):
        from datetime import datetime
        from unittest.mock import Mock

        from pa_lens.news import _backfill, _ProviderError

        when = datetime.fromisoformat(stamp('13:30:00'))
        emit = Mock(side_effect=[1, None, 1])
        stop = Event()
        report = Mock()
        pages = [
            ([article()], 'page2', when),
            _ProviderError('rest_transport_error'),
            _ProviderError('rest_rate_limited'),
            _ProviderError('rest_unavailable'),
            ([None, article('13:40:00')], None, when),
        ]
        with (patch('pa_lens.news._rest_page', side_effect=pages) as rest,
              patch.object(stop, 'wait', return_value=False) as wait):
            _backfill(when, when, {}, emit, report, stop)
        self.assertEqual([None, 'page2', 'page2', 'page2', 'page2'],
                         [call.args[0].get('page_token') for call in rest.call_args_list])
        self.assertEqual([0.5, 1, 2], [call.args[0] for call in wait.call_args_list])
        self.assertEqual('partial', report.call_args.kwargs['backfill_state'])
        self.assertEqual('invalid_articles', report.call_args.kwargs['backfill_reason'])
        self.assertEqual(1, report.call_args.kwargs['backfill_records_rejected'])
        self.assertEqual(2, report.call_args.kwargs['backfill_records_received'])

    def test_backfill_exhaustion_preserves_failed_window(self):
        from datetime import datetime
        from unittest.mock import Mock

        from pa_lens.news import _backfill, _ProviderError

        start = datetime.fromisoformat(stamp('13:30:00'))
        end = datetime.fromisoformat(stamp('13:40:00'))
        stop = Event()
        report = Mock()
        with (patch('pa_lens.news._rest_page', side_effect=_ProviderError('rest_unavailable')) as rest,
              patch.object(stop, 'wait', return_value=False)):
            _backfill(start, end, {}, self.fail, report, stop)
        self.assertEqual(4, rest.call_count)
        outcome = report.call_args.kwargs
        self.assertEqual(('partial', 'rest_unavailable'), (outcome['backfill_state'], outcome['backfill_reason']))
        self.assertEqual(('2026-12-04T13:30:00.000000Z', '2026-12-04T13:40:00.000000Z'),
                         (outcome['backfill_from'], outcome['backfill_through']))

    def test_equivalent_timestamp_reappearance_preserves_earlier_receipt(self):
        original = article()
        same_version = article(updated_at='2026-12-04T08:30:00.0-05:00')
        first = self.add(original, '13:30:04', 'backfill')
        self.assertEqual(first, self.add(same_version, '13:30:03'))
        news, = self.journal.evidence_at(KEY, stamp('13:30:03'))
        self.assertEqual('live', news['mode'])
        self.assertEqual(3000, news['payload']['created_to_received_ms'])

    def test_legacy_raw_version_updates_earliest_receipt_without_changing_id(self):
        original = article(updated_at='2026-12-04T08:30:00.000-05:00', symbols=['QQQ', 'NVDA'])
        initial = '2026-12-04T13:30:00.000000Z'
        legacy = {
            'kind': 'news', 'scope': 'symbol', 'symbol': 'QQQ', 'source': 'alpaca',
            'original_id': 1, 'version': original['updated_at'], 'event_at': initial,
            'received_at': stamp('13:30:04'), 'mode': 'backfill',
            'payload': {
                'headline': 'November jobs', 'publisher': 'Benzinga', 'symbols': ['NVDA', 'QQQ'],
                'created_at': initial, 'updated_at': initial, 'assumed_visible_at': None,
                'created_to_received_ms': None, 'macro': None, 'raw': original,
                'relevance': [
                    {'basis': 'direct', 'symbols': ['QQQ']},
                    {'basis': 'constituent', 'symbols': ['NVDA'], 'as_of': '2026-12-02',
                     'holdings_source': 'https://companiesmarketcap.com/invesco-qqq-trust/holdings/'},
                ],
            },
        }
        first = self.journal.append_evidence(legacy)
        same = article(symbols=['QQQ', 'NVDA'])
        self.assertEqual(first, self.add(same | {'headline': 'Conflicting story'}, '13:30:02'))
        self.assertEqual([], self.journal.evidence_at(KEY, stamp('13:30:03')))
        self.assertEqual(first, self.add(same, '13:30:03'))
        news, = self.journal.evidence_at(KEY, stamp('13:30:03'))
        self.assertEqual(first, news['id'])
        self.assertEqual('live', news['mode'])
        self.assertEqual(3000, news['payload']['created_to_received_ms'])
        self.assertEqual('November jobs', news['payload']['headline'])

    def test_generalized_import_keeps_listing_scopes_and_dated_exposure(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from pa_lens.news import load_exposures, load_news_file

        with TemporaryDirectory() as directory:
            config = Path(directory) / 'exposures.json'
            config.write_text(json.dumps({'GOOGL': {'industry': [{
                'effective_from': '2026-12-01', 'effective_through': '2026-12-04',
                'symbols': ['MSFT'], 'coverage': 'partial', 'source': 'test-classification',
            }]}}))
            feed = Path(directory) / 'input.jsonl'
            feed.write_text('\n'.join(json.dumps(item) for item in [
                article(symbols=['GOOGL'], headline='Alphabet release'),
                article(symbols=['MSFT'], headline='Research report'),
            ]))
            records = []
            self.assertEqual(3, load_news_file(feed, records.append, symbols=['QQQ','GOOG','GOOGL'],
                                               exposures=load_exposures(config)))
        self.assertEqual(['GOOGL', 'QQQ', 'GOOGL'], [record['symbol'] for record in records])
        self.assertEqual(['direct', 'constituent', 'industry'],
                         [record['payload']['relevance'][0]['basis'] for record in records])
        self.assertEqual('test-classification', records[2]['payload']['relevance'][0]['mapping_source'])
