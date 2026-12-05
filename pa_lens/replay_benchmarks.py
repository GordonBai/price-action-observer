"""Offline next-open price comparisons on one canonical, closed-bar tape."""
from bisect import bisect_left
from collections import Counter, deque
from contextlib import closing, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import math
from pathlib import Path
import sqlite3

from . import timeframes
from .analytics import LocalIndicators
from .core import Engine, parse_time, valid_setup_geometry
from .replay import _validated
from .timeframes import calendar, daily_session, regular_session_bounds


_COST_SCENARIOS = (0, 10, 25)


@dataclass(frozen=True)
class ReplaySignal:
    """One verified benchmark intent and the time it could be acted upon."""

    intent: str | None
    available_at: str | None
    missing_reason: str | None = None
    valid_until: str | None = None

    def __post_init__(self):
        if self.intent not in (None, 'enter_long', 'exit_long', 'maintain'):
            raise ValueError('invalid benchmark intent')
        if self.intent is not None and (self.available_at is None or self.missing_reason is not None):
            raise ValueError('a covered benchmark intent requires availability and no missing reason')
        if self.available_at is not None:
            parse_time(self.available_at)
        if self.valid_until is not None:
            parse_time(self.valid_until)


@dataclass(frozen=True)
class ReplayDecision:
    """Two arms considering the same evidence at a given archived cutoff."""

    as_of: str
    rule: ReplaySignal
    jev: ReplaySignal
    provenance: str = 'archived_live'
    shared_protection: bool = False

    def __post_init__(self):
        parse_time(self.as_of)
        if self.provenance not in ('archived_live', 'synthetic', 'recomputed', 'historical_only'):
            raise ValueError('invalid benchmark provenance')


def _cost(cost_bps):
    if (isinstance(cost_bps, bool) or not isinstance(cost_bps, (int, float)) or
            not 0 <= cost_bps < 10_000):
        raise ValueError('cost_bps must be at least 0 and below 10000')
    return cost_bps / 10_000


def _cost_key(cost_bps):
    return str(int(cost_bps)) if cost_bps == int(cost_bps) else str(cost_bps)


def _oracle_curve(prices, friction, limit):
    """Best terminal cash at each budget, updating from previous-price states."""
    if not limit:
        return [0.0]
    flat = [1.0] + [-math.inf] * limit
    long = [-math.inf] * limit
    for price in prices:
        buy = price * (1 + friction)
        sell = price * (1 - friction)
        for trades in range(limit - 1, -1, -1):
            flat[trades + 1] = max(flat[trades + 1], long[trades] * sell)
            long[trades] = max(long[trades], flat[trades] / buy)
    for trades in range(1, limit + 1):
        flat[trades] = max(flat[trades], flat[trades - 1])
    return [value - 1 for value in flat]


