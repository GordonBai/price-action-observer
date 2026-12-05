from datetime import timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pa_lens.core import parse_time
from pa_lens.thread_evaluation import ARMS, JudgmentCase, evaluate_thread_decisions
from pa_lens.thread_evaluation_projections import build_evaluation_projections, projection_body, projection_digest
from tests.test_thread_decisions import fixture, packet_and_request


DAY = '2026-12-04'
AS_OF = f'{DAY}T15:00:00Z'
CUTOFF = f'{DAY}T15:00:05Z'


def _case(id_='c1', day=DAY, event_roots=('issuer-update',), **overrides):
    return dict(case_id=id_, thread_id='A', state_id='A-state', packet_id=f'p-{id_}', plan_revision=1,
                question_version='v2', as_of=f'{day}T15:00:00Z', decision_cutoff=f'{day}T15:00:05Z',
                horizon='intraday', source='issuer', coverage='news-only', provenance='observed',
                event_roots=list(event_roots), evidence=[dict(id='e1', visible_at=f'{day}T15:00:00Z')],
                candidates=[dict(id='review', action='review_thesis', evidence_ids=['e1'], interrupt=True),
                            dict(id='abstain', action='abstain', evidence_ids=[], interrupt=False)]) | overrides


def _label(case_id, **overrides):
    return dict(case_id=case_id, acceptable_candidate_ids=['review'], abstention_acceptable=False,
                should_interrupt=True, sufficient_evidence_sets=[['e1']]) | overrides


def _predictions(case, **overrides):
    return [dict(case_id=case['case_id'], arm=arm, version='frozen', thread_id=case['thread_id'],
                 state_id=case['state_id'], packet_id=case['packet_id'], plan_revision=case['plan_revision'],
                 question_version='v2', provenance='archived', status='selected', candidate_id='review',
                 evidence_ids=['e1'], candidate_inventory=['review', 'abstain'], projection_hash='1' * 64,
                 available_at=case['as_of'], requested_at=case['as_of'], responded_at=case['as_of']) | overrides
            for arm in ARMS]


def _captured_case(id_='c1', day=DAY):
    thread, signal = fixture(thread_id='A')
    # Real runtime compiler and serializer over a synthetic test fixture. The
    # long headline distinguishes the full body from the normal projection.
    news = dict(evidence=dict(evidence_id=77, source='fiction-news', original_id='fixture', version='1',
                              event_at=f'{DAY}T15:04:01Z', known_at=f'{DAY}T15:04:02Z',
                              received_at=f'{DAY}T15:04:02Z', mode='live'),
                headline='X' * 2050, withdrawn=False, expired=False)
    signal['active_news'] = [dict(family_id='case-news', versions=[news], urgency='none', thesis_effect='none',
                                  evidence_ids=[77], support_evidence_ids=[], opposing_evidence_ids=[],
                                  corroborated_claim_ids=[])]
    thread, signal = json.loads(json.dumps([thread, signal]).replace(DAY, day))
    packet, _ = packet_and_request(thread, signal)
    model = 'fixture-model'
    frozen = dict(case_id=id_, packet=packet, thread=thread, model=model)
    variants = build_evaluation_projections(packet, thread, model=model)
    canonical = variants['jev_compact']['state']
    candidates = [dict(id=c['id'], action=c['action'], evidence_ids=c['supporting_ids'] + c['opposing_ids'],
                       interrupt=c['action'] == 'setup_confirmed') for c in canonical['candidates']]
    records = [dict(id=id_, visible_at=row.get('known_at') or packet['as_of'])
               for id_, row in packet['evidence_index'].items()]
    cutoff = parse_time(packet['as_of'])
    case = _case(id_, day, event_roots=(id_,), as_of=packet['as_of'],
                 decision_cutoff=(cutoff + timedelta(seconds=5)).isoformat(),
                 deadline_at=(cutoff + timedelta(seconds=1)).isoformat(), candidates=candidates, evidence=records,
                 state_id=thread['state_id'], plan_revision=thread['plan_revision'], packet_id=packet['packet_id'],
                 question_version=canonical['question_version'])
    preds = _predictions(case, candidate_id=candidates[0]['id'], evidence_ids=candidates[0]['evidence_ids'],
                         question_version=case['question_version'], shadow=True)
    for p in preds:
        if p['arm'] in variants:
            body = projection_body(variants[p['arm']])
            p.update(request_body=body.decode(), projection_hash=projection_digest(body),
                     candidate_inventory=[c['id'] for c in candidates])
    return case, frozen, preds


class ThreadEvaluationTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / 'manifest.json'

    def _write(self, cases, labels, predictions, captures=(), **options):
        self.path.write_text(json.dumps({
            'schema': 'pa-lens/thread-judgment-cases-v1', 'tune_from': '2026-12-02',
            'holdout_from': '2026-12-04', 'versions': dict.fromkeys(ARMS, 'frozen'),
            'cases': cases, 'labels_file': 'labels.json', 'predictions_file': 'predictions.json',
            'projection_inputs_file': 'projection_inputs.json',
        } | options))
        (self.root / 'projection_inputs.json').write_text(json.dumps(list(captures)))
        (self.root / 'labels.json').write_text(json.dumps(labels))
        (self.root / 'predictions.json').write_text(json.dumps(predictions))
        return evaluate_thread_decisions(self.path)

    def test_transitive_syndication_revision_and_threads_stay_in_one_split(self):
        cases = [_case('original', '2026-12-01', ['news-root']),
                 _case('revision', '2026-12-04', ['news-root', 'syndication-root']),
                 _case('syndication', '2026-12-07', ['syndication-root']),
                 _case('other-thread', '2026-12-07', [], thread_id='B'),
                 _case('intervening', '2026-12-03', ['unrelated'])]
        report = self._write(cases, [], [])
        rows = {row['case_id']: row for row in report['cases']}
        self.assertEqual({row['split'] for row in rows.values()}, {'holdout'})
        linked = {row['cluster_id'] for id_, row in rows.items() if id_ != 'intervening'}
        self.assertEqual(len(linked), 1)
        self.assertNotIn(rows['intervening']['cluster_id'], linked)

    def test_missing_and_late_variants_keep_denominator_and_no_false_abstention(self):
        case = _case()
        predictions = _predictions(case)
        predictions[2]['responded_at'] = predictions[2]['available_at'] = f'{DAY}T15:00:07Z'
        predictions.pop()
        report = self._write([case], [_label('c1')], predictions)
        split = report['splits']['holdout']
        self.assertEqual((split['eligible'], split['common_covered']), (1, 0))
        self.assertEqual(split['arms']['jev_full']['missing_reasons'], {'late_at_cutoff': 1})
        self.assertEqual(split['arms']['jev_compact']['missing_reasons'], {'no_prediction': 1})
        self.assertIsNone(split['arms']['rule']['common_outcomes']['wrong_abstention']['value'])
        self.assertEqual(report['rollout']['status'], 'rule_research_only')

    def test_blind_labels_only_change_scoring_of_identical_archived_predictions(self):
        case, capture, predictions = _captured_case()
        accept, abstain = case['candidates'][0], case['candidates'][-1]
        predictions[3].update(status='abstained', candidate_id=abstain['id'], evidence_ids=[])
        first = self._write([case], [_label('c1', acceptable_candidate_ids=[accept['id']],
                                          sufficient_evidence_sets=[accept['evidence_ids']])], predictions, [capture])
        case_before = self.path.read_bytes()
        preds_before = (self.root / 'predictions.json').read_bytes()
        capture_before = (self.root / 'projection_inputs.json').read_bytes()
        second = self._write([case], [_label('c1', acceptable_candidate_ids=[], abstention_acceptable=True,
                                            should_interrupt=False, sufficient_evidence_sets=[[]])], predictions,
                             [capture])
        self.assertEqual((self.root / 'projection_inputs.json').read_bytes(), capture_before)
        self.assertEqual(self.path.read_bytes(), case_before)
        self.assertEqual((self.root / 'predictions.json').read_bytes(), preds_before)
        self.assertNotIn('acceptable_candidate_ids', JudgmentCase.__dataclass_fields__)
        before = first['splits']['holdout']['arms']['jev_compact']['common_outcomes']
        after = second['splits']['holdout']['arms']['jev_compact']['common_outcomes']
        self.assertEqual(before['wrong_abstention']['value'], 1)
        self.assertEqual(before['missed_alert']['value'], 1)
        self.assertEqual(after['action_correct']['value'], 1)
        self.assertIsNone(after['action_correct']['ci95'])

    def test_invalid_future_reference_and_risk_override_are_visible_outside_mask(self):
        case = _case(protected_candidate_id='review')
        case['evidence'].append(dict(id='future', visible_at=f'{DAY}T15:00:06Z'))
        predictions = _predictions(case)
        predictions[3].update(status='abstained', candidate_id='abstain', evidence_ids=['future'], state_id='other')
        report = self._write([case], [_label('c1')], predictions)
        self.assertEqual(report['splits']['holdout']['common_covered'], 0)
        self.assertEqual(set(report['rollout']['safety_counts'].values()), {1})

    def test_observed_latency_timeout_and_historical_gap_have_distinct_denominators(self):
        observed = _case(event_version='n1/v1', published_at=f'{DAY}T14:59:59.650Z',
                         received_at=f'{DAY}T14:59:59.750Z', deadline_at=f'{DAY}T15:00:01Z')
        history = _case('history', provenance='historical', event_version='n2/v1',
                        published_at=f'{DAY}T14:59:55Z', received_at=f'{DAY}T14:59:59Z')
        predictions = _predictions(observed, rendered_at=f'{DAY}T15:00:00.100Z')
        predictions[3].update(status='timeout', rendered_at=None, requested_at=AS_OF,
                              responded_at=None, available_at=None)
        report = self._write([observed, history], [_label('c1')], predictions)
        latency = report['splits']['holdout']['observed_latency']
        self.assertEqual(latency['source_to_receive']['n'], 1)
        self.assertEqual(latency['rule']['source_to_render']['p50_ms'], 450)
        self.assertEqual(latency['rule']['source_to_render']['goal_attainment'], 1)
        self.assertEqual(latency['jev_compact']['request_to_response']['timeouts'], 1)
        self.assertIsNone(latency['jev_compact']['source_to_render']['goal_attainment'])
        self.assertEqual(latency['jev_compact']['deadline']['eligible'], 1)

    def test_forged_digests_and_changed_candidate_payload_do_not_cover(self):
        case, capture, predictions = _captured_case()
        accepted = case['candidates'][0]
        labels = [_label('c1', acceptable_candidate_ids=[accepted['id']],
                         sufficient_evidence_sets=[accepted['evidence_ids']])]
        full, compact = predictions[2:]
        self.assertNotEqual(full['request_body'], compact['request_body'])
        positive = self._write([case], labels, predictions, [capture])
        self.assertEqual(positive['splits']['holdout']['common_covered'], 1)
        full['projection_hash'] = '0' * 64
        compact_request = json.loads(compact['request_body'])
        compact_request['state']['candidates'][0]['trigger'] = '99999'
        body = projection_body(compact_request)
        compact.update(request_body=body.decode(), projection_hash=projection_digest(body))
        result = self._write([case], labels, predictions, [capture])
        holdout = result['splits']['holdout']
        self.assertEqual(holdout['common_covered'], 0)
        for arm in ('jev_full', 'jev_compact'):
            self.assertEqual(holdout['arms'][arm]['missing_reasons'], {'unverified_candidate_payload_or_wire_body': 1})

    def test_rollout_requires_deadline_target_and_excludes_wrong_packet_renders(self):
        cases, captures, labels, predictions = [], [], [], []
        for index, day in enumerate(('2026-12-04', '2026-12-07', '2026-12-08', '2026-12-09')):
            id_ = f'c{index}'
            case, capture, preds = _captured_case(id_, day)
            selected, abstain = case['candidates'][0], case['candidates'][-1]
            needs_alert = index % 2 == 0
            label = _label(id_, acceptable_candidate_ids=[selected['id']] if needs_alert else [],
                           abstention_acceptable=not needs_alert, should_interrupt=needs_alert,
                           sufficient_evidence_sets=None)
            for p in preds:
                if (p['arm'] == 'jev_compact') != needs_alert:
                    p.update(status='abstained', candidate_id=abstain['id'], evidence_ids=[])
                p['rendered_at'] = (parse_time(case['as_of']) + timedelta(seconds=2)).isoformat()
            cases.append(case)
            captures.append(capture)
            labels.append(label)
            predictions.extend(preds)
        result = self._write(cases, labels, predictions, captures, deadline_on_time_minimum=.50)
        self.assertEqual(result['rollout']['reasons'], ['held_out_deadline_target_unmet'])
        timing = result['splits']['holdout']['observed_latency']['jev_compact']['deadline']
        self.assertEqual((timing['eligible'], timing['on_time_rate']), (4, 0))
        for p in predictions:
            p['rendered_at'] = p['available_at']
        passing = self._write(cases, labels, predictions, captures, deadline_on_time_minimum=.50)
        self.assertEqual(passing['rollout']['status'], 'eligible_for_review')
        for p in predictions:
            if p['arm'] == 'jev_compact':
                p['packet_id'] = 'wrong-packet'
        wrong_packet = self._write(cases, labels, predictions, captures, deadline_on_time_minimum=.50)
        timing = wrong_packet['splits']['holdout']['observed_latency']['jev_compact']['deadline']
        self.assertEqual((timing['eligible'], timing['valid_shadow_renders'], timing['on_time']), (4, 0, 0))
        self.assertIn('held_out_deadline_evidence_missing', wrong_packet['rollout']['reasons'])

    def test_empty_sample_has_unknown_latency_and_no_rollout(self):
        report = self._write([], [], [])
        self.assertEqual(report['splits']['holdout']['observed_latency']['source_to_receive']['status'], 'unknown')
        self.assertEqual(report['splits']['holdout']['common_covered'], 0)
        self.assertIn('no_common_held_out_sample', report['rollout']['reasons'])


if __name__ == '__main__':
    unittest.main()
