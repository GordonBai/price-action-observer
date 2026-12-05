"""Append-only, receipt-aware ledger for manually confirmed trade plans and fills."""
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Context, Decimal, DecimalException, ROUND_HALF_EVEN, localcontext
from hashlib import sha256
import json
import re
from pathlib import Path

from .decision_packet import canonical_json
from .timeframes import PLAN_TIMEFRAMES

_CONDITIONS = ('entry_confirmation', 'structural_invalidation', 'hard_stop')
_EVENT_FIELDS = {'opened': {'plan'}, 'plan_confirmed': {'plan'}, 'closed': set(),
                 'fill': {'fill_id', 'side', 'shares', 'price_usd', 'price_basis', 'allocations'}}
_QUANTUM = Decimal('0.00000001')
_COST_QUANTUM = Decimal('0.000000000001')
_ZERO = Decimal(0)
_MATH_CONTEXT = Context(prec=64, rounding=ROUND_HALF_EVEN)
_LEDGER_SCHEMA = 'trade-thread-event/1'


def initialize_thread_ledger(conn):
    """Create the independent ledger tables without committing caller work."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS trade_thread_events (
            seq INTEGER PRIMARY KEY,
            operation_id TEXT NOT NULL UNIQUE,
            fill_id TEXT UNIQUE,
            symbol TEXT NOT NULL,
            type TEXT NOT NULL,
            effective_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            payload TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS trade_thread_revisions (
            thread_id TEXT NOT NULL,
            revision INTEGER NOT NULL,
            event_seq INTEGER NOT NULL REFERENCES trade_thread_events(seq),
            shares TEXT,
            PRIMARY KEY(thread_id, revision),
            UNIQUE(thread_id, event_seq)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS trade_thread_operation_ids (
            operation_id TEXT PRIMARY KEY,
            event_seq INTEGER NOT NULL REFERENCES trade_thread_events(seq),
            anchor_thread_id TEXT NOT NULL
        )
    """)


def _timestamp(value):
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if isinstance(value, datetime) and value.utcoffset() is not None:
            return value.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')
    except (ValueError, OverflowError):
        pass
    raise ValueError('ledger timestamp must have a timezone')


def _text(value, name, maximum=128, *, allowed_controls=""):
    if (not isinstance(value, str) or not value or len(value) > maximum
            or not value.strip() or any(ord(char) < 32 and char not in allowed_controls for char in value)):
        raise ValueError(f'invalid {name}')
    return value


def _object(value, name, *, required, optional=()):
    if not isinstance(value, Mapping) or set(required) - set(value) or set(value) - set(required) - set(optional):
        raise ValueError(f'invalid {name} fields')
    return value


def _decimal_text(amount):
    text = format(amount, 'f')
    return text.rstrip('0').rstrip('.') if '.' in text else text


def _amount(value, name):
    try:
        if type(value) not in (int, float, str, Decimal) or len(str(value)) > 64:
            raise ValueError
        amount = Decimal(str(value))
        with localcontext(_MATH_CONTEXT):
            if (amount.is_finite() and amount > 0 and amount.adjusted() <= 14
                    and amount.quantize(_QUANTUM) == amount):
                return _decimal_text(amount)
    except (DecimalException, ValueError):
        pass
    raise ValueError(f'{name} must be positive with at most 15 whole and 8 decimal digits')


def _json_amount(amount):
    if amount is None:
        return None
    if amount == amount.to_integral_value():
        return int(amount)
    return _decimal_text(amount)


def _basis(value):
    basis = _object(value, 'price basis', required={'adjustment', 'version'})
    if basis['adjustment'] not in ('none', 'split', 'all'):
        raise ValueError('price basis adjustment must be none, split or all')
    return {'adjustment': basis['adjustment'], 'version': _text(basis['version'], 'price basis version')}


def _timeframe(value):
    if not isinstance(value, str) or value not in PLAN_TIMEFRAMES:
        raise ValueError('timeframe must be 1m, 5m, 15m, 30m, 1h, 4h or 1D')
    return value


