"""Non-trading, closed-bar observation audit and explicitly post-hoc path review.

No strategy, fill simulation, forecast score, or automatically invented ground
truth. All artifacts containing source bars are restricted to local_data/.
"""
import argparse
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import asdict
from datetime import timedelta
import hashlib
import json
import math
from pathlib import Path
from zoneinfo import ZoneInfo

from .timeframes import consecutive_daily
from .core import Engine, parse_time
from .replay import _validated, load_bars, run_replay
from .presentation import summarize_events

NY = ZoneInfo('America/New_York')
KNOWN_CASE = '2026-11-17'


def session_date(bar):
    return parse_time(bar.time).astimezone(NY).date().isoformat()


def calendar_sample(bars):
    """First observed session of every ISO week; selected without seeing events."""
    weeks = {}
    for b in bars:
        day = parse_time(b.time).astimezone(NY).date()
        week = day.isocalendar()[:2]
        weeks.setdefault(week, day.isoformat())
    return sorted(weeks.values())


def _is_finite_number(value):
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _contiguous_segment(bars, index, max_bars):
    current = bars[index]
    seg = [current]
    nxt = current
    for j in range(index - 1, max(-1, index - max_bars), -1):
        b = bars[j]
        if current.timeframe == 'D':
            if not consecutive_daily(parse_time(b.time), parse_time(nxt.time)):
                break
        elif session_date(b) != session_date(current):
            break
        elif parse_time(nxt.time) - parse_time(b.time) != timedelta(minutes=int(current.timeframe)):
            break
        seg.append(b)
        nxt = b
    seg.reverse()
    return seg


def _true_ranges(seg):
    return [
        max(b.high - b.low, abs(b.high - seg[i - 1].close), abs(b.low - seg[i - 1].close))
        if i else (b.high - b.low)
        for i, b in enumerate(seg)
    ]


def _causal_atr_at(bars, index):
    """Mean TR over up to 15 contiguous bars ending at index, floored at 0.01."""
    tr = _true_ranges(_contiguous_segment(bars, index, 15))
    return max(sum(tr) / len(tr), 0.01)


def _resolve_first_hit(future, eff_dir, trigger, stop, target):
    """Legacy barrier metric, which counts pre-trigger invalidation as a stop."""
    if eff_dir not in ('long', 'short'):
        return None, None
    sign = 1.0 if eff_dir == 'long' else -1.0
    stp, tgt = sign * stop, sign * target
    if stp >= tgt:
        return None, None
    trig = sign * trigger if trigger is not None else None
    triggered = trig is None
    for step, b in enumerate(future, 1):
        op = sign * b.open
        fav = b.high if eff_dir == 'long' else -b.low
        adv = b.low if eff_dir == 'long' else -b.high
        if not triggered:
            if op <= stp:
                return 'hit_stop_first', step
            if fav >= trig:
                triggered = True
            else:
                if adv <= stp:
                    return 'hit_stop_first', step
                continue
        if op <= stp:
            return 'hit_stop_first', step
        if op >= tgt:
            return 'hit_target_first', step
        if adv <= stp and fav >= tgt:
            return 'ambiguous_same_bar', step
        if adv <= stp:
            return 'hit_stop_first', step
        if fav >= tgt:
            return 'hit_target_first', step
    return 'neither', None


