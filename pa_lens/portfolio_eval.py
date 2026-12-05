"""Multi-symbol portfolio evaluation, options/LEAPS risk simulation, and statistical helpers.

Pure-Python + stdlib (+ math/random) research evaluation tools. No brokerage
connectivity, live order routing, or profitability claims.
"""
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import time, timedelta
import json
import math
import random
from zoneinfo import ZoneInfo

from .core import Bar, parse_time
from .replay import run_replay
from .timeframes import calendar, consecutive_daily, daily_close, daily_session

NY = ZoneInfo('America/New_York')


def _is_finite(value) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _percentile(sorted_values: Sequence[float], q: float) -> float:
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    pos = (len(sorted_values) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_values[lo])
    frac = pos - lo
    return float(sorted_values[lo] + frac * (sorted_values[hi] - sorted_values[lo]))


@dataclass(frozen=True)
class PortfolioConfig:
    """Configuration for multi-symbol shared-pool portfolio simulation."""

    initial_capital: float = 100_000.0
    risk_budget_pct: float = 0.01
    gap_buffer_atr: float = 0.5
    max_position_weight: float = 0.25
    max_gross_exposure: float = 1.0
    max_sector_exposure: float | None = None
    cost_bps: float = 3.0
    short_borrow_annual_rate: float = 0.0
    expiry_bars: int = 3
    max_holding_bars: int | None = None
    allow_short: bool = True
    allow_fractional_shares: bool = False
    flatten_intraday_eod: bool = True

    def __post_init__(self):
        if not _is_finite(self.initial_capital) or self.initial_capital <= 0:
            raise ValueError('initial_capital must be positive and finite')
        if not _is_finite(self.risk_budget_pct) or not 0 < self.risk_budget_pct <= 1.0:
            raise ValueError('risk_budget_pct must be in (0, 1]')
        if not _is_finite(self.gap_buffer_atr) or self.gap_buffer_atr < 0:
            raise ValueError('gap_buffer_atr must be nonnegative and finite')
        if not _is_finite(self.max_position_weight) or not 0 < self.max_position_weight <= 1.0:
            raise ValueError('max_position_weight must be in (0, 1]')
        if not _is_finite(self.max_gross_exposure) or self.max_gross_exposure <= 0:
            raise ValueError('max_gross_exposure must be positive and finite')
        if self.max_sector_exposure is not None and (
            not _is_finite(self.max_sector_exposure) or self.max_sector_exposure <= 0
        ):
            raise ValueError('max_sector_exposure must be positive and finite')
        if not _is_finite(self.cost_bps) or not 0 <= self.cost_bps < 10_000:
            raise ValueError('cost_bps must be in [0, 10000)')
        if not _is_finite(self.short_borrow_annual_rate) or self.short_borrow_annual_rate < 0:
            raise ValueError('short_borrow_annual_rate must be nonnegative')
        if isinstance(self.expiry_bars, bool) or not isinstance(self.expiry_bars, int) or self.expiry_bars < 1:
            raise ValueError('expiry_bars must be a positive integer')
        if self.max_holding_bars is not None and (
            isinstance(self.max_holding_bars, bool)
            or not isinstance(self.max_holding_bars, int)
            or self.max_holding_bars < 1
        ):
            raise ValueError('max_holding_bars must be a positive integer or None')


def _coerce_bars(raw_bars: Sequence[Bar | Mapping]) -> list[Bar]:
    bars = [b if isinstance(b, Bar) else Bar.from_dict(b) for b in raw_bars]
    for idx in range(1, len(bars)):
        prev, cur = bars[idx - 1], bars[idx]
        if (cur.symbol, cur.timeframe, cur.source) != (prev.symbol, prev.timeframe, prev.source):
            raise ValueError(f'mixed bar stream for {cur.symbol}')
        if parse_time(cur.time) <= parse_time(prev.time):
            raise ValueError(f'bars for {cur.symbol} must be strictly increasing')
    return bars


def _is_segment_break(prev: Bar, cur: Bar) -> tuple[bool, bool]:
    """Return (is_new_segment, is_intraday_data_gap)."""
    t_prev, t_cur = parse_time(prev.time), parse_time(cur.time)
    if cur.timeframe == 'D':
        return (not consecutive_daily(t_prev, t_cur)), False
    if t_prev.astimezone(NY).date() != t_cur.astimezone(NY).date():
        return True, False
    is_gap = (t_cur - t_prev) != timedelta(minutes=int(cur.timeframe))
    return is_gap, is_gap


def _segment_atr(seg_bars: Sequence[Bar]) -> float:
    window = seg_bars[-15:]
    tr = [
        max(b.high - b.low, abs(b.high - window[i - 1].close), abs(b.low - window[i - 1].close))
        if i else (b.high - b.low)
        for i, b in enumerate(window)
    ]
    return max(sum(tr) / len(tr), 0.01)


def _index_events(bars: Sequence[Bar], events: Sequence[Mapping], allow_short: bool) -> tuple[dict, list]:
    time_to_idx = {b.time: i for i, b in enumerate(bars)}
    by_idx = defaultdict(list)
    seen = set()
    rejected = []
    for ev in events:
        if not isinstance(ev, Mapping):
            raise ValueError('event must be a mapping')
        if ev.get('status') != 'confirmed':
            continue
        direction = ev.get('direction')
        if direction not in ('long', 'short'):
            continue
        observed = parse_time(ev.get('observed_at')).isoformat()
        confirmed = ev.get('confirmed_at')
        if confirmed is not None:
            confirmed = parse_time(confirmed).isoformat()
            if parse_time(confirmed) < parse_time(observed):
                raise ValueError('confirmed_at precedes availability')
            observed = confirmed
        if observed not in time_to_idx:
            raise ValueError(f'confirmed event time {observed} not in bars')
        if not all(k in ev for k in ('trigger', 'stop', 'target')):
            continue
        if any(not _is_finite(ev[k]) for k in ('trigger', 'stop', 'target')):
            raise ValueError('nonfinite or nonnumeric trade levels')
        identity = ev.get('id') or json.dumps(dict(ev), sort_keys=True)
        if identity in seen:
            continue
        seen.add(identity)
        if direction == 'short' and not allow_short:
            rejected.append({'symbol': bars[0].symbol, 'event_id': ev.get('id'), 'reason': 'short_disabled'})
            continue
        by_idx[time_to_idx[observed]].append(dict(ev))
    return by_idx, rejected


def _valid_setup_geometry(direction: str, trigger: float, stop: float, target: float) -> bool:
    if direction == 'long':
        return stop > 0 and stop < trigger < target
    return trigger > 0 and target > 0 and target < trigger < stop