def _seconds(value, name):
    if type(value) is not int or value <= 0:
        raise ValueError(f'{name} must be positive integer seconds')
    return value


def _condition(value):
    raw = _object(value, 'price condition', required={'id', 'level_usd', 'comparator', 'clock'})
    comparator = raw['comparator']
    if comparator not in ('lt', 'lte', 'gt', 'gte'):
        raise ValueError('comparator must be lt, lte, gt or gte')
    clock = raw['clock']
    if isinstance(clock, Mapping) and clock.get('kind') == 'bar_close':
        _object(clock, 'bar close clock', required={'kind', 'timeframe'}, optional={'allow_short_tail'})
        allow_short_tail = clock.get('allow_short_tail', False)
        if type(allow_short_tail) is not bool:
            raise ValueError('allow_short_tail must be a boolean')
        normalized_clock = dict(kind='bar_close', timeframe=_timeframe(clock['timeframe']),
                                allow_short_tail=allow_short_tail)
    else:
        _object(clock, 'quote clock', required={'kind', 'side', 'source', 'max_age_seconds'})
        if clock['kind'] != 'quote' or clock['side'] not in ('bid', 'ask'):
            raise ValueError('clock must use a bar close or a bid/ask quote')
        normalized_clock = dict(kind='quote', side=clock['side'],
                                source=_text(clock['source'], 'quote source'),
                                max_age_seconds=_seconds(clock['max_age_seconds'], 'max_age_seconds'))
    return dict(id=_text(raw['id'], 'condition ID'), level_usd=_amount(raw['level_usd'], 'level_usd'),
                comparator=comparator, clock=normalized_clock)


def _interruption_policy(value):
    optional = {'event_kinds', 'thesis_event_kinds', 'max_event_age_seconds', 'spread_threshold_bps', 'leadership_risk'}
    raw = _object(value, 'interruption policy', required=(), optional=optional)
    policy = {}
    for name in ('event_kinds', 'thesis_event_kinds'):
        if name in raw:
            kinds = raw[name]
            if not isinstance(kinds, list):
                raise ValueError(f'{name} must be a list')
            policy[name] = sorted({_text(kind, name) for kind in kinds})
    if 'leadership_risk' in raw:
        risk = _object(raw['leadership_risk'], 'leadership risk', required={'issuers', 'announcement_publishers'})
        issuers, publishers = risk['issuers'], risk['announcement_publishers']
        if not isinstance(issuers, dict) or not 1 <= len(issuers) <= 64:
            raise ValueError('leadership risk requires named material issuers')
        aliases = {}
        for symbol, names in issuers.items():
            if not isinstance(symbol, str) or not re.fullmatch(r'[A-Z][A-Z0-9.-]{0,15}', symbol):
                raise ValueError('invalid leadership risk issuer')
            if not isinstance(names, list) or len(names) > 12:
                raise ValueError('issuer aliases must be a list')
            aliases[symbol] = sorted({_text(n, 'issuer alias', maximum=100) for n in names})
        if not isinstance(publishers, list) or not 1 <= len(publishers) <= 32:
            raise ValueError('leadership risk requires announcement publishers')
        policy['leadership_risk'] = dict(issuers=aliases, announcement_publishers=sorted(
            {_text(n, 'announcement publisher').casefold() for n in publishers}))
    if 'max_event_age_seconds' in raw:
        policy['max_event_age_seconds'] = _seconds(raw['max_event_age_seconds'], 'max_event_age_seconds')
    if 'spread_threshold_bps' in raw:
        policy['spread_threshold_bps'] = _amount(raw['spread_threshold_bps'], 'spread_threshold_bps')
    return policy


