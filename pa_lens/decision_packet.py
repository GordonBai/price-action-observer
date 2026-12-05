"""Freeze the evidence and finite actions for one closed-bar research decision."""
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
from operator import ge, gt, le, lt
from pathlib import Path

from .core import ENGINE_VERSION, parse_time, valid_setup_geometry
from .timeframes import CLOSED_BAR_GRACE, NY, regular_session_bounds


SCHEMA_VERSION = '1.0'
MARKET_MAX_AGE = timedelta(seconds=60)
MARKET_DIVERGENCE_BPS = 25
DEPTH_BANDS = (5, 10, 25)
BOOK_LEVEL_LIMIT = 25
NEWS_LIMIT = 12
NEWS_MAX_AGE = timedelta(hours=24)
PRICE_FIELDS = ('entry', 'protective_stop', 'target')
OHLCV = ('open', 'high', 'low', 'close', 'volume')
ASSUMED_MODES = frozenset({'public_time_simulated', 'synthetic'})


def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _digest(value):
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def _time(value):
    if isinstance(value, datetime):
        if value.utcoffset() is not None:
            return value.astimezone(timezone.utc)
        raise ValueError('time must have a timezone')
    return parse_time(value)


def _optional_time(value):
    try:
        return _time(value)
    except (TypeError, ValueError):
        return None


def utc_stamp(value):
    return _time(value).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _positive(value):
    number = _number(value)
    return number if number is not None and number > 0 else None


def normalize_position(position, symbol):
    """Read only the supported fields and enforce the exact instrument."""
    if position is None:
        position = {}
    if not isinstance(position, Mapping):
        raise ValueError('position must be an object')
    if position.get('symbol', symbol) != symbol:
        raise ValueError('position symbol must match the decision symbol')
    side = position.get('side', 'flat')
    if side not in ('flat', 'long'):
        raise ValueError('position side must be flat or long')
    prices = {}
    for field in PRICE_FIELDS:
        raw = position.get(field) if side == 'long' else None
        number = _positive(raw)
        if raw is not None and number is None:
            raise ValueError(f'position {field} must be a positive finite price')
        prices[field] = number
    missing = [key for key, value in prices.items() if value is None] if side == 'long' else []
    entry, stop, target = (prices[key] for key in PRICE_FIELDS)
    geometry = bool(side == 'long' and not missing and target > max(entry, stop))
    return dict(symbol=symbol, side=side, **prices, missing=missing, geometry_valid=geometry)


def load_position(path):
    with Path(path).expanduser().open(encoding='utf-8') as file:
        data = json.loads(file.read(16385))
    if not isinstance(data, dict) or not isinstance(data.get('symbol'), str) or not data['symbol']:
        raise ValueError('position file must specify a symbol')
    return normalize_position(data, data['symbol'])


def _visible_evidence(rows, key, cutoff, mode):
    source, symbol, timeframe = key
    for row in rows:
        if row.get('scope') != 'symbol' or row.get('symbol') != symbol or row.get('id') is None:
            continue
        payload = row.get('payload')
        if not isinstance(payload, Mapping):
            continue
        kind = row.get('kind')
        if kind in ('quote', 'level2') and tuple(row.get('stream_key') or ()) != (source, symbol, timeframe):
            continue
        if kind not in ('quote', 'level2', 'news'):
            continue
        event = _optional_time(row.get('event_at'))
        receipt = _optional_time(row.get('received_at'))
        assumed = row.get('mode') in ASSUMED_MODES
        if assumed and (mode == 'live' or (mode == 'replay' and kind != 'news')):
            continue
        visible = _optional_time(payload.get('assumed_visible_at')) if assumed and kind == 'news' else receipt
        if event is None or receipt is None or visible is None or not event <= visible <= cutoff:
            continue
        yield row, event, visible


def _envelope(row):
    return dict(id=f'evidence:{row["id"]}', source=row['source'], event_at=row['event_at'],
                received_at=row['received_at'], mode=row.get('mode'))


def _latest(observations, kind):
    return max((item for item in observations if item[0]['kind'] == kind),
               key=lambda item: (item[2], item[1], item[0]['id']), default=None)


def _market_reason(row, event, cutoff):
    receipt = _time(row['received_at'])
    if event.astimezone(NY).date() != cutoff.astimezone(NY).date():
        return 'different_trading_day'
    if regular_session_bounds(cutoff) is None:
        return 'non_trading_day'
    if row['payload'].get('status') != 'available':
        return row['payload'].get('reason') or 'provider_unavailable'
    if row['payload'].get('timestamp_basis') != 'provider':
        return 'source_timestamp_unavailable'
    if cutoff - min(event, receipt) > MARKET_MAX_AGE:
        return 'stale_market_evidence'
    return None


def _quote(item, cutoff):
    out = dict(id=None, status='unavailable', reason='not_recorded', bid=None, ask=None, mark=None)
    if item is None:
        return out
    row, event, _ = item
    payload = row['payload']
    raw = payload.get('raw') or {}
    quote = raw.get('quote', raw)
    spread = payload.get('quote_spread_telemetry') or {}
    bid, ask = (_positive(spread.get(key)) for key in ('bid', 'ask'))
    out.update(_envelope(row), timestamp_basis=payload.get('timestamp_basis'),
               routing=quote.get('venue') or quote.get('source'), bid=bid, ask=ask)
    reason = _market_reason(row, event, cutoff)
    if reason is None and (quote.get('symbol') != row['symbol'] or bid is None or ask is None or ask < bid):
        reason = 'invalid_or_absent_bid_ask'
    venue_dates = [_optional_time(quote.get(key)) for key in ('venue_bid_time', 'venue_ask_time')]
    out.update(venue_bid_time=utc_stamp(venue_dates[0]) if venue_dates[0] is not None else None,
               venue_ask_time=utc_stamp(venue_dates[1]) if venue_dates[1] is not None else None)
    if reason is None and any(stamp is None or not cutoff - MARKET_MAX_AGE <= stamp <= cutoff for stamp in venue_dates):
        reason = 'missing_or_stale_bid_ask_time'
    if reason:
        return dict(out, reason=reason, bid=None, ask=None)
    mark = bid + (ask - bid) / 2
    return dict(out, status='available', reason=None, mark=mark, spread_bps=(ask - bid) / mark * 10000)


