"""XNYS session bounds, daily timestamps, and cutoff-aware trade-plan frames."""
from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import hashlib
import json
import math
import re
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
CLOSED_BAR_GRACE = timedelta(seconds=20)
_SESSION = re.compile(r"\d{4}-\d{2}-\d{2}")


@lru_cache(maxsize=1)
def calendar():
    import exchange_calendars
    return exchange_calendars.get_calendar("XNYS")


@lru_cache(maxsize=32)
def _session_bounds(label: str) -> tuple[datetime, datetime] | None:
    schedule = calendar()
    if not schedule.first_session.date() <= datetime.fromisoformat(label).date() <= schedule.last_session.date():
        return None
    if not schedule.is_session(label):
        return None
    return (
        schedule.session_open(label).to_pydatetime().astimezone(timezone.utc),
        schedule.session_close(label).to_pydatetime().astimezone(timezone.utc),
    )


def regular_session_bounds(closed: datetime) -> tuple[datetime, datetime] | None:
    """Return UTC bounds for the XNYS session on the timestamp's New York date."""
    if not isinstance(closed, datetime) or closed.tzinfo is None or closed.utcoffset() is None:
        raise ValueError("close must be an aware datetime")
    return _session_bounds(closed.astimezone(NY).date().isoformat())


def daily_close(session_label: str) -> datetime:
    if not isinstance(session_label, str) or not _SESSION.fullmatch(session_label) or not calendar().is_session(session_label):
        raise ValueError("daily label is not an XNYS trading session")
    return calendar().session_close(session_label).to_pydatetime().astimezone(timezone.utc)


def daily_session(closed: datetime) -> str:
    if not isinstance(closed, datetime) or closed.tzinfo is None or closed.utcoffset() is None:
        raise ValueError("daily close must be an aware datetime")
    utc = closed.astimezone(timezone.utc)
    ny_label = utc.astimezone(NY).date().isoformat()
    if calendar().is_session(ny_label) and utc == daily_close(ny_label):
        return ny_label
    if not (utc.hour or utc.minute or utc.second or utc.microsecond):
        legacy = (utc.date() - timedelta(days=1)).isoformat()
        if calendar().is_session(legacy):
            return legacy
    raise ValueError("daily close must match XNYS session close or legacy next UTC midnight")


def consecutive_daily(old: datetime, new: datetime) -> bool:
    old_session, new_session = daily_session(old), daily_session(new)
    return new > old and calendar().next_session(old_session).date().isoformat() == new_session