def _resolve_trigger_path(future, eff_dir, trigger, stop, target, censored):
    """Classify a directional trigger and barriers from contiguous closed bars.

    The open precedes the extrema. Before activation, an opening at or beyond
    target has no observable distance to target and is classified separately.
    An intrabar trigger and stop on the same bar leave their order unknown.
    Returned bar offsets are relative to the observation and start at one.
    """
    if trigger is None:
        return 'no_trigger', None, None
    if stop is None or target is None:
        return 'missing_barriers', None, None
    sign = 1 if eff_dir == 'long' else -1
    stp, trig, tgt = sign * stop, sign * trigger, sign * target
    if eff_dir is None or not stp < trig < tgt:
        return 'unreachable_geometry', None, None

    trigger_bar = None
    for step, bar in enumerate(future, 1):
        op = sign * bar.open
        favorable = bar.high if eff_dir == 'long' else -bar.low
        adverse = bar.low if eff_dir == 'long' else -bar.high

        if trigger_bar is None:
            if op <= stp:
                return 'invalidated_before_trigger', None, step
            if op >= tgt:
                return 'opened_beyond_target', step, step
            if op < trig:
                if favorable < trig:
                    if adverse <= stp:
                        return 'invalidated_before_trigger', None, step
                    continue
                if adverse <= stp:
                    return 'ambiguous_trigger_stop_order', None, step
            trigger_bar = step

        if op <= stp:
            return 'hit_stop_first', trigger_bar, step
        if op >= tgt:
            return 'hit_target_first', trigger_bar, step
        if adverse <= stp and favorable >= tgt:
            return 'ambiguous_same_bar', trigger_bar, step
        if adverse <= stp:
            return 'hit_stop_first', trigger_bar, step
        if favorable >= tgt:
            return 'hit_target_first', trigger_bar, step

    if trigger_bar is None:
        return ('censored_before_trigger' if censored else 'untriggered'), None, None
    return ('censored_after_trigger' if censored else 'triggered_unresolved'), trigger_bar, None


def future_path(bars, index, horizon, *, direction=None, trigger=None, stop=None, target=None):
    """Separate research diagnostic, never passed back to Engine.update()."""
    if isinstance(horizon, bool) or not isinstance(horizon, int) or horizon < 1:
        raise ValueError('horizon must be a positive integer')
    if not bars:
        raise ValueError('bars must not be empty')
    if index < 0:
        index += len(bars)
    if not 0 <= index < len(bars):
        raise IndexError('bar index out of range')
    for label, val in (('trigger', trigger), ('stop', stop), ('target', target)):
        if val is not None and not _is_finite_number(val):
            raise ValueError(f'{label} must be a finite number')
    current = bars[index]
    atr = _causal_atr_at(bars, index)
    future = []
    previous = current
    for b in bars[index + 1:index + 1 + horizon]:
        if current.timeframe=='D':
            if not consecutive_daily(parse_time(previous.time),parse_time(b.time)): break
        elif session_date(b) != session_date(current):
            break
        elif parse_time(b.time)-parse_time(previous.time) != timedelta(minutes=int(current.timeframe)):
            break
        future.append(b)
        previous = b
    ref_close = current.close
    max_high = max(b.high for b in future) if future else None
    min_low = min(b.low for b in future) if future else None
    end_close = future[-1].close if future else None
    up_exc_atr = (max_high - ref_close) / atr if future else None
    down_exc_atr = (ref_close - min_low) / atr if future else None
    end_ret_atr = (end_close - ref_close) / atr if future else None
    out = {
        'mode': 'posthoc_price_path_not_pattern_correctness_or_trade_return',
        'not_available_at_observation': True,
        'requested_bars': horizon, 'bars_observed': len(future),
        'censored': len(future) < horizon,
        'reference_close': ref_close,
        'atr_at_observation': atr,
        'end_time': future[-1].time if future else None,
        'end_close_change': end_close - ref_close if future else None,
        'maximum_high': max_high,
        'minimum_low': min_low,
        'up_excursion_atr': up_exc_atr,
        'down_excursion_atr': down_exc_atr,
        'end_return_atr': end_ret_atr,
        'note': '仅事后路径；不是胜率、盈亏、成交或形态真值。日线按连续交易日；分钟线不跨会话，缺数即截断。',
    }
    if direction in ('long', 'short'):
        if future:
            if direction == 'long':
                out['mfe_atr'] = max(0.0, up_exc_atr)
                out['mae_atr'] = max(0.0, down_exc_atr)
            else:
                out['mfe_atr'] = max(0.0, down_exc_atr)
                out['mae_atr'] = max(0.0, up_exc_atr)
        else:
            out['mfe_atr'] = None
            out['mae_atr'] = None
    eff_dir = direction if direction in ('long', 'short') else None
    if stop is not None and target is not None:
        if eff_dir is None:
            eff_dir = 'long' if target > stop else 'short' if target < stop else None
        outcome, resolution_bars = _resolve_first_hit(future, eff_dir, trigger, stop, target)
        if outcome is not None:
            out['first_hit_outcome'] = outcome
            out['bars_to_resolution'] = resolution_bars
    trigger_outcome, trigger_bar, trigger_resolution_bar = _resolve_trigger_path(
        future, eff_dir, trigger, stop, target, out['censored'],
    )
    out.update({
        'trigger_path_outcome': trigger_outcome,
        'bars_to_trigger': trigger_bar,
        'bars_to_trigger_path_resolution': trigger_resolution_bar,
    })
    return out