def _portfolio_bar_batches(streams: Mapping[str, Sequence[Bar]]) -> list[tuple[str, list[tuple[str, int, Bar]]]]:
    timeline = defaultdict(list)
    daily_intervals = {}
    for sym, bars in streams.items():
        for idx, bar in enumerate(bars):
            stamp = bar.time
            if bar.timeframe == 'D':
                if bar.time not in daily_intervals:
                    session = daily_session(parse_time(bar.time))
                    daily_intervals[bar.time] = (
                        calendar().session_open(session).to_pydatetime(),
                        daily_close(session).isoformat(),
                    )
                _, stamp = daily_intervals[bar.time]
            timeline[stamp].append((sym, idx, bar))

    batches = sorted(timeline.items())
    previous_close = None
    for stamp, batch in batches:
        closed = parse_time(stamp)
        opening_times = {
            daily_intervals[bar.time][0]
            if bar.timeframe == 'D' else closed - timedelta(minutes=int(bar.timeframe))
            for _, _, bar in batch
        }
        if len({sym for sym, _, _ in batch}) != len(batch):
            raise ValueError('duplicate portfolio bar interval for a symbol')
        if len(opening_times) != 1 or (previous_close is not None and min(opening_times) < previous_close):
            raise ValueError('portfolio bars must have identical or non-overlapping time intervals')
        previous_close = closed
    return batches


