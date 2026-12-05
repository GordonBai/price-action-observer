"""Display a deliberately retrospective decision at its exact replay anchor."""

from datetime import timedelta

from .thread_decisions import _time, archived_thread_decisions, thread_context_key

SYNTHETIC_PROBE = 'synthetic-demo-recomputation'


def thread_recomputation_at(conn, thread_id, *, as_of, state_id, signal):
    """Return a separately identified recomputation without advancing the replay clock."""
    anchor = _time(as_of)
    records = archived_thread_decisions(conn, thread_id, start=anchor, end=anchor + timedelta(microseconds=1))
    context = thread_context_key(signal)
    matches = [row for row in records
               if row['state_id'] == state_id and row['context_key'] == context
               and row['market_snapshot_id'] == signal['market_snapshot_id']
               and row['mode'] == 'synthetic' and row['provenance']['work_id'] == SYNTHETIC_PROBE
               and row['actual_response_at'] is not None]
    if not matches:
        return None
    row = max(matches, key=lambda candidate: candidate['actual_response_at'])
    return dict(row['jev'], source='synthetic_offline_recomputed', decision_as_of=row['as_of'],
                recomputed_at=row['actual_response_at'], packet_id=row['packet_id'],
                cited_evidence=row['cited_evidence'])
