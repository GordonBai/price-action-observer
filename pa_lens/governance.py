"""Point-in-time CEO leadership transitions for explicitly named plan exposures."""
from datetime import timedelta
import re


# Match the issuer as the subject. Commentary about a resignation, a rumored
# return, or a past CEO speaking at a conference is not a change of office.
_OFFICE = r'(?:CEO|chief executive(?: officer)?)'
_REPORT = re.compile(r'\b(?:reportedly|reports?|rumou?rs?|could|may|might|consider(?:s|ing)?|weighs|plans? to|seeks? to|denies|denied|not|unlikely|urges?|calls? for)\b', re.I)
# Names after the office must look like names; subordinate officers and a
# reporting verb must never be interpreted as the CEO personally departing.
_NAME = r"(?:(?!(?:says|confirms|announces|reports|denies|warns|expects|names|explains|CFO|COO|CTO|hears)\b)(?-i:[A-Z][a-zA-Z’'-]+)(?:\s+(?-i:[A-Z][a-zA-Z’'-]+)){0,3} )?"
_DEPART = re.compile(r'^(?:(?:board(?: of directors)? )?(?:announces?|confirms?|accepts?) (?:the |its )?(?:CEO resignation|resignation of (?:its |the )?' + _OFFICE + r')\b|(?:board )?(?:removes|dismisses|ousts) (?:its |the )?' + _OFFICE + r'\b|' + _OFFICE + r' ' + _NAME + r'(?:resigns|steps down|is dismissed|is removed)\b)', re.I)
_RESTORE = re.compile(r'^(?:board(?: of directors)? )?(?:reinstates|reappoints)\b.{0,90}?\bas\b.{0,25}?\b' + _OFFICE + r'\b', re.I)
_TENTATIVE = re.compile(r'\b(?:remov(?:al|e)|resign(?:ation)?|stepp?ing down|oust(?:er)?|dismiss(?:al)?)\b', re.I)
_ROUTINE = re.compile(r'\b(?:planned succession|previously announced|planned retirement|as scheduled|will retire)\b', re.I)


def transition(event, policy):
    """Interpret the feed's attribution. First-party verification is a distinct claim."""
    payload = event['payload']
    if not policy or payload.get('scope_withdrawn') or payload.get('withdrawn'):
        return None
    title = str(payload.get('headline') or '').strip()
    for issuer in payload.get('symbols') or ():
        aliases = policy['issuers'].get(issuer)
        if not aliases:
            continue
        subject = '|'.join(re.escape(s) for s in sorted({issuer, *aliases}, key=len, reverse=True))
        prefix = re.match(r'^(?:' + subject + r")(?:['’]s)?\s+", title, re.I)
        if not prefix:
            continue
        rest = title[prefix.end():]
        if _ROUTINE.search(rest):
            continue
        # Evaluate modifiers only in the transition clause. A later clause
        # about reporting earnings does not turn an announcement into a rumor.
        clause = re.split(r'[;:|]|, (?:but|and|while) | and (?:reports|announces) ', rest, maxsplit=1, flags=re.I)[0]
        if re.search(r'\b(?:denies|denied|not|never|no plans?)\b', clause, re.I):
            continue
        qualified = _REPORT.search(clause)
        if not qualified and _RESTORE.search(clause):
            status = 'reinstated'
        elif not qualified and _DEPART.search(clause):
            status = 'departure'
        elif qualified and re.search(_OFFICE, rest, re.I) and _TENTATIVE.search(clause):
            status = 'reported'
        else:
            continue
        publisher = str(payload.get('publisher') or '').casefold()
        approved = publisher in policy['announcement_publishers'] and payload.get('credibility') != 'unverified'
        # "Company announces" on a trusted secondary wire is attributed reporting.
        # Trust is configured by the plan; a primary role on its own proves nothing.
        provenance = ('primary_publisher' if approved and payload.get('source_role') == 'primary'
                      else 'issuer_attributed_report' if approved and status != 'reported' else 'unverified_report')
        if not approved and status == 'reinstated':
            continue
        if not approved:
            status = 'reported'
        return dict(issuer=issuer, office='CEO', transition=status, attribution=provenance)
    return None


def states(events, thread, cutoff, version_order, event_times, parse_time, origins):
    """Fold visible, unretracted editions by effective event chronology per issuer."""
    policy = thread['plan'].get('interruption_policy', {}).get('leadership_risk')
    if not policy:
        return {}
    latest = {}
    for row in events:
        key = (row['source'], str(row['original_id']))
        if key not in latest or version_order(row) > version_order(latest[key]):
            latest[key] = row
    by_issuer = {}
    canonical, _ = origins(sorted(latest.values(), key=lambda row: (event_times(row)[1], row['id'])))
    for row in canonical.values():
        info = transition(row, policy)
        if not info:
            continue
        issuer = info['issuer']
        matches = [item['basis'] for item in row['payload'].get('relevance', ())
                   if issuer in item.get('symbols', ()) and item.get('basis') in
                   {'direct', 'holding', 'constituent', 'industry', 'sector_proxy', 'plan_issuer'}]
        if issuer != thread['symbol'] and not matches:
            continue
        occurred, known, _ = event_times(row)
        if not occurred or not known or not occurred <= known <= cutoff:
            continue
        # A much later edit of an older release does not undo a newer reinstatement.
        created = row['payload'].get('created_at') or row['event_at']
        effective = parse_time(created) or occurred
        item = dict(info, evidence_id=row['id'], source=row['source'], original_id=str(row['original_id']),
                    version=row['version'], known_at=known.isoformat(), published_at=effective.isoformat(),
                    exposure='direct' if issuer == thread['symbol'] else matches[0])
        by_issuer.setdefault(issuer, []).append((effective, occurred, known, row['id'], row, item))
    result = {}
    for issuer, history in by_issuer.items():
        last = None
        for _, _, known, _, row, item in sorted(history, key=lambda x: x[:4]):
            state = item['transition']
            if state == 'reported' and last is not None and last['status'] == 'active':
                continue
            expires = row['payload'].get('expires_at')
            expiry = parse_time(expires)
            if expiry and expiry <= cutoff:
                last = dict(item, status='expired')
            else:
                status = {'departure': 'active', 'reinstated': 'resolved', 'reported': 'watch'}[state]
                last = dict(item, status=status)
        if last and (last['status'] == 'active' or
                     cutoff - parse_time(last['known_at']) <= timedelta(days=1)):
            result[issuer] = last
    return result