def evaluate_portfolio(
    bars_by_symbol: Mapping[str, Sequence[Bar | Mapping]],
    events_by_symbol: Mapping[str, Sequence[Mapping]] | None = None,
    config: PortfolioConfig | None = None,
    *,
    sector_map: Mapping[str, str] | None = None,
    **config_overrides,
) -> dict:
    """Evaluate a multi-symbol shared-cash-pool portfolio for long & short setups.

    Shares one account equity/cash pool across symbols, computes position sizes
    using ``risk_per_share = abs(entry - stop) + gap_buffer_atr * atr``,
    enforces ``max_position_weight``, ``max_gross_exposure``, and optional
    ``max_sector_exposure``, and tracks ``planned_rr`` separately from ``fill_rr``.

    For bars with the same close timestamp, allocate opening entries against
    opening marks before releasing proceeds from concurrent opening exits.
    Opening exits can fund intrabar entries. Allocate all intrabar entries
    before settling intrabar exits because OHLC does not establish the order
    across symbols. Prioritize symbols alphabetically within each entry phase.
    Close prices, time exits, and newly confirmed signals are processed last.
    Bars across symbols may share identical time intervals or be disjoint.
    Overlapping bars with different intervals raise ``ValueError`` because
    processing them by close could fund earlier fills with later information.
    The equity curve uses the actual XNYS close for daily bars, including
    bars supplied with a legacy midnight timestamp.
    """
    if config is not None and config_overrides:
        merged = {**asdict(config), **config_overrides}
        cfg = PortfolioConfig(**merged)
    elif config is not None:
        cfg = config
    else:
        cfg = PortfolioConfig(**config_overrides)

    if not bars_by_symbol:
        raise ValueError('bars_by_symbol must not be empty')

    symbols = sorted(bars_by_symbol)
    streams = {sym: _coerce_bars(bars_by_symbol[sym]) for sym in symbols}
    if any(not bars for bars in streams.values()):
        raise ValueError('each symbol must have at least one bar')

    batches = _portfolio_bar_batches(streams)
    events_map = {}
    rejected_orders = []
    for sym in symbols:
        raw_events = events_by_symbol[sym] if events_by_symbol is not None else run_replay(streams[sym])['events']
        by_idx, pre_rejected = _index_events(streams[sym], raw_events, cfg.allow_short)
        events_map[sym] = by_idx
        rejected_orders.extend(pre_rejected)

    sectors = {sym: (sector_map[sym] if sector_map and sym in sector_map else sym) for sym in symbols}
    sector_cap = cfg.max_sector_exposure if cfg.max_sector_exposure is not None else cfg.max_gross_exposure

    cash = float(cfg.initial_capital)
    rate = cfg.cost_bps / 10_000.0
    leverage = max(0.0, cfg.max_gross_exposure - 1.0)
    short_proceeds = 0.0
    positions: dict[str, dict] = {}
    pending: dict[str, dict | None] = {sym: None for sym in symbols}
    seg_history: dict[str, list[Bar]] = {sym: [] for sym in symbols}
    prev_bar: dict[str, Bar | None] = {sym: None for sym in symbols}
    marks: dict[str, float] = {}
    trades = []
    curve = []
    peak_equity = cash
    max_drawdown = 0.0
    gross_pct_samples = []
    peak_gross_pct = 0.0

    def account_metrics() -> tuple[float, float, float, dict[str, float]]:
        net_mv = 0.0
        gross_mv = 0.0
        sec_mv = defaultdict(float)
        for sym, pos in positions.items():
            mark = marks[sym]
            sign = 1.0 if pos['direction'] == 'long' else -1.0
            notional = pos['shares'] * mark
            net_mv += sign * notional
            gross_mv += notional
            sec_mv[sectors[sym]] += notional
        equity = cash + net_mv
        return equity, gross_mv, net_mv, sec_mv

    def close_position(sym: str, bar: Bar, raw_exit: float, reason: str, ambiguous: bool = False):
        nonlocal cash, short_proceeds
        pos = positions.pop(sym)
        sign = 1.0 if pos['direction'] == 'long' else -1.0
        adj_exit = raw_exit * (1.0 - sign * rate)
        shares = pos['shares']
        borrow_cost = 0.0
        if pos['direction'] == 'short' and cfg.short_borrow_annual_rate > 0:
            days = max(0.0, (parse_time(bar.time) - parse_time(pos['entry_bar_close'])).total_seconds() / 86400.0)
            borrow_cost = (pos['entry_price'] * shares) * cfg.short_borrow_annual_rate * (days / 365.0)
        cash += sign * shares * adj_exit
        cash -= borrow_cost
        gross_pnl = sign * (raw_exit - pos['entry_price']) * shares
        net_pnl = sign * (adj_exit - pos['cost_adjusted_entry']) * shares - borrow_cost
        exit_gap_slip = max(0.0, sign * (pos['stop'] - raw_exit)) if reason == 'stop' else 0.0
        entry_notional = pos['entry_price'] * shares
        if pos['direction'] == 'short':
            short_proceeds -= entry_notional
        trades.append({
            'symbol': sym,
            'sector': sectors[sym],
            'event_id': pos['event_id'],
            'family': pos['family'],
            'direction': pos['direction'],
            'shares': shares,
            'signal_available_at': pos['signal_available_at'],
            'entry_bar_close': pos['entry_bar_close'],
            'exit_bar_close': bar.time,
            'trigger': pos['trigger'],
            'entry_price': pos['entry_price'],
            'exit_price': raw_exit,
            'cost_adjusted_entry': pos['cost_adjusted_entry'],
            'cost_adjusted_exit': adj_exit,
            'stop': pos['stop'],
            'target': pos['target'],
            'atr_at_signal': pos['atr_at_signal'],
            'gap_buffer_atr': cfg.gap_buffer_atr,
            'effective_risk_per_share': pos['effective_risk_per_share'],
            'planned_rr': pos['planned_rr'],
            'fill_rr': pos['fill_rr'],
            'entry_gap_slippage_dollars': pos['entry_gap_slippage_dollars'],
            'exit_gap_slippage_dollars': exit_gap_slip,
            'gap_slippage_dollars': pos['entry_gap_slippage_dollars'] + exit_gap_slip,
            'gross_pnl': gross_pnl,
            'net_pnl': net_pnl,
            'borrow_cost': borrow_cost,
            'return_on_notional': net_pnl / entry_notional if entry_notional else 0.0,
            'return_on_equity': net_pnl / pos['equity_at_entry'] if pos['equity_at_entry'] else 0.0,
            'exit_reason': reason,
            'ambiguous': ambiguous,
            'holding_bars': pos['holding_bars'],
        })

    def fill_entries(batch, *, at_open: bool):
        nonlocal cash, short_proceeds
        for sym, idx, b in batch:
            pend = pending[sym]
            if not pend or sym in positions:
                continue
            local = parse_time(b.time).astimezone(NY)
            is_rth = b.timeframe == 'D' or (time(9, 30) < local.time().replace(tzinfo=None) <= time(16, 0))
            if not is_rth:
                continue
            age = idx - pend['signal_index']
            if age > cfg.expiry_bars:
                rejected_orders.append({'symbol': sym, 'event_id': pend.get('id'), 'reason': 'expired'})
                pending[sym] = None
                continue
            sign = 1.0 if pend['direction'] == 'long' else -1.0
            op = sign * b.open
            fav = b.high if sign > 0 else -b.low
            adv = b.low if sign > 0 else -b.high
            trig = sign * pend['trigger']
            stp = sign * pend['stop']
            tgt = sign * pend['target']
            if (op >= trig) != at_open:
                continue
            if op <= stp:
                rejected_orders.append({'symbol': sym, 'event_id': pend.get('id'), 'reason': 'cancelled_before_trigger'})
                pending[sym] = None
                continue
            if at_open or fav >= trig:
                raw_entry = b.open if at_open else pend['trigger']
                if sign * raw_entry >= tgt or sign * raw_entry <= stp:
                    rejected_orders.append({'symbol': sym, 'event_id': pend.get('id'), 'reason': 'skipped_no_reward'})
                    pending[sym] = None
                    continue
                equity, gross_mv, _, sec_mv = account_metrics()
                atr = pend['atr_at_signal']
                eff_risk = abs(raw_entry - pend['stop']) + cfg.gap_buffer_atr * atr
                qty_risk = (equity * cfg.risk_budget_pct) / eff_risk if eff_risk > 0 else 0.0
                # Entry fees reduce equity and spendable cash at the fill.
                fee_per_share = raw_entry * rate
                cap_limits = [
                    (cfg.max_position_weight, 0.0),
                    (cfg.max_gross_exposure, gross_mv),
                    (sector_cap, sec_mv[sectors[sym]]),
                ]
                qty_cap = min(
                    (equity * cap - exposure) / (raw_entry + fee_per_share * cap)
                    for cap, exposure in cap_limits
                )
                # A short fill cannot spend its own sale proceeds or finance
                # another entry. The gross cap governs short notional.
                cash_per_share = raw_entry + fee_per_share if sign > 0 else fee_per_share
                buying_power = cash - short_proceeds + leverage * equity
                funding_per_share = cash_per_share + leverage * fee_per_share
                if funding_per_share > 0:
                    qty_cap = min(qty_cap, buying_power / funding_per_share)
                raw_qty = min(qty_risk, qty_cap)
                shares = raw_qty if cfg.allow_fractional_shares else float(math.floor(raw_qty))
                if shares <= 0:
                    rejected_orders.append({
                        'symbol': sym, 'event_id': pend.get('id'), 'reason': 'rejected_capacity_or_budget',
                    })
                    pending[sym] = None
                    continue
                adj_entry = raw_entry * (1.0 + sign * rate)
                cash -= sign * shares * adj_entry
                if sign < 0:
                    short_proceeds += shares * raw_entry
                marks[sym] = raw_entry
                planned_rr = abs(pend['target'] - pend['trigger']) / abs(pend['trigger'] - pend['stop'])
                fill_rr = abs(pend['target'] - raw_entry) / abs(raw_entry - pend['stop'])
                entry_gap_slip = max(0.0, sign * (raw_entry - pend['trigger']))
                positions[sym] = {
                    'event_id': pend.get('id'),
                    'family': pend.get('family'),
                    'direction': pend['direction'],
                    'shares': shares,
                    'signal_available_at': pend['signal_available_at'],
                    'entry_bar_close': b.time,
                    'trigger': pend['trigger'],
                    'entry_price': raw_entry,
                    'cost_adjusted_entry': adj_entry,
                    'stop': pend['stop'],
                    'target': pend['target'],
                    'atr_at_signal': atr,
                    'effective_risk_per_share': eff_risk,
                    'planned_rr': planned_rr,
                    'fill_rr': fill_rr,
                    'entry_gap_slippage_dollars': entry_gap_slip,
                    'equity_at_entry': equity,
                    'holding_bars': 0,
                }
                pending[sym] = None
            elif adv <= stp:
                rejected_orders.append({'symbol': sym, 'event_id': pend.get('id'), 'reason': 'cancelled_before_trigger'})
                pending[sym] = None

    eof_open = False
    for stamp, batch in batches:
        held_at_open = set(positions)
        gap_exits = set()
        for sym, _, b in batch:
            marks[sym] = b.open
            prev = prev_bar[sym]
            if prev is not None:
                is_break, is_intraday_gap = _is_segment_break(prev, b)
                if is_break:
                    seg_history[sym] = []
                    if b.timeframe != 'D':
                        pending[sym] = None
                        if is_intraday_gap and sym in positions:
                            gap_exits.add(sym)
            prev_bar[sym] = b

        fill_entries(batch, at_open=True)
        for sym, _, b in batch:
            if sym not in held_at_open:
                continue
            pos = positions[sym]
            if sym in gap_exits:
                close_position(sym, b, b.open, 'data_gap_exit')
                continue
            pos['holding_bars'] += 1
            sign = 1.0 if pos['direction'] == 'long' else -1.0
            opening_price = sign * b.open
            if opening_price <= sign * pos['stop']:
                close_position(sym, b, b.open, 'stop')
            elif opening_price >= sign * pos['target']:
                close_position(sym, b, pos['target'], 'target')

        fill_entries(batch, at_open=False)
        for sym, _, b in batch:
            pos = positions.get(sym)
            if not pos:
                continue
            sign = 1.0 if pos['direction'] == 'long' else -1.0
            fav = b.high if sign > 0 else -b.low
            adv = b.low if sign > 0 else -b.high
            if adv <= sign * pos['stop']:
                triggered_intrabar = sym not in held_at_open and sign * b.open < sign * pos['trigger']
                ambiguous = triggered_intrabar or fav >= sign * pos['target']
                close_position(sym, b, pos['stop'], 'stop', ambiguous)
            elif fav >= sign * pos['target']:
                close_position(sym, b, pos['target'], 'target')

        # Publish closing marks, settle scheduled exits, then arm new signals.
        for sym, idx, b in batch:
            marks[sym] = b.close
            seg_history[sym].append(b)
            pos = positions.get(sym)
            if (pos and cfg.max_holding_bars is not None
                    and pos['holding_bars'] >= cfg.max_holding_bars):
                close_position(sym, b, b.close, 'time_exit')
            local = parse_time(b.time).astimezone(NY)
            if b.timeframe != 'D' and cfg.flatten_intraday_eod and local.time().replace(tzinfo=None) == time(16, 0):
                if sym in positions:
                    close_position(sym, b, b.close, 'scheduled_rth_close', False)
                pending[sym] = None
                continue
            if b.timeframe != 'D':
                t_local = local.time().replace(tzinfo=None)
                if not (time(9, 30) < t_local < time(16, 0)):
                    continue
            for ev in events_map[sym].get(idx, []):
                if not _valid_setup_geometry(ev['direction'], ev['trigger'], ev['stop'], ev['target']):
                    rejected_orders.append({'symbol': sym, 'event_id': ev.get('id'), 'reason': 'skipped_no_reward'})
                    continue
                if sym in positions or pending[sym] is not None:
                    rejected_orders.append({'symbol': sym, 'event_id': ev.get('id'), 'reason': 'ignored_while_busy'})
                    continue
                pending[sym] = {
                    **ev,
                    'signal_available_at': b.time,
                    'signal_index': idx,
                    'atr_at_signal': _segment_atr(seg_history[sym]),
                }

        if stamp == batches[-1][0]:
            eof_open = bool(positions)
            for sym in sorted(positions):
                last = streams[sym][-1]
                close_position(sym, last, last.close, 'end_of_data_mark_not_fill')

        # Exposure statistics sample the same closing state as the curve.
        equity, gross_mv, net_mv, _ = account_metrics()
        peak_equity = max(peak_equity, equity)
        dd = 1.0 - (equity / peak_equity) if peak_equity > 0 else 0.0
        max_drawdown = max(max_drawdown, dd)
        gross_pct = gross_mv / equity if equity > 0 else 0.0
        gross_pct_samples.append(gross_pct)
        peak_gross_pct = max(peak_gross_pct, gross_pct)
        curve.append({
            'time': stamp,
            'equity': equity,
            'cash': cash,
            'gross_exposure': gross_mv,
            'net_exposure': net_mv,
            'gross_exposure_pct': gross_pct,
            'open_positions': len(positions),
            'drawdown': dd,
        })

    final_equity = cash
    n = len(trades)
    wins = sum(1 for t in trades if t['net_pnl'] > 0)
    return {
        'trades': trades,
        'rejected_orders': rejected_orders,
        'equity_curve': curve,
        'summary': {
            'policy': 'shared_pool_multi_symbol_risk_budget_portfolio',
            'symbols': symbols,
            'initial_capital': cfg.initial_capital,
            'final_equity': final_equity,
            'net_pnl': final_equity - cfg.initial_capital,
            'net_return': (final_equity / cfg.initial_capital) - 1.0,
            'max_drawdown': max_drawdown,
            'trade_count': n,
            'long_trades': sum(1 for t in trades if t['direction'] == 'long'),
            'short_trades': sum(1 for t in trades if t['direction'] == 'short'),
            'win_rate': (wins / n) if n else None,
            'avg_planned_rr': (sum(t['planned_rr'] for t in trades) / n) if n else None,
            'avg_fill_rr': (sum(t['fill_rr'] for t in trades) / n) if n else None,
            'avg_rr_slippage': (sum(t['planned_rr'] - t['fill_rr'] for t in trades) / n) if n else None,
            'peak_gross_exposure_pct': peak_gross_pct,
            'avg_gross_exposure_pct': (sum(gross_pct_samples) / len(gross_pct_samples)) if gross_pct_samples else 0.0,
            'rejected_count': len(rejected_orders),
            'end_of_data_mark_not_fill': eof_open,
            'config': asdict(cfg),
        },
    }