def _plan(value):
    required = {'thesis', 'holding_horizon', 'decision_tf', 'observe_tf', 'price_basis'}
    optional = {'execution_tf', 'interruption_policy', *_CONDITIONS}
    raw = _object(value, 'plan', required=required, optional=optional)
    plan = dict(thesis=_text(raw['thesis'], 'thesis', maximum=8192, allowed_controls='\n\r\t'),
                holding_horizon=_text(raw['holding_horizon'], 'holding_horizon'),
                decision_tf=_timeframe(raw['decision_tf']), observe_tf=_timeframe(raw['observe_tf']),
                price_basis=_basis(raw['price_basis']),
                interruption_policy=_interruption_policy(raw.get('interruption_policy', {})))
    execution = raw.get('execution_tf')
    plan['execution_tf'] = _timeframe(execution) if execution is not None else None
    for name in _CONDITIONS:
        plan[name] = _condition(raw[name]) if raw.get(name) is not None else None
    ids = [plan[name]['id'] for name in _CONDITIONS if plan[name] is not None]
    if len(ids) != len(set(ids)):
        raise ValueError('price condition IDs must be distinct within a plan')
    return plan


def _fill(raw, anchor):
    shares = _amount(raw['shares'], 'shares')
    side = raw['side']
    if side not in ('buy', 'sell'):
        raise ValueError('fill side must be buy or sell')
    allocations = {}
    if not isinstance(raw['allocations'], list) or not raw['allocations']:
        raise ValueError('fill requires a list of allocations')
    for row in raw['allocations']:
        _object(row, 'allocation', required={'thread_id', 'shares'})
        thread_id = _text(row['thread_id'], 'thread ID')
        if thread_id in allocations:
            raise ValueError('each Thread can occur once per fill')
        allocations[thread_id] = _amount(row['shares'], 'allocated shares')
    with localcontext(_MATH_CONTEXT):
        if sum(map(Decimal, allocations.values()), _ZERO) != Decimal(shares):
            raise ValueError('allocated shares must sum to the fill total')
    if anchor not in allocations:
        raise ValueError('the anchor Thread must receive part of the fill')
    return dict(fill_id=_text(raw['fill_id'], 'fill ID'), side=side, shares=shares,
                price_usd=_amount(raw['price_usd'], 'price_usd'), price_basis=_basis(raw['price_basis']),
                allocations=allocations)


def _normalize(raw):
    if not isinstance(raw, Mapping):
        raise ValueError('thread event must be an object')
    kind = raw.get('type')
    if not isinstance(kind, str) or kind not in _EVENT_FIELDS:
        raise ValueError('thread event type must be opened, fill, plan_confirmed or closed')
    common = {'operation_id', 'thread_id', 'symbol', 'type', 'effective_at', 'source'}
    _object(raw, 'thread event', required=common | _EVENT_FIELDS[kind],
            optional={'recorded_at', 'mode', 'schema'})
    if raw.get('schema', _LEDGER_SCHEMA) != _LEDGER_SCHEMA:
        raise ValueError('unsupported thread event schema')
    operation_id = _text(raw['operation_id'], 'operation ID')
    anchor = _text(raw['thread_id'], 'thread ID')
    symbol = _text(raw['symbol'], 'symbol')
    if not re.fullmatch(r'[A-Z0-9][A-Z0-9.\-]{0,19}', symbol):
        raise ValueError('use the exact uppercase US listing symbol')
    mode = raw.get('mode', 'manual')
    if mode not in ('manual', 'historical_import', 'synthetic'):
        raise ValueError('ledger mode must be manual, historical_import or synthetic')
    payload = dict(type=kind, symbol=symbol, effective_at=_timestamp(raw['effective_at']),
                   source=_text(raw['source'], 'event source'), mode=mode)
    if 'plan' in raw:
        payload['plan'] = _plan(raw['plan'])
    if kind == 'fill':
        payload.update(_fill(raw, anchor))
    else:
        payload['thread_id'] = anchor
    recorded_at = _timestamp(raw['recorded_at']) if 'recorded_at' in raw else None
    return operation_id, anchor, recorded_at, payload


_SELECT_EVENTS = """
    SELECT r.thread_id, r.revision, r.shares, e.operation_id, e.effective_at, e.recorded_at, e.payload
    FROM trade_thread_revisions r JOIN trade_thread_events e ON e.seq=r.event_seq
"""


