"""Create a fresh, invented GOOGL demo and run TypeSafe on its frozen anchors.

Run `python -m examples.pa.thread_demo_jev --dir <new directory>` with
JEV_PROVIDER=typesafe and JEV_API_KEY set. Each result retains its actual
receipt and is displayed only as a retrospective synthetic judgment.
"""
import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from pa_lens.jev import typesafe_transport
from pa_lens.service import Journal
from pa_lens.thread_decision_worker import _call
from pa_lens.thread_decisions import (
    build_thread_request, finish_thread_decision, record_thread_decision,
    resolve_thread_choice, unavailable_thread_choice,
)
from pa_lens.thread_recompute import SYNTHETIC_PROBE
from .thread_demo import seed
from .thread_demo_tape import PRICE_BASIS, SOURCE


def run(directory, transport, model='jev-1.14.0'):
    # Reserve an unused directory before seeding. Inputs to this probe come
    # exclusively from the fixed local fixture, including every news headline.
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    demo = seed(directory)
    journal = Journal(demo['database'])
    rows = []

    def now():
        return datetime.now(timezone.utc)

    try:
        anchors = json.loads(Path(demo['replay_anchors'][demo['replay_session']]).read_text())
        for anchor in anchors:
            if anchor['id'] not in {'opening', 'news', 'failure', 'protection'}:
                continue
            for thread_id in ('A', 'B'):
                cutoff = anchor['as_of']
                thread = journal.thread_at(thread_id, as_of=cutoff)
                packet = journal.build_thread_packet_at(thread_id, as_of=cutoff, mode='synthetic',
                                                        source_provenance={SOURCE: {'price_basis': PRICE_BASIS}})
                request = build_thread_request(packet, thread, packet['candidates'], model=model)
                with journal.conn:
                    record_thread_decision(journal.conn, packet, available_at=now(), request=request,
                                           work_id=SYNTHETIC_PROBE)
                response, error, audit = _call(transport, request, now=now)
                if error:
                    verdict = unavailable_thread_choice(error, **audit)
                else:
                    verdict = resolve_thread_choice(response, request, current_revision=thread,
                                                    now=audit['responded_at']) | audit
                with journal.conn:
                    finish_thread_decision(journal.conn, packet, verdict, available_at=audit['responded_at'],
                                           response=response)
                rows.append(dict(anchor=anchor['id'], thread_id=thread_id, rule=packet['rule']['action'],
                                 status=verdict['status'], action=(verdict['selection'] or {}).get('action'),
                                 reason=verdict['reason'], elapsed_ms=audit['elapsed_ms'],
                                 depth_levels=(packet['microstructure']['depth'] or {}).get('sent_levels')))
    finally:
        journal.close()
    return dict(demo=demo, judgements=rows)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dir', type=Path, required=True, help='new directory for the synthetic database')
    args = parser.parse_args()
    transport = typesafe_transport()
    if transport is None:
        parser.error('set JEV_PROVIDER=typesafe and JEV_API_KEY to run the synthetic probe')
    try:
        print(json.dumps(run(args.dir, transport), ensure_ascii=False, indent=2))
    except FileExistsError:
        parser.error('the output directory must be new')