# ---------------------------------------------------------------------------
# Options / LEAPS & Vertical Spread Risk Simulator
# ---------------------------------------------------------------------------

def _validate_bsm_inputs(spot: float, strike: float, time_to_expiry: float, rate: float, option_type: str, dividend_yield: float) -> str:
    if not _is_finite(spot) or spot <= 0:
        raise ValueError('spot must be positive and finite')
    if not _is_finite(strike) or strike <= 0:
        raise ValueError('strike must be positive and finite')
    if not _is_finite(time_to_expiry) or time_to_expiry < 0:
        raise ValueError('time_to_expiry must be nonnegative and finite')
    if not _is_finite(rate) or not _is_finite(dividend_yield):
        raise ValueError('rate and dividend_yield must be finite')
    kind = option_type.lower()
    if kind not in ('call', 'put'):
        raise ValueError("option_type must be 'call' or 'put'")
    return kind


def bsm_greeks(
    spot: float,
    strike: float,
    time_to_expiry: float,
    rate: float = 0.04,
    volatility: float = 0.30,
    option_type: str = 'call',
    dividend_yield: float = 0.0,
) -> dict:
    """Closed-form Black-Scholes-Merton price, intrinsic/extrinsic decomposition, and analytical Greeks."""
    kind = _validate_bsm_inputs(spot, strike, time_to_expiry, rate, option_type, dividend_yield)
    if not _is_finite(volatility) or volatility < 0:
        raise ValueError('volatility must be nonnegative and finite')

    intrinsic = max(0.0, spot - strike) if kind == 'call' else max(0.0, strike - spot)
    if time_to_expiry == 0 or volatility == 0:
        disc_q = math.exp(-dividend_yield * time_to_expiry)
        disc_r = math.exp(-rate * time_to_expiry)
        fwd_diff = spot * disc_q - strike * disc_r
        price = max(0.0, fwd_diff) if kind == 'call' else max(0.0, -fwd_diff)
        if kind == 'call':
            delta = disc_q if spot * disc_q > strike * disc_r else 0.0
        else:
            delta = -disc_q if strike * disc_r > spot * disc_q else 0.0
        extrinsic = max(0.0, price - intrinsic)
        return {
            'price': price,
            'intrinsic_value': intrinsic,
            'extrinsic_value': extrinsic,
            'extrinsic_value_ratio': (extrinsic / price) if price > 0 else 0.0,
            'delta': delta,
            'gamma': 0.0,
            'theta': 0.0,
            'theta_per_day': 0.0,
            'vega': 0.0,
            'vega_per_1pct': 0.0,
            'rho': 0.0,
            'd1': None,
            'd2': None,
        }

    sqrt_t = math.sqrt(time_to_expiry)
    d1 = (math.log(spot / strike) + (rate - dividend_yield + 0.5 * volatility * volatility) * time_to_expiry) / (
        volatility * sqrt_t
    )
    d2 = d1 - volatility * sqrt_t
    disc_q = math.exp(-dividend_yield * time_to_expiry)
    disc_r = math.exp(-rate * time_to_expiry)
    pdf_d1 = _norm_pdf(d1)
    vega = spot * disc_q * pdf_d1 * sqrt_t
    gamma = (disc_q * pdf_d1) / (spot * volatility * sqrt_t)

    if kind == 'call':
        nd1 = _norm_cdf(d1)
        nd2 = _norm_cdf(d2)
        price = spot * disc_q * nd1 - strike * disc_r * nd2
        delta = disc_q * nd1
        theta_annual = (
            -(spot * disc_q * pdf_d1 * volatility) / (2.0 * sqrt_t)
            - rate * strike * disc_r * nd2
            + dividend_yield * spot * disc_q * nd1
        )
        rho = strike * time_to_expiry * disc_r * nd2
    else:
        n_neg_d1 = _norm_cdf(-d1)
        n_neg_d2 = _norm_cdf(-d2)
        price = strike * disc_r * n_neg_d2 - spot * disc_q * n_neg_d1
        delta = disc_q * (_norm_cdf(d1) - 1.0)
        theta_annual = (
            -(spot * disc_q * pdf_d1 * volatility) / (2.0 * sqrt_t)
            + rate * strike * disc_r * n_neg_d2
            - dividend_yield * spot * disc_q * n_neg_d1
        )
        rho = -strike * time_to_expiry * disc_r * n_neg_d2

    extrinsic = max(0.0, price - intrinsic)
    return {
        'price': price,
        'intrinsic_value': intrinsic,
        'extrinsic_value': extrinsic,
        'extrinsic_value_ratio': (extrinsic / price) if price > 0 else 0.0,
        'delta': delta,
        'gamma': gamma,
        'theta': theta_annual,
        'theta_per_day': theta_annual / 365.0,
        'vega': vega,
        'vega_per_1pct': vega / 100.0,
        'rho': rho,
        'd1': d1,
        'd2': d2,
    }