def hindsight_upper_bound(prices, *, cost_bps, max_round_trips) -> float:
    """Long/cash oracle over chronological price marks and an at-most-K budget."""
    friction = _cost(cost_bps)
    if (isinstance(max_round_trips, bool) or not isinstance(max_round_trips, int) or
            max_round_trips < 0):
        raise ValueError('max_round_trips must be a nonnegative integer')
    prices = list(prices)
    if any(isinstance(p, bool) or not isinstance(p, (int, float)) or
           not 0 < p < math.inf for p in prices):
        raise ValueError('oracle prices must be finite positive numbers')
    return _oracle_curve(prices, friction, min(max_round_trips, len(prices) // 2))[-1]


def _bar_times(bar):
    close = parse_time(bar.time)
    if bar.timeframe == 'D':
        session = daily_session(close)
        schedule = calendar()
        return (schedule.session_open(session).to_pydatetime(),
                schedule.session_close(session).to_pydatetime())
    open_time = close - timedelta(minutes=int(bar.timeframe))
    if ':regular:' in bar.source:
        bounds = regular_session_bounds(close)
        if bounds and bounds[0] < close <= bounds[1]:
            duration = int(bar.timeframe) * 60
            offset = (close - bounds[0]).total_seconds()
            remainder = offset % duration
            if remainder and close == bounds[1]:
                open_time = close - timedelta(seconds=remainder)
    return open_time, close


def _indicator_targets(history, measured):
    fast = slow = None
    macd_fast = macd_slow = None
    macd_signal = 0.0
    local_indicators = LocalIndicators()
    long_ema = long_channel = long_macd = long_rsi = False
    highs, lows = deque(maxlen=20), deque(maxlen=10)
    ema, donchian, macd, rsi = [], [], [], []
    for index, bar in enumerate(history + measured):
        # Existing indicator state is used at this open, including a completed warmup signal.
        if index >= len(history):
            ema.append(long_ema)
            donchian.append(long_channel)
            macd.append(long_macd)
            rsi.append(long_rsi)
        if fast is None:
            fast = slow = macd_fast = macd_slow = bar.close
        else:
            fast += (bar.close - fast) * (2 / 21)
            slow += (bar.close - slow) * (2 / 51)
            macd_fast += (bar.close - macd_fast) * (2 / 13)
            macd_slow += (bar.close - macd_slow) * (2 / 27)
        long_ema = fast > slow
        if long_channel:
            long_channel = not (len(lows) == 10 and bar.close < min(lows))
        elif len(highs) == 20 and bar.close > max(highs):
            long_channel = True
        highs.append(bar.high)
        lows.append(bar.low)
        # Seed each price EMA at the first close and the signal EMA at the
        # first MACD (zero). Allow decisions after 26 + 9 - 1 closes.
        macd_line = macd_fast - macd_slow
        macd_signal += (macd_line - macd_signal) * (2 / 10)
        long_macd = index >= 33 and macd_line > macd_signal

        local_indicators.update(bar)
        rsi_value = local_indicators.snapshot()['rsi14']['value']
        if rsi_value is not None:
            if rsi_value <= 30:
                long_rsi = True
            elif rsi_value >= 70:
                long_rsi = False
    return {'ema_20_50': ema, 'donchian_20_10': donchian,
            'macd_12_26_9': macd, 'rsi_14_30_70': rsi}


def _price_rule_targets(history, measured):
    """Arm closed-bar confirmations, then wait for a qualifying close before entry."""
    engine = Engine()
    for bar in history:
        engine.update(bar)
    targets = []
    position, armed, expiry = None, None, 0
    armed_count = entries = 0
    for index, bar in enumerate(measured):
        targets.append(position is not None)
        events = engine.update(bar)
        if position is not None:
            if bar.close <= position['stop'] or bar.close >= position['target']:
                position = None
            continue
        if armed is not None and (index > expiry or bar.close <= armed['stop'] or bar.close >= armed['target'] or
                any(e['family'] in ('session_reset', 'data_gap') for e in events)):
            armed = None
        if armed is not None and bar.close >= armed['trigger']:
            position, armed = armed, None
            entries += 1
            continue
        if armed is None:
            armed = next((e for e in events if e['status'] == 'confirmed' and e['direction'] == 'long' and
                          valid_setup_geometry('long', e.get('trigger'), e.get('stop'), e.get('target')) and
                          e.get('target_state_at_creation') != 'already_touched'), None)
            if armed is not None:
                expiry = index + engine.config.setup_expiry
                armed_count += 1
    return targets, {'engine_config_hash': engine.config_hash, 'armed_plans': armed_count, 'entry_signals': entries}


def _filled_position_metrics(bars, targets, friction, *, terminal_exit=True):
    cash, units, peak, drawdown = 1.0, 0.0, 1.0, 0.0
    round_trips = held_bars = 0
    for bar, target in zip(bars, targets, strict=True):
        if target and not units:
            units, cash = cash / (bar.open * (1 + friction)), 0.0
        elif not target and units:
            cash, units = units * (bar.open * (1 - friction)), 0.0
            round_trips += 1
        held_bars += bool(units)
        equity = cash + units * bar.close
        peak = max(peak, equity)
        drawdown = max(drawdown, 1 - equity / peak)
    if not terminal_exit:
        return {'completed_round_trips': round_trips, 'position_open': bool(units),
                'marked_equity_change': cash + units * bars[-1].close - 1}
    if units:
        cash = units * (bars[-1].close * (1 - friction))
        round_trips += 1
        drawdown = max(drawdown, 1 - cash / peak)
    return {
        'status': 'evaluated', 'net_return': cash - 1, 'max_drawdown': drawdown,
        'round_trips': round_trips, 'exposure': held_bars / len(bars),
    }


def _unavailable(reason):
    return dict(status='unavailable', reason=reason, net_return=None,
                max_drawdown=None, round_trips=None, exposure=None,
                same_k_hindsight_return=None, same_k_gap_percentage_points=None)


def _intent_at(signal, cutoff, opening):
    if signal is None:
        return None, 'no_archived_decision'
    if signal.intent is None:
        return None, signal.missing_reason or 'no_verified_intent'
    if not cutoff <= parse_time(signal.available_at) <= opening:
        return None, 'unavailable_at_execution_cutoff'
    if signal.valid_until is not None and opening > parse_time(signal.valid_until):
        return None, 'market_evidence_expired'
    return signal.intent, None


def _archive_targets(decisions, opening_times, start):
    """One fixed mask per provenance. Each packet is eligible at one listed open."""
    selected = {}
    provenance_counts = Counter()
    ambiguous = Counter()
    for decision in sorted(decisions, key=lambda row: parse_time(row.as_of)):
        cutoff = parse_time(decision.as_of)
        provenance_counts[decision.provenance] += 1
        rule_ready = parse_time(decision.rule.available_at) if decision.rule.available_at else cutoff
        index = bisect_left(opening_times, max(cutoff, rule_ready))
        if index == len(opening_times) or (index == 0 and cutoff < start):
            continue
        slot = selected.setdefault(decision.provenance, {})
        existing = slot.get(index)
        if existing and existing[1].shared_protection and not decision.shared_protection:
            continue
        if existing and existing[0] == cutoff and existing[1].shared_protection == decision.shared_protection:
            ambiguous[decision.provenance] += 1
            unavailable = ReplaySignal(None, None, 'ambiguous_archived_cutoff')
            decision = ReplayDecision(decision.as_of, unavailable, unavailable, decision.provenance)
        slot[index] = (cutoff, decision)

    scenarios = {}
    for provenance in sorted({'archived_live', *provenance_counts}):
        covered = Counter()
        reasons = {arm: Counter() for arm in ('rule', 'jev')}
        segments = []
        segment = []
        observations = selected.get(provenance, {})
        paired_inference = shared_protection = 0
        for index, opening in enumerate(opening_times):
            cutoff, decision = observations.get(index, (None, None))
            pair = {}
            for arm in reasons:
                signal = getattr(decision, arm) if decision else None
                intent, reason = _intent_at(signal, cutoff, opening)
                if reason:
                    reasons[arm][reason] += 1
                else:
                    covered[arm] += 1
                    pair[arm] = intent
            paired_inference += len(pair) == len(reasons)
            if decision and decision.shared_protection and pair.get('rule') == 'exit_long':
                pair['jev'] = 'exit_long'
                shared_protection += 1
            if len(pair) == len(reasons):
                segment.append((index, pair))
            elif segment:
                segments.append(segment)
                segment = []
        if segment:
            segments.append(segment)
        common = sum(map(len, segments))
        coverage = {
            'eligible_opens': len(opening_times), 'archive_rows': provenance_counts[provenance],
            'matched_opens': len(observations), 'common_covered_opens': common,
            'common_inference_covered_opens': paired_inference, 'shared_protection_opens': shared_protection,
            'ambiguous_archive_rows': ambiguous[provenance],
            'common_segments': len(segments), 'isolated_common_opens': sum(len(seg) == 1 for seg in segments),
            'arms': {arm: {'covered_opens': covered[arm], 'missing_reasons': dict(reasons[arm])}
                     for arm in reasons},
        }
        scenarios[provenance] = coverage, segments
    return scenarios


def _paired_segment(bars, segment, friction, *, terminal_exit):
    first, last = segment[0][0], segment[-1][0]
    sample = bars[first:last + 1]
    positions = {'rule': False, 'jev': False}
    targets = {arm: [] for arm in positions}
    for _, pair in segment:
        for arm, intent in pair.items():
            if intent != 'maintain':
                positions[arm] = intent == 'enter_long'
            targets[arm].append(positions[arm])
    metrics = {arm: _filled_position_metrics(sample, wanted, friction, terminal_exit=terminal_exit)
               for arm, wanted in targets.items()}
    return sample, metrics


def _add_oracle_comparisons(bars, friction, metrics, reference_budgets=()):
    mark_prices = [*(bar.open for bar in bars), bars[-1].close]
    budgets = {0, *reference_budgets, *(result['round_trips'] for result in metrics)}
    available_budget = len(mark_prices) // 2
    oracle = _oracle_curve(mark_prices, friction, min(max(budgets), available_budget))
    for result in metrics:
        upper = oracle[result['round_trips']]
        result['same_k_hindsight_return'] = upper
        result['same_k_gap_percentage_points'] = 100 * (upper - result['net_return'])
    return {str(k): oracle[min(k, available_budget)] for k in sorted(budgets)}


def benchmark_replay(bars, *, start, end, cost_bps, decisions=()) -> dict:
    """Compare fixed price rules and the paired archived policy on a frozen tape."""
    _cost(cost_bps)
    start, end = parse_time(start), parse_time(end)
    if start >= end:
        raise ValueError('benchmark start must precede end')
    tape = _validated(bars)
    history, measured, opening_times = [], [], []
    for bar in tape:
        open_time, close = _bar_times(bar)
        if start <= open_time < end:
            if close > end:
                raise ValueError('end cuts through a measured bar')
            measured.append(bar)
            opening_times.append(open_time)
        elif close <= start:
            history.append(bar)
    if not measured:
        raise ValueError('no measured bars in benchmark window')
    if any(left >= right for left, right in zip(opening_times, opening_times[1:])):
        raise ValueError('bar opens must be strictly increasing')
    targets = {
        'cash': [False] * len(measured), 'buy_hold': [True] * len(measured),
        **_indicator_targets(history, measured),
    }
    archive = _archive_targets(decisions, opening_times, start)
    price_rule, price_rule_diagnostics = _price_rule_targets(history, measured)
    recomputed_at = datetime.now(timezone.utc).isoformat()
    scenarios = {}
    for bps in dict.fromkeys((cost_bps, *_COST_SCENARIOS)):
        friction = _cost(bps)
        metrics = {name: _filled_position_metrics(measured, wanted, friction)
                   for name, wanted in targets.items()}
        comparisons = {}
        covered_segments = {}
        price_rule_metrics = _filled_position_metrics(measured, price_rule, friction)
        evaluated = [*metrics.values(), price_rule_metrics]
        for provenance, (coverage, segments) in archive.items():
            if coverage['common_covered_opens'] == len(measured):
                _, pair = _paired_segment(measured, segments[0], friction, terminal_exit=True)
                comparisons[provenance] = pair
                if coverage['common_inference_covered_opens']:
                    evaluated.extend(pair.values())
                    status = 'full_window_covered'
                else:
                    evaluated.append(pair['rule'])
                    pair['jev'] = _unavailable('no_independent_model_judgment')
                    status = 'rule_only_full_window'
                covered_segments[provenance] = {'status': status, 'segments': []}
                continue
            reason = ('no_common_covered_opens' if not coverage['common_covered_opens']
                      else 'incomplete_common_coverage')
            comparisons[provenance] = {arm: _unavailable(reason) for arm in ('rule', 'jev')}
            fragments = [{'first_open': opening_times[segment[0][0]].isoformat(),
                          'last_close': _bar_times(measured[segment[-1][0]])[1].isoformat(),
                          'bars': len(segment)} for segment in segments]
            prefix = None
            if segments and segments[0][0][0] == 0:
                _, arms = _paired_segment(measured, segments[0], friction, terminal_exit=False)
                prefix = {**fragments[0], 'arms': arms, 'status': 'descriptive_mark_without_liquidation'}
            covered_segments[provenance] = {
                'status': 'coverage_diagnostics_only' if fragments else 'no_common_covered_segment',
                'segments': fragments, 'causal_prefix_mark': prefix,
            }
        scenarios[_cost_key(bps)] = {
            'cost_bps_per_side': bps, 'price_strategies': metrics, 'paired_policies': comparisons,
            'covered_segments': covered_segments, 'recomputed_price_rule': price_rule_metrics,
            'hindsight_upper_bound': _add_oracle_comparisons(measured, friction, evaluated, (1, 8)),
        }
    return {
        'schema': 'pa-lens/replay-benchmark-v1',
        'stream': {field: getattr(measured[0], field) for field in ('symbol', 'timeframe', 'source')},
        'window': {'start': start.isoformat(), 'end': end.isoformat(), 'interval_basis': 'bar_open',
                   'warmup_bars': len(history), 'measured_bars': len(measured),
                   'first_open': opening_times[0].isoformat(), 'last_close': _bar_times(measured[-1])[1].isoformat(),
                   'zero_volume_bars': sum(bar.volume == 0 for bar in measured)},
        'execution': {'entry_and_exit': 'next_listed_open', 'terminal_exit': 'last_measured_close',
                      'capital': 'single_full_capital_long_or_cash', 'zero_volume': 'price_marks_only'},
        'recomputed_price_rule': {'recomputed_at': recomputed_at, **price_rule_diagnostics,
                                  'basis': 'closed_bar_long_confirmation_then_trigger_and_boundary_closes',
                                  'signal_bars': len(measured), 'evidence': 'canonical_price_only'},
        'coverage': {provenance: coverage for provenance, (coverage, _) in archive.items()},
        'primary': scenarios[_cost_key(cost_bps)], 'cost_scenarios': scenarios,
    }


def _archive_signal(item, available_at, *, durable=False):
    if isinstance(item, dict):
        intent = item.get('benchmark_intent')
        # The archive flag qualifies executable transitions. An explicit maintain
        # may carry valid evidence without authorizing a transition.
        if available_at is not None and (intent == 'maintain' or
                (item.get('benchmark_eligible') is True and intent in ('enter_long', 'exit_long'))):
            return ReplaySignal(intent, available_at, valid_until=None if durable else item.get('valid_until'))
        return ReplaySignal(None, available_at, item.get('reason') or 'no_verified_benchmark_intent')
    return ReplaySignal(None, available_at, 'no_archived_action')


def _same_stream(archived, benchmark):
    if not isinstance(archived, dict) or benchmark is None:
        return False
    frames = getattr(timeframes, 'PLAN_TIMEFRAMES', {})
    timeframe = archived.get('timeframe')
    return (archived.get('source') == benchmark['source'] and archived.get('symbol') == benchmark['symbol'] and
            frames.get(timeframe, timeframe) == benchmark['timeframe'])


def _normalize_archive_row(row, *, thread_id, stream):
    if row.get('thread_id') != thread_id or not _same_stream(row.get('stream'), stream):
        return None, 'stream_or_thread_mismatch'
    if not all(row.get(key) is not None for key in ('state_id', 'packet_id', 'market_snapshot_id', 'plan_revision', 'question_version')):
        return None, 'missing_frozen_identity'
    provenance = row.get('provenance')
    if not isinstance(provenance, dict):
        return None, 'unsupported_archive_provenance'
    lanes = {
        ('live', 'observed'): ('archived_live', 'recorded'),
        ('synthetic', 'synthetic'): ('synthetic', 'synthetic'),
        ('replay', 'historical_reconstruction'): ('recomputed', 'offline_recomputed'),
    }
    lane_and_model_origin = lanes.get((row.get('mode'), provenance.get('rule')))
    if lane_and_model_origin is None:
        return None, 'unsupported_archive_provenance'
    lane, expected_origin = lane_and_model_origin
    rule_item = row.get('rule') or {}
    rule = _archive_signal(rule_item, row.get('available_at'), durable=(
        rule_item.get('action') in ('review_hard_stop', 'review_structure', 'setup_invalidated')))
    model = row.get('jev') or {}
    responded = model.get('responded_at')
    available = model.get('available_at')
    if provenance.get('jev') != expected_origin:
        missing = model.get('reason') or provenance.get('jev') or 'no_archived_model'
        jev = ReplaySignal(None, available, missing)
    elif model.get('status') not in ('selected', 'abstained'):
        jev = ReplaySignal(None, available, model.get('reason') or model.get('status') or 'no_archived_model')
    elif not responded or not available:
        jev = ReplaySignal(None, available, 'missing_model_receipt')
    else:
        ready = max(parse_time(responded), parse_time(available)).isoformat()
        if model['status'] == 'abstained':
            jev = ReplaySignal('maintain', ready)
        else:
            jev = _archive_signal(model.get('selection'), ready)
    shared_protection = rule.intent == 'exit_long' and rule_item.get('action') == 'review_hard_stop'
    return ReplayDecision(row['as_of'], rule, jev, lane, shared_protection), None


def _opening_snapshot(conn, row, opening):
    from .service import Journal
    from .thread_decisions import thread_market_observations_at
    from .thread_monitor import signals_at, thread_market_selection
    from .trade_threads import thread_at

    # Reuse the Journal's causal query on the existing read-only transaction,
    # without constructing a Journal, creating tables or starting workers.
    class Reader:
        lock = nullcontext()
        _legacy_historical_receipts = Journal._legacy_historical_receipts

    reader = Reader()
    reader.conn = conn
    stream = row['stream']
    lane = 'observed' if row['mode'] == 'live' else 'replay'
    thread = thread_at(conn, row['thread_id'], as_of=opening)
    market_mode, tape = thread_market_selection(thread, lane)
    market = Journal.thread_market_at(reader, stream['symbol'], as_of=opening, mode=market_mode, tape=tape,
                                     source_provenance=row.get('source_provenance') or {})
    signal = signals_at(conn, row['thread_id'], as_of=opening, mode=lane, market_at=None, market=market)
    stream_key = stream['source'], stream['symbol'], timeframes.PLAN_TIMEFRAMES.get(stream['timeframe'], stream['timeframe'])
    observations = thread_market_observations_at(conn, stream_key, as_of=opening,
                                                 include_synthetic=tape == 'synthetic')
    return market, signal, observations


def _mask_signal(signal, reason):
    return ReplaySignal(None, signal.available_at, reason) if reason else signal


def _recheck_archive_open(conn, row, decision, opening, *, market_schema):
    from .trade_threads import thread_at

    state = thread_at(conn, row['thread_id'], as_of=opening)
    if not state or state['state_id'] != row['state_id']:
        reason = 'archived_thread_state_not_current_at_open'
        return replace(decision, rule=_mask_signal(decision.rule, reason),
                       jev=_mask_signal(decision.jev, reason), shared_protection=False), [reason]
    covered_arms = [arm for arm in ('rule', 'jev') if getattr(decision, arm).intent is not None]
    if not covered_arms:
        return decision, []
    reasons = dict.fromkeys(covered_arms, 'execution_market_evidence_unavailable')
    if market_schema:
        from .thread_decisions import cited_fact_status

        market, signal, observations = _opening_snapshot(conn, row, opening)
        if signal is not None:
            reasons = {arm: cited_fact_status(row, signal, market=market, market_observations=observations, arm=arm)
                       for arm in covered_arms}
    return replace(decision, rule=_mask_signal(decision.rule, reasons.get('rule')),
                   jev=_mask_signal(decision.jev, reasons.get('jev')),
                   shared_protection=decision.shared_protection and not reasons.get('rule')), sorted(
                       {reason for reason in reasons.values() if reason})


def read_benchmark_archive(path, *, thread_id, bars, start, end):
    """Read versioned archived decisions only; the evidence journal is never opened for writes."""
    if not thread_id or not isinstance(thread_id, str):
        raise ValueError('thread_id must be a nonempty string')
    path = Path(path).expanduser().resolve()
    stream = ({field: getattr(bars[0], field) for field in ('symbol', 'timeframe', 'source')}
              if bars else None)
    start_dt, end_dt = parse_time(start), parse_time(end)
    if start_dt >= end_dt:
        raise ValueError('benchmark start must precede end')
    opening_times = sorted(opening for opening, _ in map(_bar_times, bars) if start_dt <= opening < end_dt)
    legacy = 0
    rows = []
    normalized, rejected, origins = [], Counter(), Counter()
    try:
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
            conn.execute('BEGIN')
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'decision_packets' in tables and stream is not None:
                legacy = conn.execute('''
                    SELECT count(*) FROM decision_packets WHERE symbol=? AND timeframe=? AND source=?
                        AND julianday(as_of) >= julianday(?) AND julianday(as_of) < julianday(?)
                ''', (stream['symbol'], stream['timeframe'], stream['source'], start, end)).fetchone()[0]
            if 'thread_decisions_v2' in tables:
                from .thread_decisions import archived_thread_decisions
                market_schema = {'bars', 'synthetic_bar_visibility', 'evidence', 'market_attempts'} <= tables
                rows = archived_thread_decisions(conn, thread_id, start=start_dt, end=end_dt)
                for row in rows:
                    if isinstance(row.get('provenance'), dict):
                        origins[row['provenance'].get('jev') or 'unknown'] += 1
                    decision, reason = _normalize_archive_row(row, thread_id=thread_id, stream=stream)
                    if decision is None:
                        rejected[reason] += 1
                        continue
                    rule_ready = parse_time(decision.rule.available_at or decision.as_of)
                    index = bisect_left(opening_times, max(rule_ready, parse_time(decision.as_of)))
                    if index < len(opening_times):
                        decision, reasons = _recheck_archive_open(conn, row, decision, opening_times[index],
                                                                  market_schema=market_schema)
                        rejected.update(reasons)
                    normalized.append(decision)
    except sqlite3.Error as exc:
        raise ValueError(f'could not read decision archive: {exc}') from exc
    return normalized, {
        'thread_id': thread_id, 'status': 'archive_found' if rows else 'no_thread_decisions_in_window',
        'archive_rows': len(rows), 'matching_rows': len(normalized), 'excluded_rows_by_reason': dict(rejected),
        'unbound_v1_stream_rows': legacy, 'jev_provenance_counts': dict(origins),
    }
