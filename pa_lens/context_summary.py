"""Project the current closed-bar context from a stream's retained observations."""
from collections.abc import Mapping, Sequence
import copy
from datetime import timedelta
import math

from .core import Bar, Config, Engine, parse_time, valid_setup_geometry
from .timeframes import NY, calendar, consecutive_daily


RECENT_RESOLUTION_BARS = 5
_AVAILABLE = 'AVAILABLE_SOURCE_UNKNOWN'
_READY = 'READY_FOR_RESEARCH'
_CLEAR_QUALITY = {'SOURCE_DEPENDENT', 'NO_QUARANTINED_OBSERVATIONS', 'ELIGIBLE_OBSERVATIONS'}
_NATIVE_LABELS = {
    'ema20': 'EMA20', 'vwap': 'VWAP', 'atr14': 'ATR14', 'rsi14': 'RSI14',
    'pivot_points': 'Pivot', 'macd': 'MACD',
}
_MULTISTAGE = {
    'double_bottom', 'double_top', 'three_push_wedge', 'failed_failure',
    'opening_reversal', 'mtr_development', 'final_flag_development',
}
_ACTIONABLE = _MULTISTAGE | {
    'range_breakout', 'breakout_observation', 'failed_breakout',
    'opening_breakout_mode', 'tight_channel', 'spike_and_channel',
    'high_attempt', 'low_attempt',
}
_OBSERVED_SETUPS = {'high_attempt', 'low_attempt', 'trend_line_retest'}
_TRACKED_TARGETS = {'double_bottom', 'double_top', 'range_breakout'}
_RESOLVED = {'invalidated', 'expired', 'reached'}
_COORDINATES = (
    'neckline', 'confirmation_level', 'invalidation_extreme', 'line_value',
    'trigger', 'stop', 'target', 'range_high', 'range_low', 'signal_bar_extreme',
)
_TRADE_LEVELS = ('trigger', 'stop', 'target')
_STRUCTURAL_LEVELS = {
    'neckline': 'Neckline', 'confirmation_level': 'Confirm',
    'trigger': 'Trig', 'stop': 'Stop', 'target': 'MM',
}


