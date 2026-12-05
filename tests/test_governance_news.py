import unittest
from datetime import timedelta
from tempfile import TemporaryDirectory
from pathlib import Path

from pa_lens import governance
from pa_lens.news import normalize_news
from pa_lens.service import Journal
from pa_lens.thread_decisions import build_thread_request, compile_thread_packet
from pa_lens.thread_monitor import _event_times, _optional_time, _origins, _version_order, signals_at
from tests.test_thread_monitor import open_thread, market_at


POLICY = {'issuers': {'NVDA': ['NVIDIA']}, 'announcement_publishers': ['wire']}
START = _optional_time('2026-12-04T15:00:00Z')
DEPART = 'NVIDIA Announces CEO Resignation and Leadership Transition'
RESTORE = 'NVIDIA Board Reinstates Jane Doe as President and CEO'


def article(ident, headline, hours, **fields):
    when = (START + timedelta(hours=hours)).isoformat()
    body = {'id': ident, 'source': 'wire', 'headline': headline, 'symbols': ['NVDA'],
            'created_at': when, **fields}
    row = normalize_news(body, source='alpaca', received_at=when, mode='synthetic',
                         holdings=(), named_issuers=['NVDA'], symbol='SOXL')
    row['id'] = ident
    return row


def fold(rows, hours):
    cutoff = START + timedelta(hours=hours)
    visible = [row for row in rows if _event_times(row)[1] <= cutoff]
    thread = {'symbol': 'SOXL', 'plan': {'interruption_policy': {'leadership_risk': POLICY}}}
    return governance.states(visible, thread, cutoff, _version_order, _event_times, _optional_time, _origins)


class LeadershipNewsTests(unittest.TestCase):
    def test_issue_attribution_and_transition_clauses(self):
        cases = {
            DEPART: 'departure', RESTORE: 'reinstated',
            'NVIDIA CEO Jane Doe Resigns': 'departure',
            'NVIDIA Announces CEO Resignation and Reports Third-Quarter Results': 'departure',
            'NVIDIA Board Reinstates Jane Doe as CEO; successor not yet named': 'reinstated',
            'NVIDIA Board Reportedly Considering CEO Removal': 'reported',
            'NVIDIA CEO Says COO Resigns After Probe': None,
            "NVIDIA CEO confirms rival's CEO resigns": None,
            'NVIDIA denies CEO removal reports': None, 'NVIDIA will not reinstate former CEO': None,
            'Government pushes NVIDIA to reinstate Jane Doe as CEO': None,
            'NVIDIA Faces Lawsuits Following CEO Resignation': None,
            'NVIDIA announces CEO resignation as part of planned succession': None,
            'NVIDIA announces software product following CEO resignation': None,
        }
        for headline, expected in cases.items():
            with self.subTest(headline=headline):
                result = governance.transition(article(1, headline, 0), POLICY) or {}
                self.assertEqual(expected, result.get('transition'))
        self.assertEqual('reported', governance.transition(article(1, DEPART, 0, source='unknown'), POLICY)['transition'])
        self.assertIsNone(governance.transition(article(1, RESTORE, 0, source='unknown'), POLICY))

    def test_asof_supersession_retraction_and_expiry(self):
        rumor = article(1, 'NVIDIA Board Reportedly Considering CEO Removal', 0)
        released = article(2, DEPART, 1)
        resolved = article(3, RESTORE, 100)
        self.assertEqual('watch', fold([rumor, released, resolved], 0)['NVDA']['status'])
        self.assertEqual('active', fold([rumor, released, resolved], 99)['NVDA']['status'])
        self.assertEqual('resolved', fold([rumor, released, resolved], 101)['NVDA']['status'])
        self.assertEqual({}, fold([rumor, released, resolved], 130))
        updated = (START + timedelta(hours=103)).isoformat()
        edited = article(2, DEPART, 1, updated_at=updated)
        self.assertEqual('resolved', fold([released, resolved, edited], 104)['NVDA']['status'])
        revoked = article(2, DEPART, 1, updated_at=updated, withdrawn=True)
        self.assertEqual({}, fold([released, revoked], 104))
        expiry = (START + timedelta(hours=4)).isoformat()
        self.assertEqual('expired', fold([article(1, DEPART, 0, expires_at=expiry)], 5)['NVDA']['status'])
        self.assertEqual('active', fold([article(1, DEPART, 0, expires_at='malformed')], 25)['NVDA']['status'])

    def test_worker_authorizes_only_explicit_public_issuer_tags(self):
        from pa_lens.thread_decision_worker import _policy_allows
        fact = dict(id='evidence:8', kind='news', source='alpaca', mode='live', event_at=START.isoformat(),
                    received_at=START.isoformat(), known_at=START.isoformat(), original_id='8', version='1',
                    exposure=[{'basis': 'plan_issuer', 'symbols': ['NVDA']}])
        state = dict(mode='live', as_of=START.isoformat(), thread={'named_public_issuers': ['NVDA']},
                     evidence_index={'evidence:8': fact}, price_action={'conditions': {}}, microstructure={})
        self.assertTrue(_policy_allows({'state': state}, {'alpaca'}, {}))
        self.assertFalse(_policy_allows({'state': state}, {'different_source'}, {}))
        state['thread']['named_public_issuers'] = ['AMD']
        self.assertFalse(_policy_allows({'state': state}, {'alpaca'}, {}))
        state['thread']['named_public_issuers'] = ['NVDA']
        fact['exposure'][0]['mapping_source'] = 'private holdings'
        self.assertFalse(_policy_allows({'state': state}, {'alpaca'}, {}))

    def test_persisted_flat_plan_forbids_new_risk_and_resolves_on_matching_issuer(self):
        with TemporaryDirectory() as folder:
            journal = Journal(Path(folder) / 'test.sqlite3')
            try:
                policy = {'leadership_risk': POLICY}
                open_thread(journal, 'risk', 'swing', policy, symbol='SOXL')
                open_thread(journal, 'ordinary', 'swing', {}, symbol='SOXL')
                self.assertEqual({'SOXL': {'NVDA'}}, journal.named_news_issuers_at(START))
                for row in (article(1, DEPART, 0), article(2, RESTORE, 100)):
                    row.pop('id')
                    journal.append_evidence(row)
                def view(thread_id, hours):
                    return signals_at(journal.conn, thread_id, as_of=START+timedelta(hours=hours),
                                      market_at=market_at, mode='replay')
                self.assertFalse(view('ordinary', 2)['active_news'])
                active = view('risk', 73)
                self.assertEqual('defer_governance_entry', active['rule_signal'])
                thread = journal.thread_at('risk', as_of=START+timedelta(hours=73))
                packet = compile_thread_packet(active, thread, mode='replay',
                                               stream={'symbol': 'SOXL','source': 'feed','timeframe': '5'})
                req = build_thread_request(packet, thread, packet['candidates'], model='jev-test')
                state = req['state']
                self.assertEqual(['defer_governance_entry', 'abstain'], [c['action'] for c in state['candidates']])
                self.assertEqual('issuer_attributed_report', state['governance_events'][0]['attribution'])
                self.assertEqual(['NVDA'], state['thread']['named_public_issuers'])
                self.assertNotEqual('defer_governance_entry', view('risk', 102)['rule_signal'])
            finally:
                journal.close()