def _decode(row):
    thread_id, revision, shares, operation_id, effective_at, recorded_at, raw = row
    payload = json.loads(raw)
    # Project this allocation only, including for the visible state fingerprint.
    payload.pop('allocations', None)
    payload.pop('shares', None)
    return dict(thread_id=thread_id, revision=revision, allocated_fill_shares=shares,
                operation_id=operation_id, effective_at=effective_at, recorded_at=recorded_at,
                **{key: value for key, value in payload.items()
                   if key not in ('effective_at', 'thread_id')})


def _event_ref(event):
    return {key: event[key] for key in ('operation_id', 'effective_at', 'recorded_at', 'source', 'mode')}


def _fold(events):
    if not events:
        return None
    opening, *following = events
    if opening['type'] != 'opened':
        raise ValueError('first visible event must open the Thread')
    plan = opening['plan']
    plan_event = opening
    position_revision = opening['revision']
    position_opened = None
    closing = None
    shares = _ZERO
    average = None
    basis = None
    with localcontext(_MATH_CONTEXT):
        for item in following:
            kind = item['type']
            if item['symbol'] != opening['symbol']:
                raise ValueError('event symbol must match each allocated Thread')
            if closing is not None:
                raise ValueError('cannot append an effective event after the Thread is closed')
            if kind == 'plan_confirmed':
                plan = item['plan']
                plan_event = item
            elif kind == 'closed':
                if shares:
                    raise ValueError('Thread must be flat to close')
                closing = item
            elif kind == 'fill':
                allocation = Decimal(item['allocated_fill_shares'])
                if basis is not None and item['price_basis'] != basis:
                    raise ValueError('fill price basis differs from the held shares')
                if item['side'] == 'buy':
                    if not shares:
                        position_opened = item
                    value = shares * (average or _ZERO) + allocation * Decimal(item['price_usd'])
                    shares += allocation
                    average = value / shares
                    basis = item['price_basis']
                else:
                    if allocation > shares:
                        raise ValueError('sale exceeds allocated shares')
                    shares -= allocation
                    if not shares:
                        average, basis = None, None
                        position_opened = None
                position_revision = max(position_revision, item['revision'])
        displayed_average = average.quantize(_COST_QUANTUM) if average is not None else None
    stop = plan['hard_stop']
    return dict(
        thread_id=opening['thread_id'], symbol=opening['symbol'], currency='USD', venue_calendar='XNYS',
        revision=max(item['revision'] for item in events), plan_revision=plan_event['revision'],
        position_revision=position_revision, status='closed' if closing else 'open',
        opened=_event_ref(opening), confirmed=_event_ref(plan_event),
        closed=_event_ref(closing) if closing else None,
        side='long' if shares else 'flat', allocated_shares=_json_amount(shares),
        position_opened=_event_ref(position_opened) if position_opened else None,
        average_cost_usd=_json_amount(displayed_average), price_basis=basis, plan=plan,
        active_stop_usd=_json_amount(Decimal(stop['level_usd'])) if stop else None,
        stop_clock=stop['clock'] if stop else None,
    )


def _verify_timelines(conn, thread_id, new_visible_at):
    """Check every affected visibility interval, including future-effective fills."""
    rows = conn.execute(_SELECT_EVENTS + ' WHERE r.thread_id=? ORDER BY e.effective_at,e.seq',
                        (thread_id,))
    timeline = [(max(item['effective_at'], item['recorded_at']), item) for item in map(_decode, rows)]
    cutoffs = sorted({visible_at for visible_at, _ in timeline if visible_at >= new_visible_at})
    for cutoff in cutoffs:
        _fold([item for visible_at, item in timeline if visible_at <= cutoff])