def _finite(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _native_summary(native):
    items = []
    for key, label in _NATIVE_LABELS.items():
        if key not in native:
            continue
        entry = native[key]
        status = entry.get('status', 'UNAVAILABLE')
        display_value = entry.get('value')
        values = entry.get('values', {})
        if key == 'pivot_points' and values:
            display_value = ' / '.join(
                f'{label} {values[field]}' for field, label in (('pivot', 'P'), ('r1', 'R1'), ('s1', 'S1'))
                if values.get(field) is not None
            )
        if key == 'macd' and values:
            fields = (('MACD', values.get('macd')), ('Sig', values.get('signal')),
                      ('Hist', values.get('histogram')), ('Δ', entry.get('histogram_delta')))
            display_value = ' / '.join(f'{label} {value}' for label, value in fields if value is not None)
        items.append(dict(
            key=key, label=label, status=status,
            display_value=str(display_value) if status == _AVAILABLE and display_value is not None else None,
            relation=entry.get('relation'), distance=_finite(entry.get('distance')),
            atr_multiple=_finite(entry.get('atr_multiple')), reason=entry.get('reason'),
        ))
    return {'status': native.get('status', 'UNAVAILABLE'), 'items': items}


def _setup_levels(event):
    anchors = event.get('anchors', {})
    levels = {}
    range_bounds = anchors.get('opening_range', {})
    if event['family'] in {'range_breakout', 'final_flag_development'}:
        range_bounds = anchors
    for key in _COORDINATES:
        value = _finite(event.get(key))
        if value is None:
            value = _finite(anchors.get(key))
        if value is None and key in ('range_high', 'range_low'):
            value = _finite(range_bounds.get(key.removeprefix('range_')))
        if value is not None:
            levels[key] = value
    return levels


def _breakout_key(event):
    anchors = event.get('anchors', {})
    key = (anchors.get('breakout_time'), event.get('direction'),
           anchors.get('range_high'), anchors.get('range_low'))
    return key if all(value is not None for value in key) else None


def _resolve_episode(episode, event, observed, index, status):
    episode['setup'].update(status=status, observed_at=event['observed_at'],
                            explanation=event.get('explanation', ''))
    episode.update(observed=observed, index=index)


def _str_list(value):
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    return [str(item) for item in value if isinstance(item, str) and item]


def _setup(event, root, prior):
    family = event['family']
    anchors = event.get('anchors', {})
    stage = event.get('stage') or anchors.get('stage') or event.get('attempt_label')
    if family == 'trend_line_retest':
        stage = stage or family
    early = event.get('early_entry_scenario')
    if not isinstance(early, Mapping):
        early = prior.get('early_entry_scenario')
    pro_ev = _str_list(event.get('pro_evidence')) or list(prior.get('pro_evidence', ()))
    con_ev = _str_list(event.get('con_evidence')) or list(prior.get('con_evidence', ()))
    out = dict(
        id=root, family=prior.get('family', family), status=event['status'],
        direction=event.get('direction', 'neutral'), observed_at=event['observed_at'],
        stage=stage, levels={**prior.get('levels', {}), **_setup_levels(event)},
        explanation=event.get('explanation', ''),
    )
    out['_plan'] = tuple(event[key] if event.get(key) is not None else anchors.get(key)
                         for key in _TRADE_LEVELS)
    for key in ('context', 'volatility_regime'):
        if event.get(key):
            out[key] = event[key]
    if isinstance(early, Mapping):
        out['early_entry_scenario'] = copy.deepcopy(dict(early))
    if _finite(event.get('breakout_bar_stop')) is not None:
        out['breakout_bar_stop'] = _finite(event.get('breakout_bar_stop'))
    if _finite(event.get('breakout_bar_rr')) is not None:
        out['breakout_bar_rr'] = _finite(event.get('breakout_bar_rr'))
    if _finite(event.get('ex_ante_rr')) is not None:
        out['ex_ante_rr'] = _finite(event.get('ex_ante_rr'))
    if event.get('rr_warning'):
        out['rr_warning'] = str(event['rr_warning'])
    if pro_ev:
        out['pro_evidence'] = pro_ev
    if con_ev:
        out['con_evidence'] = con_ev
    if _finite(event.get('rvol')) is not None:
        out['rvol'] = _finite(event.get('rvol'))
    if isinstance(event.get('volume_confirmed'), bool):
        out['volume_confirmed'] = event['volume_confirmed']
    return out


def _active_structures(segment_times, events, focus_count, target_parents):
    live, recent = [], []
    if not segment_times or not focus_count:
        return {'live_setups': live, 'recent_resolved': recent}
    focus_start = segment_times[-min(focus_count, len(segment_times))]
    recent_start = segment_times[-min(focus_count, len(segment_times), RECENT_RESOLUTION_BARS)]
    segment_start, latest = segment_times[0], segment_times[-1]

    episodes, confirmation_ids, breakout_ids = {}, {}, {}
    for index, event in enumerate(events):
        family, status = event['family'], event['status']
        if family not in _ACTIONABLE and family not in ('trend_line_retest', 'measured_move'):
            continue
        observed = parse_time(event['observed_at'])
        if not segment_start <= observed <= latest:
            continue
        parent = event.get('parent_id')
        if family == 'measured_move':
            if status not in ('reached', 'invalidated'):
                continue
            episode = episodes.get(confirmation_ids.get(parent))
            if episode is None and observed >= recent_start and parent in target_parents:
                confirmed = target_parents[parent]
                root = confirmed.get('parent_id') or confirmed['id']
                episode = dict(setup=_setup(confirmed, root, {}), latest_family=confirmed['family'])
                episodes[root] = episode
            if episode is not None:
                _resolve_episode(episode, event, observed, index, status)
                episode['setup']['target_state'] = status
            continue

        parent_episode = episodes.get(parent)
        root = event['id']
        if family == 'trend_line_retest':
            if parent_episode is None or parent_episode['setup']['family'] != 'mtr_development':
                continue
            root = parent
        elif family in _MULTISTAGE and parent_episode is not None and parent_episode['setup']['family'] == family:
            root = parent
        elif family in _TRACKED_TARGETS and status == 'confirmed' and parent and parent_episode is None:
            root = parent
        prior = episodes.get(root, {}).get('setup', {})
        setup = _setup(event, root, prior)
        if family in _TRACKED_TARGETS and status == 'confirmed':
            confirmation_ids[event['id']] = root
            creation = event.get('target_state_at_creation')
            if creation == 'already_touched':
                setup.update(status='reached', target_state='reached')
            elif creation == 'pending':
                setup['target_state'] = 'pending'
        episodes[root] = dict(setup=setup, observed=observed, index=index, latest_family=family)

        if status == 'confirmed' and family in ('breakout_observation', 'failed_breakout'):
            key = _breakout_key(event)
            if key is not None:
                if family == 'breakout_observation':
                    breakout_ids[key] = root
                elif key in breakout_ids:
                    original = episodes[breakout_ids.pop(key)]
                    _resolve_episode(original, event, observed, index, 'invalidated')

    for episode in sorted(episodes.values(), key=lambda row: (row['observed'], row['index']), reverse=True):
        setup = episode['setup']
        status = setup['status']
        if status in _RESOLVED and episode['observed'] >= recent_start:
            setup.pop('_plan')
            recent.append(setup)
        elif episode['observed'] >= focus_start and (
            status in ('candidate', 'confirmed')
            or (status == 'observed' and episode['latest_family'] in _OBSERVED_SETUPS)
        ):
            live.append(setup)
    return {'live_setups': live, 'recent_resolved': recent}


def _last_swing_indices(segment):
    for side, label, sign in (('high', 'SwHi', 1), ('low', 'SwLo', -1)):
        for index in range(len(segment) - 3, 1, -1):
            price = segment[index][side]
            neighbors = segment[index - 2:index] + segment[index + 1:index + 3]
            if all(sign * price > sign * bar[side] for bar in neighbors):
                yield side, label, index
                break


def _swing_levels(segment):
    for side, label, index in _last_swing_indices(segment):
        yield f'swing_{side}', label, segment[index][side], 'swing'


def confirmed_frame_structure(segments):
    """Expose the latest swings and all five closed-bar references per confirmation."""
    structure = dict(swing_high=None, swing_low=None)
    for segment in reversed(segments):
        for side, _, index in _last_swing_indices(segment):
            key = f'swing_{side}'
            if structure[key] is not None:
                continue
            pivot = segment[index]
            window = segment[index - 2:index + 3]
            known_at = max((row['known_at'] for row in window), key=parse_time)
            structure[key] = dict(
                kind=key, price=pivot[side], timeframe=pivot['timeframe'],
                source=pivot['source'], price_basis=pivot['price_basis'], bar_id=pivot['id'],
                pivot_at=pivot['closed_at'], confirmed_at=window[-1]['closed_at'], known_at=known_at,
                evidence_ids=[row['id'] for row in window],
            )
        if all(structure.values()):
            break
    structure['reason'] = (None if any(structure.values()) else
                           'no_confirmed_swing' if any(len(segment) >= 5 for segment in segments) else
                           'insufficient_contiguous_eligible_bars')
    return structure


def _prior_session_levels(bars, times):
    if len(bars) < 2:
        return
    timeframe = bars[-1]['timeframe']
    if timeframe == 'D':
        if consecutive_daily(*times[-2:]):
            yield 'prior_session_high', 'PrevDayHi', bars[-2]['high'], 'swing'
            yield 'prior_session_low', 'PrevDayLo', bars[-2]['low'], 'swing'
        return

    schedule = calendar()
    try:
        session = schedule.previous_session(times[-1].astimezone(NY).date().isoformat())
    except (ValueError, OverflowError):
        # Manual intraday feeds can include non-session dates or older history.
        return
    opened = schedule.session_open(session).to_pydatetime()
    closed = schedule.session_close(session).to_pydatetime()
    step = timedelta(minutes=int(timeframe))
    expected, remainder = divmod(closed - opened, step)
    if remainder:
        return
    prior = [(bar, time) for bar, time in zip(bars, times) if opened < time <= closed]
    if len(prior) != expected or any(time != opened + i * step for i, (_, time) in enumerate(prior, 1)):
        return
    yield 'prior_session_high', 'PDH', max(bar['high'] for bar, _ in prior), 'swing'
    yield 'prior_session_low', 'PDL', min(bar['low'] for bar, _ in prior), 'swing'


def _level_candidates(bars, times, segment, live_setups, native, htf_levels=()):
    yield from _swing_levels(segment)
    yield from _prior_session_levels(bars, times)
    if len(segment) >= 20:
        yield 'range_high', '20B Hi', max(bar['high'] for bar in segment[-20:]), 'swing'
        yield 'range_low', '20B Lo', min(bar['low'] for bar in segment[-20:]), 'swing'
    for setup in live_setups:
        for key, label in _STRUCTURAL_LEVELS.items():
            yield key, label, setup['levels'].get(key), 'structure'
    for key in ('ema20', 'vwap'):
        entry = native.get(key, {})
        if entry.get('status') == _AVAILABLE:
            yield key, _NATIVE_LABELS[key], entry.get('value'), 'native'
    pivots = native.get('pivot_points', {})
    if pivots.get('status') == _AVAILABLE:
        values = pivots.get('values', {})
        yield 'pivot', 'Pivot P', values.get('pivot', pivots.get('value')), 'native'
        yield 'r1', 'R1', values.get('r1'), 'native'
        yield 's1', 'S1', values.get('s1'), 'native'
    for level in htf_levels:
        yield level['kind'], level['label'], level['price'], 'htf'


def _key_levels(bars, times, segment, live_setups, native, atr, htf_levels=()):
    if not bars:
        return []
    levels, seen = [], set()
    for kind, label, value, source in _level_candidates(bars, times, segment, live_setups, native, htf_levels=htf_levels):
        price = _finite(value)
        if price is None or (kind, round(price, 4)) in seen:
            continue
        distance = _finite(bars[-1]['close'] - price)
        if distance is None:
            continue
        seen.add((kind, round(price, 4)))
        multiple = _finite(distance / atr) if atr else None
        levels.append(dict(kind=kind, label=label, price=price, distance=distance,
                           atr_multiple=round(multiple, 2) if multiple is not None else None, source=source))
    return sorted(levels, key=lambda entry: entry['price'], reverse=True)


def _direction_lean(context, market_cycle):
    always_in = market_cycle.get('always_in_lean')
    phase = market_cycle.get('phase')
    if context == 'trend_up' or always_in == 'bull' or phase in ('strong_trend_up', 'broad_channel_up'):
        return 'bull'
    if context == 'trend_down' or always_in == 'bear' or phase in ('strong_trend_down', 'broad_channel_down'):
        return 'bear'
    return 'neutral'


def _htf_levels_and_ema(bars, htf_stream, reference_atr):
    if not bars or not htf_stream:
        return None, []
    current_close = _finite(bars[-1]['close'])
    if current_close is None:
        return None, []
    htf_bars = list(htf_stream.get('bars') or ())
    htf_state = htf_stream.get('state') or {}
    htf_native = htf_stream.get('native_interpretation') or {}
    if not htf_bars and not htf_state:
        return None, []

    htf_ema20 = None
    if htf_native.get('ema20', {}).get('status') == _AVAILABLE:
        htf_ema20 = _finite(htf_native['ema20'].get('value'))
    if htf_ema20 is None:
        local_ema = htf_state.get('local_indicators', {}).get('ema20', {})
        if isinstance(local_ema, Mapping) and local_ema.get('ready', True):
            htf_ema20 = _finite(local_ema.get('value'))
    if htf_ema20 is None and len(htf_bars) >= 20:
        ema = _finite(htf_bars[0].get('close'))
        if ema is not None:
            for item in htf_bars[1:]:
                close_v = _finite(item.get('close'))
                if close_v is not None:
                    ema += (2.0 / 21.0) * (close_v - ema)
            htf_ema20 = ema

    candidates = []
    if htf_bars:
        htf_seg_count = htf_state.get('bars_in_segment', len(htf_bars))
        htf_seg = htf_bars[max(0, len(htf_bars) - htf_seg_count):]
        for kind, label, price, _ in _swing_levels(htf_seg):
            candidates.append((f'htf_{kind}', f'HTF {label}', price))
        if len(htf_seg) >= 20:
            candidates.append(('htf_range_high', 'HTF 20B Hi', max(b['high'] for b in htf_seg[-20:])))
            candidates.append(('htf_range_low', 'HTF 20B Lo', min(b['low'] for b in htf_seg[-20:])))
        candidates.append(('htf_last_high', 'HTF LastHi', htf_bars[-1]['high']))
        candidates.append(('htf_last_low', 'HTF LastLo', htf_bars[-1]['low']))
    if htf_ema20 is not None:
        candidates.append(('htf_ema20', 'HTF EMA20', htf_ema20))
    for key, label in (('vwap', 'HTF VWAP'),):
        entry = htf_native.get(key, {})
        if entry.get('status') == _AVAILABLE:
            candidates.append((f'htf_{key}', label, entry.get('value')))
    pivots = htf_native.get('pivot_points', {})
    if pivots.get('status') == _AVAILABLE:
        values = pivots.get('values', {})
        candidates.append(('htf_pivot', 'HTF Pivot P', values.get('pivot', pivots.get('value'))))
        candidates.append(('htf_r1', 'HTF R1', values.get('r1')))
        candidates.append(('htf_s1', 'HTF S1', values.get('s1')))

    for existing in (htf_stream.get('key_levels') or htf_stream.get('summary', {}).get('key_levels') or ()):
        if isinstance(existing, Mapping) and existing.get('price') is not None:
            lbl = str(existing.get('label') or existing.get('kind') or 'Level')
            if not lbl.startswith('HTF '):
                lbl = f'HTF {lbl}'
            knd = str(existing.get('kind') or 'htf_level')
            if not knd.startswith('htf_'):
                knd = f'htf_{knd}'
            candidates.append((knd, lbl, existing['price']))

    levels, seen = [], set()
    for kind, label, raw_price in candidates:
        price = _finite(raw_price)
        if price is None or (kind, round(price, 4)) in seen:
            continue
        seen.add((kind, round(price, 4)))
        dist = _finite(current_close - price)
        if dist is None:
            continue
        mult = _finite(dist / reference_atr) if reference_atr else None
        levels.append({
            'kind': kind,
            'label': label,
            'price': price,
            'distance': round(dist, 6),
            'atr_multiple': round(mult, 2) if mult is not None else None,
            'source': 'htf',
        })
    max_dist = max(12.0 * (reference_atr or 0.0), abs(current_close) * 0.2)
    levels.sort(key=lambda row: abs(row['distance']))
    near = [row for row in levels if abs(row['distance']) <= max_dist][:10]
    if not near:
        near = levels[:6]
    return htf_ema20, near


def _htf_limitation(stream, state):
    readiness = stream.get('readiness')
    freshness = stream.get('freshness')
    for quality in (stream.get('data_quality'), state.get('data_quality')):
        if isinstance(quality, Mapping):
            if quality.get('quarantined_count') or quality.get('interpretation_status') == 'known_revision_or_late_data':
                return 'DATA_REVIEW_REQUIRED'
            quality = quality.get('acquisition_status') or quality.get('status')
        if quality is not None and quality not in _CLEAR_QUALITY:
            return quality
    for metadata in (stream, state):
        for flag in _str_list(metadata.get('data_quality_flags')):
            if flag not in _CLEAR_QUALITY:
                return flag
    if freshness is not None and freshness != 'RECENT':
        return freshness
    if readiness is not None and readiness != _READY:
        return readiness
    if stream.get('ready') is False:
        return 'NOT_READY'
    return None


def _htf_alignment(bars, engine_state, htf_stream, reference_atr, live_setups):
    if htf_stream is None:
        return None
    htf_bars = list(htf_stream.get('bars') or ())
    latest_dt = parse_time(bars[-1]['time']) if bars else None
    htf_state = htf_stream.get('state') or {}
    htf_freshness = htf_stream.get('freshness')
    htf_readiness = htf_stream.get('readiness')
    limitation = _htf_limitation(htf_stream, htf_state)
    state_time = htf_stream.get('last_bar_close') or (htf_state.get('last_bar') or {}).get('time')
    causal_bars = [b for b in htf_bars if latest_dt and parse_time(b['time']) <= latest_dt]
    if limitation is None and (
        len(causal_bars) != len(htf_bars) or latest_dt is None
        or (state_time and parse_time(state_time) > latest_dt)
    ):
        # Summary, native values and levels belong to the later snapshot.
        # Rebuild only from closed bars available to this caller.
        config = htf_state.get('config') or {}
        engine = Engine(Config(**config))
        for bar in causal_bars:
            engine.update(Bar.from_dict(bar))
        htf_bars = causal_bars
        htf_state = engine.snapshot()
        htf_stream = {
            'source': htf_stream.get('source'), 'htf_source': htf_stream.get('htf_source'),
            'timeframe': htf_stream.get('timeframe'), 'bars': causal_bars, 'state': htf_state,
        }
        htf_freshness = None
        htf_readiness = 'WARMUP' if htf_state['bars_in_segment'] < engine.config.min_history else None
        limitation = htf_readiness or _htf_limitation(htf_stream, htf_state)
    if limitation == 'WARMUP':
        htf_context = 'warmup'
        htf_mc = {}
    elif limitation is not None:
        htf_context = 'unavailable'
        htf_mc = {}
    elif not htf_bars and not htf_state:
        htf_context = 'warmup'
        htf_mc = {}
    else:
        htf_context = htf_state.get('context') or htf_stream.get('summary', {}).get('regime', {}).get('context') or 'warmup'
        htf_mc = copy.deepcopy(htf_state.get('market_cycle') or {})
        if not htf_mc and htf_context not in (None, 'warmup'):
            htf_mc = {'phase': htf_context, 'always_in_lean': _direction_lean(htf_context, {})}
    htf_timeframe = str(htf_stream.get('timeframe') or 'UNAVAILABLE')
    htf_source = htf_stream.get('htf_source') or htf_stream.get('source')
    unavailable = (
        latest_dt is None or limitation is not None
        or htf_context in (None, 'warmup', 'unavailable')
    )
    htf_ema20, htf_levels_near = (
        (None, []) if unavailable else _htf_levels_and_ema(bars, htf_stream, reference_atr)
    )
    if htf_ema20 is not None and bars:
        cur_close = _finite(bars[-1]['close'])
        htf_ema20_relation = (
            'above' if cur_close > htf_ema20 else 'below' if cur_close < htf_ema20 else 'equal'
        )
    else:
        htf_ema20_relation = 'UNAVAILABLE'

    if unavailable:
        alignment = 'UNAVAILABLE'
        htf_dir = 'neutral'
    else:
        htf_dir = _direction_lean(htf_context, htf_mc)
        ltf_context = engine_state.get('context', 'warmup')
        ltf_mc = engine_state.get('market_cycle') or {}
        ltf_dir = _direction_lean(ltf_context, ltf_mc)
        if ltf_dir == 'neutral':
            dirs = {
                'bull' if s.get('direction') == 'long' else 'bear'
                for s in live_setups if s.get('direction') in ('long', 'short')
            }
            if len(dirs) == 1:
                ltf_dir = next(iter(dirs))
        if htf_dir == 'neutral' or ltf_dir == 'neutral':
            alignment = 'NEUTRAL_HTF'
        elif htf_dir == ltf_dir:
            alignment = 'ALIGNED'
        else:
            alignment = 'COUNTER_HTF'
    return {
        'htf_timeframe': htf_timeframe,
        'htf_source': htf_source,
        'htf_freshness': htf_freshness,
        'htf_readiness': htf_readiness,
        'htf_unavailable_reason': limitation,
        'htf_context': htf_context,
        'htf_market_cycle': htf_mc,
        'htf_ema20_value': round(htf_ema20, 6) if htf_ema20 is not None else None,
        'htf_ema20_relation': htf_ema20_relation,
        'htf_levels_near_price': htf_levels_near,
        'alignment': alignment,
        '_htf_dir': htf_dir,
    }


def _compute_rr(direction, entry, stop, target):
    if direction not in ('long', 'short'):
        return None
    e, s, t = _finite(entry), _finite(stop), _finite(target)
    if e is None or s is None or t is None:
        return None
    risk = (e - s) if direction == 'long' else (s - e)
    if risk <= 0:
        return None
    reward = (t - e) if direction == 'long' else (e - t)
    return round(reward / risk, 3)


def _extract_symbol_quote(quote_telemetry, bars):
    if not isinstance(quote_telemetry, Mapping) or not quote_telemetry:
        return None
    if 'spread' in quote_telemetry or 'bid' in quote_telemetry:
        return quote_telemetry
    symbol = bars[0].get('symbol') if bars else None
    if symbol and isinstance(quote_telemetry.get(symbol), Mapping):
        return quote_telemetry[symbol]
    return None


def _match_baseline_rows(items, family, status, direction, context, volatility_regime):
    candidates = [
        item for item in items if isinstance(item, Mapping)
        and item.get('family') == family
        and item.get('status') in (status, None)
        and item.get('direction') == direction
    ]
    if not candidates:
        return None
    exact = [
        c for c in candidates if c.get('context') == context
        and (volatility_regime is None or c.get('volatility_regime') in (volatility_regime, 'ALL', None))
    ]
    ctx_only = [c for c in candidates if c.get('context') == context]
    matched = exact or (ctx_only if volatility_regime is None else [])
    return matched[0] if matched else None


def _resolve_edge_baseline(edge_baseline, family, status, direction, context, volatility_regime):
    if edge_baseline is None:
        return None
    row = None
    if callable(edge_baseline):
        for call in (
            lambda: edge_baseline(family, status, direction, context, volatility_regime=volatility_regime),
            lambda: edge_baseline(family, status, direction, context),
            lambda: edge_baseline(family=family, status=status, direction=direction, context=context),
        ):
            try:
                row = call()
                break
            except TypeError:
                continue
    elif isinstance(edge_baseline, Mapping):
        if edge_baseline.get('schema') == 'pa-lens/audit-edge-v1':
            edge_baseline = edge_baseline.get('conditional_edge')
            if not isinstance(edge_baseline, Mapping):
                return None
        if edge_baseline.get('schema') == 'pa-lens/conditional-edge-v1' or 'groups' in edge_baseline:
            try:
                from . import audit as _audit
                lookup = getattr(_audit, 'lookup_edge_baseline', None)
                if callable(lookup):
                    row = lookup(edge_baseline, family, status, direction, context, volatility_regime=volatility_regime)
            except (ImportError, TypeError):
                row = None
        if row is None:
            key_candidates = (
                (family, status, direction, context, volatility_regime),
                (family, status, direction, context),
                (family, status, direction),
                f'{family}|{status}|{direction}|{context}|{volatility_regime}',
                f'{family}:{status}:{direction}:{context}:{volatility_regime}',
                f'{family}:{status}:{direction}:{context}',
                f'{family}|{status}|{direction}|{context}',
                f'{family}:{status}:{direction}',
                f'{family}|{status}|{direction}',
            )
            for container_key in ('buckets', 'cells', 'groups', 'context_aggregates', 'rows', 'matrix'):
                container = edge_baseline.get(container_key)
                if isinstance(container, Sequence) and not isinstance(container, (str, bytes)):
                    row = _match_baseline_rows(container, family, status, direction, context, volatility_regime)
                elif isinstance(container, Mapping):
                    for key in key_candidates:
                        if key in container and isinstance(container[key], Mapping):
                            row = container[key]
                            break
                    if row is None:
                        row = _match_baseline_rows(container.values(), family, status, direction, context, volatility_regime)
                if row is not None:
                    break
            if row is None:
                for key in key_candidates:
                    if key in edge_baseline and isinstance(edge_baseline[key], Mapping):
                        row = edge_baseline[key]
                        break
            if row is None and ('n' in edge_baseline or 'mfe_atr_p50' in edge_baseline or 'evidence_role' in edge_baseline):
                row = edge_baseline
    if not isinstance(row, Mapping):
        return None
    copied = copy.deepcopy(dict(row))
    copied['probability'] = None
    copied.setdefault('evidence_role', 'in_sample_posthoc_baseline_not_live_probability')
    return copied


def _find_blocking_levels(direction, entry_ref, target, risk, key_levels, htf_levels):
    if direction not in ('long', 'short') or entry_ref is None or target is None:
        return [], None, False
    eps = 1e-9
    scanned = []
    seen = set()
    for lvl in [*key_levels, *htf_levels]:
        if lvl.get('source') == 'structure':
            continue
        price = _finite(lvl.get('price'))
        if price is None:
            continue
        sig = (lvl.get('label'), round(price, 4))
        if sig in seen:
            continue
        seen.add(sig)
        if direction == 'long' and entry_ref + eps < price < target - eps:
            dist = price - entry_ref
            scanned.append((price, dist, lvl))
        elif direction == 'short' and target + eps < price < entry_ref - eps:
            dist = entry_ref - price
            scanned.append((price, dist, lvl))
    if not scanned:
        return [], None, False
    scanned.sort(key=lambda item: item[1])
    blockers = []
    for price, dist, lvl in scanned:
        hr = round(dist / risk, 3) if risk is not None and risk > 0 else None
        blockers.append({
            'kind': lvl.get('kind'),
            'label': lvl.get('label'),
            'price': price,
            'source': lvl.get('source'),
            'distance_from_entry': round(dist, 6),
            'headroom_r': hr,
        })
    first_hr = blockers[0]['headroom_r']
    return blockers, first_hr, bool(first_hr is not None and first_hr < 1.0)


def _evaluate_live_setups(
    live_setups, bars, times, key_levels,
    quote_telemetry, htf_alignment, edge_baseline, context, volatility_regime, tick,
):
    bar_by_time = {times[i]: bars[i] for i in range(len(bars))} if bars else {}
    latest_close = _finite(bars[-1]['close']) if bars else None
    quote_row = _extract_symbol_quote(quote_telemetry, bars)
    htf_levels = htf_alignment.get('htf_levels_near_price', ()) if htf_alignment else ()
    htf_dir = htf_alignment.get('_htf_dir', 'neutral') if htf_alignment else 'neutral'
    evaluated = []

    for setup in live_setups:
        levels = setup['levels']
        direction = setup.get('direction', 'neutral')
        raw_plan = setup.pop('_plan')
        trigger, stop, target = plan = tuple(_finite(value) for value in raw_plan)
        early = setup.get('early_entry_scenario')

        raw_scenario = raw_plan
        scenario = plan
        early_rr = None
        if isinstance(early, Mapping):
            early_target = next((early[key] for key in ('target_mm', 'target_neckline', 'target')
                                 if early.get(key) is not None), None)
            raw_early = (early.get('trigger'), early.get('stop'), early_target)
            early_scenario = tuple(_finite(value) for value in raw_early)
            if setup['status'] == 'candidate' and all(value is None for value in raw_plan):
                raw_scenario = raw_early
                scenario = early_scenario
            early_rr = _finite(early.get('rr_mm'))
            if early_rr is None:
                early_rr = _finite(early.get('rr_neckline'))
            if early_rr is None:
                early_rr = _finite(early.get('rr'))
            if early_rr is None:
                early_rr = _compute_rr(direction, *early_scenario)
            else:
                early_rr = round(early_rr, 3)

        planned_rr = _compute_rr(direction, trigger, stop, target)
        if planned_rr is None and setup.get('ex_ante_rr') is not None:
            planned_rr = round(setup['ex_ante_rr'], 3)
        current_close_rr = _compute_rr(direction, latest_close, stop, target)

        b_stop = _finite(setup.get('breakout_bar_stop'))
        if b_stop is None and setup.get('status') == 'confirmed' and direction in ('long', 'short'):
            obs_bar = bar_by_time.get(parse_time(setup['observed_at']))
            if obs_bar is not None:
                b_stop = obs_bar['low'] - tick if direction == 'long' else obs_bar['high'] + tick
        breakout_bar_rr = _finite(setup.get('breakout_bar_rr'))
        if breakout_bar_rr is None:
            breakout_bar_rr = _compute_rr(direction, trigger if trigger is not None else latest_close, b_stop, target)
        else:
            breakout_bar_rr = round(breakout_bar_rr, 3)

        geometry_reason = None
        if any(raw is not None and price is None for raw, price in zip(raw_scenario, scenario)):
            geometry_reason = 'invalid_geometry'
        elif None in scenario:
            geometry_reason = 'missing_levels'
        elif not valid_setup_geometry(direction, *scenario):
            geometry_reason = 'invalid_geometry'

        entry_ref, eval_stop, eval_target = scenario if geometry_reason is None else (None, None, None)
        risk = abs(entry_ref - eval_stop) if geometry_reason is None else None
        blocking_levels, headroom_r, path_blocked = _find_blocking_levels(
            direction, entry_ref, eval_target, risk, key_levels, htf_levels,
        )

        quote_feasibility = None
        if quote_row is not None:
            spread = _finite(quote_row.get('spread'))
            spread_bps = _finite(quote_row.get('spread_bps'))
            if spread is not None and spread_bps is not None:
                target_dist = (
                    abs(eval_target - entry_ref)
                    if eval_target is not None and entry_ref is not None and abs(eval_target - entry_ref) > 0
                    else None
                )
                ratio = round(spread / target_dist, 4) if target_dist else None
                cost_warning = bool(ratio is not None and ratio > 0.15)
                quote_feasibility = {
                    'bid': _finite(quote_row.get('bid')),
                    'ask': _finite(quote_row.get('ask')),
                    'mid': _finite(quote_row.get('mid')),
                    'spread': spread,
                    'spread_bps': spread_bps,
                    'target_distance': round(target_dist, 6) if target_dist is not None else None,
                    'spread_to_target_ratio': ratio,
                    'cost_warning': cost_warning,
                }

        empirical = _resolve_edge_baseline(
            edge_baseline, setup['family'], setup['status'], direction,
            setup.get('context', context), setup.get('volatility_regime', volatility_regime),
        )
        rr_warning = setup.get('rr_warning')
        if rr_warning is None and planned_rr is not None and planned_rr < 1.0:
            rr_warning = 'NEGATIVE_EX_ANTE_RR'

        if htf_alignment is None or htf_alignment.get('alignment') == 'UNAVAILABLE':
            setup_htf = 'UNAVAILABLE'
        elif htf_dir == 'neutral' or direction not in ('long', 'short'):
            setup_htf = 'NEUTRAL_HTF'
        else:
            setup_dir = 'bull' if direction == 'long' else 'bear'
            setup_htf = 'ALIGNED' if setup_dir == htf_dir else 'COUNTER_HTF'

        eval_fields = {
            'geometry_reason': geometry_reason,
            'scenario_levels': dict(zip(_TRADE_LEVELS, scenario)) if geometry_reason is None else None,
            'planned_rr': planned_rr,
            'current_close_rr': current_close_rr,
            'early_rr': early_rr,
            'breakout_bar_rr': breakout_bar_rr,
            'breakout_bar_stop': round(b_stop, 6) if b_stop is not None else None,
            'rr_warning': rr_warning,
            'blocking_levels': blocking_levels,
            'headroom_r': headroom_r,
            'path_blocked': path_blocked,
            'quote_feasibility': quote_feasibility,
            'empirical_baseline': empirical,
            'htf_alignment': setup_htf,
            'probability': None,
        }
        setup.update(copy.deepcopy(eval_fields))
        evaluated.append({
            'id': setup['id'],
            'family': setup['family'],
            'status': setup['status'],
            'direction': direction,
            'stage': setup.get('stage'),
            'observed_at': setup['observed_at'],
            'levels': copy.deepcopy(levels),
            **({'early_entry_scenario': copy.deepcopy(dict(early))} if isinstance(early, Mapping) else {}),
            **eval_fields,
        })
    return evaluated


def _order_environment(context, market_cycle, efficiency, segment_events, live_setups):
    if context == 'warmup':
        return 'AVOID_CHOP'
    phase = market_cycle.get('phase')
    latest_chop_idx = -1
    latest_breakout_idx = -1
    latest_env = None
    for idx, ev in enumerate(segment_events):
        fam = ev.get('family')
        if fam in ('barbwire', 'tight_trading_range'):
            latest_chop_idx = idx
        elif fam in ('range_breakout', 'breakout_observation', 'tight_channel') and ev.get('status') == 'confirmed':
            latest_breakout_idx = idx
        if ev.get('order_environment') in ('STOP_ORDER_FAVORED', 'LIMIT_BLSH_FAVORED', 'AVOID_CHOP'):
            latest_env = ev['order_environment']
    if latest_chop_idx > latest_breakout_idx and latest_chop_idx >= max(0, len(segment_events) - 8):
        if phase in (None, 'tight_range', 'range_or_transition') or any(
            ev.get('family') == 'barbwire' for ev in segment_events[latest_chop_idx:]
        ):
            return 'AVOID_CHOP'
    if phase == 'tight_range':
        return 'AVOID_CHOP'
    if latest_env is not None:
        return latest_env
    if any(
        s['family'] in ('tight_channel', 'range_breakout', 'breakout_observation') and s['status'] == 'confirmed'
        for s in live_setups
    ):
        return 'STOP_ORDER_FAVORED'
    mc_env = market_cycle.get('order_environment')
    if mc_env in ('STOP_ORDER_FAVORED', 'LIMIT_BLSH_FAVORED', 'AVOID_CHOP'):
        return mc_env
    if context in ('trend_up', 'trend_down') or phase in ('strong_trend_up', 'strong_trend_down'):
        return 'STOP_ORDER_FAVORED'
    if context == 'range_or_transition' and efficiency < 0.2 and market_cycle.get('volatility_regime') == 'COMPRESSED':
        return 'AVOID_CHOP'
    return 'LIMIT_BLSH_FAVORED'


def _market_cycle_read(bars, segment, engine_state, efficiency):
    context = engine_state.get('context', 'warmup')
    market_cycle = copy.deepcopy(engine_state.get('market_cycle') or {})
    local_ind = engine_state.get('local_indicators') or {}

    def _from_ind(key):
        val = local_ind.get(key)
        if isinstance(val, Mapping):
            return val.get('value')
        return val

    range_loc = _finite(market_cycle.get('range_location_pct'))
    if range_loc is None:
        range_loc = _finite(_from_ind('range_location_pct'))
    if range_loc is None and segment:
        win = segment[-20:]
        hi20 = max(b['high'] for b in win)
        lo20 = min(b['low'] for b in win)
        span20 = hi20 - lo20
        range_loc = round(max(0.0, min(1.0, (bars[-1]['close'] - lo20) / span20)), 4) if span20 > 0 else 0.5

    vol_regime = market_cycle.get('volatility_regime') or _from_ind('volatility_regime')

    rvol_20 = _finite(market_cycle.get('rvol_20'))
    if rvol_20 is None:
        rvol_20 = _finite(_from_ind('rvol_20'))
    if rvol_20 is None and len(segment) >= 20:
        vols = [_finite(b.get('volume')) for b in segment[-20:]]
        if all(v is not None for v in vols):
            avg_v = sum(vols) / len(vols)
            if avg_v > 0:
                rvol_20 = round(vols[-1] / avg_v, 3)

    gap_atr = _finite(market_cycle.get('overnight_gap_atr'))
    range_zone = market_cycle.get('range_zone')
    if range_zone is None and range_loc is not None:
        range_zone = 'top_third' if range_loc >= 2.0 / 3.0 else 'bottom_third' if range_loc <= 1.0 / 3.0 else 'middle_third'

    return {
        'context': context,
        'phase': market_cycle.get('phase', context),
        'efficiency_20': round(efficiency, 4),
        'market_cycle': market_cycle,
        'range_location_pct': range_loc,
        'range_zone': range_zone,
        'volatility_regime': vol_regime,
        'rvol_20': rvol_20,
        'overnight_gap_atr': gap_atr,
    }


def _build_decision_brief(
    bars, engine_state, market_cycle_read, htf_alignment, order_environment,
    live_setups, setups_evaluated, segment_events, quote_telemetry, stream_readiness,
):
    context = market_cycle_read['context']
    range_loc = market_cycle_read['range_location_pct']
    range_zone = market_cycle_read['range_zone']
    vol_regime = market_cycle_read['volatility_regime']
    rvol_20 = market_cycle_read['rvol_20']
    gap_atr = market_cycle_read['overnight_gap_atr']

    pro_reasons, con_reasons, playbook = [], [], []
    readiness_limited = stream_readiness is not None and stream_readiness != _READY
    if readiness_limited:
        con_reasons.append(f'Stream readiness is {stream_readiness}. Candidate watch requires READY_FOR_RESEARCH.')
    disappointment_seen = any(
        ev.get('family') == 'disappointment_follow_through'
        or (ev.get('family') == 'breakout_follow_through' and ev.get('anchors', {}).get('quality') == 'weak')
        or ev.get('disappointment')
        for ev in segment_events[-5:]
    )

    if context in ('trend_up', 'trend_down'):
        pro_reasons.append(f"LTF context is directional ({context}, eff={market_cycle_read['efficiency_20']:.2f}).")
    elif context == 'warmup':
        con_reasons.append('Stream is still in warmup; insufficient bars for reliable structure context.')
    else:
        con_reasons.append(f"LTF context is {context}; breakouts fail more often than trend follow-through.")

    if order_environment == 'AVOID_CHOP':
        con_reasons.append('Order environment is AVOID_CHOP (tight range/barbwire/warmup friction).')
    elif order_environment == 'STOP_ORDER_FAVORED':
        pro_reasons.append('Order environment favors with-trend stop orders on pullbacks/breakouts.')
    else:
        pro_reasons.append('Order environment favors limit BLSH at range extremes rather than mid-range stop chasing.')
        if range_zone == 'middle_third':
            con_reasons.append('Price sits in middle third of recent 20-bar range (poor swing location).')

    if rvol_20 is not None:
        if rvol_20 >= 1.2:
            pro_reasons.append(f'Relative volume confirms participation (RVOL20={rvol_20:.2f}).')
        elif rvol_20 < 0.8:
            con_reasons.append(f'Below-average participation (RVOL20={rvol_20:.2f}); breakout follow-through risk.')

    if vol_regime == 'COMPRESSED':
        con_reasons.append('Volatility regime is COMPRESSED; watch for chop before range expansion.')
    elif vol_regime == 'HIGH_VOLATILITY':
        con_reasons.append('Volatility regime is HIGH_VOLATILITY; wider stops reduce ex-ante R:R.')

    if gap_atr is not None and abs(gap_atr) >= 1.0:
        con_reasons.append(f'Large overnight gap ({gap_atr:+.2f} ATR) increases early-session range uncertainty.')

    if htf_alignment is not None:
        align = htf_alignment.get('alignment')
        htf_tf = htf_alignment.get('htf_timeframe')
        htf_ctx = htf_alignment.get('htf_context')
        if align == 'ALIGNED':
            pro_reasons.append(f'HTF ({htf_tf} {htf_ctx}) aligns with local direction.')
        elif align == 'COUNTER_HTF':
            con_reasons.append(f'Setup leans COUNTER_HTF against {htf_tf} {htf_ctx}.')
        elif align == 'NEUTRAL_HTF':
            con_reasons.append(f'HTF ({htf_tf} {htf_ctx}) is neutral/range; expect two-sided magnets.')
        else:
            limitation = htf_alignment.get('htf_unavailable_reason')
            detail = f' ({limitation})' if limitation is not None else ''
            con_reasons.append(f'HTF ({htf_tf}) alignment is UNAVAILABLE{detail}.')

    if engine_state.get('data_quality') == 'DATA_QUALITY_UNKNOWN':
        con_reasons.append('Data quality is DATA_QUALITY_UNKNOWN (omitted/unverified source markers).')

    viable_setups = 0
    for raw_setup, ev_setup in zip(live_setups, setups_evaluated):
        for item in raw_setup.get('pro_evidence', ()):
            if item not in pro_reasons:
                pro_reasons.append(item)
        for item in raw_setup.get('con_evidence', ()):
            if item not in con_reasons:
                con_reasons.append(item)

        label = f"{ev_setup['family']} ({ev_setup['status']}/{ev_setup['direction']})"
        p_rr = ev_setup['planned_rr']
        e_rr = ev_setup['early_rr']
        bb_rr = ev_setup['breakout_bar_rr']
        blocked = ev_setup['path_blocked']
        qf = ev_setup['quote_feasibility']
        cost_warn = bool(qf and qf.get('cost_warning'))

        geometry_reason = ev_setup['geometry_reason']
        if geometry_reason == 'invalid_geometry':
            con_reasons.append(f'{label} has invalid_geometry. Executable levels require positive prices in directional order.')
            continue
        if geometry_reason == 'missing_levels':
            con_reasons.append(f'{label} lacks a complete trigger, stop and target.')
            continue

        if p_rr is not None:
            if p_rr >= 1.5:
                pro_reasons.append(f'{label} offers favorable planned_rr={p_rr:.2f}.')
            elif p_rr >= 1.0:
                pro_reasons.append(f'{label} clears 1.0R planned_rr={p_rr:.2f}.')
            else:
                con_reasons.append(f'{label} has negative/poor ex-ante planned_rr={p_rr:.2f} (<1.0R).')
                if bb_rr is not None and bb_rr >= 1.0:
                    pro_reasons.append(f'{label} improves to breakout_bar_rr={bb_rr:.2f} with tighter breakout-bar stop.')
        elif e_rr is not None:
            if e_rr >= 1.0:
                pro_reasons.append(f'{label} candidate has early_rr={e_rr:.2f} ahead of neckline break.')
            else:
                con_reasons.append(f'{label} early_rr={e_rr:.2f} is below 1.0R.')

        if blocked:
            first_b = ev_setup['blocking_levels'][0]
            con_reasons.append(
                f"{label} path blocked by {first_b['label']} @ {first_b['price']:.4g} "
                f"(headroom={ev_setup['headroom_r']:.2f}R < 1.0R)."
            )
        elif ev_setup.get('levels', {}).get('target') is not None:
            pro_reasons.append(f'{label} has unobstructed path to target.')

        if cost_warn:
            con_reasons.append(
                f"{label} quote spread ({qf['spread_bps']:.1f} bps) exceeds 15% of target distance "
                f"({qf['spread_to_target_ratio']:.1%})."
            )
        elif qf is not None:
            pro_reasons.append(f"Quote spread {qf['spread_bps']:.1f} bps is within target budget.")

        eb = ev_setup.get('empirical_baseline')
        if eb is not None:
            n = eb.get('n', 0)
            resolved = eb.get('trigger_path_resolved_n')
            if resolved is not None:
                rate = _finite(eb.get('triggered_target_before_stop_rate'))
                conditioning = f'{resolved} resolved post-trigger paths'
                if rate is not None:
                    conditioning += f', target before stop among those paths={rate:.1%}'
            else:
                rate = _finite(eb.get('target_before_stop_rate'))
                conditioning = f'legacy barrier rate={rate:.1%}' if rate is not None else 'legacy baseline'
            detail = f'n={n}, {conditioning}, probability=None'
            small_sample = eb.get('low_sample_warning') or eb.get('trigger_path_low_sample_warning') or resolved == 0
            if small_sample:
                con_reasons.append(f'In-sample post-hoc baseline has a small sample ({detail}).')
            else:
                pro_reasons.append(f'In-sample post-hoc baseline ({detail}).')

        scenario = ev_setup['scenario_levels']
        if scenario is not None and not blocked and not cost_warn and ev_setup['htf_alignment'] != 'COUNTER_HTF':
            scenario_rr = _compute_rr(ev_setup['direction'], scenario['trigger'], scenario['stop'], scenario['target'])
            if scenario_rr is not None and scenario_rr >= 1.0:
                viable_setups += 1

    if not setups_evaluated:
        quote_row = _extract_symbol_quote(quote_telemetry, bars)
        if quote_row is not None and _finite(quote_row.get('spread_bps')) is not None:
            sbps = _finite(quote_row.get('spread_bps'))
            if sbps >= 50.0:
                con_reasons.append(f'Observed quote spread is wide ({sbps:.1f} bps).')
            else:
                pro_reasons.append(f'Observed quote spread is tight ({sbps:.1f} bps).')

    if disappointment_seen:
        con_reasons.append('Recent breakout showed weak follow-through / disappointment risk.')

    # Concrete If-Then invalidation playbook
    primary = next((setup for setup in setups_evaluated if setup['geometry_reason'] is None), None)
    if primary is not None:
        p_levels = primary['scenario_levels']
        p_stop = p_levels['stop']
        p_bb_stop = primary['breakout_bar_stop']
        p_dir = primary['direction']
        cmp_word = 'at/below' if p_dir == 'long' else 'at/above'
        extra = ''
        if (valid_setup_geometry(p_dir, p_levels['trigger'], p_bb_stop, p_levels['target'])
                and abs(p_levels['trigger'] - p_bb_stop) < abs(p_levels['trigger'] - p_stop)):
            extra = f' (or tighter breakout-bar stop {p_bb_stop:.4g})'
        playbook.append(
            f"IF price trades {cmp_word} structural stop {p_stop:.4g}{extra}, "
            f"THEN {primary['family']} thesis is invalidated — stand aside."
        )
        if primary['path_blocked'] and primary['blocking_levels']:
            b0 = primary['blocking_levels'][0]
            playbook.append(
                f"IF price stalls or forms reversal tail at blocking level {b0['label']} ({b0['price']:.4g}), "
                "THEN avoid chasing with < 1.0R headroom or scalp exit."
            )
        playbook.append(
            "IF next 1-2 closed bars fail to follow through (weak close or reverse inside breakout/neckline), "
            "THEN treat as disappointment and tighten to breakeven/exit rather than holding for swing MM."
        )
        if primary['htf_alignment'] != 'UNAVAILABLE':
            htf_tf = htf_alignment.get('htf_timeframe')
            htf_ctx = htf_alignment.get('htf_context')
            if primary['htf_alignment'] == 'COUNTER_HTF':
                playbook.append(
                    f"IF setup is COUNTER_HTF vs {htf_tf} ({htf_ctx}), "
                    "THEN limit expectation to quick scalp and exit immediately if HTF trend resumes."
                )
            else:
                playbook.append(
                    f"IF HTF ({htf_tf}) shifts against setup direction or rejects an HTF level, "
                    "THEN downgrade stance to WAIT_NO_EDGE."
                )
    else:
        playbook.append(
            "IF no active setup has a valid trigger, stop and target, "
            "THEN remain OBSERVATION_ONLY until a clean trigger and >= 1.0R headroom appear."
        )

    if readiness_limited or context == 'warmup' or not setups_evaluated:
        stance = 'OBSERVATION_ONLY'
    elif order_environment == 'AVOID_CHOP' or viable_setups == 0:
        stance = 'WAIT_NO_EDGE'
    else:
        stance = 'CANDIDATE_WATCH'

    return {
        'stance': stance,
        'execution': 'disabled_research_copilot_only',
        'probability': None,
        'market_cycle_read': market_cycle_read,
        'htf_context': copy.deepcopy(htf_alignment) if htf_alignment is not None else None,
        'order_environment': order_environment,
        'setups_evaluated': setups_evaluated,
        'viable_setup_count': viable_setups,
        'pro_reasons': pro_reasons,
        'con_reasons': con_reasons,
        'invalidation_playbook': playbook,
    }


def summarize_stream(
    bars: Sequence[dict], events: Sequence[dict], engine_state: dict,
    native_interpretation: dict | None = None, *, focus_bars: int | None = None,
    target_parents: Mapping[str, dict] | None = None,
    htf_stream: Mapping | None = None,
    quote_telemetry: Mapping | None = None,
    edge_baseline: Mapping | None = None,
    stream_readiness: str | None = None,
) -> dict:
    """Summarize ordered bars and events at the latest bar close.

    Target parents map confirmation IDs to originating events that may have
    aged out of the retained bars or events. An explicit stream readiness
    status limits the decision brief to observation until ready for research.
    """
    bars = list(bars)
    times = [parse_time(bar['time']) for bar in bars]
    native = native_interpretation or {}
    bars_in_segment = engine_state.get('bars_in_segment', len(bars))
    segment_start = max(0, len(bars) - bars_in_segment)
    segment = bars[segment_start:]
    segment_times = times[segment_start:]
    focus_count = min(len(bars), max(0, focus_bars or 30))

    closes = [bar['close'] for bar in segment[-20:]]
    path = sum(abs(end - start) for start, end in zip(closes, closes[1:]))
    efficiency = abs(closes[-1] - closes[0]) / path if path else 0.0
    engine_atr = _finite(engine_state.get('local_indicators', {}).get('atr_engine', {}).get('value'))
    atr14 = native.get('atr14', {})
    native_atr = _finite(atr14.get('value')) if atr14.get('status') == _AVAILABLE else None
    reference_atr, atr_origin = None, None
    if native_atr is not None and native_atr > 0:
        reference_atr, atr_origin = native_atr, 'robinhood_native_atr14'
    elif engine_atr is not None and engine_atr > 0:
        reference_atr, atr_origin = engine_atr, 'local_engine_atr15'

    active = _active_structures(segment_times, events, focus_count, target_parents or {})
    htf_raw = _htf_alignment(bars, engine_state, htf_stream, reference_atr, active['live_setups'])
    htf_levels = htf_raw.get('htf_levels_near_price', ()) if htf_raw else ()
    key_levels = _key_levels(bars, times, segment, active['live_setups'], native, reference_atr, htf_levels=htf_levels)

    segment_events = []
    if segment_times:
        seg_start_dt, seg_end_dt = segment_times[0], segment_times[-1]
        for ev in events:
            obs_dt = parse_time(ev['observed_at'])
            if seg_start_dt <= obs_dt <= seg_end_dt:
                segment_events.append(ev)

    market_cycle_read = _market_cycle_read(bars, segment, engine_state, efficiency)
    tick = _finite(engine_state.get('config', {}).get('tick')) or 0.01
    setups_evaluated = _evaluate_live_setups(
        active['live_setups'], bars, times, key_levels,
        quote_telemetry, htf_raw, edge_baseline,
        market_cycle_read['context'], market_cycle_read['volatility_regime'], tick,
    )
    htf_alignment = None
    if htf_raw is not None:
        htf_alignment = {k: v for k, v in htf_raw.items() if k != '_htf_dir'}

    order_env = _order_environment(
        market_cycle_read['context'], market_cycle_read['market_cycle'],
        efficiency, segment_events, active['live_setups'],
    )
    decision_brief = _build_decision_brief(
        bars, engine_state, market_cycle_read, htf_alignment, order_env,
        active['live_setups'], setups_evaluated, segment_events, quote_telemetry, stream_readiness,
    )

    return {
        'regime': dict(context=engine_state.get('context', 'warmup'), efficiency_20=efficiency,
                       bars_total=engine_state.get('total_bars', len(bars)), bars_in_segment=bars_in_segment,
                       focus_window_bars=focus_count, engine_atr=engine_atr,
                       reference_atr=reference_atr, atr_origin=atr_origin),
        'native_summary': _native_summary(native),
        'active_structures': active,
        'key_levels': key_levels,
        'htf_alignment': htf_alignment,
        'decision_brief': decision_brief,
    }