def quote_telemetry_at(evidence, stream_key, as_of, *, mode='live'):
    """Project only quote telemetry eligible for the packet at this cutoff."""
    cutoff = _time(as_of)
    quote = _quote(_latest(_visible_evidence(evidence, stream_key, cutoff, mode), 'quote'), cutoff)
    if quote['status'] != 'available':
        return None
    return dict(bid=quote['bid'], ask=quote['ask'], mid=quote['mark'],
                spread=quote['ask'] - quote['bid'], spread_bps=quote['spread_bps'],
                checked_at=quote['received_at'])


def _sweep(levels, midpoint, direction):
    remaining = 1.0
    notional = 0.0
    for price, quantity in levels:
        fill = min(remaining, quantity)
        notional += price * fill
        remaining -= fill
        if remaining <= 1e-12:
            return round(direction * (notional / midpoint - 1) * 10000, 6)
    return None


def _book_features(bids, asks, midpoint):
    bid_size, ask_size = (sum(quantity for _, quantity in side[:2]) for side in (bids, asks))
    bands = {}
    for bps in DEPTH_BANDS:
        buy, sell = (
            sum(quantity for price, quantity in side if abs(price - midpoint) <= midpoint * bps / 10000 + 1e-9)
            for side in (bids, asks)
        )
        total = buy + sell
        bands[str(bps)] = dict(bid_quantity=buy, ask_quantity=sell,
                               imbalance=(buy - sell) / total if buy and sell else None)
    buy_bps = _sweep(asks, midpoint, 1)
    sell_bps = _sweep(bids, midpoint, -1)
    return dict(spread_bps=round((asks[0][0] - bids[0][0]) / midpoint * 10000, 6),
                imbalance_top2=(bid_size - ask_size) / (bid_size + ask_size), within_bps=bands,
                sweep=dict(quantity=1, unit='shares', buy_bps=buy_bps, sell_bps=sell_bps,
                           buy_reason='insufficient_depth' if buy_bps is None else None,
                           sell_reason='insufficient_depth' if sell_bps is None else None))


def _raw_levels(value):
    if not isinstance(value, list):
        return None
    levels = []
    for row in value:
        if not isinstance(row, dict) or _positive(row.get('price')) is None or _positive(row.get('quantity')) is None:
            return None
        levels.append([row['price'], row['quantity']])
    return levels


def _book(item, cutoff, quote):
    features = dict(spread_bps=None, imbalance_top2=None,
                    within_bps={str(bps): dict(bid_quantity=None, ask_quantity=None, imbalance=None) for bps in DEPTH_BANDS},
                    sweep=dict(quantity=1, unit='shares', buy_bps=None, sell_bps=None))
    out = dict(id=None, status='unavailable', reason='not_recorded', snapshot_ref=None,
               price_unit='USD/share', unit='shares', bids=[], asks=[], received_levels=[0, 0],
               sent_levels=[0, 0], truncated=False, coverage=None, features=features)
    if item is None:
        return out
    row, event, _ = item
    payload = row['payload']
    raw = payload.get('raw') or {}
    bids, asks = (_raw_levels(raw.get(side)) for side in ('bids', 'asks'))
    received = [len(raw[side]) if isinstance(raw.get(side), list) else 0 for side in ('bids', 'asks')]
    sent = [side[:BOOK_LEVEL_LIMIT] if side is not None else [] for side in (bids, asks)]
    out.update(_envelope(row), received_levels=received,
               snapshot_ref=dict(evidence_id=row['id'], sha256=payload.get('snapshot_sha256')),
               routing=raw.get('venue') or raw.get('source'), timestamp_basis=payload.get('timestamp_basis'),
               scope='provider_visible_ladder')
    reason = _market_reason(row, event, cutoff)
    if reason is None:
        if raw.get('symbol') != row['symbol'] or payload.get('quantity_unit') != 'shares':
            reason = 'instrument_or_unit_mismatch'
        elif bids is None or asks is None:
            reason = 'invalid_levels'
        elif not bids or not asks:
            reason = 'one_sided_book' if bids or asks else 'empty_book'
    if reason:
        return dict(out, reason=reason)
    bid_levels = sorted(((float(p), float(q)) for p, q in bids), reverse=True)
    ask_levels = sorted((float(p), float(q)) for p, q in asks)
    best_bid, best_ask = bid_levels[0][0], ask_levels[0][0]
    midpoint = best_bid + (best_ask - best_bid) / 2
    if best_ask < best_bid:
        return dict(out, reason='crossed_book')
    if not math.isfinite(sum(quantity for side in (bid_levels, ask_levels) for _, quantity in side)):
        return dict(out, reason='invalid_levels')
    if quote['mark'] is not None and abs(midpoint / quote['mark'] - 1) * 10000 > MARKET_DIVERGENCE_BPS:
        return dict(out, reason='quote_book_price_divergence')
    # Forward the closest levels in a stable order, retaining the original values.
    out.update(bids=sorted(bids, key=lambda level: float(level[0]), reverse=True)[:BOOK_LEVEL_LIMIT],
               asks=sorted(asks, key=lambda level: float(level[0]))[:BOOK_LEVEL_LIMIT],
               sent_levels=[len(side) for side in sent], truncated=any(levels > BOOK_LEVEL_LIMIT for levels in received),
               coverage=dict(best_bid=best_bid, best_ask=best_ask,
                             lowest_bid=bid_levels[-1][0], highest_ask=ask_levels[-1][0]))
    return dict(out, status='available', reason=None,
                features=_book_features(bid_levels, ask_levels, midpoint))


def _macro_values(raw):
    if not isinstance(raw, Mapping):
        return None
    values = {key: raw[key] for key in ('actual', 'consensus', 'previous', 'previous_revised')
              if key in raw and (raw[key] is None or type(raw[key]) in (int, float) and math.isfinite(raw[key]))}
    for key in ('unit', 'period', 'consensus_reason', 'previous_period'):
        if isinstance(raw.get(key), str):
            values[key] = raw[key][:100]
    revisions = raw.get('revisions')
    if isinstance(revisions, list):
        values['revisions'] = [
            {key: row[key] for key in ('period', 'previous', 'revised') if key in row}
            for row in revisions[:12] if isinstance(row, Mapping)
        ]
    return values or None