def _percentile(sorted_values, q):
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    pos = (len(sorted_values) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_values[lo])
    frac = pos - lo
    return float(sorted_values[lo] + frac * (sorted_values[hi] - sorted_values[lo]))


def _extract_volatility_regime(row, event):
    for container in (event, row, event.get('market_cycle') if isinstance(event.get('market_cycle'), Mapping) else None,
                      event.get('anchors') if isinstance(event.get('anchors'), Mapping) else None):
        if isinstance(container, Mapping):
            regime = container.get('volatility_regime')
            if isinstance(regime, str) and regime:
                return regime
    return 'unknown'


def _compute_group_stats(key_fields, records, min_samples):
    mfes = sorted(p['mfe_atr'] for _, p in records if _is_finite_number(p.get('mfe_atr')))
    maes = sorted(p['mae_atr'] for _, p in records if _is_finite_number(p.get('mae_atr')))
    ends = sorted(p['end_return_atr'] for _, p in records if _is_finite_number(p.get('end_return_atr')))
    outcomes = [p.get('first_hit_outcome') for _, p in records if p.get('first_hit_outcome') is not None]
    target_hits = sum(1 for o in outcomes if o == 'hit_target_first')
    stop_hits = sum(1 for o in outcomes if o == 'hit_stop_first')
    ambiguous_hits = sum(1 for o in outcomes if o == 'ambiguous_same_bar')
    unresolved = sum(1 for o in outcomes if o == 'neither')
    resolved = target_hits + stop_hits + ambiguous_hits
    n = len(records)
    trigger_path_counts = Counter(
        p['trigger_path_outcome'] for _, p in records
        if isinstance(p.get('trigger_path_outcome'), str) and p['trigger_path_outcome']
    )
    triggered_target_hits = trigger_path_counts['hit_target_first']
    trigger_path_resolved_n = triggered_target_hits + trigger_path_counts['hit_stop_first']
    return {
        **key_fields,
        'n': n,
        'n_observed': len(ends),
        'n_resolved': resolved,
        'n_target_first': target_hits,
        'n_stop_first': stop_hits,
        'n_ambiguous_same_bar': ambiguous_hits,
        'n_unresolved': unresolved,
        'mfe_atr_p25': _percentile(mfes, 0.25),
        'mfe_atr_p50': _percentile(mfes, 0.50),
        'mfe_atr_p75': _percentile(mfes, 0.75),
        'mae_atr_p25': _percentile(maes, 0.25),
        'mae_atr_p50': _percentile(maes, 0.50),
        'mae_atr_p75': _percentile(maes, 0.75),
        'end_return_atr_p50': _percentile(ends, 0.50),
        'target_before_stop_rate': (target_hits / resolved) if resolved > 0 else None,
        'trigger_path_counts': dict(sorted(trigger_path_counts.items())),
        'trigger_path_missing_n': n - sum(trigger_path_counts.values()),
        'trigger_path_resolved_n': trigger_path_resolved_n,
        'trigger_path_low_sample_warning': trigger_path_resolved_n < min_samples,
        'triggered_target_before_stop_rate': (
            triggered_target_hits / trigger_path_resolved_n if trigger_path_resolved_n else None
        ),
        'low_sample_warning': n < min_samples,
        'evidence_role': 'in_sample_posthoc_baseline_not_live_probability',
    }