def is_daily_fresh(closed: datetime, now: datetime, grace_seconds: int = 7200) -> bool:
    session = daily_session(closed)
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be an aware datetime")
    utc_closed = closed.astimezone(timezone.utc)
    utc_now = now.astimezone(timezone.utc)
    if utc_closed > utc_now + timedelta(seconds=5):
        return False
    ny_today = utc_now.astimezone(NY).date()
    lookback = timedelta(days=max(14, int(grace_seconds // 86400) + 14))
    sessions = calendar().sessions_in_range((ny_today - lookback).isoformat(), ny_today.isoformat())
    grace = timedelta(seconds=grace_seconds)
    required = [s.date().isoformat() for s in sessions if daily_close(s.date().isoformat()) + grace <= utc_now]
    return not required or session >= required[-1]


def next_daily_close(now: datetime, settle_seconds: float = 10) -> float:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be an aware datetime")
    utc_now = now.astimezone(timezone.utc)
    ny_today = utc_now.astimezone(NY).date()
    sessions = calendar().sessions_in_range(ny_today.isoformat(), (ny_today + timedelta(days=14)).isoformat())
    settle = timedelta(seconds=settle_seconds)
    for s in sessions:
        target = daily_close(s.date().isoformat()) + settle
        if target > utc_now:
            return (target - utc_now).total_seconds()
    raise ValueError("no upcoming XNYS session close found")


PLAN_TIMEFRAMES = {'1m': '1', '5m': '5', '15m': '15', '30m': '30', '1h': '60', '4h': '240', '1D': 'D'}
_PLAN_BY_ENGINE = {engine: plan for plan, engine in PLAN_TIMEFRAMES.items()}


def plan_timeframe(timeframe):
    if timeframe in PLAN_TIMEFRAMES:
        return timeframe
    try:
        return _PLAN_BY_ENGINE[timeframe]
    except KeyError:
        raise ValueError('unsupported plan timeframe') from None


def _stamp(value):
    return value.isoformat().replace('+00:00', 'Z')


def _stream_metadata(source, streams):
    info = streams.get(source, {})
    bounds = info.get('bounds', 'regular')
    basis = info.get('price_basis')
    parts = source.split(':')
    if len(parts) >= 4 and parts[0] == 'robinhood':
        bounds = parts[2]
        if not isinstance(basis, Mapping) or basis.get('adjustment') != parts[3]:
            basis = {'adjustment': parts[3]}
    return bounds, basis


def _frame_inputs(bars, cutoff, provenance):
    """Validate cutoff-visible inputs once for all frames of this instrument."""
    from dataclasses import asdict

    from .core import Bar, parse_time

    mode = provenance.get('mode', 'observed')
    if mode not in ('observed', 'replay'):
        raise ValueError('frame mode must be observed or replay')
    streams = provenance.get('streams', {})
    symbol = provenance.get('symbol')
    inputs, rejections = defaultdict(dict), []
    receipt_streams = set()
    first_session = None
    for row in bars:
        raw = asdict(row) if isinstance(row, Bar) else row
        bar = Bar.from_dict({**raw, 'timeframe': PLAN_TIMEFRAMES.get(raw['timeframe'], raw['timeframe'])})
        if symbol is None:
            symbol = bar.symbol
        if symbol != bar.symbol:
            raise ValueError('frame inputs must use one exact symbol')
        closed = parse_time(bar.time)
        visibility = raw.get('visibility', provenance.get('visibility', 'observed'))
        receipt = parse_time(raw['received_at']) if raw.get('received_at') is not None else None
        assumed = visibility in ('historical_reconstruction', 'synthetic')
        assumed_stamp = raw.get('assumed_visible_at') if visibility == 'synthetic' else None
        receipt_aware = mode == 'observed' or not assumed or bool(assumed_stamp)
        if assumed and mode == 'replay':
            known = max(closed, parse_time(assumed_stamp)) if assumed_stamp else closed
        elif receipt is not None:
            known = max(closed, receipt)
            if assumed:
                visibility = 'historical_import'
        else:
            continue
        if known > cutoff:
            continue

        width = None if bar.timeframe == 'D' else int(bar.timeframe)
        label = daily_session(closed) if width is None else closed.astimezone(NY).date().isoformat()
        session = _session_bounds(label)
        bounds, basis = _stream_metadata(bar.source, streams)
        basis = raw.get('price_basis', basis)
        original_close = closed
        opened = None
        reason = None
        if bounds != 'regular' or session is None:
            reason = 'not_regular_xnys_session'
        elif width is None:
            opened, closed = session
        else:
            start, end = session
            step = timedelta(minutes=width)
            opened = parse_time(raw['opened_at']) if raw.get('opened_at') else closed - step
            aligned = (start <= opened < closed <= end and (opened - start) % step == timedelta(0)
                       and closed == min(opened + step, end))
            if not aligned:
                reason = 'not_aligned_to_xnys_session'
        if session is not None:
            first_session = min(first_session or label, label)
        if reason:
            rejections.append(dict(source=bar.source, timeframe=bar.timeframe,
                                   input_closed_at=_stamp(original_close), reason=reason))
            continue
        key = (label, bar.source, bar.timeframe)
        if receipt_aware:
            receipt_streams.add((bar.source, bar.timeframe))
        evidence_id = raw.get('id') or f'bar:{bar.source}/{bar.symbol}/{bar.timeframe}/{_stamp(original_close)}'
        item = dict(id=evidence_id, opened=opened, closed=closed, known=known, basis=basis,
                    receipt=receipt, visibility=visibility,
                    open=bar.open, high=bar.high, low=bar.low, close=bar.close, volume=bar.volume)
        if closed in inputs[key] and inputs[key][closed] != item:
            raise ValueError('conflicting frame input at the same source/timeframe close')
        inputs[key][closed] = item

    sessions = defaultdict(list)
    for (label, source, interval), items in sorted(inputs.items()):
        sessions[label].append((source, interval, items))
    return symbol, first_session, sessions, rejections, receipt_streams


def _window(start, end, step):
    current = start
    while current < end:
        closed = min(current + step, end)
        yield current, closed
        current = closed


def _bucket_candidate(streams, interval, opened, closed):
    partial = None
    for source, base, items in streams:
        if base == interval:
            item = items.get(closed)
            if item is not None and item['opened'] == opened:
                return source, base, [item], (), None
            continue
        if base == 'D' or (interval != 'D' and int(base) >= int(interval)):
            continue
        step = timedelta(minutes=int(base))
        parts, missing = [], []
        for expected_open, expected_close in _window(opened, closed, step):
            item = items.get(expected_close)
            if item is not None and item['opened'] == expected_open:
                parts.append(item)
            else:
                missing.append(expected_close)
        reason = None
        if missing:
            reason = 'missing_input_bars'
        elif any(item['basis'] != parts[0]['basis'] for item in parts[1:]):
            reason = 'mixed_price_basis'
        elif not math.isfinite(sum(item['volume'] for item in parts)):
            reason = 'invalid_derived_volume'
        if reason is None:
            return source, base, parts, (), None
        if partial is None or len(parts) > len(partial[2]):
            partial = source, base, parts, missing, reason
    return partial or (None, interval, (), (closed,), 'no_aligned_bars')


def _project_frame(prepared, timeframe, cutoff, mode):
    from .context_summary import confirmed_frame_structure

    symbol, first_session, sessions, rejections, receipt_streams = prepared
    interval = PLAN_TIMEFRAMES[timeframe]
    utc_day = cutoff.astimezone(NY).date().isoformat()
    schedule = calendar()
    last_label = min(utc_day, schedule.last_session.date().isoformat())
    first_label = first_session or utc_day
    labels = schedule.sessions_in_range(first_label, last_label) if (
        schedule.first_session.date().isoformat() <= first_label <= last_label) else ()
    bars, gaps, segments, segment = [], [], [], []
    current_bucket = None
    full_bucket_count = 0
    last_closed_is_receipt_aware = False
    for label in labels:
        label = label.date().isoformat()
        start, end = _session_bounds(label)
        if start > cutoff:
            break
        if interval not in ('D', '240') and segment:
            segments.append(segment)
            segment = []
        step = end - start if interval == 'D' else timedelta(minutes=int(interval))
        aligned_streams = sorted(sessions[label], key=lambda stream: (
            stream[1] != interval, -int(stream[1]) if stream[1] != 'D' else 0, stream[0]))
        for opened, closed in _window(start, end, step):
            minutes = int((closed - opened).total_seconds() // 60)
            short = closed - opened < step
            bucket = dict(calendar='XNYS', session_date=label, timeframe=timeframe,
                          opened_at=_stamp(opened), closed_at=_stamp(closed), actual_minutes=minutes,
                          short_tail=short)
            if closed > cutoff:
                current_bucket = dict(bucket, complete=False, eligible_for_confirmation=False, reason='bucket_open')
                break
            source, base, parts, missing, reason = _bucket_candidate(aligned_streams, interval, opened, closed)
            bucket.update(source=source, input_timeframe=base, complete=reason is None,
                          eligible_for_confirmation=reason is None and not short,
                          expected_inputs=len(parts) + len(missing), observed_inputs=len(parts))
            if not short:
                full_bucket_count += 1
            receipt_aware = (source, base) in receipt_streams if source is not None else last_closed_is_receipt_aware
            if reason is not None:
                grace = CLOSED_BAR_GRACE if mode == 'observed' or receipt_aware else timedelta(0)
                gaps.append(dict(bucket, reason=reason, settles_at=_stamp(closed + grace),
                                 missing_input_closes=[_stamp(t) for t in missing]))
                if not short and segment:
                    segments.append(segment)
                    segment = []
                continue

            last_closed_is_receipt_aware = receipt_aware
            input_ids = [item['id'] for item in parts]
            identity = json.dumps([timeframe, input_ids], separators=(',', ':'))
            bucket.update(
                id=input_ids[0] if base == interval else 'frame:' + hashlib.sha256(identity.encode()).hexdigest(),
                origin='native' if base == interval else 'derived',
                input_ids=input_ids, price_basis=parts[0]['basis'],
                known_at=_stamp(max(closed, max(item['known'] for item in parts))),
                received_at=_stamp(max(item['receipt'] for item in parts))
                if all(item['receipt'] is not None for item in parts) else None,
                visibility=sorted({item['visibility'] for item in parts}),
                open=parts[0]['open'], high=max(item['high'] for item in parts),
                low=min(item['low'] for item in parts), close=parts[-1]['close'],
                volume=sum(item['volume'] for item in parts),
            )
            bars.append(bucket)
            if short:
                continue
            if segment and any(segment[-1][key] != bucket[key] for key in ('source', 'input_timeframe', 'price_basis')):
                segments.append(segment)
                segment = []
            segment.append(bucket)
    if segment:
        segments.append(segment)
    return dict(symbol=symbol, timeframe=timeframe, calendar='XNYS', mode=mode, as_of=_stamp(cutoff),
                bars=bars, current_bucket=current_bucket, last_bar=bars[-1] if bars else None,
                last_confirmed_bar=next((bar for bar in reversed(bars) if bar['eligible_for_confirmation']), None),
                last_confirmed_structure=confirmed_frame_structure(segments),
                coverage=dict(first_session=first_session, full_buckets=full_bucket_count,
                              confirmed_buckets=sum(len(s) for s in segments),
                              longest_confirmation_run=max(map(len, segments), default=0)),
                gaps=gaps, rejected=[row for row in rejections if row['timeframe'] == interval or
                                     (row['timeframe'] != 'D' and
                                      (interval == 'D' or int(row['timeframe']) < int(interval)))])


def frame_at(bars, *, timeframe, as_of, calendar_name, provenance):
    """Read XNYS OHLCV and two-sided swing confirmations at an aware cutoff.

    Inputs use engine close timestamps plus optional received_at, opened_at,
    visibility and evidence ID. Simulated close visibility requires replay mode.
    The streams mapping declares regular bounds and exact-version price bases.
    """
    from .core import parse_time

    if calendar_name != 'XNYS':
        raise ValueError('only the XNYS calendar is supported')
    cutoff = parse_time(as_of)
    return _project_frame(_frame_inputs(bars, cutoff, provenance), plan_timeframe(timeframe),
                          cutoff, provenance.get('mode', 'observed'))


def market_frames_at(bars, *, as_of, provenance, timeframes=None):
    from .core import parse_time

    cutoff = parse_time(as_of)
    prepared = _frame_inputs(bars, cutoff, provenance)
    frames = {}
    for value in timeframes if timeframes is not None else PLAN_TIMEFRAMES:
        timeframe = plan_timeframe(value)
        frames[timeframe] = _project_frame(prepared, timeframe, cutoff, provenance.get('mode', 'observed'))
    return frames