def _expected(value, allocations, anchor):
    if type(value) is int and len(allocations) == 1:
        value = {anchor: value}
    if not isinstance(value, Mapping) or set(value) != set(allocations):
        raise ValueError('expected revision is required for each allocated Thread')
    if any(type(revision) is not int or revision < 0 for revision in value.values()):
        raise ValueError('expected revision must be a nonnegative integer')
    return value


def _latest_revision(conn, thread_id):
    return conn.execute(
        'SELECT COALESCE(MAX(revision),0) FROM trade_thread_revisions WHERE thread_id=?', (thread_id,),
    ).fetchone()[0]


def _revision_for_event(conn, event_seq, thread_id):
    return conn.execute(
        'SELECT revision FROM trade_thread_revisions WHERE event_seq=? AND thread_id=?',
        (event_seq, thread_id),
    ).fetchone()[0]


def _append(conn, raw, expected_revision):
    operation_id, anchor, recorded_at, event = _normalize(raw)
    kind, symbol, effective_at = (event[key] for key in ('type', 'symbol', 'effective_at'))
    allocations = event.get('allocations', {anchor: None})
    expected = _expected(expected_revision, allocations, anchor)
    payload = canonical_json(event)
    existing = conn.execute("""
        SELECT e.seq, e.payload, i.anchor_thread_id, e.recorded_at
        FROM trade_thread_operation_ids i JOIN trade_thread_events e ON e.seq=i.event_seq
        WHERE i.operation_id=?
    """, (operation_id,)).fetchone()
    if existing is not None:
        seq, original, original_anchor, original_receipt = existing
        if payload != original or anchor != original_anchor:
            raise ValueError('operation ID conflicts with an existing event')
        if recorded_at is not None and recorded_at != original_receipt:
            raise ValueError('operation ID conflicts with the existing recorded_at')
        return _revision_for_event(conn, seq, anchor), False, allocations
    if event['mode'] == 'manual' and recorded_at is not None:
        raise ValueError('new manual events must omit recorded_at so the local clock records receipt')
    if kind == 'fill':
        existing = conn.execute('SELECT seq,payload,recorded_at FROM trade_thread_events WHERE fill_id=?',
                                (event['fill_id'],)).fetchone()
        if existing is not None:
            seq, original, original_receipt = existing
            if payload != original:
                raise ValueError('fill ID conflicts with an existing execution or allocation')
            if recorded_at is not None and recorded_at != original_receipt:
                raise ValueError('fill ID conflicts with the existing recorded_at')
            conn.execute('INSERT INTO trade_thread_operation_ids VALUES (?,?,?)', (operation_id, seq, anchor))
            return _revision_for_event(conn, seq, anchor), False, allocations

    revisions = {}
    for thread_id, expected_value in expected.items():
        latest = _latest_revision(conn, thread_id)
        if latest != expected_value:
            raise ValueError(f'Thread {thread_id} expected revision {expected_value}, found {latest}')
        if (kind == 'opened') != (latest == 0):
            raise ValueError('opened must create a new Thread and precede every subsequent event')
        revisions[thread_id] = latest + 1

    if recorded_at is None:
        recorded_at = _timestamp(datetime.now(timezone.utc))
    seq = conn.execute("""
        INSERT INTO trade_thread_events(operation_id,fill_id,symbol,type,effective_at,recorded_at,payload)
        VALUES (?,?,?,?,?,?,?)
    """, (operation_id, event.get('fill_id'), symbol, kind, effective_at, recorded_at, payload)).lastrowid
    conn.execute('INSERT INTO trade_thread_operation_ids VALUES (?,?,?)', (operation_id, seq, anchor))
    conn.executemany('INSERT INTO trade_thread_revisions VALUES (?,?,?,?)',
                     [(thread_id, revisions[thread_id], seq, shares) for thread_id, shares in allocations.items()])
    for thread_id in allocations:
        _verify_timelines(conn, thread_id, max(effective_at, recorded_at))
    return revisions[anchor], True, allocations