def _latest_news(observations, mode, cutoff):
    current = {}
    for row, event, visible in observations:
        if row['kind'] != 'news' or cutoff - event > NEWS_MAX_AGE:
            continue
        payload = row['payload']
        if not payload.get('headline') or not (payload.get('relevance') or payload.get('scope_withdrawn')):
            continue
        key = (row['source'], row['original_id'])
        order = (event, row.get('mode') not in ASSUMED_MODES, visible, row['id'])
        if key not in current or order > current[key][0]:
            current[key] = order, row
    rows = sorted((entry for entry in current.values() if not entry[1]['payload'].get('scope_withdrawn')),
                  key=lambda item: item[0], reverse=True)
    items = []
    for _, row in rows[:NEWS_LIMIT]:
        payload = row['payload']
        items.append(dict(_envelope(row), original_id=row['original_id'], version=row['version'],
                          via=row['source'], publisher=payload.get('publisher'), headline=payload['headline'][:500],
                          created_at=payload.get('created_at'), updated_at=payload.get('updated_at'),
                          assumed_visible_at=payload.get('assumed_visible_at'), relevance=payload.get('relevance'),
                          holdings_coverage=payload.get('holdings_coverage'), macro=_macro_values(payload.get('macro')),
                          created_to_received_ms=payload.get('created_to_received_ms')))
    return dict(connection='replay' if mode == 'replay' else 'unknown', items=items,
                eligible_count=len(rows), truncated=len(rows) > NEWS_LIMIT,
                reason=None if rows else 'no_visible_relevant_news'), [row['id'] for _, row in rows]


def _return_30m(bars, timeframe):
    if not timeframe.isdigit() or int(timeframe) == 0 or 30 % int(timeframe):
        return None, 'unsupported_interval'
    minutes = int(timeframe)
    required = 30 // minutes + 1
    window = bars[-required:]
    if len(window) < required:
        return None, 'missing_bars'
    end = _time(window[-1]['time'])
    bounds = regular_session_bounds(end)
    if bounds is None or not bounds[0] < _time(window[0]['time']) < end <= bounds[1]:
        return None, 'cross_session_window'
    if any(_time(bar['time']) != end - timedelta(minutes=minutes * offset)
           for offset, bar in enumerate(reversed(window))):
        return None, 'nonconsecutive_bars'
    base = _positive(window[0]['close'])
    if base is None:
        return None, 'invalid_base_close'
    return window[-1]['close'] / base - 1, None


