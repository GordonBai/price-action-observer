"""Deterministic event routing, rule records and private model work for trade Threads."""
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
from uuid import uuid4

from . import governance
from .news import release_origin
from .timeframes import NY, calendar, regular_session_bounds
from .trade_threads import thread_at, threads_at

_SCHEMA = 'thread-signal/1'
_DISCOVERY_WINDOW = timedelta(days=1)
_MAX_BBO_AGE = timedelta(seconds=15)
_HARD_KINDS = {'hard_stop', 'review_hard_stop', 'intraday_position_at_close'}
_SIMULATED_NEWS = {'synthetic', 'public_time_simulated'}


def _time(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError('an aware cutoff or event time is required')
    return value.astimezone(timezone.utc)


def _optional_time(value):
    try:
        return _time(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _stamp(value):
    return _time(value).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _identity(*value):
    return sha256(_encoded(value).encode()).hexdigest()


def _number(value):
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _text(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def initialize_monitor(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS thread_monitor_signals (
            signal_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, state_id TEXT NOT NULL,
            revision INTEGER NOT NULL, plan_revision INTEGER NOT NULL,
            lane TEXT NOT NULL, kind TEXT NOT NULL, slot TEXT NOT NULL, as_of TEXT NOT NULL,
            hard INTEGER NOT NULL, payload TEXT NOT NULL
        )""")
    conn.execute("""
        CREATE INDEX IF NOT EXISTS thread_monitor_signal_cutoff
        ON thread_monitor_signals(lane, thread_id, kind, slot, as_of)
        """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS thread_monitor_work (
            work_id TEXT PRIMARY KEY REFERENCES thread_monitor_signals(signal_id),
            lane TEXT NOT NULL, thread_id TEXT NOT NULL, slot TEXT NOT NULL, eligible_at TEXT NOT NULL,
            hard INTEGER NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            claim_token TEXT, lease_until TEXT, detail TEXT
        )""")
    conn.execute("""
        CREATE INDEX IF NOT EXISTS thread_monitor_work_ready
        ON thread_monitor_work(lane, status, eligible_at, hard, work_id)
        """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS thread_monitor_wakes (
            wake_id INTEGER PRIMARY KEY, kind TEXT NOT NULL, symbol TEXT NOT NULL,
            event_ref TEXT NOT NULL, known_at TEXT NOT NULL, payload TEXT NOT NULL,
            UNIQUE(kind, symbol, event_ref)
        )""")
    conn.execute("""
        CREATE INDEX IF NOT EXISTS thread_monitor_wake_known
        ON thread_monitor_wakes(known_at, wake_id)
        """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS thread_monitor_news_scope
        ON evidence(kind, scope_key, received_at, event_at)
        """)


def _intraday(thread):
    return thread['plan']['holding_horizon'].casefold() in {'intraday', 'day', 'same_day', 'scalp'}


@lru_cache(maxsize=128)
def _intraday_bounds(opened_at):
    opened = _time(opened_at)
    bounds = regular_session_bounds(opened)
    if bounds is not None and opened < bounds[1]:
        return bounds
    schedule = calendar()
    label = opened.astimezone(NY).date().isoformat()
    session = schedule.date_to_session(label, direction='next')
    if bounds is not None:
        session = schedule.next_session(session)
    return tuple(value.to_pydatetime().astimezone(timezone.utc)
                 for value in (schedule.session_open(session), schedule.session_close(session)))


def _expiry(thread, cutoff):
    if not _intraday(thread):
        return None
    _, closes = _intraday_bounds(thread['opened']['effective_at'])
    if cutoff < closes:
        return None
    return dict(kind='intraday_position_at_close' if thread['side'] == 'long' else 'intraday_expired',
                session_date=closes.astimezone(NY).date().isoformat(), event_at=_stamp(closes),
                allocated_shares=thread['allocated_shares'],
                manual_follow_up=thread['side'] == 'long')


def _day_is_active(thread, cutoff):
    if not _intraday(thread):
        return True
    opened, closed = _intraday_bounds(thread['opened']['effective_at'])
    return opened <= cutoff < closed


def _event_times(event):
    occurred = _optional_time(event.get('event_at'))
    received = _optional_time(event.get('received_at'))
    simulated = event.get('mode') in _SIMULATED_NEWS
    available = _optional_time(event['payload'].get('assumed_visible_at')) if simulated else received
    return occurred, available, received


def _publisher(event):
    return _text(event['payload'].get('publisher')) or event['source']


def _family(event):
    payload = event['payload']
    explicit = _text(payload.get('lineage_family')) or _text(payload.get('event_family'))
    return explicit if explicit else _identity(release_origin(event))


def _version_order(event):
    # Exact publication identity also breaks ties when provider events differ below a microsecond.
    version = str(event['payload'].get('origin_version', event['version']))
    key = (0, int(version)) if version.isascii() and version.isdecimal() and len(version) < 25 else (1, version)
    published = _optional_time(event['payload'].get('origin_published_at')) or _time(event['event_at'])
    return published, key


def _ref(event):
    occurred, available, received = _event_times(event)
    return dict(evidence_id=event.get('id'), source=event['source'], publisher=_publisher(event),
                original_id=str(event['original_id']), version=str(event['version']), mode=event.get('mode'),
                event_at=_stamp(occurred) if occurred else None, known_at=_stamp(available) if available else None,
                received_at=_stamp(received) if received else None)


def _event_kinds(payload):
    kind = _text(payload.get('event_kind'))
    if kind:
        return {kind}
    topics = {item.get('topic') for item in (payload.get('relevance') or ())
              if isinstance(item, dict) and item.get('basis') == 'us_macro'}
    return ({'macro'} | {topic for topic in topics if isinstance(topic, str)}) if topics else {'company'}


def _exposure(event, thread):
    payload = event['payload']
    symbol = thread['symbol']
    matching_scope = event.get('symbol') == symbol
    if event.get('scope') == 'symbol' and not matching_scope:
        return []
    relevance = [item for item in (payload.get('relevance') or ()) if isinstance(item, dict)]
    named = thread['plan'].get('interruption_policy', {}).get('leadership_risk', {}).get('issuers', {})
    output = [item for item in relevance if item.get('basis') == 'us_macro' or
              (matching_scope and (item.get('basis') != 'plan_issuer' or
                                   set(item.get('symbols', ())).intersection(named)))]
    if symbol in (payload.get('symbols') or ()) and not any(item.get('basis') == 'direct' for item in output):
        output.append(dict(basis='direct', symbols=[symbol]))
    if matching_scope and not relevance and not output and not payload.get('scope_withdrawn'):
        output.append(dict(basis='symbol_scope', symbols=[symbol]))
    return output


def _price_reaction(market, cutoff):
    eligible = []
    for entry in market.get('quotes', {}).values():
        candidates = entry.get('history') or [entry.get('latest') or {}]
        visible = [row for row in candidates if
                   (known := _optional_time(row.get('known_at'))) is not None and known <= cutoff]
        item = max(visible, default={}, key=lambda row: (row['known_at'], row['event_at'], str(row['id'])))
        sides = item.get('sides') or {}
        bid = sides.get('bid') or {}
        ask = sides.get('ask') or {}
        times = [_optional_time(value) for value in
                 (item.get('known_at'), item.get('event_at'), bid.get('event_at'), ask.get('event_at'))]
        bid_price = _number(bid.get('value_usd'))
        ask_price = _number(ask.get('value_usd'))
        if (item.get('reason') or any(t is None or not cutoff - _MAX_BBO_AGE <= t <= cutoff for t in times)
                or abs(times[2] - times[3]) > timedelta(seconds=1)
                or bid_price is None or ask_price is None or not 0 < bid_price <= ask_price):
            continue
        spread = (ask_price - bid_price) / ((ask_price + bid_price) / 2) * 10000
        eligible.append((min(times[2], times[3]), str(item.get('source') or ''), dict(
            evidence_id=item.get('id'), source=item.get('source'), quote_event_at=item.get('event_at'),
            quote_known_at=item.get('known_at'), spread_bps=str(spread.quantize(Decimal('.000001'))),
            reason=None)))
    if not eligible:
        return dict(evidence_id=None, source=None, quote_event_at=None, quote_known_at=None,
                    spread_bps=None, reason='co_timed_recent_bid_ask_unavailable')
    return max(eligible, key=lambda entry: entry[:2])[2]


def _source_confidence(payload):
    role = _text(payload.get('source_role'))
    if payload.get('credibility') == 'unverified':
        return 'unverified'
    return {'primary': 'primary_source', 'independent': 'independent_source'}.get(role, 'unverified')


def _release_values(payload):
    macro = payload.get('macro')
    macro = macro if isinstance(macro, dict) else {}
    expected_source = _text(payload.get('expectation_source')) or _text(macro.get('consensus_source'))
    expected = payload.get('expectation', macro.get('consensus')) if expected_source else None
    return dict(expectation=expected, expectation_source=expected_source, actual=macro.get('actual'),
                surprise=macro.get('surprise') if expected_source else None, unit=macro.get('unit'))


def route_event(event, thread, *, market, as_of):
    """Apply one plan's news policy using only the version and BBO visible at the cutoff."""
    cutoff = _time(as_of)
    payload = event['payload']
    occurred, known, _ = _event_times(event)
    exposure = _exposure(event, thread)
    kinds = _event_kinds(payload)
    policy = thread['plan'].get('interruption_policy', {})
    thesis_kinds = set(policy.get('thesis_event_kinds', ()))
    interruption_kinds = set(policy.get('event_kinds', ()))
    age = (cutoff - occurred).total_seconds() if occurred else None
    active_session = _day_is_active(thread, cutoff)
    visible = occurred is not None and known is not None and occurred <= known <= cutoff
    direct = any(item.get('basis') == 'direct' for item in exposure)
    confidence = _source_confidence(payload)
    trusted = confidence != 'unverified'
    claim = payload.get('thesis_effect')
    scope_withdrawn = payload.get('scope_withdrawn') is True and event.get('symbol') == thread['symbol']
    scope_added = payload.get('scope_added_on_revision') is True
    withdrawn = payload.get('withdrawn') is True
    expires = _optional_time(payload.get('expires_at'))
    expired = expires is not None and expires <= cutoff
    thesis_matches = bool(kinds & thesis_kinds)
    if withdrawn or scope_withdrawn or expired or not thesis_matches:
        effect = 'unchanged'
    elif claim in ('supports', 'challenges', 'unchanged') and trusted and direct:
        effect = claim
    else:
        effect = 'unknown'
    reaction = _price_reaction(market, known) if visible and exposure else _price_reaction({}, cutoff)
    threshold = _number(policy.get('spread_threshold_bps'))
    spread = _number(reaction['spread_bps'])
    rule = market.get('rule_plan', {}).get('rule_signal')
    if not visible:
        urgency, reason = 'none', 'event_version_not_visible'
    elif thread['status'] == 'closed' or not (exposure or scope_withdrawn):
        urgency, reason = 'none', 'no_open_exposure'
    elif scope_withdrawn:
        urgency, reason = 'background', 'listing_scope_withdrawn'
    elif scope_added:
        urgency, reason = 'background', 'listing_scope_added_by_correction'
    elif withdrawn or expired:
        urgency, reason = 'background', 'event_withdrawn_or_expired'
    elif rule == 'setup_invalidated' and _intraday(thread):
        urgency, reason = 'none', 'intraday_setup_ended'
    elif not active_session:
        urgency, reason = 'background', 'outside_thread_session'
    elif not kinds & interruption_kinds:
        urgency, reason = 'background', 'event_kind_not_interrupting'
    elif age > policy.get('max_event_age_seconds', _DISCOVERY_WINDOW.total_seconds()):
        urgency, reason = 'background', 'event_older_than_interruption_budget'
    elif threshold is not None and (spread is None or spread < threshold):
        urgency, reason = 'background', 'spread_threshold_unproven'
    elif threshold is None and not (effect in ('supports', 'challenges') and direct):
        urgency, reason = 'background', 'material_price_or_thesis_effect_unproven'
    else:
        urgency, reason = 'now', 'thread_interruption_policy_met'
    return dict(schema='thread-news/1', thread_id=thread['thread_id'], state_id=thread['state_id'],
                market_snapshot_id=market.get('snapshot_id'), family_id=_family(event),
                event_kinds=sorted(kinds), urgency=urgency,
                thesis_effect=effect if visible and (exposure or scope_withdrawn) else 'unknown',
                reason=reason, evidence_ids=[event['id']] if visible and event.get('id') is not None else [],
                evidence=_ref(event) if visible else None, exposure=exposure, confidence=confidence,
                headline=payload.get('headline') if visible else None,
                correction=payload.get('correction') is True or scope_withdrawn or scope_added,
                scope_withdrawn=scope_withdrawn, scope_added_on_revision=scope_added,
                strength=_text(payload.get('strength')), direction=_text(payload.get('direction')) or 'unknown',
                **_release_values(payload),
                review_condition=_text(payload.get('review_condition')), expires_at=payload.get('expires_at'),
                withdrawn=withdrawn, expired=expired, price_reaction=reaction,
                claim_id=_text(payload.get('claim_id')), supersedes=[])


def _news_rows(conn, symbol, cutoff, *, mode, opening_mode=None):
    if mode == 'observed':
        prefix, visibility, match, availability = '', 'received_at', '', ()
    else:
        prefix = 'simulated:'
        visibility = "json_extract(payload, '$.assumed_visible_at')"
        match = 'AND mode=?'
        availability = ('synthetic' if opening_mode == 'synthetic' else 'public_time_simulated',)
    rows = conn.execute(f"""
        SELECT id, scope, symbol, source, original_id, version, event_at, received_at, mode, payload
        FROM evidence WHERE kind='news' AND scope_key IN (?,?)
          AND event_at<=? AND {visibility}>=event_at AND {visibility}<=? {match}
        ORDER BY {visibility}, event_at, id
        """, (f'{prefix}symbol:{symbol}', f'{prefix}shared', cutoff, cutoff, *availability))
    return [dict(id=row[0], kind='news', scope=row[1], symbol=row[2], source=row[3], original_id=row[4],
                 version=row[5], event_at=row[6], received_at=row[7], mode=row[8], payload=json.loads(row[9]))
            for row in rows]


def _origins(rows):
    latest = {}
    older = defaultdict(list)
    for event in rows:
        origin = release_origin(event)
        if event['payload'].get('source_role') == 'syndicated' and not event['payload'].get('origin_version'):
            if origin in latest:
                continue
        elif origin in latest and latest[origin]['payload'].get('source_role') == 'syndicated':
            older[origin].append(latest[origin])
            latest[origin] = event
            continue
        previous = latest.get(origin)
        if previous is None:
            latest[origin] = event
        elif _version_order(event) > _version_order(previous):
            older[origin].append(previous)
            latest[origin] = event
        elif _version_order(event) < _version_order(previous):
            older[origin].append(event)
    return latest, older


def _family_news(origins, thread, market, as_of, governance_by_id=None):
    latest, older = origins
    active = []
    for origin, event in latest.items():
        decision = route_event(event, thread, market=market, as_of=as_of)
        state = (governance_by_id or {}).get(event['id'])
        if state and decision['evidence'] and decision['exposure']:
            risk = state['status'] == 'active'
            decision.update(governance=state, event_kinds=['ceo_transition'],
                            confidence=state['attribution'], strength='high' if risk else None,
                            direction='risk_off' if risk else 'unknown',
                            thesis_effect='challenges' if risk else 'unknown' if state['status'] == 'watch' else 'unchanged',
                            urgency='now' if risk and _day_is_active(thread, _time(as_of)) else 'background',
                            reason='issuer_leadership_' + state['status'])
        decision['supersedes'] = [_ref(previous) for previous in older[origin]]
        if decision['reason'] != 'no_open_exposure':
            active.append(decision)
    if not active:
        return None
    active.sort(key=lambda item: item['evidence']['known_at'], reverse=True)
    support = sorted(i for item in active if item['thesis_effect'] == 'supports' for i in item['evidence_ids'])
    opposing = sorted(i for item in active if item['thesis_effect'] == 'challenges' for i in item['evidence_ids'])
    claims = defaultdict(set)
    for item in active:
        claim_id = item['claim_id']
        if claim_id and item['confidence'] in ('primary_source', 'independent_source') and not item['withdrawn']:
            claims[claim_id].add(item['evidence']['publisher'].casefold())
    corroborated = sorted(claim for claim, publishers in claims.items() if len(publishers) > 1)
    correction = any(item['scope_withdrawn'] or (item['correction'] and item['confidence'] == 'primary_source'
                     and item['thesis_effect'] == 'unchanged') for item in active)
    effect = ('unknown' if support and opposing else 'supports' if support else 'challenges' if opposing else
              'unknown' if not correction and any(item['thesis_effect'] == 'unknown' for item in active)
              else 'unchanged')
    urgency = max((item['urgency'] for item in active), key=('none', 'background', 'now').index)
    return dict(family_id=active[0]['family_id'], thesis_effect=effect, urgency=urgency, versions=active,
                support_evidence_ids=support, opposing_evidence_ids=opposing, corroborated_claim_ids=corroborated,
                evidence_ids=[i for item in active for i in item['evidence_ids']],
                latest_known_at=active[0]['evidence']['known_at'])


def _evaluate(thread, market):
    # Allows direct routing callers to provide BBO context without running a frame evaluator.
    if 'rule_plan' in market:
        return market['rule_plan']
    if 'frames' in market:
        from .decision_packet import evaluate_thread_plan
        return evaluate_thread_plan(thread, market)
    return dict(rule_signal='wait_for_evidence', conditions={}, barriers=[], proposed_stop=None)


def _signal(thread, market, *, as_of, mode, kind, slot, version_key, **body):
    signal_id = _identity(_SCHEMA, mode, thread['thread_id'], thread['revision'], thread['state_id'],
                          kind, slot, version_key)
    return dict(schema=_SCHEMA, signal_id=signal_id, thread_id=thread['thread_id'],
                symbol=thread['symbol'], revision=thread['revision'], plan_revision=thread['plan_revision'],
                state_id=thread['state_id'], market_snapshot_id=market.get('snapshot_id'),
                availability_mode=mode, as_of=_stamp(as_of), kind=kind, slot=slot, **body)


def _save(conn, signal, *, work):
    lane, slot = signal['availability_mode'], signal['slot']
    hard = signal['kind'] in _HARD_KINDS
    cursor = conn.execute("""
        INSERT OR IGNORE INTO thread_monitor_signals
        VALUES(:signal_id,:thread_id,:state_id,:revision,:plan_revision,:availability_mode,:kind,
               :slot,:as_of,:hard,:payload)
        """, signal | dict(hard=hard, payload=_encoded(signal)))
    if not cursor.rowcount:
        return False
    if not hard:
        conn.execute("""
            UPDATE thread_monitor_work SET status='superseded', claim_token=NULL, lease_until=NULL,
                  detail=? WHERE lane=? AND thread_id=? AND slot=? AND hard=0
                  AND status IN ('pending','claimed')
                  AND EXISTS (SELECT 1 FROM thread_monitor_signals prior
                              WHERE prior.signal_id=thread_monitor_work.work_id AND prior.as_of<=?)
            """, (signal['signal_id'], lane, signal['thread_id'], slot, signal['as_of']))
    if not work:
        return True
    conn.execute("""
        INSERT INTO thread_monitor_work(work_id,lane,thread_id,slot,eligible_at,hard,status)
        VALUES(?,?,?,?,?,?,?)
        """, (signal['signal_id'], lane, signal['thread_id'], slot, signal['as_of'], hard, 'pending'))
    return True


@contextmanager
def _transaction(conn):
    if conn.in_transaction:
        yield
    else:
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            yield


def dispatch_event(conn, event, *, as_of, market_at=None, mode='observed'):
    """Record one received news version and enqueue at most one work item per eligible Thread."""
    if event.get('kind', 'news') != 'news':
        raise ValueError('dispatch_event expects one news version')
    payload = event['payload']
    if payload.get('scope_added_on_revision'):
        return []
    scope_withdrawn = payload.get('scope_withdrawn') is True
    cutoff = _stamp(as_of)
    occurred, known, _ = _event_times(event)
    if known is None or occurred is None or not occurred <= known <= _time(cutoff):
        return []
    if (event.get('mode') in _SIMULATED_NEWS) == (mode == 'observed'):
        return []
    made = []
    with _transaction(conn):
        initialize_monitor(conn)
        by_symbol = defaultdict(list)
        for thread in threads_at(conn, as_of=cutoff):
            past_scope = scope_withdrawn and thread['symbol'] == event.get('symbol')
            if thread['status'] == 'open' and (past_scope or _exposure(event, thread)):
                by_symbol[thread['symbol']].append(thread)
        family = _family(event)
        for symbol, threads in by_symbol.items():
            # A shared release and a symbol-tagged copy share the same origin.
            rows = [row for row in _news_rows(conn, symbol, cutoff, mode=mode,
                                             opening_mode=threads[0]['opened']['mode']) if _family(row) == family]
            incoming_id = event.get('id')
            if incoming_id is None or not any(row['id'] == incoming_id for row in rows):
                rows.append(event)
            origins = _origins(rows)
            current, older = origins
            origin = release_origin(event)
            selected = current[origin]
            if selected != event and (incoming_id is None or selected.get('id') != incoming_id):
                continue
            revision_key = (origin, _version_order(event)[1], _source_confidence(event['payload']))
            is_correction = (scope_withdrawn or payload.get('correction') is True
                             or payload.get('withdrawn') is True or bool(older[origin]))
            market = None
            for thread in threads:
                policy = thread['plan'].get('interruption_policy', {})
                governance_policy = policy.get('leadership_risk')
                governance_delivery = governance_policy and any(
                    governance.transition(row, governance_policy) for row in (event, *older[origin]))
                if not governance_delivery and not is_correction and _time(cutoff) - occurred > _DISCOVERY_WINDOW:
                    continue
                if is_correction and not governance_delivery:
                    policy = thread['plan'].get('interruption_policy', {})
                    relevant = set(policy.get('event_kinds', ())) | set(policy.get('thesis_event_kinds', ()))
                    prior = conn.execute("""
                        SELECT payload FROM thread_monitor_signals
                        WHERE lane=? AND thread_id=? AND kind='news' AND slot=? AND as_of<=?
                          AND (NOT ? OR (json_extract(payload, '$.news.evidence.source')=?
                                         AND json_extract(payload, '$.news.evidence.original_id')=?))
                        ORDER BY as_of DESC LIMIT 1
                        """, (mode, thread['thread_id'], family, cutoff, scope_withdrawn,
                          event['source'], str(event['original_id']))).fetchone()
                    if not prior:
                        continue
                    previous = json.loads(prior[0])['news']
                    previous_kinds = set(previous['event_kinds'])
                    if scope_withdrawn:
                        affected = (previous['urgency'] == 'now' or previous['thesis_effect'] in ('supports', 'challenges')
                                    or (previous['thesis_effect'] == 'unknown'
                                        and previous_kinds & set(policy.get('thesis_event_kinds', ()))))
                        if previous.get('scope_withdrawn') or not affected:
                            continue
                    elif not (_event_kinds(payload) | previous_kinds) & relevant:
                        continue
                base = _signal(thread, {}, as_of=cutoff, mode=mode, kind='news', slot=family,
                               version_key=revision_key)
                if conn.execute('SELECT 1 FROM thread_monitor_signals WHERE signal_id=?',
                                (base['signal_id'],)).fetchone():
                    continue
                if market is None:
                    market = market_at(symbol, as_of=cutoff) if market_at else {}
                rule = _evaluate(thread, market)
                routed = _family_news(origins, thread, market | {'rule_plan': rule}, cutoff)
                if not routed:
                    continue
                news = next((item for item in routed['versions'] if item['evidence']['evidence_id'] == incoming_id), None)
                if news is None or news['urgency'] == 'none':
                    continue
                sig = base | dict(market_snapshot_id=market.get('snapshot_id'), news=news,
                                  active_news=routed, rule_signal=rule['rule_signal'])
                if _save(conn, sig, work=True):
                    made.append(sig)
    return made


def record_market_rules(conn, *, as_of, market_at, symbol=None, mode='observed', clock_needed=None):
    """Persist causal rules and historical hard boundaries on a market or clock wake."""
    cutoff = _stamp(as_of)
    made = []
    with _transaction(conn):
        initialize_monitor(conn)
        by_symbol = defaultdict(list)
        for thread in threads_at(conn, as_of=cutoff):
            if thread['status'] == 'open' and (symbol is None or symbol == thread['symbol']):
                by_symbol[thread['symbol']].append(thread)
        for listing, threads in by_symbol.items():
            eligible = [thread for thread in threads if clock_needed is None or clock_needed(thread)]
            market = market_at(listing, as_of=cutoff) if eligible else {}
            for thread in threads:
                if thread in eligible:
                    rule = _evaluate(thread, market)
                    for boundary in rule['barriers']:
                        if boundary['kind'] != 'hard_stop':
                            continue
                        sig = _signal(thread, market, as_of=cutoff, mode=mode, kind='hard_stop',
                                      slot='hard_stop', version_key=boundary['id'], boundary=boundary,
                                      rule_signal='review_hard_stop')
                        if _save(conn, sig, work=True):
                            made.append(sig)
                    conditions = rule['conditions']
                    observed = [((condition.get('observed') or {}).get('id'), condition.get('status'))
                                for condition in conditions.values()]
                    signal_name = rule['rule_signal']
                    version_key = (signal_name, observed)
                    if thread['plan'].get('interruption_policy', {}).get('leadership_risk'):
                        projected = signals_at(conn, thread['thread_id'], as_of=cutoff, market_at=market_at,
                                               mode=mode, market=market)
                        signal_name = projected['rule_signal']
                        version_key = (*version_key, projected['governance_events'])
                    sig = _signal(thread, market, as_of=cutoff, mode=mode, kind='market', slot='market',
                                  version_key=version_key, rule_signal=signal_name,
                                  conditions=conditions, proposed_stop=rule['proposed_stop'])
                    if _save(conn, sig, work=signal_name in {'review_governance_exit', 'defer_governance_entry', 'setup_confirmed', 'setup_invalidated',
                                                                  'review_structure', 'needs_reconciliation'}):
                        made.append(sig)
                expiry = _expiry(thread, _time(cutoff))
                if expiry:
                    sig = _signal(thread, market, as_of=cutoff, mode=mode, kind=expiry['kind'],
                                  slot='intraday_close', version_key=expiry['event_at'], boundary=expiry,
                                  rule_signal=expiry['kind'])
                    if _save(conn, sig, work=expiry['manual_follow_up']):
                        made.append(sig)
    return made


def thread_market_selection(thread, mode):
    """Choose visibility and tape by the Thread's opening provenance."""
    origin = thread['opened']['mode']
    if origin == 'manual':
        return 'observed', 'observed'
    if mode == 'replay':
        return 'replay', 'synthetic' if origin == 'synthetic' else 'historical'
    return mode, None


def signals_at(conn, thread_id, *, as_of, market_at, mode='observed', market=None):
    """Read one private Thread's causal projection without modifying its journal."""
    if mode not in ('observed', 'replay'):
        raise ValueError('Thread signals mode must be observed or replay')
    cutoff = _stamp(as_of)
    thread = thread_at(conn, thread_id, as_of=cutoff)
    if thread is None:
        return None
    lane, tape = thread_market_selection(thread, mode)
    if market is None:
        market = market_at(thread['symbol'], as_of=cutoff)
    rule = _evaluate(thread, market)
    context = market | {'rule_plan': rule}
    family_rows = defaultdict(list)
    rows = _news_rows(conn, thread['symbol'], cutoff, mode=lane, opening_mode=thread['opened']['mode'])
    issuer_states = governance.states(rows, thread, _time(cutoff), _version_order, _event_times, _optional_time, _origins)
    governance_by_id = {state['evidence_id']: state for state in issuer_states.values()}
    for event in rows:
        family_rows[_family(event)].append(event)
    active = []
    for family in family_rows.values():
        news = _family_news(_origins(family), thread, context, cutoff, governance_by_id)
        if news and (_time(cutoff) - _time(news['latest_known_at']) <= _DISCOVERY_WINDOW
                     or news['thesis_effect'] in ('supports', 'challenges')
                     or any(item['review_condition'] and not (item['withdrawn'] or item['expired'])
                            for item in news['versions'])):
            active.append(news)
    active.sort(key=lambda item: (any(i in governance_by_id for i in item['evidence_ids']),
                                  item['latest_known_at'], item['family_id']), reverse=True)
    boundaries = {item['id']: item for item in rule['barriers'] if item['kind'] == 'hard_stop'}
    archived = conn.execute("""
        SELECT 1 FROM sqlite_master WHERE type='table' AND name='thread_monitor_signals'
        """).fetchone()
    if archived:
        for (payload,) in conn.execute("""
            SELECT payload FROM thread_monitor_signals
            WHERE lane=? AND thread_id=? AND kind='hard_stop' AND as_of<=?
            ORDER BY as_of
            """, (lane, thread_id, cutoff)):
            boundary = json.loads(payload)['boundary']
            evidence = boundary['evidence']
            if tape == 'observed' and (
                    evidence.get('mode') in _SIMULATED_NEWS or (evidence.get('source') or '').startswith('synthetic')
                    or set(evidence.get('visibility', ())) & {'synthetic', 'historical_import',
                                                              'historical_reconstruction'}):
                continue
            if _time(boundary['known_at']) <= _time(cutoff):
                boundaries[boundary['id']] = boundary
    historical = sorted(boundaries.values(), key=lambda item: (item['known_at'], item['id']))
    held_since = (thread.get('position_opened') or {}).get('effective_at')
    pending_stop = next((item for item in reversed(historical)
                         if thread['side'] == 'long' and (not held_since or item['effective_at'] >= held_since)), None)
    expiry = _expiry(thread, _time(cutoff)) if thread['status'] == 'open' else None
    signal = rule['rule_signal']
    if signal != 'needs_reconciliation':
        signal = 'review_hard_stop' if pending_stop else expiry['kind'] if expiry else signal
    material = any(state['status'] == 'active' for state in issuer_states.values())
    if (material and not pending_stop and not expiry and thread['status'] == 'open'
            and signal not in ('needs_reconciliation', 'setup_invalidated', 'review_structure', 'review_hard_stop')):
        signal = 'review_governance_exit' if thread['side'] == 'long' else 'defer_governance_entry'
    return dict(schema=_SCHEMA, as_of=cutoff, availability_mode=lane, thread_id=thread_id,
                governance_events=sorted(issuer_states.values(), key=lambda state: state['issuer']),
                state_id=thread['state_id'], revision=thread['revision'], plan_revision=thread['plan_revision'],
                market_snapshot_id=market.get('snapshot_id'), rule_signal=signal, price_rule=rule,
                hard_boundary=pending_stop, prior_hard_boundaries=historical, expiry=expiry,
                manual_follow_up=bool(pending_stop or (expiry and expiry['manual_follow_up'])),
                active_news=active,
                urgency=max((item['urgency'] for item in active), default='none',
                            key=('none', 'background', 'now').index),
                support_evidence_ids=sorted({i for item in active for i in item['support_evidence_ids']}),
                opposing_evidence_ids=sorted({i for item in active for i in item['opposing_evidence_ids']}))


def work_items(conn, *, mode='observed', thread_id=None, status=None):
    """List durable private work, including superseded and completed items when requested."""
    rows = conn.execute("""
        SELECT w.work_id,w.eligible_at,w.hard,w.status,w.attempts,w.lease_until,w.detail,s.payload
        FROM thread_monitor_work w JOIN thread_monitor_signals s ON s.signal_id=w.work_id
        WHERE w.lane=? AND (? IS NULL OR w.thread_id=?) AND (? IS NULL OR w.status=?)
        ORDER BY w.hard DESC,w.eligible_at,w.work_id
        """, (mode, thread_id, thread_id, status, status))
    return [dict(work_id=row[0], eligible_at=row[1], hard=bool(row[2]), status=row[3], attempts=row[4],
                 lease_until=row[5], detail=row[6], signal=json.loads(row[7])) for row in rows]


def claim_work(conn, *, as_of, mode='observed', lease_seconds=60, thread_ids=None):
    """Claim one item. Expired leases can be reclaimed after a worker crash."""
    if type(lease_seconds) is not int or not 0 < lease_seconds <= 3600:
        raise ValueError('lease_seconds must be 1..3600')
    now = _stamp(as_of)
    token = uuid4().hex
    lease = _stamp(_time(now) + timedelta(seconds=lease_seconds))
    with _transaction(conn):
        row = conn.execute("""
            UPDATE thread_monitor_work
            SET status='claimed', attempts=attempts+1, claim_token=?, lease_until=?
            WHERE work_id=(
                SELECT work_id FROM thread_monitor_work
                WHERE lane=? AND eligible_at<=?
                  AND (? IS NULL OR thread_id IN (SELECT value FROM json_each(?))) AND
                      (status='pending' OR (status='claimed' AND lease_until<=?))
                ORDER BY hard DESC,eligible_at,work_id LIMIT 1
            )
            RETURNING work_id,eligible_at,hard,status,attempts,lease_until,detail
            """, (token, lease, mode, now, None if thread_ids is None else _encoded(sorted(thread_ids)),
              None if thread_ids is None else _encoded(sorted(thread_ids)), now)).fetchone()
        if not row:
            return None
        signal = conn.execute('SELECT payload FROM thread_monitor_signals WHERE signal_id=?', (row[0],)).fetchone()
    return dict(work_id=row[0], eligible_at=row[1], hard=bool(row[2]), status=row[3], attempts=row[4],
                lease_until=row[5], detail=row[6], signal=json.loads(signal[0]), claim_token=token)


def finish_work(conn, work_id, claim_token, *, as_of, retry_at=None, detail=None):
    """Finish a current claim or schedule its retry, with no effect from stale workers."""
    now = _stamp(as_of)
    eligible = _stamp(retry_at) if retry_at is not None else now
    if eligible < now:
        raise ValueError('retry cannot precede the finish cutoff')
    with _transaction(conn):
        result = conn.execute("""
            UPDATE thread_monitor_work SET status=?, eligible_at=?, detail=?,
                claim_token=NULL, lease_until=NULL
            WHERE work_id=? AND status='claimed' AND claim_token=? AND lease_until>?
            """, ('completed' if retry_at is None else 'pending', eligible, detail, work_id, claim_token, now))
        return bool(result.rowcount)


def load_source_provenance(path):
    """Load explicitly declared source bases for both clock rules and private projections."""
    with open(path, encoding='utf-8') as file:
        value = json.load(file)
    if not isinstance(value, dict) or any(not isinstance(item, dict) for item in value.values()):
        raise ValueError('thread provenance must map exact market sources to metadata objects')
    return value


def enqueue_wake(conn, kind, *, symbol, event_ref, known_at, payload):
    """Store a wake in the same transaction as its causal receipt."""
    if kind not in ('startup', 'close') and not conn.execute("""
            SELECT 1 FROM trade_thread_events WHERE type='opened' AND (?='' OR symbol=?) LIMIT 1
            """, (symbol, symbol)).fetchone():
        return False
    cursor = conn.execute("""
        INSERT OR IGNORE INTO thread_monitor_wakes(kind,symbol,event_ref,known_at,payload)
        VALUES(?,?,?,?,?)
        """, (kind, symbol, str(event_ref), _stamp(known_at), _encoded(payload)))
    return bool(cursor.rowcount)


def _wake_checks(thread, kind, payload):
    if kind == 'quote':
        plan = thread['plan']
        return any(condition and condition['clock']['kind'] == 'quote'
                   and condition['clock']['source'] == payload['source']
                   for condition in (plan['entry_confirmation'], plan['structural_invalidation'], plan['hard_stop']))
    if kind != 'bar':
        return kind != 'close'
    from .timeframes import PLAN_TIMEFRAMES

    closed = _time(payload['time'])
    bounds = regular_session_bounds(closed)
    if bounds is None or not bounds[0] < closed <= bounds[1]:
        return False
    plan = thread['plan']
    checks = {plan['decision_tf']}
    if thread['side'] == 'long' and plan['hard_stop']:
        checks.add(plan['observe_tf'])
    for condition in (plan['entry_confirmation'], plan['structural_invalidation'], plan['hard_stop']):
        if condition and condition['clock']['kind'] == 'bar_close':
            checks.add(condition['clock']['timeframe'])
    if closed == bounds[1]:
        return True
    source_tf = payload['timeframe']
    if not source_tf.isdecimal():
        return False
    minutes = (closed - bounds[0]).total_seconds() / 60
    return any(int(source_tf) <= target and minutes % target == 0
               for frame in checks if frame != '1D' for target in (int(PLAN_TIMEFRAMES[frame]),))


def drain_wakes(conn, *, as_of, market_at, limit=4, on_signals=None):
    """Drain an ordered batch. Rule records and queue acknowledgement commit together."""
    cutoff = _stamp(as_of)
    processed = 0
    while processed < limit:
        with _transaction(conn):
            row = conn.execute("""
                SELECT wake_id,kind,symbol,known_at,payload FROM thread_monitor_wakes
                WHERE known_at<=? ORDER BY known_at,wake_id LIMIT 1
                """, (cutoff,)).fetchone()
            if row is None:
                break
            wake_id, kind, symbol, known, raw = row
            payload = json.loads(raw)
            markets = {}

            def shared_market(symbol, *, as_of):
                if symbol not in markets:
                    markets[symbol] = market_at(symbol, as_of=as_of)
                return markets[symbol]

            if kind == 'news':
                signals = dispatch_event(conn, payload, as_of=known, market_at=shared_market)
            else:
                signals = record_market_rules(conn, as_of=known, market_at=shared_market, symbol=symbol or None,
                                              clock_needed=lambda thread: _wake_checks(thread, kind, payload))
            if on_signals is not None:
                on_signals(signals, as_of=known, market_at=shared_market)
            conn.execute('DELETE FROM thread_monitor_wakes WHERE wake_id=?', (wake_id,))
        processed += 1
    return processed


class ThreadMonitorRuntime:
    """Wake only for receipts, initial catch-up and actual XNYS session closes."""

    def __init__(self, journal):
        import threading

        self.journal = journal
        self.ready = threading.Event()
        self.stopping = False
        self.thread = None
        self.last_error = None

    def start(self):
        from threading import Thread

        if self.thread is not None:
            return
        now = datetime.now(timezone.utc)
        with self.journal.lock, self.journal.conn:
            self.journal._queue_thread_wake('startup', symbol='', event_ref=_stamp(now),
                                           known_at=now, payload={})
        self.thread = Thread(target=self._run, name='pa-thread-monitor', daemon=True)
        self.thread.start()

    def _run(self):
        import logging

        from .timeframes import next_daily_close

        now = datetime.now(timezone.utc)
        close = now + timedelta(seconds=next_daily_close(now, settle_seconds=0))
        while not self.stopping:
            self.ready.clear()
            now = datetime.now(timezone.utc)
            if now >= close:
                with self.journal.lock, self.journal.conn:
                    self.journal._queue_thread_wake('close', symbol='', event_ref=_stamp(close),
                                                   known_at=close, payload={})
                close = now + timedelta(seconds=next_daily_close(now, settle_seconds=0))
            try:
                processed = self.journal.drain_thread_monitor(as_of=now)
            except Exception as exc:
                # The unacknowledged wake remains durable. Report only the error type.
                self.last_error = type(exc).__name__
                logging.getLogger(__name__).error('Thread monitor wake failed (%s)', self.last_error)
                self.ready.wait(timeout=5)
                continue
            self.last_error = None
            if processed >= 4:
                continue
            with self.journal.lock:
                due = self.journal.conn.execute('SELECT MIN(known_at) FROM thread_monitor_wakes').fetchone()[0]
            until = min(close, _time(due)) if due else close
            self.ready.wait(timeout=max(0, (until - datetime.now(timezone.utc)).total_seconds()))

    def stop(self):
        self.stopping = True
        self.ready.set()
        if self.thread is not None:
            self.thread.join()