def bsm_price(
    spot: float,
    strike: float,
    time_to_expiry: float,
    rate: float = 0.04,
    volatility: float = 0.30,
    option_type: str = 'call',
    dividend_yield: float = 0.0,
) -> float:
    """Closed-form Black-Scholes-Merton option price."""
    return bsm_greeks(spot, strike, time_to_expiry, rate, volatility, option_type, dividend_yield)['price']


def implied_volatility(
    market_price: float,
    spot: float,
    strike: float,
    time_to_expiry: float,
    rate: float = 0.04,
    option_type: str = 'call',
    dividend_yield: float = 0.0,
    *,
    tol: float = 1e-7,
    max_iter: int = 100,
) -> float:
    """Solve Black-Scholes-Merton implied volatility via safeguarded Newton-Bisection."""
    kind = _validate_bsm_inputs(spot, strike, time_to_expiry, rate, option_type, dividend_yield)
    if time_to_expiry <= 0:
        raise ValueError('time_to_expiry must be positive for implied volatility')
    if not _is_finite(market_price) or market_price <= 0:
        raise ValueError('market_price must be positive and finite')

    disc_spot = spot * math.exp(-dividend_yield * time_to_expiry)
    disc_strike = strike * math.exp(-rate * time_to_expiry)
    lower = max(0.0, disc_spot - disc_strike) if kind == 'call' else max(0.0, disc_strike - disc_spot)
    upper = disc_spot if kind == 'call' else disc_strike
    if market_price <= lower + 1e-12 or market_price >= upper - 1e-12:
        raise ValueError('market_price is outside BSM no-arbitrage bounds')

    lo, hi = 1e-6, 5.0
    while bsm_price(spot, strike, time_to_expiry, rate, hi, kind, dividend_yield) < market_price and hi < 20.0:
        hi *= 2.0

    # Brenner-Subrahmanyam starting guess clamped strictly inside bracket
    guess = math.sqrt(2.0 * math.pi / time_to_expiry) * (market_price / spot)
    sigma = guess if lo < guess < hi else 0.5 * (lo + hi)

    for _ in range(max_iter):
        g = bsm_greeks(spot, strike, time_to_expiry, rate, sigma, kind, dividend_yield)
        diff = g['price'] - market_price
        if abs(diff) < tol or (hi - lo) < tol:
            return sigma
        if diff < 0:
            lo = max(lo, sigma)
        else:
            hi = min(hi, sigma)
        vega = g['vega']
        if vega > 1e-10:
            cand = sigma - diff / vega
            sigma = cand if lo < cand < hi else 0.5 * (lo + hi)
        else:
            sigma = 0.5 * (lo + hi)
    return sigma


def estimate_option_slippage(
    *,
    mid: float,
    bid: float | None = None,
    ask: float | None = None,
    spot: float | None = None,
    strike: float | None = None,
    volume: float | None = None,
    base_half_spread: float = 0.005,
    ref_volume: float = 100.0,
) -> dict:
    """Spread-, moneyness-, and volume-aware adverse execution slippage proxy."""
    if not _is_finite(mid) or mid <= 0:
        raise ValueError('mid must be positive and finite')
    if bid is not None and ask is not None:
        if not _is_finite(bid) or not _is_finite(ask) or bid < 0 or ask < bid:
            raise ValueError('invalid bid/ask quote')
        spread_pct = (ask - bid) / mid
        half_spread_pct = 0.5 * spread_pct
    else:
        spread_pct = 2.0 * base_half_spread
        half_spread_pct = base_half_spread

    moneyness_distance = abs(spot - strike) / spot if (_is_finite(spot) and _is_finite(strike) and spot > 0) else 0.0
    moneyness_addon = 0.005 * moneyness_distance
    if volume is not None:
        vol_val = max(float(volume), 1.0)
        volume_addon = 0.01 * min(5.0, math.sqrt(ref_volume / vol_val))
    else:
        volume_addon = 0.01

    adverse_pct = half_spread_pct + moneyness_addon + volume_addon
    return {
        'mid': mid,
        'spread_pct': spread_pct,
        'half_spread_pct': half_spread_pct,
        'moneyness_distance': moneyness_distance,
        'moneyness_addon': moneyness_addon,
        'volume_addon': volume_addon,
        'adverse_slippage_pct': adverse_pct,
        'buy_fill_price': mid * (1.0 + adverse_pct),
        'sell_fill_price': max(0.01, mid * (1.0 - adverse_pct)),
    }


def _contract_quote(contract: Mapping) -> tuple[float, float | None, float | None, float]:
    bid = contract.get('bid')
    ask = contract.get('ask')
    if bid is not None and ask is not None:
        if not _is_finite(bid) or not _is_finite(ask) or bid <= 0 or ask < bid:
            raise ValueError('contract bid/ask must be valid positive numbers')
        mid = 0.5 * (float(bid) + float(ask))
        spread_pct = (float(ask) - float(bid)) / mid
        return mid, float(bid), float(ask), spread_pct
    mid_val = contract.get('mid', contract.get('price'))
    if not _is_finite(mid_val) or mid_val <= 0:
        raise ValueError('contract requires valid bid/ask or mid/price')
    spread_pct = float(contract.get('spread_pct', 0.0))
    return float(mid_val), None, None, spread_pct