@contextmanager
def _write_transaction(conn):
    if conn.in_transaction:
        raise ValueError('thread writes require a connection with no open transaction')
    conn.execute('BEGIN IMMEDIATE')
    try:
        initialize_thread_ledger(conn)
        yield
        conn.execute('COMMIT')
    except BaseException:
        if conn.in_transaction:
            conn.execute('ROLLBACK')
        raise


def append_thread_event(conn, event, *, expected_revision):
    """Atomically append a manual operation and return its anchor Thread's revision.

    One expected revision per allocation is required for a multi-Thread fill.
    Duplicate operations return the original revision without moving either clock.
    """
    with _write_transaction(conn):
        revision, _, _ = _append(conn, event, expected_revision)
    return revision


def _has_ledger(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE name='trade_thread_events' AND type='table'").fetchone()


def _visible_state(events):
    state = _fold(events)
    if state is not None:
        # Revisions can stay constant when a lower-numbered event becomes visible.
        identity = canonical_json({'schema': 'trade-thread-state/1', 'events': events})
        state['state_id'] = sha256(identity.encode('utf-8')).hexdigest()
        state['visible_at'] = max(max(event['effective_at'], event['recorded_at']) for event in events)
    return state


def thread_at(conn, thread_id, *, as_of):
    """Read a Thread once both effective and recorded times are visible, or return None."""
    cutoff = _timestamp(as_of)
    if not _has_ledger(conn):
        return None
    rows = conn.execute(_SELECT_EVENTS + """
        WHERE r.thread_id=? AND e.effective_at<=? AND e.recorded_at<=? ORDER BY e.effective_at,e.seq
    """, (thread_id, cutoff, cutoff))
    return _visible_state(list(map(_decode, rows)))


def threads_at(conn, *, as_of):
    """Read all visible Threads under the same SQLite read snapshot."""
    cutoff = _timestamp(as_of)
    if not _has_ledger(conn):
        return []
    rows = conn.execute(_SELECT_EVENTS + """
        WHERE e.effective_at<=? AND e.recorded_at<=? ORDER BY r.thread_id,e.effective_at,e.seq
    """, (cutoff, cutoff))
    timelines = {}
    for item in map(_decode, rows):
        timelines.setdefault(item['thread_id'], []).append(item)
    return [_visible_state(timeline) for timeline in timelines.values()]


def price_basis_status(thread, market_basis):
    """Require one compatible basis before comparing market prices to plan levels."""
    result = dict(status='needs_reconciliation', numeric_comparisons_allowed=False)
    try:
        market_basis = _basis(market_basis)
    except ValueError:
        return dict(result, reason='market_price_basis_missing' if market_basis is None else 'market_price_basis_invalid')
    if market_basis != thread['plan']['price_basis']:
        return dict(result, reason='plan_price_basis_mismatch')
    if thread['side'] == 'long' and market_basis != thread['price_basis']:
        return dict(result, reason='position_price_basis_mismatch')
    return dict(status='matched', numeric_comparisons_allowed=True, reason=None)


def _unique_json_fields(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f'duplicate JSON field: {key}')
        value[key] = item
    return value


def import_thread_events(conn, path):
    """Import one ordered JSONL batch atomically and report its current ledger revisions."""
    inserted = replayed = 0
    affected = set()
    with Path(path).expanduser().open(encoding='utf-8') as file, _write_transaction(conn):
        for line_number, line in enumerate(file, 1):
            if not line.strip():
                continue
            try:
                raw = json.loads(line, parse_float=Decimal, object_pairs_hook=_unique_json_fields)
                if not isinstance(raw, dict) or 'expected_revision' not in raw:
                    raise ValueError('each row needs an event and expected_revision')
                expected = raw.pop('expected_revision')
                _, created, allocations = _append(conn, raw, expected)
            except ValueError as exc:
                raise ValueError(f'thread import line {line_number}: {exc}') from exc
            affected.update(allocations)
            inserted += int(created)
            replayed += int(not created)
        revisions = {thread_id: _latest_revision(conn, thread_id) for thread_id in sorted(affected)}
    return dict(new_events=inserted, replayed_events=replayed, thread_revisions=revisions)
