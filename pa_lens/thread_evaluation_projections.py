"""Offline reproduction of actual TypeSafe wire bodies from one frozen Thread packet."""
from hashlib import sha256

from .decision_packet import canonical_json
from .jev import BODY_LIMIT
from .thread_decisions import QUESTION_VERSION, _hash, _time, _visible, _wire_request, build_thread_request


PROJECTION_ARMS = ('jev_full', 'jev_compact')


def build_evaluation_projections(packet, thread, *, model):
    """Keep the rule-admitted candidate records intact across both prompt variants."""
    raw_packet = {key: value for key, value in packet.items() if key != 'packet_id'}
    if packet['packet_id'] != _hash(raw_packet):
        raise ValueError('evaluation packet does not match its frozen digest')
    cutoff = _time(packet['as_of'])
    evidence = packet['evidence_index']
    if any(row['kind'] != 'plan' and not _visible(row, cutoff) for row in evidence.values()):
        raise ValueError('evaluation packet contains evidence unavailable at its cutoff')
    compact = build_thread_request(packet, thread, packet['candidates'], model=model,
                                   question_version=QUESTION_VERSION)
    full_state = {key: value for key, value in compact['state'].items() if key != 'projection_hash'}
    # Full retains each causal evidence version carried by the signed-off packet.
    # The normal runtime projection keeps the same admitted choices and may trim evidence.
    full_state.update(evidence_index=evidence, truncation=dict.fromkeys(full_state['truncation'], 0))
    full = _wire_request(full_state, model)
    if len(canonical_json(full).encode()) > BODY_LIMIT:
        full = None
    return {'jev_full': full, 'jev_compact': compact}


def projection_body(request):
    """Match the exact UTF-8 serializer used by the TypeSafe transport."""
    return canonical_json(request).encode()


def projection_digest(body):
    return sha256(body).hexdigest()