def _contract_time_years(contract: Mapping) -> float | None:
    if contract.get('time_to_expiry') is not None:
        return float(contract['time_to_expiry'])
    if contract.get('dte') is not None:
        return float(contract['dte']) / 365.0
    return None


def _contract_analytics(
    contract: Mapping,
    mid: float,
    *,
    spot: float | None = None,
    time_to_expiry: float | None = None,
    rate: float = 0.04,
    dividend_yield: float = 0.0,
) -> dict | None:
    s = contract.get('spot', spot)
    t = _contract_time_years(contract)
    if t is None:
        t = time_to_expiry
    strike = contract.get('strike')
    if not (_is_finite(s) and _is_finite(t) and _is_finite(strike) and s > 0 and t > 0 and strike > 0):
        return None
    kind = contract.get('option_type', 'call')
    iv = contract.get('iv', contract.get('volatility'))
    if iv is None:
        try:
            iv = implied_volatility(mid, float(s), float(strike), float(t), rate, kind, dividend_yield)
        except ValueError:
            return None
    greeks = bsm_greeks(float(s), float(strike), float(t), rate, float(iv), kind, dividend_yield)
    greeks['implied_volatility'] = float(iv)
    greeks['delta_capital_efficiency'] = (greeks['delta'] * float(s)) / mid if mid > 0 else 0.0
    return greeks


def _liquidity_failure(contract: Mapping, *, min_volume: int, max_spread_pct: float, min_open_interest: int = 0) -> str | None:
    volume = contract.get('volume')
    if volume is None or not _is_finite(volume) or volume < min_volume:
        return 'illiquid_low_volume'
    oi = contract.get('open_interest')
    if min_open_interest > 0 and (oi is None or not _is_finite(oi) or oi < min_open_interest):
        return 'illiquid_low_open_interest'
    _, _, _, spread_pct = _contract_quote(contract)
    if spread_pct > max_spread_pct:
        return 'illiquid_wide_spread'
    return None


def construct_bull_call_spread(
    long_contract: Mapping,
    short_contract: Mapping,
    *,
    account_equity: float,
    max_account_fraction: float = 0.25,
    multiplier: int = 100,
    fee_per_contract_leg: float = 0.65,
    max_spread_pct: float = 0.15,
    min_volume: int = 10,
    rate: float = 0.04,
    dividend_yield: float = 0.0,
) -> dict:
    """Build a Bull Call Vertical Spread from long & higher-strike short call contracts."""
    k_long = float(long_contract['strike'])
    k_short = float(short_contract['strike'])
    if k_short <= k_long:
        raise ValueError('short_contract strike must exceed long_contract strike')
    long_mid, long_bid, long_ask, _ = _contract_quote(long_contract)
    short_mid, short_bid, short_ask, _ = _contract_quote(short_contract)

    long_slip = estimate_option_slippage(
        mid=long_mid, bid=long_bid, ask=long_ask,
        spot=long_contract.get('spot'), strike=k_long, volume=long_contract.get('volume'),
    )
    short_slip = estimate_option_slippage(
        mid=short_mid, bid=short_bid, ask=short_ask,
        spot=short_contract.get('spot', long_contract.get('spot')), strike=k_short, volume=short_contract.get('volume'),
    )
    long_fill = long_slip['buy_fill_price']
    short_fill = short_slip['sell_fill_price']
    width = k_short - k_long
    net_debit_per_share = long_fill - short_fill
    net_debit_dollars = net_debit_per_share * multiplier + 2.0 * fee_per_contract_leg
    max_profit_dollars = width * multiplier - net_debit_dollars
    naked_dollars = long_fill * multiplier + fee_per_contract_leg

    long_g = _contract_analytics(long_contract, long_mid, rate=rate, dividend_yield=dividend_yield)
    short_g = _contract_analytics(
        short_contract, short_mid, spot=long_contract.get('spot'),
        time_to_expiry=_contract_time_years(long_contract), rate=rate, dividend_yield=dividend_yield,
    )
    spread_greeks = None
    if long_g and short_g:
        spread_greeks = {
            'net_delta': long_g['delta'] - short_g['delta'],
            'net_gamma': long_g['gamma'] - short_g['gamma'],
            'net_theta_per_day': long_g['theta_per_day'] - short_g['theta_per_day'],
            'net_vega': long_g['vega'] - short_g['vega'],
        }

    return {
        'structure': 'bull_call_vertical_spread',
        'long_strike': k_long,
        'short_strike': k_short,
        'width': width,
        'long_fill_price': long_fill,
        'short_fill_price': short_fill,
        'net_debit_per_share': net_debit_per_share,
        'net_debit_dollars': net_debit_dollars,
        'max_loss_dollars': net_debit_dollars,
        'max_profit_dollars': max_profit_dollars,
        'max_reward_to_risk': (max_profit_dollars / net_debit_dollars) if net_debit_dollars > 0 else None,
        'breakeven': k_long + net_debit_per_share,
        'account_fraction': net_debit_dollars / account_equity,
        'within_cap': (net_debit_dollars / account_equity) <= max_account_fraction and net_debit_dollars > 0 and max_profit_dollars > 0,
        'capital_saved_dollars': naked_dollars - net_debit_dollars,
        'long_slippage': long_slip,
        'short_slippage': short_slip,
        'greeks': spread_greeks,
        'liquidity_ok': (
            _liquidity_failure(long_contract, min_volume=min_volume, max_spread_pct=max_spread_pct) is None
            and _liquidity_failure(short_contract, min_volume=min_volume, max_spread_pct=max_spread_pct) is None
        ),
    }