def summarize_conditional_edge(tape, min_samples=10):
    """Aggregate empirical post-hoc ATR excursion and barrier stats by condition.

    The trigger-aware rate uses only unambiguous target and stop observations
    following activation. Rows without a trigger path outcome are counted as
    missing and contribute only to the legacy metrics.
    """
    if isinstance(min_samples, bool) or not isinstance(min_samples, int) or min_samples < 1:
        raise ValueError('min_samples must be a positive integer')
    rows = tape.get('events', []) if isinstance(tape, Mapping) else list(tape)
    grouped_5 = defaultdict(list)
    grouped_4 = defaultdict(list)
    total = 0
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError('tape records must be mappings')
        ev = row.get('event') if isinstance(row.get('event'), Mapping) else row
        path = row.get('posthoc_path') if isinstance(row.get('posthoc_path'), Mapping) else row
        family = ev.get('family') or 'unknown'
        status = ev.get('status') or 'unknown'
        direction = ev.get('direction') or 'neutral'
        context = ev.get('context') or 'unknown'
        vol_regime = _extract_volatility_regime(row, ev)
        pair = (ev, path)
        grouped_5[(family, status, direction, context, vol_regime)].append(pair)
        grouped_4[(family, status, direction, context)].append(pair)
        total += 1
    groups = [
        _compute_group_stats(
            {
                'family': k[0],
                'status': k[1],
                'direction': k[2],
                'context': k[3],
                'volatility_regime': k[4],
            },
            grouped_5[k],
            min_samples,
        )
        for k in sorted(grouped_5)
    ]
    context_aggregates = [
        _compute_group_stats(
            {
                'family': k[0],
                'status': k[1],
                'direction': k[2],
                'context': k[3],
                'volatility_regime': 'ALL',
            },
            grouped_4[k],
            min_samples,
        )
        for k in sorted(grouped_4)
    ]
    return {
        'schema': 'pa-lens/conditional-edge-v1',
        'evidence_role': 'in_sample_posthoc_baseline_not_live_probability',
        'probability': None,
        'min_samples': min_samples,
        'total_events': total,
        'group_count': len(groups),
        'groups': groups,
        'context_aggregates': context_aggregates,
    }


def lookup_edge_baseline(edge_summary, family, status, direction, context, *, volatility_regime=None):
    """Look up an empirical baseline dict from summarize_conditional_edge() output, or None."""
    if not edge_summary:
        return None
    ctx = context or 'unknown'
    dir_ = direction or 'neutral'
    if isinstance(edge_summary, Mapping):
        groups = edge_summary.get('groups', [])
        aggregates = edge_summary.get('context_aggregates', [])
    elif isinstance(edge_summary, list):
        groups = edge_summary
        aggregates = []
    else:
        return None
    matches = [
        g for g in groups
        if g.get('family') == family
        and g.get('status') == status
        and (g.get('direction') or 'neutral') == dir_
        and (g.get('context') or 'unknown') == ctx
    ]
    if volatility_regime is not None:
        for g in matches:
            if g.get('volatility_regime') == volatility_regime:
                return dict(g)
        return None
    if len(matches) == 1:
        return dict(matches[0])
    if len(matches) > 1:
        for agg in aggregates:
            if (agg.get('family') == family and agg.get('status') == status
                    and (agg.get('direction') or 'neutral') == dir_
                    and (agg.get('context') or 'unknown') == ctx):
                return dict(agg)
        return dict(max(matches, key=lambda g: g.get('n', 0)))
    return None


def _anchor_times(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, str) and (key.endswith('time') or key in ('start','end','confirmed_at','episode_start')):
                try:
                    yield parse_time(item).isoformat()
                except ValueError:
                    pass
            elif isinstance(item, (dict,list)):
                yield from _anchor_times(item)
    elif isinstance(value, list):
        for item in value:
            yield from _anchor_times(item)