def _bar_reason(last, timeframe, cutoff, mode):
    if not last:
        return 'no_visible_closed_bars'
    bounds = regular_session_bounds(cutoff)
    if bounds is None or not bounds[0] <= cutoff <= bounds[1] + CLOSED_BAR_GRACE:
        return 'outside_regular_session'
    close = _time(last['time'])
    if not bounds[0] < close <= bounds[1]:
        return 'different_trading_day'
    if timeframe.isdigit() and int(timeframe) > 0:
        step = timedelta(minutes=int(timeframe))
        effective = min(bounds[1], cutoff - CLOSED_BAR_GRACE if mode == 'live' else cutoff)
        expected = bounds[0] + ((effective - bounds[0]) // step) * step
        if close < expected:
            return 'overdue_closed_bar'
    return None


def live_market_status(attempts, as_of):
    """Check the latest received quote and book attempts at the display cutoff."""
    cutoff = _time(as_of)
    valid_times = {}
    for kind, row in attempts.items():
        event, received = _time(row['event_at']), _time(row['received_at'])
        if event <= received <= cutoff:
            valid_times[kind] = (row, event, received)
    quote = _quote(valid_times.get('quote'), cutoff)
    level2 = _book(valid_times.get('level2'), cutoff, quote)
    current = {}
    for kind, projected in (('quote', quote), ('level2', level2)):
        row = attempts.get(kind)
        status, reason = projected['status'], projected['reason']
        if row is not None and kind not in valid_times:
            reason = 'market_evidence_timing_unverified'
        elif reason in ('stale_market_evidence', 'different_trading_day'):
            status = 'expired'
        envelope = _envelope(row) if row is not None else dict(id=None, event_at=None, received_at=None, source=None)
        current[kind] = dict(envelope, status=status, reason=reason)
    return current


def live_bar_reason(last_closed_at, timeframe, as_of):
    return _bar_reason({'time': last_closed_at} if last_closed_at else None, timeframe, _time(as_of), 'live')


def _five_minute_event(events, source, timeframe, cutoff):
    if timeframe != '1':
        return None
    candidates = (event for event in events if event.get('family') == 'higher_timeframe_bar'
                  and _time(event['observed_at']) <= cutoff)
    event = max(candidates, key=lambda item: _time(item['observed_at']), default=None)
    if event is None:
        return None
    anchor = event['anchors']
    return dict(id=event['id'], timeframe='5', source=source, derivation='five_complete_one_minute_bars',
                closed_at=anchor['close_time'], first_component_close=anchor['first_component_close'],
                **{field: anchor[field] for field in OHLCV})


def _technicals(stream, bars, cutoff, reason, safe_state):
    state = stream.get('state', {}) if safe_state else {}
    summary = stream.get('summary', {}) if safe_state else {}
    brief = summary.get('decision_brief', {})
    local = state.get('local_indicators', {})
    native = stream.get('native_interpretation', {}) if safe_state else {}
    available = {}
    for key in ('ema20', 'atr14', 'rsi14', 'vwap', 'pivot_points', 'macd'):
        value = native.get(key)
        if not isinstance(value, Mapping):
            continue
        receipt = _optional_time(value.get('received_at'))
        event = _optional_time(value.get('effective_at'))
        safe_value = dict(status=value.get('status'), reason=value.get('reason'))
        if value.get('status') == 'AVAILABLE_SOURCE_UNKNOWN' and receipt and event and max(receipt, event) <= cutoff:
            safe_value.update({name: value.get(name) for name in
                               ('snapshot_id', 'source', 'received_at', 'effective_at', 'value', 'values')})
        available[key] = safe_value
    def indicator(name):
        local_value = local.get(name, {})
        value = available.get(name, {}).get('value')
        if value is None and local_value.get('ready'):
            value = local_value.get('value')
        return _number(value)
    last = bars[-1] if bars else {}
    timeframe = stream['timeframe']
    return_30m, return_reason = _return_30m(bars, timeframe)
    bar_window = [{field: bar[field] for field in ('time', *OHLCV) if field in bar} for bar in bars[-31:]]
    closed_at = last.get('time')
    tech_id = f'technicals:{_digest([stream["source"], stream["symbol"], timeframe, closed_at])[:16]}' if bars else None
    ema20 = indicator('ema20')
    atr14 = _number(available.get('atr14', {}).get('value'))
    if atr14 is None:
        atr14 = indicator('atr14_wilder')
    return dict(id=tech_id, bars_source=stream['source'], last_closed_at=closed_at,
                received_at=stream.get('received_at') if safe_state else None,
                visibility=stream.get('bar_visibility') or ('observed' if bars else 'unavailable'),
                tf=f'{timeframe}m' if timeframe.isdigit() else timeframe, timeframe=timeframe,
                close=last.get('close'), ohlcv=bar_window, price_unit='USD/share', volume_unit='shares',
                ema20=ema20, atr14=atr14, rvol=brief.get('market_cycle_read', {}).get('rvol_20'),
                indicator_origins={'ema20': 'provider' if available.get('ema20', {}).get('value') is not None else ('local' if ema20 is not None else None),
                                   'atr14': 'provider' if available.get('atr14', {}).get('value') is not None else ('local_wilder' if atr14 is not None else None)},
                return_30m=return_30m, return_30m_reason=return_reason, native=available,
                volatility_regime=brief.get('market_cycle_read', {}).get('volatility_regime'),
                htf_alignment=summary.get('htf_alignment'),
                latest_complete_5m=(_five_minute_event(stream.get('events', ()), stream['source'], timeframe, cutoff)
                                    if safe_state and bars else None),
                status='available' if reason is None else 'unavailable', reason=reason)


def _pa(summary, events, *, source, symbol, timeframe, closed_at, cutoff):
    brief = summary.get('decision_brief', {})
    active = {setup['id']: setup for setup in summary.get('active_structures', {}).get('live_setups', ())}
    first_events = {event['id']: event['observed_at'] for event in events}
    setups = []
    for setup in brief.get('setups_evaluated', ()):
        observed = _optional_time(setup.get('observed_at'))
        if observed is None or observed > cutoff:
            continue
        setup_id = setup['id']
        context = active.get(setup_id, {})
        scenarios = setup.get('scenario_levels') or {}
        direction = setup.get('direction')
        valid = (setup.get('geometry_reason') is None and valid_setup_geometry(
            direction, scenarios.get('trigger'), scenarios.get('stop'), scenarios.get('target')))
        prepared = {key: setup.get(key) for key in
                    ('id', 'family', 'status', 'direction', 'stage', 'observed_at', 'geometry_reason',
                     'planned_rr', 'headroom_r', 'path_blocked', 'blocking_levels', 'htf_alignment')}
        if not valid and prepared['geometry_reason'] is None:
            prepared['geometry_reason'] = 'invalid_geometry'
        # Strip embedded quotes and alternative geometries from the model path.
        # The model can cite only the separately validated market evidence.
        setups.append(dict(prepared, scenario_levels=scenarios if valid else None,
                           status_reason=prepared['geometry_reason'],
                           pro=context.get('pro_evidence', []), con=context.get('con_evidence', []),
                           first_observed_at=first_events.get(setup_id) or setup['observed_at'],
                           confirmed_at=setup['observed_at'] if setup['status'] == 'confirmed' else None))
    pa_id = f'pa:{_digest([source, symbol, timeframe, closed_at])[:16]}' if closed_at else None
    rule = {key: brief.get(key) for key in ('stance', 'execution', 'order_environment', 'invalidation_playbook')}
    rule['stance'] = brief.get('stance_without_quote', rule['stance'])
    rule.update(setups_evaluated=setups, probability=None)
    return dict(id=pa_id, stage=rule['stance'], regime=brief.get('market_cycle_read', {}).get('context'),
                setups=setups, rule_brief=rule)


def _entry_limitation(setup, last, quote):
    levels = setup['scenario_levels']
    if levels is None:
        return setup['geometry_reason']
    stop, target = levels['stop'], levels['target']
    if last <= stop:
        return 'closed_price_at_or_below_setup_stop'
    if last >= target:
        return 'closed_price_at_or_above_setup_target'
    if setup['path_blocked']:
        return 'path_blocked'
    if setup['htf_alignment'] == 'COUNTER_HTF':
        return 'counter_higher_timeframe'
    execution_ref = max(last, levels['trigger'])
    headroom = _number(setup['headroom_r'])
    if (target - execution_ref) / (execution_ref - stop) < 1 or (headroom is not None and headroom < 1):
        return 'insufficient_reward_to_risk'
    if quote['status'] == 'available' and quote['ask'] - quote['bid'] > .15 * (target - execution_ref):
        return 'spread_exceeds_target_budget'
    return None


def position_boundary_action(position, technicals):
    """Prioritize a reached long-position boundary using the eligible close."""
    if (position['side'] != 'long' or not position['geometry_valid']
            or technicals['status'] != 'available'):
        return None
    last = technicals['close']
    if last <= position['protective_stop']:
        return 'review_stop'
    if last >= position['target']:
        return 'review_take_profit'
    return None


def _actions(pa, pos, technicals, quote, stream_ready):
    boundary = position_boundary_action(pos, technicals)
    if boundary is not None:
        return {boundary: [], 'insufficient_evidence': []}
    allowed = {'wait': [], 'insufficient_evidence': []}
    if technicals['status'] != 'available':
        return allowed
    if pos['side'] == 'long':
        if pos['geometry_valid']:
            allowed.update(hold=[], review_take_profit=[], review_stop=[], review_exit=[])
        return allowed
    last = technicals['close']
    for setup in pa['setups']:
        if setup['direction'] != 'long':
            continue
        limitation = _entry_limitation(setup, last, quote)
        setup['entry_limitation'] = limitation or (
            'rule_context_limits_entry' if not stream_ready or pa['stage'] != 'CANDIDATE_WATCH' else None)
        if setup['entry_limitation'] is not None:
            continue
        status = setup['status']
        if status == 'candidate':
            allowed.setdefault('watch_breakout', []).append(setup['id'])
        elif status == 'confirmed':
            allowed.setdefault('watch_retest', []).append(setup['id'])
            if last >= setup['scenario_levels']['trigger']:
                allowed.setdefault('conditional_long', []).append(setup['id'])
    return allowed


def _fallback(pa, position, technicals, allowed):
    fallback = dict(action='wait', reason='no_eligible_long_setup', setup_id=None, invalidation_id=None,
                    trigger=None, protective_stop=None, target=None, supporting_ids=[])
    if position['side'] == 'long':
        if not position['geometry_valid']:
            reason = 'position_fields_required' if position['missing'] else 'position_geometry_invalid'
            return dict(fallback, action='insufficient_evidence', reason=reason)
        stop, target = position['protective_stop'], position['target']
        fallback.update(protective_stop=stop, target=target, trigger=position['entry'],
                        invalidation_id='invalidation:position', supporting_ids=['position'])
        if technicals['status'] != 'available':
            return dict(fallback, reason=technicals['reason'])
        boundary = position_boundary_action(position, technicals)
        if boundary == 'review_stop':
            return dict(fallback, action='review_stop', reason='closed_price_at_or_below_protective_stop')
        if boundary == 'review_take_profit':
            return dict(fallback, action='review_take_profit', reason='closed_price_at_or_above_target')
        return dict(fallback, action='hold', reason='closed_price_within_position_plan')
    if technicals['status'] != 'available':
        return dict(fallback, action='insufficient_evidence', reason=technicals['reason'])
    action = next((name for name in ('conditional_long', 'watch_retest', 'watch_breakout') if name in allowed), None)
    setup = next((setup for setup in pa['setups'] if setup['id'] in allowed[action]), None) if action else None
    if setup:
        levels = setup['scenario_levels']
        return dict(fallback, action=action, reason=f'rule_{action}', setup_id=setup['id'],
                    trigger=levels['trigger'], protective_stop=levels['stop'], target=levels['target'],
                    invalidation_id=f'invalidation:{setup["id"]}', supporting_ids=[setup['id']])
    reference = next((item for item in pa['setups'] if item['direction'] == 'long'
                      and item['scenario_levels'] is not None and item.get('entry_limitation')), None)
    if reference is not None:
        levels = reference['scenario_levels']
        return dict(fallback, reason=reference['entry_limitation'], setup_id=reference['id'],
                    trigger=levels['trigger'], protective_stop=levels['stop'], target=levels['target'],
                    invalidation_id=f'invalidation:{reference["id"]}', supporting_ids=[reference['id']])
    return fallback


def decision_trigger(packet):
    """Live re-evaluation identity excludes quote, depth and wall-clock refreshes."""
    return _digest(dict(position=packet['position'], last_closed_at=packet['technicals']['last_closed_at'],
                        bar_status=packet['technicals']['reason'], stage=packet['pa']['stage'],
                        setups=[{key: setup[key] for key in ('id', 'status', 'stage', 'scenario_levels',
                                                             'path_blocked', 'blocking_levels', 'htf_alignment',
                                                             'geometry_reason', 'headroom_r')}
                                for setup in packet['pa']['setups']],
                        news_versions=packet['news']['version_ids'],
                        action_setups=packet['action_setups'], rule_identity=packet['rule_identity']))


def build_packet(stream, evidence, position, *, as_of, mode):
    """Freeze one exact stream, cutoff and position into a canonical packet."""
    if mode not in ('live', 'replay', 'synthetic'):
        raise ValueError('decision mode must be live, replay or synthetic')
    cutoff = _time(as_of)
    source, symbol, timeframe = (stream[key] for key in ('source', 'symbol', 'timeframe'))
    pos = normalize_position(position, symbol)
    all_bars = stream.get('bars', ())
    bars = [bar for bar in all_bars if
            all(bar.get(key, val) == val for key, val in (('source', source), ('symbol', symbol), ('timeframe', timeframe)))
            and bar.get('bar_closed', True) is True and bar.get('final', True) is True and _time(bar['time']) <= cutoff]
    receipt = _optional_time(stream.get('received_at'))
    simulated_bars = mode == 'replay' and stream.get('bar_visibility') in {'historical_only', 'public_time_simulated', 'historical_reconstruction'}
    safe_state = len(bars) == len(all_bars) and (receipt is None or receipt <= cutoff or simulated_bars)
    if receipt is not None and receipt > cutoff and not simulated_bars:
        bars = []
    bar_reason = _bar_reason(bars[-1] if bars else None, timeframe, cutoff, mode)
    if not safe_state and bar_reason is None:
        bar_reason = 'stream_not_frozen_at_cutoff'
    technicals = _technicals(stream, bars, cutoff, bar_reason, safe_state)
    observations = list(_visible_evidence(evidence, (source, symbol, timeframe), cutoff, mode))
    quote = _quote(_latest(observations, 'quote'), cutoff)
    level2 = _book(_latest(observations, 'level2'), cutoff, quote)
    news, version_ids = _latest_news(observations, mode, cutoff)
    news['version_ids'] = version_ids
    if mode == 'live' and stream.get('news_connection'):
        news['connection'] = stream['news_connection']
    pa = _pa(stream.get('summary', {}) if safe_state and bars else {}, stream.get('events', ()), source=source, symbol=symbol,
             timeframe=timeframe, closed_at=technicals['last_closed_at'], cutoff=cutoff)
    actions = _actions(pa, pos, technicals, quote, stream.get('ready'))
    fallback = _fallback(pa, pos, technicals, actions)
    index = {}
    for kind, item in (('quote', quote), ('level2', level2), ('technicals', technicals), ('pa', pa)):
        if item['id'] is not None and item.get('status', 'available') == 'available':
            index[item['id']] = dict(kind=kind, symbol=symbol)
    for item in news['items']:
        index[item['id']] = dict(kind='news', symbol=symbol)
    for setup in pa['setups']:
        index[setup['id']] = dict(kind='setup', symbol=symbol, setup_id=setup['id'])
        if setup['scenario_levels'] is not None:
            index[f'invalidation:{setup["id"]}'] = dict(kind='invalidation', symbol=symbol, setup_id=setup['id'],
                                                       price=setup['scenario_levels']['stop'])
    if pos['side'] == 'long':
        index['position'] = dict(kind='position', symbol=symbol)
        if pos['geometry_valid']:
            index['invalidation:position'] = dict(kind='invalidation', symbol=symbol, price=pos['protective_stop'])
    missing = {}
    for key, item in (('quote', quote), ('level2', level2), ('bars', technicals), ('news', news)):
        if item['reason']:
            missing[key] = item['reason']
    for key in ('ema20', 'atr14', 'rvol', 'htf_alignment'):
        if technicals[key] is None:
            missing[key] = 'unavailable_at_cutoff'
    if technicals['return_30m_reason']:
        missing['return_30m'] = technicals['return_30m_reason']
    if not any(row.get('value') is not None or row.get('values') for row in technicals['native'].values()):
        missing['native_indicators'] = 'unavailable_at_cutoff'
    qvenue, bvenue = quote.get('routing'), level2.get('routing')
    packet = dict(schema_version=SCHEMA_VERSION, mode=mode, as_of=utc_stamp(cutoff),
                  instrument=dict(symbol=symbol, market='us_equity', session='XNYS_regular',
                                  trading_day=cutoff.astimezone(NY).date().isoformat(), source=source, timeframe=timeframe),
                  quote=quote, level2=level2, technicals=technicals, pa=pa, news=news, position=pos,
                  rule_identity=stream.get('rule_identity', {'engine_version': ENGINE_VERSION}),
                  quality=dict(missing=missing,
                               book_age_ms=round((cutoff - _time(level2['event_at'])).total_seconds() * 1000)
                               if level2['id'] is not None else None,
                               cross_venue=qvenue != bvenue if qvenue and bvenue else None),
                  allowed_actions=list(actions), action_setups=actions, evidence_index=index, fallback=fallback)
    return dict(packet, packet_id=_digest(packet))


_THREAD_CONDITIONS = ('entry_confirmation', 'structural_invalidation', 'hard_stop')
_PRICE_COMPARATORS = {'lt': lt, 'lte': le, 'gt': gt, 'gte': ge}


def _thread_quote_price_basis(stream, payload, streams):
    from .timeframes import _stream_metadata

    if payload.get('price_basis') is not None:
        return payload['price_basis']
    declared = streams.get(stream, {}).get('quote_price_basis')
    if declared is not None:
        return declared
    basis = _stream_metadata(stream, streams)[1]
    if stream.startswith('robinhood:') and (basis is None or basis.get('adjustment') != 'none'):
        # A live quotation is the as-traded BBO, even when acquired alongside adjusted bars.
        return {'adjustment': 'none'}
    return basis


def _thread_quotes(rows, symbol, streams):
    by_source = {}
    for ident, provider, source, event_at, received_at, mode, raw, last_attempt, *tail in rows:
        stream_timeframe = tail[0] if tail else None
        payload = json.loads(raw)
        event, receipt = _time(event_at), _time(received_at)
        if mode == 'public_time_simulated' or event > receipt:
            continue
        raw_quote = payload.get('raw')
        quote = raw_quote.get('quote', raw_quote) if isinstance(raw_quote, Mapping) else {}
        quote = quote if isinstance(quote, Mapping) else {}
        telemetry = payload.get('quote_spread_telemetry')
        telemetry = telemetry if isinstance(telemetry, Mapping) else {}
        prices, sides = {}, {}
        for side in ('bid', 'ask'):
            value = _thread_price(quote.get(f'{side}_price', quote.get(side, telemetry.get(side))))
            if value is not None:
                prices[side] = value
            side_stamp = _optional_time(quote.get(f'venue_{side}_time'))
            if value is not None and side_stamp is not None and side_stamp <= event:
                sides[side] = dict(value_usd=_price_text(value), event_at=utc_stamp(side_stamp))
        reason = None
        one_sided = len(sides) == 1 and payload.get('reason') == 'invalid_or_absent_bid_ask'
        if payload.get('status') != 'available' and not one_sided:
            reason = payload.get('reason') or 'provider_unavailable'
        elif payload.get('timestamp_basis') != 'provider':
            reason = 'source_timestamp_unavailable'
        elif quote.get('symbol') != symbol:
            reason = 'quote_symbol_mismatch'
        elif len(prices) == 2 and prices['bid'] > prices['ask']:
            reason = 'crossed_quote'
        item = dict(id=f'evidence:{ident}', sequence=ident, source=source, provider=provider, mode=mode,
                    event_at=utc_stamp(event), known_at=utc_stamp(receipt), received_at=utc_stamp(receipt),
                    checked_at=last_attempt or utc_stamp(receipt), sides=sides, reason=reason,
                    stream_timeframe=stream_timeframe,
                    price_basis=_thread_quote_price_basis(source, payload, streams))
        by_source.setdefault(source, []).append(item)
    for items in by_source.values():
        items.sort(key=lambda row: (row['known_at'], row['event_at'], row['sequence']))
    return {source: dict(latest=max(items, key=lambda row: (row['checked_at'], row['event_at'], row['sequence'])),
                         history=items) for source, items in by_source.items()}


def thread_market_snapshot(symbol, bars, quote_rows, *, as_of, mode, streams, timeframes=None,
                           coverage_start=None):
    """Build the shared market projection independently from any trade plan."""
    from .timeframes import market_frames_at

    frames = market_frames_at(bars, as_of=as_of, timeframes=timeframes,
                              provenance=dict(symbol=symbol, mode=mode, streams=streams))
    market = dict(symbol=symbol, as_of=utc_stamp(as_of), calendar='XNYS', mode=mode, frames=frames,
                  quotes=_thread_quotes(quote_rows, symbol, streams), coverage_start=coverage_start)
    return dict(market, snapshot_id=_digest(market))


def _thread_price(value):
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() and amount > 0 else None


def _price_met(value, comparator, level):
    return _PRICE_COMPARATORS[comparator](value, level)


def _price_text(value):
    text = format(Decimal(str(value)), 'f')
    return text.rstrip('0').rstrip('.') if '.' in text else text


def _bar_sample(row, previous=None):
    return dict(id=row['id'], kind='bar_close', field='close', value_usd=_price_text(row['close']),
                event_at=row['closed_at'], known_at=row['known_at'], received_at=row['received_at'],
                source=row['source'], timeframe=row['timeframe'], input_timeframe=row['input_timeframe'],
                visibility=row['visibility'],
                session_date=row['session_date'], opened_at=row['opened_at'],
                actual_minutes=row['actual_minutes'], short_tail=row['short_tail'],
                price_basis=row['price_basis'], bar=row, previous=previous)


def _quote_sample(row, clock, cutoff):
    if row is None:
        return None, 'quote_source_unavailable'
    if row['reason'] is not None:
        return None, row['reason']
    side = clock['side']
    selected = row['sides'].get(side)
    if selected is None:
        return None, 'quote_side_unavailable'
    event = _time(selected['event_at'])
    session = regular_session_bounds(event)
    if session is None or not session[0] <= event <= session[1]:
        return None, 'quote_outside_regular_session'
    if cutoff - event > timedelta(seconds=clock['max_age_seconds']):
        return None, 'stale_quote'
    sample = dict(id=row['id'], kind='quote', field=side, value_usd=selected['value_usd'],
                  event_at=selected['event_at'], known_at=row['known_at'], received_at=row['received_at'],
                  source=row['source'], mode=row['mode'], price_basis=row['price_basis'],
                  stream_timeframe=row.get('stream_timeframe'),
                  expires_at=utc_stamp(event + timedelta(seconds=clock['max_age_seconds'])))
    return sample, None


def _condition_samples(market, clock, cutoff):
    if clock['kind'] == 'quote':
        quotes = market['quotes'].get(clock['source'], {})
        latest, reason = _quote_sample(quotes.get('latest'), clock, cutoff)
        history = []
        for quote in quotes.get('history', ()):
            sample, _ = _quote_sample(quote, clock, _time(quote['known_at']))
            if sample is not None:
                history.append(sample)
        return latest, history, reason

    frame = market['frames'].get(clock['timeframe'], {})
    if not frame:
        return None, [], 'frame_not_projected'
    history = []
    prior = None
    for row in frame.get('bars', ()):
        if not row['eligible_for_confirmation'] and not clock['allow_short_tail']:
            continue
        history.append(_bar_sample(row, prior))
        prior = row
    if not history:
        return None, history, 'no_eligible_closed_bar'
    return history[-1], history, None


def _bar_range(sample, condition):
    if sample['kind'] == 'quote':
        return None, None
    bar = sample['bar']
    level = Decimal(condition['level_usd'])
    range_crossed = Decimal(str(bar['low'])) <= level <= Decimal(str(bar['high']))
    previous = sample['previous']
    if not (previous and previous['price_basis'] == bar['price_basis'] and
            previous['source'] == bar['source'] and previous['closed_at'] == bar['opened_at']):
        return range_crossed, None
    comparator = condition['comparator']
    gap = (not _price_met(Decimal(str(previous['close'])), comparator, level)
           and _price_met(Decimal(str(bar['open'])), comparator, level))
    return range_crossed, gap


def _price_fact(thread, name, condition, sample, effective_at, known_at):
    range_crossed, gap = _bar_range(sample, condition)
    bar = sample.get('bar', {})
    evidence = {key: value for key, value in sample.items() if key not in ('bar', 'previous')}
    previous = sample.get('previous') if gap else None
    if previous:
        known_at = max(known_at, _time(previous['known_at']))
    fact = dict(kind=name, condition_id=condition['id'], thread_id=thread['thread_id'],
                plan_revision=thread['plan_revision'], level_usd=condition['level_usd'],
                comparator=condition['comparator'], effective_at=utc_stamp(effective_at),
                known_at=utc_stamp(max(known_at, _time(evidence['known_at']))), evidence=evidence,
                range_crossed=range_crossed, gap_across_level=gap,
                previous_bar_id=previous['id'] if previous else None, opened_at=bar.get('opened_at'))
    return dict(fact, id='barrier:' + _digest(fact))


def _evaluate_price_condition(thread, name, condition, market, cutoff, market_basis_status):
    from .trade_threads import price_basis_status

    unavailable = dict(status='unavailable', observed=None, range_crossed=None, gap_across_level=None)
    if condition is None:
        return dict(unavailable, status='unset', reason='condition_not_recorded'), []
    clock = condition['clock']
    details = dict(condition_id=condition['id'], level_usd=condition['level_usd'],
                   comparator=condition['comparator'], clock=clock)
    if name == 'hard_stop' and thread['side'] != 'long':
        return dict(unavailable, **details, status='inactive', reason='position_flat'), []

    latest, history, reason = _condition_samples(market, clock, cutoff)
    refs = [thread['confirmed']]
    if name == 'hard_stop' and thread.get('position_opened') is not None:
        refs.append(thread['position_opened'])
    effective_at = max(_time(ref['effective_at']) for ref in refs)
    known_at = max(_time(ref['recorded_at']) for ref in refs)

    def matches(sample):
        return _price_met(Decimal(sample['value_usd']), condition['comparator'], Decimal(condition['level_usd']))

    def valid_basis(sample):
        return price_basis_status(thread, sample['price_basis'])['numeric_comparisons_allowed']

    def applies(sample):
        return _time(sample['event_at']) >= effective_at

    barriers = []
    if name != 'entry_confirmation':
        crossed = False
        for sample in history:
            if not applies(sample) or not valid_basis(sample):
                continue
            met = matches(sample)
            if met and not crossed:
                barriers.append(_price_fact(thread, name, condition, sample, effective_at, known_at))
            crossed = met
    if clock['kind'] == 'bar_close' and not market_basis_status['numeric_comparisons_allowed']:
        reason = market_basis_status['reason']
    elif latest is not None and not applies(latest):
        reason = 'observation_precedes_active_plan_or_position'
    elif latest is not None and not valid_basis(latest):
        reason = price_basis_status(thread, latest['price_basis'])['reason']
    if clock['kind'] == 'bar_close':
        frame = market['frames'].get(clock['timeframe'], {})
        latest_at = _time(latest['event_at']) if latest is not None else None
        gaps = [item for item in reversed(frame.get('gaps', ()))
                if (clock['allow_short_tail'] or not item['short_tail'])
                and _time(item['closed_at']) >= effective_at
                and (latest_at is None or _time(item['closed_at']) > latest_at)]
        overdue = next((item for item in gaps if _time(item['settles_at']) <= cutoff), None)
        if overdue is not None:
            details['newer_gap'] = overdue
            if reason in (None, 'no_eligible_closed_bar'):
                reason = 'overdue_closed_bar'
                details['last_eligible_observation'] = (
                    {key: value for key, value in latest.items() if key not in ('bar', 'previous')}
                    if latest is not None else None)
        if latest_at is not None and clock['timeframe'] not in ('1D', '4h'):
            session = regular_session_bounds(cutoff)
            if session is not None and session[0] <= cutoff and latest_at <= session[0]:
                reason = reason or 'previous_session_bar'
    if reason is not None:
        return dict(unavailable, **details, reason=reason), barriers
    observed = {key: value for key, value in latest.items() if key not in ('bar', 'previous')}
    range_crossed, gap = _bar_range(latest, condition)
    return dict(details, status='met' if matches(latest) else 'clear', reason=None, observed=observed,
                range_crossed=range_crossed, gap_across_level=gap), barriers


def _trailing_proposal(thread, observation, reference):
    from .trade_threads import price_basis_status

    hard_stop = thread['plan']['hard_stop']
    if thread['side'] != 'long' or hard_stop is None or hard_stop['comparator'] not in ('lt', 'lte'):
        return None, 'no_long_protection_to_raise'
    if reference is None:
        return None, 'reference_price_unavailable'
    swing = observation.get('swing_low')
    if swing is None:
        return None, observation.get('reason') or 'no_confirmed_swing_low'
    basis = price_basis_status(thread, swing['price_basis'])
    if not basis['numeric_comparisons_allowed']:
        return None, basis['reason']
    level = Decimal(str(swing['price']))
    if not Decimal(hard_stop['level_usd']) < level < Decimal(reference['value_usd']):
        return None, 'swing_not_between_stop_and_reference'
    proposal = dict(level_usd=_price_text(level), kind='raise_long_protection', swing=swing,
                    reference=reference, clock=hard_stop['clock'])
    return proposal, None


def evaluate_thread_plan(thread, market):
    """Evaluate a persisted plan against one market cutoff, without ledger writes."""
    from .trade_threads import price_basis_status

    if thread is None or (thread['symbol'], thread['venue_calendar']) != (market['symbol'], market['calendar']):
        raise ValueError('thread instrument must match the market snapshot')
    plan = thread['plan']
    cutoff = _time(market['as_of'])
    if _time(thread['visible_at']) > cutoff:
        raise ValueError('thread state is not visible at the market cutoff')
    observed = market['frames'].get(plan['observe_tf'], {}).get('last_confirmed_structure', {})
    decision_structure = market['frames'].get(plan['decision_tf'], {}).get('last_confirmed_structure', {})
    last_bars = [frame['last_bar'] for frame in market['frames'].values() if frame['last_bar'] is not None]
    latest = max(last_bars, key=lambda row: (_time(row['closed_at']), -row['actual_minutes']), default=None)
    reference = _bar_sample(latest) if latest is not None else None
    if reference:
        reference = {key: value for key, value in reference.items() if key not in ('bar', 'previous')}
    hard_clock = thread['stop_clock']
    quote_reference = None
    if hard_clock is not None and hard_clock['kind'] == 'quote':
        quote = market['quotes'].get(hard_clock['source'], {}).get('latest')
        quote_reference, _ = _quote_sample(quote, hard_clock, cutoff)
    basis_reference = reference or quote_reference
    basis = price_basis_status(thread, basis_reference['price_basis']) if basis_reference else dict(
        status='unavailable', numeric_comparisons_allowed=True, reason='reference_price_unavailable')
    conditions, barriers = {}, []
    if thread['status'] == 'open':
        for name in _THREAD_CONDITIONS:
            conditions[name], found = _evaluate_price_condition(thread, name, plan[name], market, cutoff, basis)
            barriers.extend(found)
    barrier_kinds = {fact['kind'] for fact in barriers}
    signal = 'wait_for_setup' if plan['entry_confirmation'] else 'continue_plan'
    if thread['status'] == 'closed':
        signal = 'thread_closed'
    elif hard_clock and hard_clock['kind'] == 'quote' and conditions['hard_stop']['status'] == 'met':
        signal = 'review_hard_stop'
    elif not basis['numeric_comparisons_allowed']:
        signal = 'needs_reconciliation'
    elif 'hard_stop' in barrier_kinds:
        signal = 'review_hard_stop'
    elif 'structural_invalidation' in barrier_kinds:
        signal = 'setup_invalidated' if plan['entry_confirmation'] else 'review_structure'
    elif any(conditions[name]['status'] == 'unavailable' for name in
             ('entry_confirmation', 'structural_invalidation')):
        signal = 'wait_for_evidence'
    elif conditions['entry_confirmation']['status'] == 'met':
        signal = 'setup_confirmed'
    proposal_reference = quote_reference if hard_clock and hard_clock['kind'] == 'quote' else reference
    if proposal_reference is not None and not price_basis_status(thread, proposal_reference['price_basis'])['numeric_comparisons_allowed']:
        proposal_reference = None
    if basis['numeric_comparisons_allowed'] and signal not in ('thread_closed', 'review_hard_stop', 'review_structure'):
        proposal, proposal_reason = _trailing_proposal(thread, observed, proposal_reference)
    else:
        proposal, proposal_reason = None, 'plan_requires_review'
    return dict(thread_id=thread['thread_id'], symbol=thread['symbol'], snapshot_id=market['snapshot_id'],
                as_of=market['as_of'], state_id=thread['state_id'], plan_revision=thread['plan_revision'],
                position_revision=thread['position_revision'], allocated_shares=thread['allocated_shares'],
                decision_tf=plan['decision_tf'], observe_tf=plan['observe_tf'], execution_tf=plan['execution_tf'],
                active_stop_usd=thread['active_stop_usd'], stop_clock=thread['stop_clock'],
                price_basis=basis, rule_signal=signal, conditions=conditions,
                barriers=sorted(barriers, key=lambda fact: (fact['known_at'], fact['id'])),
                decision_structure=decision_structure, observation_structure=observed,
                reference=reference, proposed_stop=proposal, proposal_reason=proposal_reason)
