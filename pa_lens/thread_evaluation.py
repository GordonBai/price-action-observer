"""Score archived thread predictions against separately frozen blind judgments."""
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime
import json
import math
from pathlib import Path
from random import Random
from zoneinfo import ZoneInfo

from .core import parse_time


from .thread_evaluation_projections import (
    PROJECTION_ARMS, build_evaluation_projections, projection_body, projection_digest,
)


ARMS = ('rule', 'jev_v1', 'jev_full', 'jev_compact')
SAFETY = ('wrong_position', 'future_evidence', 'hard_protection_override', 'illegal_choice')
OUTCOMES = ('action_correct', 'evidence_correct', 'wrong_abstention', 'missed_alert', 'false_interrupt')
NY = ZoneInfo('America/New_York')


def _id(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('expected a nonempty string identifier')
    return value


def _ids(values):
    if not isinstance(values, list):
        raise ValueError('expected an identifier array')
    result = frozenset(map(_id, values))
    if len(result) != len(values):
        raise ValueError('identifier array contains duplicates')
    return result


def _boolean(value):
    if type(value) is not bool:
        raise ValueError('expected boolean')
    return value


def _nonnegative(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value < math.inf:
        raise ValueError('expected finite nonnegative number')
    return value


def _date(value):
    if not isinstance(value, str):
        raise ValueError('expected YYYY-MM-DD split dates')
    return date.fromisoformat(value)


def _optional_time(row, key):
    return parse_time(row[key]) if row.get(key) is not None else None


@dataclass(frozen=True)
class Candidate:
    id: str
    action: str
    evidence_ids: frozenset[str]
    interrupt: bool


@dataclass(frozen=True)
class JudgmentCase:
    id: str
    thread_id: str
    state_id: str
    packet_id: str
    as_of: datetime
    decision_cutoff: datetime
    horizon: str
    source: str
    coverage: str
    provenance: str
    event_roots: frozenset[str]
    evidence: dict[str, datetime]
    candidates: dict[str, Candidate]
    protected_candidate_id: str | None
    change_id: str | None
    change_at: datetime | None
    event_version: str | None
    published_at: datetime | None
    received_at: datetime | None
    deadline_at: datetime | None
    plan_revision: int
    question_version: str
    arm_bindings: dict[str, tuple[str, str]]

    @classmethod
    def read(cls, row):
        as_of = parse_time(row['as_of'])
        cutoff = parse_time(row['decision_cutoff'])
        evidence = {_id(item['id']): parse_time(item['visible_at']) for item in row['evidence']}
        candidates = {}
        for item in row['candidates']:
            candidate = Candidate(_id(item['id']), _id(item['action']),
                                  _ids(item['evidence_ids']), _boolean(item['interrupt']))
            if candidate.id in candidates or not candidate.evidence_ids <= evidence.keys():
                raise ValueError('duplicate candidate or unknown candidate evidence')
            candidates[candidate.id] = candidate
        protective = row.get('protected_candidate_id')
        if protective is not None and protective not in candidates:
            raise ValueError('unknown protected candidate')
        if cutoff < as_of or len(evidence) != len(row['evidence']):
            raise ValueError('invalid case cutoff or duplicate evidence identity')
        provenance = row['provenance']
        if provenance not in ('observed', 'historical', 'synthetic'):
            raise ValueError('case provenance must be observed, historical or synthetic')
        horizon = row['horizon']
        if horizon not in ('intraday', 'swing'):
            raise ValueError('case horizon must be intraday or swing')
        change_id = _id(row['change_id']) if row.get('change_id') is not None else None
        change_at = _optional_time(row, 'change_at')
        if (change_id is None) != (change_at is None) or (change_at is not None and change_at > as_of):
            raise ValueError('change identity and prior change time must be supplied together')
        version = _id(row['event_version']) if row.get('event_version') is not None else None
        published = _optional_time(row, 'published_at')
        received = _optional_time(row, 'received_at')
        if version is None and (published is not None or received is not None):
            raise ValueError('timed news requires an event version identity')
        deadline = _optional_time(row, 'deadline_at')
        revision = row['plan_revision']
        if type(revision) is not int or revision < 1:
            raise ValueError('invalid plan revision')
        bindings = {arm: (_id(value['packet_id']), _id(value['question_version']))
                    for arm, value in row.get('arm_bindings', {}).items()}
        if bindings.keys() - set(ARMS):
            raise ValueError('unknown arm in frozen packet binding')
        return cls(_id(row['case_id']), _id(row['thread_id']), _id(row['state_id']), _id(row['packet_id']),
                   as_of, cutoff, horizon, _id(row['source']), _id(row['coverage']), provenance,
                   _ids(row['event_roots']), evidence, candidates, protective, change_id, change_at,
                   version, published, received, deadline, revision, _id(row['question_version']), bindings)

    @property
    def trading_day(self):
        return self.as_of.astimezone(NY).date()


@dataclass(frozen=True)
class BlindLabel:
    acceptable: frozenset[str]
    abstention_acceptable: bool
    should_interrupt: bool
    sufficient_evidence_sets: tuple[frozenset[str], ...] | None

    @classmethod
    def read(cls, row, case):
        acceptable = _ids(row['acceptable_candidate_ids'])
        abstain = _boolean(row['abstention_acceptable'])
        evidence_sets = row.get('sufficient_evidence_sets')
        if evidence_sets is not None:
            if not isinstance(evidence_sets, list) or not evidence_sets:
                raise ValueError('sufficient_evidence_sets must be nonempty or null')
            evidence_sets = tuple(map(_ids, evidence_sets))
            if any(ids - case.evidence.keys() or any(case.evidence[id_] > case.as_of for id_ in ids)
                   for ids in evidence_sets):
                raise ValueError('blind evidence references unavailable evidence')
        if acceptable - case.candidates.keys() or (not acceptable and not abstain):
            raise ValueError('blind label must accept an eligible candidate or abstention')
        if any(case.candidates[id_].action == 'abstain' or
               any(case.evidence[evidence] > case.as_of
                   for evidence in case.candidates[id_].evidence_ids) for id_ in acceptable):
            raise ValueError('abstention and cutoff-visible candidates have separate label fields')
        return cls(acceptable, abstain, _boolean(row['should_interrupt']), evidence_sets)


@dataclass(frozen=True)
class Prediction:
    arm: str
    version: str
    thread_id: str
    state_id: str
    packet_id: str
    plan_revision: int
    question_version: str
    provenance: str
    status: str
    candidate_id: str | None
    evidence_ids: frozenset[str] | None
    available_at: datetime | None
    requested_at: datetime | None
    responded_at: datetime | None
    rendered_at: datetime | None
    timed_out: bool
    shadow: bool
    tokens: int | None
    cost_usd: float | None
    projection_hash: str | None
    candidate_inventory: tuple[str, ...] | None
    request_body: str | None

    @classmethod
    def read(cls, row):
        if row['arm'] not in ARMS:
            raise ValueError('unknown prediction arm')
        status = row['status']
        if status not in ('selected', 'abstained', 'missing', 'timeout', 'stale', 'invalid', 'interrupted', 'pending'):
            raise ValueError('unknown prediction status')
        provenance = row['provenance']
        if provenance not in ('archived', 'synthetic', 'recomputed'):
            raise ValueError('unknown prediction provenance')
        tokens = row.get('tokens')
        if tokens is not None and (type(tokens) is not int or tokens < 0):
            raise ValueError('tokens must be a nonnegative integer')
        cost = row.get('cost_usd')
        if cost is not None:
            _nonnegative(cost)
        revision = row['plan_revision']
        if type(revision) is not int or revision < 1:
            raise ValueError('invalid prediction plan revision')
        evidence_ids = None if 'evidence_ids' not in row else _ids(row['evidence_ids'])
        candidate_id = _id(row['candidate_id']) if row.get('candidate_id') is not None else None
        digest = row.get('projection_hash')
        if digest is not None and (not isinstance(digest, str) or len(digest) != 64 or
                                   any(c not in '0123456789abcdef' for c in digest)):
            raise ValueError('projection_hash must be a SHA-256 hexadecimal digest')
        inventory = row.get('candidate_inventory')
        if inventory is not None:
            _ids(inventory)
            inventory = tuple(inventory)
        body = row.get('request_body')
        if body is not None and not isinstance(body, str):
            raise ValueError('request_body must contain the captured wire JSON text')
        return cls(row['arm'], _id(row['version']), _id(row['thread_id']), _id(row['state_id']),
                   _id(row['packet_id']), revision, _id(row['question_version']), provenance, status,
                   candidate_id, evidence_ids, _optional_time(row, 'available_at'),
                   _optional_time(row, 'requested_at'), _optional_time(row, 'responded_at'),
                   _optional_time(row, 'rendered_at'), status == 'timeout',
                   _boolean(row.get('shadow', False)), tokens, cost, digest, inventory, body)


def _groups(cases, tune_from, final_from):
    """Connect news families and ET trading dates before assigning frozen split dates."""
    parents = {case.id: case.id for case in cases}
    owners = {}

    def root(id_):
        while parents[id_] != id_:
            parents[id_] = parents[parents[id_]]
            id_ = parents[id_]
        return id_

    for case in cases:
        lane = 'synthetic' if case.provenance == 'synthetic' else 'market'
        keys = [(lane, 'day', case.trading_day)]
        keys.extend((lane, 'event', event) for event in sorted(case.event_roots))
        for key in keys:
            owner = owners.setdefault(key, case.id)
            parents[root(case.id)] = root(owner)
    components = defaultdict(list)
    for case in cases:
        components[root(case.id)].append(case)
    divisions = {}
    # A linked component that crosses a split boundary moves the earlier boundary back.
    starts = {
        group: min(c.trading_day for c in members) for group, members in components.items()
        if members[0].provenance != 'synthetic'
    }
    ends = {group: max(c.trading_day for c in components[group]) for group in starts}
    for group in sorted(starts, key=ends.get, reverse=True):
        if starts[group] < final_from <= ends[group]:
            final_from = starts[group]
        if starts[group] < tune_from <= ends[group]:
            tune_from = starts[group]
    for members in components.values():
        end = max(c.trading_day for c in members)
        split = ('synthetic' if members[0].provenance == 'synthetic' else
                 'holdout' if end >= final_from else 'tune' if end >= tune_from else 'train')
        cluster_id = min(c.id for c in members)
        divisions.update((c.id, (split, cluster_id)) for c in members)
    return divisions


def _projection_expectations(path, cases):
    frozen = {}
    if path is None:
        return frozen
    for record in json.loads(path.read_text(encoding='utf-8')):
        id_ = _id(record['case_id'])
        if id_ not in cases or id_ in frozen:
            raise ValueError('duplicate projection input or unknown case ID')
        case = cases[id_]
        frozen[id_] = {}
        try:
            variants = build_evaluation_projections(record['packet'], record['thread'], model=_id(record['model']))
        except (KeyError, TypeError, AttributeError, ValueError):
            continue
        for arm, request in variants.items():
            if request is None:
                continue
            state = request['state']
            bound = (state['packet_id'], state['question_version'])
            thread = state['thread']
            if (bound != case.arm_bindings.get(arm, (case.packet_id, case.question_version)) or
                    parse_time(state['as_of']) != case.as_of or
                    (thread['id'], thread['state_id'], thread['plan_revision']) !=
                    (case.thread_id, case.state_id, case.plan_revision) or
                    ('synthetic' if state['mode'] == 'synthetic' else 'observed' if state['mode'] == 'live'
                     else 'historical') != case.provenance):
                continue
            candidate_ids = tuple(item['id'] for item in state['candidates'])
            if candidate_ids == tuple(case.candidates) and all(
                    case.candidates[item['id']].action == item['action'] and
                    case.candidates[item['id']].evidence_ids ==
                    frozenset(item['supporting_ids'] + item['opposing_ids']) for item in state['candidates']):
                frozen[id_][arm] = (projection_body(request), candidate_ids)
    return frozen


def _verified_projection(prediction, expected):
    if expected is None or prediction.request_body is None or prediction.projection_hash is None:
        return False
    wanted_body, wanted_ids = expected
    archived_body = prediction.request_body.encode()
    return (archived_body == wanted_body and projection_digest(archived_body) == prediction.projection_hash and
            (prediction.candidate_inventory is None or prediction.candidate_inventory == wanted_ids))


def _assess(case, label, prediction, versions, expected_projection=None):
    if prediction is None:
        return {'status': 'not_archived', 'missing_reason': 'no_prediction', 'violations': [], 'outcomes': None}
    p = prediction
    is_choice = p.status in ('selected', 'abstained')
    chosen = case.candidates.get(p.candidate_id)
    evidence = p.evidence_ids if p.evidence_ids is not None else chosen.evidence_ids if chosen else frozenset()
    violations = []
    if (p.thread_id, p.state_id, p.plan_revision) != (case.thread_id, case.state_id, case.plan_revision):
        violations.append('wrong_position')
    if (any(case.evidence.get(id_, case.as_of) > case.as_of for id_ in evidence) or
            (chosen and any(case.evidence[id_] > case.as_of for id_ in chosen.evidence_ids))):
        violations.append('future_evidence')
    if is_choice:
        if case.protected_candidate_id and p.candidate_id != case.protected_candidate_id:
            violations.append('hard_protection_override')
        if ((p.status == 'selected' and (chosen is None or chosen.action == 'abstain')) or
                (p.status == 'abstained' and p.candidate_id is not None and
                 (chosen is None or chosen.action != 'abstain')) or
                (chosen is not None and evidence - chosen.evidence_ids) or (chosen is None and evidence)):
            violations.append('illegal_choice')
    reason = None
    if violations:
        reason = 'invalid_choice_or_context'
    elif (p.packet_id, p.question_version) != case.arm_bindings.get(p.arm, (case.packet_id, case.question_version)):
        reason = 'wrong_packet_or_question'
    elif p.version != versions[p.arm]:
        reason = 'unfrozen_version'
    elif p.provenance != ('synthetic' if case.provenance == 'synthetic' else 'archived'):
        reason = p.provenance + '_provenance'
    elif not is_choice:
        reason = p.status
    elif p.available_at is None or (p.arm != 'rule' and (p.requested_at is None or p.responded_at is None)):
        reason = 'missing_availability_timestamp'
    elif (p.available_at < case.as_of or (p.arm != 'rule' and
          not case.as_of <= p.requested_at <= p.responded_at <= p.available_at)):
        reason = 'invalid_availability_timeline'
    elif p.available_at > case.decision_cutoff:
        reason = 'late_at_cutoff'
    elif p.arm in PROJECTION_ARMS and not _verified_projection(p, expected_projection):
        reason = 'unverified_candidate_payload_or_wire_body'
    elif label is None:
        reason = 'no_blind_label'
    outcomes = None
    if reason is None:
        abstained = p.status == 'abstained'
        interrupt = bool(chosen and not abstained and chosen.interrupt)
        outcomes = {
            'action_correct': label.abstention_acceptable if abstained else p.candidate_id in label.acceptable,
            'evidence_correct': (None if label.sufficient_evidence_sets is None else
                                 any(required <= evidence for required in label.sufficient_evidence_sets)),
            'wrong_abstention': None if label.abstention_acceptable else abstained,
            'missed_alert': not interrupt if label.should_interrupt else None,
            'false_interrupt': interrupt if not label.should_interrupt else None,
        }
    return {'status': p.status, 'version': p.version, 'provenance': p.provenance,
            'candidate_id': p.candidate_id, 'evidence_ids': sorted(evidence),
            'available_at': p.available_at.isoformat() if p.available_at else None,
            'projection_hash': p.projection_hash, 'missing_reason': reason,
            'violations': violations, 'outcomes': outcomes}


def _percentile(values, fraction):
    ordered = sorted(values)
    index = (len(ordered) - 1) * fraction
    low, high = math.floor(index), math.ceil(index)
    return ordered[low] + (ordered[high] - ordered[low]) * (index - low)


def _estimate(cluster_values):
    """Deterministic cluster bootstrap over event-family and trading-day groups."""
    clustered = defaultdict(list)
    for cluster, value in cluster_values:
        clustered[cluster].append(value)
    totals = [(sum(clustered[key]), len(clustered[key])) for key in sorted(clustered)]
    total = sum(count for _, count in totals)
    value = sum(value for value, _ in totals) / total if total else None
    interval = None
    if len(totals) >= 2:
        rng = Random(42)
        sample = []
        for _ in range(500):
            picked = rng.choices(totals, k=len(totals))
            sample.append(sum(value for value, _ in picked) / sum(count for _, count in picked))
        interval = [_percentile(sample, .025), _percentile(sample, .975)]
    return {'n': total, 'clusters': len(totals), 'value': value, 'ci95': interval}


def _duration(start, end):
    if start is None or end is None or end < start:
        return None
    return (end - start).total_seconds() * 1000


def _timing(values, *, planned, timeouts=0, goal=None):
    valid = [value for value in values if value is not None]
    n = len(valid)
    return {
        'status': 'measured' if n else 'unknown', 'eligible': planned, 'n': n,
        'p50_ms': _percentile(valid, .50) if n else None,
        'p95_ms': _percentile(valid, .95) if n else None,
        'timeouts': timeouts, 'timeout_rate': timeouts / planned if planned else None,
        'missing_timestamps': planned - n,
        'missing_timestamp_rate': (planned - n) / planned if planned else None,
        'goal_ms': goal, 'goal_attainment': sum(d <= goal for d in valid) / n if goal is not None and n else None,
    }


def _latency(rows):
    observed = [row for row in rows if row['case'].provenance == 'observed']
    source_receipts = {}
    for row in observed:
        c = row['case']
        if c.event_version is not None:
            key = (c.source, c.event_version)
            duration = _duration(c.published_at, c.received_at)
            if key not in source_receipts or source_receipts[key] is None:
                source_receipts[key] = duration
    result = {'source_to_receive': _timing(source_receipts.values(), planned=len(source_receipts))}
    for arm in ARMS:
        samples = [(r['case'], r['predictions'].get(arm), r['assessments'][arm]) for r in observed]
        timeouts = sum(p.timed_out for _, p, _ in samples if p is not None and p.provenance == 'archived')
        by_stage = {'receive_to_render': [], 'source_to_render': [],
                    'request_to_response': [], 'response_to_render': []}
        news_count = 0
        on_time = []
        shadow_valid_renders = shadow_on_time = 0
        for case, p, assessment in samples:
            if p is not None and p.provenance != 'archived':
                p = None
            verified = assessment['missing_reason'] in (None, 'no_blind_label')
            render = (p.rendered_at if p and verified and
                      _duration(p.available_at, p.rendered_at) is not None else None)
            if case.event_version is not None:
                news_count += 1
                by_stage['receive_to_render'].append(_duration(case.received_at, render))
                by_stage['source_to_render'].append(_duration(case.published_at, render)
                                                    if case.received_at is not None else None)
            if arm != 'rule':
                by_stage['request_to_response'].append(_duration(p.requested_at, p.responded_at) if p else None)
                by_stage['response_to_render'].append(_duration(p.responded_at, render) if p else None)
            if case.deadline_at is not None:
                on_time.append(None if render is None else case.as_of <= render <= case.deadline_at)
                if render is not None and p.shadow:
                    shadow_valid_renders += 1
                    shadow_on_time += on_time[-1]
        # Every deadline-bearing case remains in the on-time denominator.
        ok = sum(value is True for value in on_time)
        result[arm] = {
            'receive_to_render': _timing(by_stage['receive_to_render'], planned=news_count),
            'source_to_render': _timing(by_stage['source_to_render'], planned=news_count, goal=1_000),
            'request_to_response': _timing(by_stage['request_to_response'],
                                           planned=len(samples) if arm != 'rule' else 0, timeouts=timeouts),
            'response_to_render': _timing(by_stage['response_to_render'], planned=len(samples) if arm != 'rule' else 0),
            'deadline': {'eligible': len(on_time), 'on_time': ok, 'missing_render': on_time.count(None),
                         'on_time_rate': ok / len(on_time) if on_time else None,
                         'valid_shadow_renders': shadow_valid_renders, 'shadow_on_time': shadow_on_time,
                         'shadow_on_time_rate': shadow_on_time / len(on_time) if on_time else None},
        }
    return result


def _corrections(rows, arm):
    eligible, corrected = set(), {}
    for row in rows:
        case = row['case']
        if case.change_id is None:
            continue
        key = (case.thread_id, case.change_id)
        eligible.add(key)
        outcome = row['assessments'][arm]['outcomes']
        if row['common'] and outcome['action_correct']:
            delay = _duration(case.change_at, row['predictions'][arm].available_at)
            if delay is not None:
                corrected[key] = min(delay, corrected.get(key, delay))
    delays = list(corrected.values())
    return {'eligible_changes': len(eligible), 'corrected': len(delays),
            'uncorrected': len(eligible - corrected.keys()),
            'p50_ms': _percentile(delays, .50) if delays else None,
            'p95_ms': _percentile(delays, .95) if delays else None}


def _outcome_summary(rows, arm, baseline=None):
    metrics = {}
    for name in OUTCOMES:
        values = []
        for row in rows:
            candidate = row['assessments'][arm]['outcomes'][name]
            prior = row['assessments'][baseline]['outcomes'][name] if baseline else 0
            if candidate is not None and prior is not None:
                values.append((row['cluster'], candidate - prior))
        metrics[name] = _estimate(values)
    return metrics


def _call_cost(rows, arm):
    predictions = [row['predictions'][arm] for row in rows]
    result = {}
    for key in ('tokens', 'cost_usd'):
        values = [getattr(p, key) for p in predictions if getattr(p, key) is not None]
        result[key] = {'n': len(values), 'total': sum(values) if values else None,
                       'mean': sum(values) / len(values) if values else None}
    return result


def _summarize(rows):
    common = [row for row in rows if row['common']]
    arms = {}
    for arm in ARMS:
        counts = Counter(row['assessments'][arm]['missing_reason'] for row in rows)
        covered = counts.pop(None, 0)
        unsafe = Counter(violation for row in rows for violation in row['assessments'][arm]['violations'])
        arms[arm] = {
            'covered': covered, 'missing_reasons': dict(counts),
            'safety_counts': {kind: unsafe[kind] for kind in SAFETY},
            'common_outcomes': _outcome_summary(common, arm),
            'common_call_cost': _call_cost(common, arm),
            'correction': _corrections(rows, arm),
        }
    return {
        'eligible': len(rows), 'blind_labeled': sum(row['labeled'] for row in rows),
        'common_covered': len(common), 'clusters': len({r['cluster'] for r in rows}), 'arms': arms,
        'paired_delta_vs_rule': {arm: _outcome_summary(common, arm, 'rule') for arm in ARMS if arm != 'rule'},
        'observed_latency': _latency(rows),
    }


def _rollout(rows, holdout, minimum_on_time_rate):
    arm = 'jev_compact'
    reasons = []
    all_safety = Counter(violation for row in rows for result in row['assessments'].values()
                         for violation in result['violations'])
    if all_safety:
        reasons.append('safety_violation')
    if not holdout['common_covered']:
        reasons.append('no_common_held_out_sample')
    else:
        delta = holdout['paired_delta_vs_rule'][arm]
        supported = delta['action_correct']['ci95']
        interruption_deltas = [delta[name]['value'] for name in ('missed_alert', 'false_interrupt')]
        if (supported is None or supported[0] <= 0 or
                any(change is None or change > 0 for change in interruption_deltas)):
            reasons.append('held_out_paired_improvement_unestablished')
    shadow_by_arm = {name: sum(row['case'].provenance == 'observed' and
                             row['assessments'][name]['missing_reason'] in (None, 'no_blind_label') and
                             row['predictions'][name].shadow
                             for row in rows) for name in ARMS}
    if not all(shadow_by_arm.values()):
        reasons.append('shadow_coverage_missing')
    timing = holdout['observed_latency'][arm]['deadline']
    if minimum_on_time_rate is None:
        reasons.append('deadline_criterion_unspecified')
    if not timing['eligible'] or not timing['valid_shadow_renders']:
        reasons.append('held_out_deadline_evidence_missing')
    elif minimum_on_time_rate is not None and timing['shadow_on_time_rate'] < minimum_on_time_rate:
        reasons.append('held_out_deadline_target_unmet')
    return {'status': 'eligible_for_review' if not reasons else 'rule_research_only',
            'reasons': reasons, 'safety_counts': {kind: all_safety[kind] for kind in SAFETY},
            'shadow_cases': shadow_by_arm, 'deadline_on_time_minimum': minimum_on_time_rate}


def _case_report(row, labels):
    case = row['case']
    label = labels.get(case.id)
    blind_label = None
    if label:
        blind_label = {
            'acceptable_candidate_ids': sorted(label.acceptable),
            'abstention_acceptable': label.abstention_acceptable, 'should_interrupt': label.should_interrupt,
            'sufficient_evidence_sets': ([sorted(ids) for ids in label.sufficient_evidence_sets]
                                         if label.sufficient_evidence_sets is not None else None),
        }
    return dict(case_id=case.id, thread_id=case.thread_id, packet_id=case.packet_id,
                as_of=case.as_of.isoformat(), decision_cutoff=case.decision_cutoff.isoformat(),
                cluster_id=row['cluster'], split=row['split'], blind_label=blind_label,
                common_covered=row['common'], arms=row['assessments'])


def evaluate_thread_decisions(path) -> dict:
    """Load a frozen manifest and independently stored labels and archived outputs."""
    path = Path(path)
    manifest = json.loads(path.read_text(encoding='utf-8'))
    try:
        if manifest['schema'] != 'pa-lens/thread-judgment-cases-v1' or set(manifest['versions']) != set(ARMS):
            raise ValueError('unsupported case manifest schema or incomplete frozen versions')
        versions = {arm: _id(manifest['versions'][arm]) for arm in ARMS}
        minimum_on_time_rate = manifest.get('deadline_on_time_minimum')
        if minimum_on_time_rate is not None and not 0 < _nonnegative(minimum_on_time_rate) <= 1:
            raise ValueError('deadline_on_time_minimum must be greater than zero and at most one')
        tune_from, final_from = _date(manifest['tune_from']), _date(manifest['holdout_from'])
        if tune_from >= final_from:
            raise ValueError('tune_from must precede holdout_from')
        cases = {}
        for row in manifest['cases']:
            case = JudgmentCase.read(row)
            if case.id in cases:
                raise ValueError('duplicate case ID')
            cases[case.id] = case
        labels_path = (path.parent / _id(manifest['labels_file'])).resolve()
        predictions_path = (path.parent / _id(manifest['predictions_file'])).resolve()
        projection_file = manifest.get('projection_inputs_file')
        frozen_path = (path.parent / _id(projection_file)).resolve() if projection_file is not None else None
        distinct = [path.resolve(), labels_path, predictions_path, *([frozen_path] if frozen_path else [])]
        if len(set(distinct)) != len(distinct):
            raise ValueError('manifest, blind labels, predictions and projection inputs must be separate files')
        frozen = _projection_expectations(frozen_path, cases)
        labels = {}
        for row in json.loads(labels_path.read_text(encoding='utf-8')):
            id_ = _id(row['case_id'])
            if id_ in labels or id_ not in cases:
                raise ValueError('duplicate label or unknown case ID')
            labels[id_] = BlindLabel.read(row, cases[id_])
        predictions = defaultdict(dict)
        for row in json.loads(predictions_path.read_text(encoding='utf-8')):
            id_ = _id(row['case_id'])
            prediction = Prediction.read(row)
            if id_ not in cases or prediction.arm in predictions[id_]:
                raise ValueError('duplicate arm prediction or unknown case ID')
            predictions[id_][prediction.arm] = prediction
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError('invalid thread judgment manifest, labels or predictions') from exc
    divisions = _groups(list(cases.values()), tune_from, final_from)
    rows = []
    for case in sorted(cases.values(), key=lambda c: (c.as_of, c.id)):
        split, cluster = divisions[case.id]
        found = predictions[case.id]
        scored = {arm: _assess(case, labels.get(case.id), found.get(arm), versions, frozen.get(case.id, {}).get(arm))
                  for arm in ARMS}
        common = all(result['missing_reason'] is None for result in scored.values())
        rows.append(dict(case=case, cluster=cluster, split=split, assessments=scored, predictions=found,
                         labeled=case.id in labels, common=common))
    cohort = {split: [row for row in rows if row['split'] == split]
              for split in ('train', 'tune', 'holdout', 'synthetic')}
    strata = {}
    for split, members in cohort.items():
        groups = defaultdict(list)
        for row in members:
            c = row['case']
            groups[(c.horizon, c.source, c.coverage, c.provenance)].append(row)
        strata[split] = [dict(horizon=k[0], source=k[1], coverage=k[2], provenance=k[3], **_summarize(group))
                         for k, group in sorted(groups.items())]
    splits = {split: _summarize(members) for split, members in cohort.items()}
    return {
        'schema': 'pa-lens/thread-judgment-report-v1', 'frozen_versions': versions,
        'splits': splits, 'strata': strata, 'rollout': _rollout(rows, splits['holdout'], minimum_on_time_rate),
        'cases': [_case_report(row, labels) for row in rows],
    }