def _fingerprint(events):
    return hashlib.sha256(json.dumps(events, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def audit_bars(bars, config=None, *, horizon=20, known_case_date=KNOWN_CASE):
    """Replay once, then attach historical evidence and independent future paths.

    Calendar sample consists of first session per ISO week plus known-case day.
    Prefix checks use 1,5,20,60,120 and final bar on each selected session. Each
    checkpoint is independently rebuilt from that session's first bar, consistent
    with Engine's session reset. The cross-session reset marker is excluded from
    this comparison, not from the exported event tape.
    """
    if isinstance(horizon, bool) or not isinstance(horizon, int) or horizon < 1:
        raise ValueError('horizon must be a positive integer')
    bars = _validated(bars)
    if not bars:
        raise ValueError('audit requires at least one bar')
    replay = run_replay(bars, config)
    events = replay['events']
    index = {b.time: i for i,b in enumerate(bars)}
    by_day = defaultdict(list)
    events_day = defaultdict(list)
    for b in bars:
        by_day[session_date(b)].append(b)
    for e in events:
        events_day[session_date(bars[index[e['observed_at']]])].append(e)
    selected = calendar_sample(bars)
    if known_case_date in by_day and known_case_date not in selected:
        selected.append(known_case_date)
        selected.sort()
    daily = bars[0].timeframe=='D'
    checks = []
    for day in selected:
        if daily:
            session_bars=bars
            counts=[index[by_day[day][0].time]+1]
            reference=events
        else:
            session_bars=by_day[day]
            counts=sorted({min(n,len(session_bars)) for n in (1,5,20,60,120,len(session_bars))})
            reference=events_day[day]
        for count in counts:
            rebuilt=run_replay(session_bars[:count],config)['events']
            expected=[e for e in reference if e['observed_at']<=session_bars[count-1].time and e['family']!='session_reset']
            checks.append({'session':day,'bars':count,'until':session_bars[count-1].time,
                           'passed':rebuilt==expected,'rebuilt_sha256':_fingerprint(rebuilt),
                           'full_prefix_sha256':_fingerprint(expected)})
    tape = []
    for e in events:
        i = index[e['observed_at']]
        times = set(_anchor_times(e.get('anchors', {})))
        times.update(b.time for b in bars[max(0,i-4):i+1] if daily or session_date(b)==session_date(bars[i]))
        evidence = [asdict(bars[index[t]]) for t in sorted(times) if t in index and index[t] <= i]
        vol_regime = e['volatility_regime']
        tape.append({'event':e, 'observed_bar':asdict(bars[i]), 'evidence_bars':evidence,
                     'volatility_regime':vol_regime,
                     'evidence_note':'最近最多5根及可解析的历史锚点；完整窗口请按源行情复核，不是完整图表证明。',
                     'posthoc_path':future_path(bars,i,horizon,direction=e.get('direction'),trigger=e.get('trigger'),stop=e.get('stop'),target=e.get('target')),
                     'known_case_not_blind':session_date(bars[i])==known_case_date})
    annotations = []
    for day in selected:
        for e in events_day[day]:
            annotations.append({'kind':'emitted_event','session':day,'observed_at':e['observed_at'],
                                'event_id':e['id'],'family':e['family'],'review_label':None,
                                'reviewer':None,'notes':None,'missed_patterns':[],
                                'known_case_not_blind':day==known_case_date})
        for i in range(0,len(by_day[day]),60):
            window=by_day[day][i:i+60]
            annotations.append({'kind':'fixed_time_window','session':day,'start':window[0].time,
                                'end':window[-1].time,'event_id':None,'family':None,'review_label':None,
                                'reviewer':None,'notes':None,'missed_patterns':[],
                                'known_case_not_blind':day==known_case_date})
    display = summarize_events(events, min_priority=3, cooldown_minutes=15)
    display_counts = dict.fromkeys(by_day, 0)
    for group in display['groups']:
        day = parse_time(group['observed_at']).astimezone(NY).date().isoformat()
        display_counts[day] += 1
    observed_hours = None if bars[0].timeframe=="D" else sum(int(b.timeframe) for b in bars)/60
    display_summary = {
        'stats':display['stats'], 'config':display['config'],
        'presentation_version':display['presentation_version'],
        'groups_by_session':display_counts,
        'groups_per_session':display['stats']['displayed_groups']/len(by_day),
        'groups_per_hour':display['stats']['displayed_groups']/observed_hours if observed_hours else None,
        'observed_hours':observed_hours,
        'denominator_note':'Daily OHLCV does not measure observed hours.' if observed_hours is None else '观测bar数量×各bar周期，不含隔夜、缺失时段；不是墙钟覆盖时长。',
        'interpretation':'展示优先级与冷却仅降噪，不是置信度、准确率或交易建议；原始事件全部保留。',
    }
    package = Path(__file__).resolve().parent
    code_digest = hashlib.sha256()
    code_files = sorted(package.glob('*.py'))
    for source_file in code_files:
        code_digest.update(source_file.name.encode()+b'\0'+source_file.read_bytes()+b'\0')
    knowledge_file = package.parent/'knowledge'/'concepts.json'
    summary = dict(replay['summary'])
    summary.update({
        'mode':'observation_audit_no_trading_policy', 'schema':'pa-lens/audit-v1',
        'observer_code_sha256':code_digest.hexdigest(),
        'observer_code_files':[p.name for p in code_files],
        'knowledge_sha256':hashlib.sha256(knowledge_file.read_bytes()).hexdigest(),
        'known_case_date':known_case_date,'known_case_present':known_case_date in by_day,
        'known_case_note':'11/17已被观察，仅为已知案例，不是盲测。',
        'selection_rule':'first_observed_session_per_ISO_week_plus_known_case_no_event_or_return_selection',
        'sample_sessions':selected, 'sample_bars':sum(len(by_day[d]) for d in selected),
        'sample_events':sum(len(events_day[d]) for d in selected),
        'annotation_rows':len(annotations),'completed_human_labels':0,
        'precision':None,'recall':None,'insight_accuracy':None,
        'accuracy_note':'待独立人工标注；事件数量、因果一致性和后续涨跌都不是准确率。固定时间窗用于审查漏报。',
        'future_horizon_bars':horizon,
        'prefix_consistency':{'passed':all(c['passed'] for c in checks),'checks':len(checks),'details':checks},
        'event_count':len(events),
        'display_projection':display_summary,
        'sessions':len(by_day),
        'daily_events':{d:dict(Counter(e['family']+':'+e['status'] for e in es)) for d,es in events_day.items()},
        'limitations':['形态阈值为工程近似；语境或候选不等于方向预测。','仅已提供行情；不宣称完整市场时段或已核验复权。',
                       '样本内来源和已知案例有选择偏差；没有独立人工真值。','路径指标不含交易执行，也不构成投资建议。'],
    })
    return {'summary':summary,'events':tape,'annotations':annotations,
            'display_examples':display['groups'][:10]}


def write_audit(result, out):
    """Never accidentally export licensed raw bars into tracked/public locations."""
    root = Path(__file__).resolve().parents[1]/'local_data'
    out = Path(out).resolve()
    if not out.is_relative_to(root.resolve()) or out == root.resolve():
        raise ValueError('audit output must be a subdirectory of repository local_data/')
    out.mkdir(parents=True, exist_ok=True)
    (out/'summary.json').write_text(json.dumps(result['summary'],ensure_ascii=False,indent=2)+'\n')
    for key in ('events','annotations','display_examples'):
        (out/(key+'.jsonl')).write_text(''.join(json.dumps(row,ensure_ascii=False,sort_keys=True)+'\n' for row in result[key]))
    (out/'README.txt').write_text('LOCAL ONLY: includes third-party OHLCV evidence. Do not commit or redistribute without data rights.\n'
        'events.jsonl: causal events plus separate posthoc future paths.\n'
        'annotations.jsonl: blank human labels, including fixed time windows to detect omissions.\n'
        'No prediction accuracy, trading performance or verified human ground truth is claimed.\n')


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('input',type=Path)
    p.add_argument('--out',type=Path,required=True)
    p.add_argument('--open-time-minutes',type=int)
    p.add_argument('--session',help='Optional NY session YYYY-MM-DD; warmup from that session only')
    p.add_argument('--horizon',type=int,default=20)
    args=p.parse_args(argv)
    bars=load_bars(args.input,open_time_minutes=args.open_time_minutes)
    if args.session:
        bars=[b for b in bars if session_date(b)==args.session]
    result=audit_bars(bars,horizon=args.horizon)
    result['summary']['input_file_sha256']=hashlib.sha256(args.input.read_bytes()).hexdigest()
    write_audit(result,args.out)
    print(json.dumps({'bars':len(bars),'events':result['summary']['event_count'],
                      'sample_sessions':result['summary']['sample_sessions'],
                      'prefix_checks_passed':result['summary']['prefix_consistency']['passed'],
                      'accuracy':None},ensure_ascii=False))


if __name__=='__main__':
    main()