def evaluate_option_entry(
    account_equity: float,
    long_contract: Mapping,
    *,
    chain: Sequence[Mapping] | None = None,
    max_account_fraction: float = 0.25,
    max_spread_pct: float = 0.15,
    min_volume: int = 10,
    min_open_interest: int = 0,
    multiplier: int = 100,
    fee_per_contract_leg: float = 0.65,
    rate: float = 0.04,
    dividend_yield: float = 0.0,
) -> dict:
    """Evaluate a candidate call entry with liquidity/spread guards and concentration fallback.

    If the single long call exceeds ``max_account_fraction`` of ``account_equity``,
    automatically constructs/recommends a defined-risk Bull Call Vertical Spread.
    Rejects illiquid, wide-spread, or unresolvably concentrated entries.
    """
    if not _is_finite(account_equity) or account_equity <= 0:
        raise ValueError('account_equity must be positive and finite')
    if not _is_finite(max_account_fraction) or not 0 < max_account_fraction <= 1.0:
        raise ValueError('max_account_fraction must be in (0, 1]')

    mid, bid, ask, spread_pct = _contract_quote(long_contract)
    fail_reason = _liquidity_failure(
        long_contract, min_volume=min_volume, max_spread_pct=max_spread_pct, min_open_interest=min_open_interest,
    )
    slip = estimate_option_slippage(
        mid=mid, bid=bid, ask=ask,
        spot=long_contract.get('spot'), strike=long_contract.get('strike'), volume=long_contract.get('volume'),
    )
    greeks = _contract_analytics(long_contract, mid, rate=rate, dividend_yield=dividend_yield)

    if fail_reason is not None:
        return {
            'action': 'REJECTED',
            'reason': fail_reason,
            'structure': None,
            'spread_pct': spread_pct,
            'slippage': slip,
            'greeks': greeks,
        }

    naked_debit = slip['buy_fill_price'] * multiplier + fee_per_contract_leg
    naked_fraction = naked_debit / account_equity
    if naked_fraction <= max_account_fraction:
        return {
            'action': 'APPROVE_LONG_CALL',
            'reason': 'within_concentration_and_liquidity_caps',
            'structure': 'long_call',
            'long_strike': float(long_contract['strike']),
            'fill_price': slip['buy_fill_price'],
            'net_debit_dollars': naked_debit,
            'max_loss_dollars': naked_debit,
            'account_fraction': naked_fraction,
            'spread_pct': spread_pct,
            'slippage': slip,
            'greeks': greeks,
        }

    # Concentration cap exceeded: attempt Bull Call Vertical Spread construction
    long_strike = float(long_contract['strike'])
    long_expiry = long_contract.get('expiry')
    viable_spreads = []
    if chain is not None:
        for cand in chain:
            if float(cand.get('strike', 0)) <= long_strike:
                continue
            if long_expiry is not None and cand.get('expiry') is not None and cand.get('expiry') != long_expiry:
                continue
            if _liquidity_failure(cand, min_volume=min_volume, max_spread_pct=max_spread_pct, min_open_interest=min_open_interest):
                continue
            spread = construct_bull_call_spread(
                long_contract, cand,
                account_equity=account_equity, max_account_fraction=max_account_fraction,
                multiplier=multiplier, fee_per_contract_leg=fee_per_contract_leg,
                max_spread_pct=max_spread_pct, min_volume=min_volume,
                rate=rate, dividend_yield=dividend_yield,
            )
            if spread['within_cap'] and spread['liquidity_ok']:
                viable_spreads.append(spread)
        if viable_spreads:
            best = max(viable_spreads, key=lambda s: (s['width'], s['max_profit_dollars']))
            return {
                'action': 'RECOMMEND_BULL_CALL_SPREAD',
                'reason': 'naked_call_exceeded_concentration_cap_converted_to_vertical',
                'structure': 'bull_call_vertical_spread',
                'naked_account_fraction': naked_fraction,
                'synthetic_short_leg': False,
                'greeks': greeks,
                **best,
            }
        return {
            'action': 'REJECTED',
            'reason': 'concentration_cap_exceeded_no_viable_spread',
            'structure': None,
            'naked_account_fraction': naked_fraction,
            'max_account_fraction': max_account_fraction,
            'slippage': slip,
            'greeks': greeks,
        }

    # Theoretical vertical spread synthesis when no chain was provided and BSM params exist
    s = long_contract.get('spot')
    t = _contract_time_years(long_contract)
    if greeks is not None and _is_finite(s) and _is_finite(t):
        iv = greeks['implied_volatility']
        steps = (5.0, 1.0) if float(s) >= 25.0 else (1.0,)
        for step in steps:
            start_k = math.ceil((long_strike + step) / step) * step
            for idx in range(1, 25):
                k_short = start_k + (idx - 1) * step
                theo_price = bsm_price(float(s), k_short, float(t), rate, iv, 'call', dividend_yield)
                if theo_price <= 0.05:
                    continue
                synth_short = {
                    'strike': k_short,
                    'expiry': long_expiry,
                    'price': theo_price,
                    'spot': float(s),
                    'time_to_expiry': float(t),
                    'iv': iv,
                    'volume': long_contract.get('volume'),
                }
                spread = construct_bull_call_spread(
                    long_contract, synth_short,
                    account_equity=account_equity, max_account_fraction=max_account_fraction,
                    multiplier=multiplier, fee_per_contract_leg=fee_per_contract_leg,
                    max_spread_pct=max_spread_pct, min_volume=min_volume,
                    rate=rate, dividend_yield=dividend_yield,
                )
                if spread['within_cap']:
                    viable_spreads.append(spread)
            if viable_spreads:
                break
        if viable_spreads:
            best = max(viable_spreads, key=lambda item: (item['width'], item['max_profit_dollars']))
            return {
                'action': 'RECOMMEND_BULL_CALL_SPREAD',
                'reason': 'naked_call_exceeded_concentration_cap_recommended_theoretical_vertical',
                'structure': 'bull_call_vertical_spread',
                'naked_account_fraction': naked_fraction,
                'synthetic_short_leg': True,
                'greeks': greeks,
                **best,
            }

    return {
        'action': 'REJECTED',
        'reason': 'concentration_cap_exceeded',
        'structure': None,
        'naked_account_fraction': naked_fraction,
        'max_account_fraction': max_account_fraction,
        'slippage': slip,
        'greeks': greeks,
    }


def evaluate_option_roll(
    held_contract: Mapping,
    candidate_contract: Mapping,
    *,
    spot: float,
    time_to_expiry: float,
    rate: float = 0.04,
    dividend_yield: float = 0.0,
    multiplier: int = 100,
    fee_per_contract_leg: float = 0.65,
    max_spread_pct: float = 0.15,
    min_volume: int = 10,
    max_held_extrinsic_ratio: float = 0.15,
    min_efficiency_gain: float = 1.20,
    min_new_delta: float = 0.50,
    min_net_credit_dollars: float = 1.0,
) -> dict:
    """Evaluate rolling a held call up to a higher strike using extrinsic ratio & delta capital efficiency."""
    if not _is_finite(spot) or spot <= 0 or not _is_finite(time_to_expiry) or time_to_expiry <= 0:
        raise ValueError('spot and time_to_expiry must be positive and finite')
    k_held = float(held_contract['strike'])
    k_cand = float(candidate_contract['strike'])
    held_mid, held_bid, held_ask, _ = _contract_quote(held_contract)
    cand_mid, cand_bid, cand_ask, _ = _contract_quote(candidate_contract)

    held_slip = estimate_option_slippage(
        mid=held_mid, bid=held_bid, ask=held_ask, spot=spot, strike=k_held, volume=held_contract.get('volume'),
    )
    cand_slip = estimate_option_slippage(
        mid=cand_mid, bid=cand_bid, ask=cand_ask, spot=spot, strike=k_cand, volume=candidate_contract.get('volume'),
    )
    held_metrics = _contract_analytics(
        held_contract, held_mid, spot=spot, time_to_expiry=time_to_expiry, rate=rate, dividend_yield=dividend_yield,
    )
    cand_metrics = _contract_analytics(
        candidate_contract, cand_mid, spot=spot, time_to_expiry=time_to_expiry, rate=rate, dividend_yield=dividend_yield,
    )
    if held_metrics is None or cand_metrics is None:
        raise ValueError('unable to derive BSM metrics for held or candidate contract')

    net_credit_per_share = held_slip['sell_fill_price'] - cand_slip['buy_fill_price']
    net_credit_dollars = net_credit_per_share * multiplier - 2.0 * fee_per_contract_leg
    efficiency_gain = (
        cand_metrics['delta_capital_efficiency'] / held_metrics['delta_capital_efficiency']
        if held_metrics['delta_capital_efficiency'] > 0 else 0.0
    )

    reasons = []
    if k_cand <= k_held:
        reasons.append('candidate_strike_not_higher')
    if _liquidity_failure(held_contract, min_volume=min_volume, max_spread_pct=max_spread_pct):
        reasons.append('illiquid_held_leg')
    if _liquidity_failure(candidate_contract, min_volume=min_volume, max_spread_pct=max_spread_pct):
        reasons.append('illiquid_candidate_leg')
    if net_credit_dollars < min_net_credit_dollars or net_credit_per_share > (k_cand - k_held) + 1e-9:
        reasons.append('insufficient_or_invalid_net_credit')
    if held_metrics['extrinsic_value_ratio'] > max_held_extrinsic_ratio:
        reasons.append('held_extrinsic_still_high')
    if efficiency_gain < min_efficiency_gain:
        reasons.append('insufficient_delta_capital_efficiency_gain')
    if cand_metrics['delta'] < min_new_delta:
        reasons.append('new_delta_too_low')

    action = 'ROLL' if not reasons else 'HOLD'
    return {
        'action': action,
        'reasons': reasons or ['extrinsic_depleted_and_efficiency_improved'],
        'held_strike': k_held,
        'candidate_strike': k_cand,
        'net_credit_per_share': net_credit_per_share,
        'net_credit_dollars': net_credit_dollars,
        'capital_released_pct': net_credit_dollars / (held_mid * multiplier) if held_mid > 0 else 0.0,
        'efficiency_gain': efficiency_gain,
        'held_metrics': held_metrics,
        'candidate_metrics': cand_metrics,
        'slippage_details': {'held_sell': held_slip, 'candidate_buy': cand_slip},
    }


# ---------------------------------------------------------------------------
# Statistical Significance Helpers
# ---------------------------------------------------------------------------

def block_bootstrap_ci(
    returns: Sequence[float],
    block_size: int = 10,
    iterations: int = 1000,
    seed: int = 42,
    *,
    alpha: float = 0.05,
) -> dict:
    """Circular block bootstrap exploratory confidence interval for autocorrelated returns."""
    if isinstance(block_size, bool) or not isinstance(block_size, int) or block_size < 1:
        raise ValueError('block_size must be a positive integer')
    if isinstance(iterations, bool) or not isinstance(iterations, int) or iterations < 1:
        raise ValueError('iterations must be a positive integer')
    if not _is_finite(alpha) or not 0 < alpha < 1:
        raise ValueError('alpha must be in (0, 1)')
    vals = [float(x) for x in returns]
    if not vals:
        raise ValueError('returns must not be empty')
    if any(not _is_finite(x) for x in vals):
        raise ValueError('returns must contain only finite numbers')

    n = len(vals)
    eff_block = min(block_size, n)
    num_blocks = math.ceil(n / eff_block)
    rng = random.Random(seed)

    boot_means = []
    boot_sums = []
    for _ in range(iterations):
        sample = []
        for _ in range(num_blocks):
            start = rng.randrange(n)
            for offset in range(eff_block):
                sample.append(vals[(start + offset) % n])
                if len(sample) == n:
                    break
            if len(sample) == n:
                break
        total = sum(sample)
        boot_sums.append(total)
        boot_means.append(total / n)

    boot_means.sort()
    boot_sums.sort()
    obs_sum = sum(vals)
    obs_mean = obs_sum / n
    boot_mean = sum(boot_means) / iterations
    var = sum((m - boot_mean) ** 2 for m in boot_means) / max(1, iterations - 1)
    ci_low = _percentile(boot_means, alpha / 2.0)
    ci_high = _percentile(boot_means, 1.0 - alpha / 2.0)
    sum_low = _percentile(boot_sums, alpha / 2.0)
    sum_high = _percentile(boot_sums, 1.0 - alpha / 2.0)

    return {
        'n': n,
        'block_size': block_size,
        'effective_block_size': eff_block,
        'iterations': iterations,
        'seed': seed,
        'confidence_level': 1.0 - alpha,
        'observed_mean': obs_mean,
        'ci_low': ci_low,
        'ci_high': ci_high,
        'bootstrap_mean': boot_mean,
        'bootstrap_std': math.sqrt(var),
        'includes_zero': ci_low <= 0.0 <= ci_high,
        'observed_sum': obs_sum,
        'sum_ci_low': sum_low,
        'sum_ci_high': sum_high,
        'method': 'circular_block_bootstrap',
        'note': 'exploratory_confidence_interval_not_live_edge_proof',
    }


def _extract_timestamp(item) -> str | None:
    if hasattr(item, 'time'):
        return getattr(item, 'time')
    if isinstance(item, Mapping):
        for key in ('time', 'observed_at', 'date', 'timestamp'):
            if key in item:
                return item[key]
    return None


def walk_forward_slices(
    items: Sequence,
    *,
    train_size: int | None = None,
    test_size: int | None = None,
    step_size: int | None = None,
    anchored: bool = False,
) -> list[dict]:
    """Generate chronological, non-overlapping-train/test walk-forward folds."""
    seq = list(items)
    n = len(seq)
    if n < 2:
        return []
    tr_size = train_size if train_size is not None else max(1, int(n * 0.5))
    te_size = test_size if test_size is not None else max(1, (n - tr_size) // 3 or 1)
    st_size = step_size if step_size is not None else te_size
    for name, val in (('train_size', tr_size), ('test_size', te_size), ('step_size', st_size)):
        if isinstance(val, bool) or not isinstance(val, int) or val < 1:
            raise ValueError(f'{name} must be a positive integer')

    slices = []
    fold = 0
    split = tr_size
    while split + te_size <= n:
        train_start = 0 if anchored else split - tr_size
        train_end = split
        test_start = split
        test_end = split + te_size
        train_chunk = seq[train_start:train_end]
        test_chunk = seq[test_start:test_end]
        slices.append({
            'fold': fold,
            'anchored': anchored,
            'train_range': (train_start, train_end),
            'test_range': (test_start, test_end),
            'train_count': len(train_chunk),
            'test_count': len(test_chunk),
            'train_start_time': _extract_timestamp(train_chunk[0]),
            'train_end_time': _extract_timestamp(train_chunk[-1]),
            'test_start_time': _extract_timestamp(test_chunk[0]),
            'test_end_time': _extract_timestamp(test_chunk[-1]),
            'train': train_chunk,
            'test': test_chunk,
        })
        fold += 1
        split += st_size
    return slices
