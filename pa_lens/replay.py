"""Causal replay and explicitly hypothetical, long-only OHLC execution estimates.

This is not a broker, fill simulator with tick precision, or profitability claim.
All event and bar timestamps denote availability / interval close, not exact fills.
"""
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
import csv
import hashlib
import json
import math
from pathlib import Path
from threading import RLock
from zoneinfo import ZoneInfo

from .context_summary import summarize_stream
from .core import Bar, Config, Engine, parse_time
from .timeframes import daily_close, regular_session_bounds

NY = ZoneInfo('America/New_York')


def _utc_now():
    return datetime.now(timezone.utc)


def _validated(bars):
    """Validate one stream in input order and remove identical adjacent duplicates."""
    out = []
    for b in bars:
        if not isinstance(b, Bar):
            raise ValueError('expected Bar objects')
        if out:
            prev = out[-1]
            if (b.symbol, b.timeframe, b.source) != (prev.symbol, prev.timeframe, prev.source):
                raise ValueError('mixed bar streams')
            if parse_time(b.time) < parse_time(prev.time):
                raise ValueError('out-of-order bars; input is not silently sorted')
            if b.time == prev.time:
                if b == prev:
                    continue
                raise ValueError('conflicting revision; choose an explicit data version')
        out.append(b)
    return out


def load_bars(path, *, open_time_minutes=None):
    """Read canonical JSONL or CSV. `time` is UTC/aware bar CLOSE, not open time."""
    if open_time_minutes is not None and (isinstance(open_time_minutes,bool) or not isinstance(open_time_minutes,int) or not 1 <= open_time_minutes <= 240):
        raise ValueError('open_time_minutes must be integer 1..240')
    def normalize(row):
        if not isinstance(row,dict):raise ValueError('bar must be an object')
        if 'timestamp' in row and 'time' not in row:
            if open_time_minutes is None:
                raise ValueError('timestamp requires explicit open_time_minutes adapter')
            row=dict(row)
            row['time']=(parse_time(row['timestamp'])+timedelta(minutes=open_time_minutes)).isoformat()
            row['timeframe']=str(open_time_minutes)
            row['source']=':'.join(str(row.get(k,'unknown')) for k in ('source','feed','adjustment'))
        return Bar.from_dict(row)
    path = Path(path)
    records = []
    if path.suffix.lower() == '.csv':
        with path.open(newline='', encoding='utf-8-sig') as f:
            for rownum, row in enumerate(csv.DictReader(f), 2):
                try:
                    for field in ('open','high','low','close','volume'):
                        if field in row and row[field] != '':
                            row[field] = float(row[field])
                        elif field == 'volume':
                            row.pop(field, None)
                    if 'final' in row:
                        if row['final'].lower() not in ('true','1'):
                            raise ValueError('nonfinal CSV bar')
                        row['final'] = True
                    records.append(normalize(row))
                except (ValueError, TypeError, KeyError) as ex:
                    raise ValueError(f'CSV row {rownum}: {ex}') from ex
    else:
        with path.open(encoding='utf-8') as f:
            for rownum, line in enumerate(f, 1):
                if not line.strip():
                    continue
                try:
                    records.append(normalize(json.loads(line)))
                except (ValueError, TypeError, KeyError) as ex:
                    raise ValueError(f'JSONL line {rownum}: {ex}') from ex
    return _validated(records)


def run_replay(bars, config=None):
    """Feed completed bars sequentially; no look-ahead or future parameter fitting."""
    bars = _validated(bars)
    engine = Engine(config)
    events = []
    daily = defaultdict(int)
    digest = hashlib.sha256()
    for b in bars:
        events.extend(engine.update(b))
        daily[parse_time(b.time).astimezone(NY).date().isoformat()] += 1
        digest.update((json.dumps(asdict(b),sort_keys=True)+'\n').encode())
    return {
        'events': events,
        'summary': {
            'bars':len(bars), 'sessions':len(daily), 'bars_per_session':dict(daily),
            'first_bar':bars[0].time if bars else None,
            'last_bar':bars[-1].time if bars else None,
            'stream':engine.stream, 'config':asdict(engine.config),
            'config_hash':engine.config_hash,'canonical_data_sha256':digest.hexdigest(),
            'events_by_family_status':dict(Counter(e['family']+':'+e['status'] for e in events)),
            'unexpected_gaps':engine.gap_count,
            'mode':'sequential_closed_bar_replay',
            'coverage_note':'Observed sessions/bars only; no exchange-calendar completeness claim.',
        },
        'snapshot':engine.snapshot(),
    }


class DashboardReplay:
    """Causal dashboard views over a fixed session tape and existing evidence."""

    def __init__(self, journal, session, *, thread_anchors=None):
        self.journal = journal
        self.session = session
        self.close = daily_close(session)
        if self.close > _utc_now():
            raise ValueError('replay session must have closed')
        self.open, _ = regular_session_bounds(self.close)
        self.start = self.open.astimezone(NY).replace(hour=0, minute=0).astimezone(timezone.utc)
        self._streams = journal.replay_bars(self.close)
        self._lock = RLock()
        self._prepared = lru_cache(maxsize=12)(self._prepare)
        self._snapshot_streams = lru_cache(maxsize=12)(self._project)
        self._recomputed_time = lru_cache(maxsize=48)(lambda packet_id: datetime.now(timezone.utc).isoformat())
        self.anchors = self._anchors()
        points = thread_anchors if thread_anchors is not None else self.anchors
        self.thread_navigation = dict(session=session, start=self.start.isoformat(),
                                      close=self.close.isoformat(), anchors=self._thread_anchors(points))

    def _thread_anchors(self, points):
        if not isinstance(points, list) or len(points) > 40:
            raise ValueError('thread replay anchors must be a list with at most 40 entries')
        anchors = []
        for point in points:
            if (not isinstance(point, dict) or set(point) != {'id', 'label', 'as_of'} or
                    any(not isinstance(value, str) or not 1 <= len(value) <= 128
                        for value in point.values())):
                raise ValueError('invalid thread replay anchor')
            anchors.append(dict(point, as_of=self.cutoff(parse_time(point['as_of'])).isoformat()))
        if len({point['id'] for point in anchors}) != len(anchors):
            raise ValueError('duplicate thread replay anchor')
        return sorted(anchors, key=lambda point: point['as_of'])

    def cutoff(self, when=None):
        when = self.close if when is None else when
        if (not isinstance(when, datetime) or when.utcoffset() is None or
                not self.start <= when <= self.close):
            raise ValueError('as_of must fall on the replay session date by its XNYS close')
        return when

    def has_stream(self, key):
        return key in self._streams

    def _prepare(self, cutoff):
        from .service import _stream_freshness

        streams, confirmations = {}, []
        for key, bars in self._streams.items():
            source, symbol, timeframe = key
            projection = self.journal._new()
            receipt, prefix_visible_at = None, None
            provenances = set()
            for bar, visible_at, bar_receipt, bar_visibility in bars:
                closed = parse_time(bar['time'])
                if closed > cutoff:
                    break
                if visible_at > cutoff:
                    continue
                receipt = bar_receipt
                provenances.add(bar_visibility)
                prefix_visible_at = max(prefix_visible_at or visible_at, visible_at)
                events = self.journal._update_stream(projection, bar)
                if prefix_visible_at > closed:
                    events = [dict(event, visible_at=prefix_visible_at.isoformat()) for event in events]
                self.journal._append_stream_events(projection, events)
                if self.open < closed and any(event['status'] == 'confirmed' and
                        all(event.get(field) is not None for field in ('trigger', 'stop', 'target'))
                        for event in events):
                    confirmations.append(prefix_visible_at)
            prepared_bars = list(projection['bars'])
            state = projection['engine'].snapshot()
            last = parse_time(prepared_bars[-1]['time']) if prepared_bars else None
            freshness, age = _stream_freshness(last, cutoff, timeframe) if last else ('WAITING_FOR_DATA', None)
            warm = state.get('bars_in_segment', 0) >= projection['engine'].config.min_history
            readiness = freshness if freshness != 'RECENT' else ('READY_FOR_RESEARCH' if warm else 'WARMUP')
            visibility = 'mixed' if len(provenances) > 1 else next(iter(provenances), 'unavailable')
            quality = {'observed': 'OBSERVED', 'mixed': 'MIXED_PROVENANCE', 'unavailable': 'WAITING_FOR_DATA'}
            streams[(symbol, timeframe, source)] = dict(
                source=source, symbol=symbol, timeframe=timeframe,
                positions=list(self.journal.position_presets(symbol)),
                bars=prepared_bars, bar_count=projection['bar_count'], events=list(projection['events']),
                state=state, display=projection['display'].snapshot(),
                target_parents={ident: parent for batch in projection['target_parents'] for ident, parent in batch.items()},
                last_dt=last, last_bar_close=prepared_bars[-1]['time'] if last else None,
                received_at=receipt, age_seconds=round(age, 2) if age is not None else None,
                freshness=freshness, readiness=readiness, ready=readiness == 'READY_FOR_RESEARCH',
                native_interpretation={'status':'HISTORICAL_UNAVAILABLE', 'reason':'replay_native_not_reconstructed'},
                bar_visibility=visibility,
                data_quality={'status':quality.get(visibility, 'HISTORICAL_ONLY'),
                              'interpretation_basis':'cutoff_visible_closed_bar_prefix'},
            )
        return streams, confirmations

    def _anchors(self):
        first_close = self.open + timedelta(minutes=5)
        # Use the first causally visible premarket release for a relevant stream.
        premarket = []
        for key in self._streams:
            rows = self.journal.evidence_at(key, self.open) + self.journal.replay_news_at(key, self.open)
            for row in rows:
                if row['kind'] == 'news' and row['payload'].get('relevance'):
                    visible = parse_time(row['payload'].get('assumed_visible_at') or row['received_at'])
                    if self.start < visible < self.open:
                        premarket.append(visible)
        release = min(premarket, default=self.open - timedelta(hours=1))
        _, confirmations = self._prepared(self.close)
        change = min((closed for closed in confirmations if closed > first_close), default=None)
        points = [('before-news', '盘前事件前', max(self.start, release-timedelta(seconds=1))),
                  ('premarket', '盘前事件' if premarket else '盘前截点', release),
                  ('first-close', '首根常规 5m', first_close)]
        if change is not None:
            points.append(('setup-change', '剧本变化', change))
        return [dict(id=ident, label=label, as_of=when.isoformat()) for ident, label, when in points]

    def _stream_at(self, key, cutoff, prepared):
        source, symbol, timeframe = key
        slot = (symbol, timeframe, source)
        item = prepared[slot]
        htf = (self.journal._select_htf_stream(*slot, prepared, item['last_dt'], cutoff)
               if item['last_dt'] is not None else None)
        summary = summarize_stream(item['bars'], item['events'], item['state'], item['native_interpretation'],
                                   stream_readiness=item['readiness'], target_parents=item['target_parents'],
                                   htf_stream=htf)
        return {name: value for name, value in item.items() if name not in ('last_dt', 'target_parents')} | {
            'summary': summary, 'freshness': 'HISTORICAL',
        }

    def _project(self, cutoff):
        prepared, _ = self._prepared(cutoff)
        return [self._stream_at(key, cutoff, prepared) for key in self._streams]

    def snapshot(self, cutoff=None):
        cutoff = self.cutoff(cutoff)
        with self._lock:
            streams = self._snapshot_streams(cutoff)
        return dict(mode='replay', dashboard_mode='replay', as_of=cutoff.isoformat(),
                    replay=dict(session=self.session, anchors=self.anchors), streams=streams,
                    native_indicators={'items': [], 'slot_count': 0, 'truncated': False},
                    acquisitions=[], transport=[], live_verified=False, news_status={'connection':'replay'},
                    notice='XNYS 历史回放。实收 K 线按接收时刻可见，历史导入按收盘时刻重建。')

    def health(self, cutoff=None):
        result = self.snapshot(cutoff)
        result['streams'] = [{field: stream[field] for field in (
            'symbol', 'timeframe', 'source', 'bar_count', 'last_bar_close', 'readiness',
            'bar_visibility', 'data_quality')} for stream in result['streams']]
        return result

    def decision(self, key, cutoff, position):
        """Reuse an archived live packet only at an identical evidence cutoff."""
        cutoff = self.cutoff(cutoff)
        name = 'flat' if position['side'] == 'flat' else 'sample-long'
        if position != self.journal.position_presets(key[1]).get(name):
            raise ValueError('replay position must be one of the configured local presets')
        with self._lock:
            prepared, _ = self._prepared(cutoff)
            stream = self._stream_at(key, cutoff, prepared)
            result = self.journal.evaluate_decision(stream, as_of=cutoff, mode='replay',
                                                   position=position, allow_model=False)
            archived = self.journal.archive_for_replay(key, result['packet'])
            if archived is not None:
                return archived
            return {**result, 'recomputed_at': self._recomputed_time(result['packet']['packet_id'])}

    def queue_anchor_models(self):
        """For explicit startup opt-in, queue frozen inputs at the navigation points."""
        cutoffs = {self.close, *(parse_time(anchor['as_of']) for anchor in self.anchors)}
        for cutoff in sorted(cutoffs):
            prepared, _ = self._prepared(cutoff)
            for key in self._streams:
                for position in self.journal.position_presets(key[1]).values():
                    if self.decision(key, cutoff, position).get('recomputed_at') is not None:
                        stream = self._stream_at(key, cutoff, prepared)
                        self.journal.evaluate_decision(stream, as_of=cutoff, mode='replay', position=position)


def evaluate(bars, events, cost_bps=3.0, expiry_bars=20):
    """Estimate a fixed one-position, 100%-notional, long-only paper policy.

    Confirmed events arm AFTER their bar closes. Oldest pending setup wins; new
    setups while armed/in position are ignored. No shorts or actual orders.
    Fill proxy=max(trigger,next bar open), only if positive remaining reward.
    Stop-first on ambiguous bars; gap stops use worse open. Profit limits never
    get gap improvement. On missing data exit at next observed open and flag it.
    RTH 16:00 closes flatten; incomplete EOF positions get a disclosed mark.
    cost_bps applies adverse price friction on EACH side, not measured quotes.
    """
    if isinstance(cost_bps,bool) or not isinstance(cost_bps,(int,float)) or not math.isfinite(cost_bps) or not 0 <= cost_bps < 10000:
        raise ValueError('cost_bps must be finite and in [0,10000)')
    if isinstance(expiry_bars,bool) or not isinstance(expiry_bars,int) or expiry_bars < 1:
        raise ValueError('expiry_bars must be a positive integer')
    bars = _validated(bars)
    if bars and bars[0].timeframe=="D": raise ValueError("legacy policy is intraday only")
    index = {b.time:i for i,b in enumerate(bars)}
    by_bar = defaultdict(list)
    seen = set()
    ignored_short = 0
    for event in events:
        if not isinstance(event,dict):raise ValueError('event must be an object')
        if event.get('status') != 'confirmed':continue
        observed = parse_time(event.get('observed_at')).isoformat()
        confirmed = event.get('confirmed_at')
        if confirmed is not None:
            confirmed = parse_time(confirmed).isoformat()
            if parse_time(confirmed) < parse_time(observed):
                raise ValueError('confirmed_at precedes availability')
            observed = confirmed
        if observed not in index:raise ValueError('confirmed event time is not in input bars')
        if event.get('direction') != 'long':
            ignored_short += int(event.get('direction') == 'short');continue
        if not all(k in event for k in ('trigger','stop','target')):continue
        if any(isinstance(event[k],bool) or not isinstance(event[k],(float,int)) or not math.isfinite(event[k]) for k in ('trigger','stop','target')):
            raise ValueError('nonfinite or nonnumeric trade levels')
        identity = event.get('id') or json.dumps(event,sort_keys=True)
        if identity in seen:continue
        seen.add(identity)
        by_bar[index[observed]].append(event)
    trades=[]; pending=None; position=None; equity=1.0; peak=1.0; max_dd=0.0
    curve=[]; daily={}; prev=None; exposed=0; ambiguity_count=0
    skipped_reward=0; cancelled=0; expired=0; ignored_busy=0; gap_exits=0
    rate=cost_bps/10000

    def close_position(b, raw_price, reason, ambiguous=False):
        nonlocal position,equity
        p=position
        adjusted_entry=p['entry_price']*(1+rate)
        adjusted_exit=raw_price*(1-rate)
        net=adjusted_exit/adjusted_entry-1
        gross=raw_price/p['entry_price']-1
        equity=p['equity_before']*(1+net)
        exit_gap_slippage = max(0.0, p['stop'] - raw_price) if reason == 'stop' else 0.0
        trades.append({
            'event_id':p['event_id'],'family':p['family'],'direction':'long',
            'signal_available_at':p['signal_available_at'],'entry_bar_close':p['entry_bar_close'],
            'exit_bar_close':b.time,'trigger':p['trigger'],
            'entry_price':p['entry_price'],'exit_price':raw_price,
            'cost_adjusted_entry':adjusted_entry,'cost_adjusted_exit':adjusted_exit,
            'stop':p['stop'],'target':p['target'],
            'planned_rr':p['planned_rr'],'fill_rr':p['fill_rr'],
            'entry_gap_slippage_dollars':p['entry_gap_slippage_dollars'],
            'exit_gap_slippage_dollars':exit_gap_slippage,
            'gap_slippage_dollars':p['entry_gap_slippage_dollars']+exit_gap_slippage,
            'exit_reason':reason,
            'ambiguous':ambiguous,'gross_return':gross,'net_return':net,
            'equity_after':equity,'cost_bps_per_side':cost_bps,
            'execution':'hypothetical_OHLC_proxy_not_actual_fill'})
        position=None

    for i,b in enumerate(bars):
        local=parse_time(b.time).astimezone(NY)
        day=local.date().isoformat()
        is_rth=time(9,30)<local.time().replace(tzinfo=None)<=time(16,0)
        daily.setdefault(day, {'bars':0,'equity_open':equity,'equity_close':equity,'trades':0})
        daily[day]['bars']+=1
        day_changed=prev is not None and parse_time(prev.time).astimezone(NY).date()!=local.date()
        gap=prev is not None and (parse_time(b.time)-parse_time(prev.time)).total_seconds()!=int(b.timeframe)*60
        in_bar_ambiguity=False
        if gap:
            pending=None
            if position:
                close_position(b,b.open,'data_gap_exit')
                gap_exits+=1
        if day_changed:pending=None
        if position:
            exposed+=1
            stop_hit=b.low<=position['stop'];target_hit=b.high>=position['target']
            in_bar_ambiguity=stop_hit and target_hit
            if stop_hit:close_position(b,min(b.open,position['stop']),'stop',in_bar_ambiguity)
            elif target_hit:close_position(b,position['target'],'target')
        elif pending and is_rth:
            age=i-pending['index']
            if age>expiry_bars:
                expired+=1;pending=None
            elif b.open<=pending['stop']:
                # Open is the first observed price: invalidation precedes any rally.
                cancelled+=1;pending=None
            elif b.high>=pending['trigger']:
                raw_entry=max(b.open,pending['trigger'])
                if raw_entry>=pending['target'] or raw_entry<=pending['stop']:
                    skipped_reward+=1;pending=None
                else:
                    planned_rr = (pending['target'] - pending['trigger']) / (pending['trigger'] - pending['stop'])
                    fill_rr = (pending['target'] - raw_entry) / (raw_entry - pending['stop'])
                    position={**pending,'entry_price':raw_entry,'entry_bar_close':b.time,'equity_before':equity,
                              'planned_rr':planned_rr,'fill_rr':fill_rr,
                              'entry_gap_slippage_dollars':raw_entry-pending['trigger']}
                    pending=None;exposed+=1
                    stop_hit=b.low<=position['stop'];target_hit=b.high>=position['target']
                    # Stop may precede trigger within OHLC; stop-first is pessimistic.
                    in_bar_ambiguity=stop_hit
                    if stop_hit:close_position(b,position['stop'],'stop',True)
                    elif target_hit:close_position(b,position['target'],'target')
            elif b.low<=pending['stop']:
                cancelled+=1;pending=None
        if in_bar_ambiguity:ambiguity_count+=1
        if local.time().replace(tzinfo=None)==time(16,0):
            if position:close_position(b,b.close,'scheduled_rth_close')
            pending=None
        # Only now does this bar's newly confirmed signal become available.
        if is_rth and local.time().replace(tzinfo=None)<time(16,0):
            for ev in by_bar.get(i,[]):
                if ev['target']<=ev['trigger'] or ev['stop']>=ev['trigger'] or ev['stop']<=0:
                    skipped_reward+=1;continue
                if position or pending:
                    ignored_busy+=1;continue
                pending={**ev,'event_id':ev.get('id'),'family':ev.get('family'),
                         'signal_available_at':b.time,'index':i}
        marked=equity
        if position:marked=position['equity_before']*(b.close*(1-rate))/(position['entry_price']*(1+rate))
        peak=max(peak,marked);max_dd=max(max_dd,1-marked/peak)
        curve.append({'time':b.time,'equity_marked':marked,'equity_realized':equity,'position_open':bool(position)})
        daily[day]['equity_close']=marked
        prev=b
    incomplete_mark=position is not None
    if position:
        close_position(bars[-1],bars[-1].close,'end_of_data_mark_not_fill')
        curve[-1].update(equity_realized=equity,position_open=False)
    for tr in trades:
        day=parse_time(tr['exit_bar_close']).astimezone(NY).date().isoformat()
        daily[day]['trades']+=1
    n=len(trades)
    gross_equity=math.prod(1+t['gross_return'] for t in trades)
    returns=[t['net_return'] for t in trades]
    return {'trades':trades,'equity_curve':curve,'sessions':daily,'summary':{
        'policy':'long_only_one_position_100pct_notional_no_leverage',
        'trades':n,'net_return':equity-1,'gross_return':gross_equity-1,
        'expectancy_mean_trade_return':sum(returns)/n if n else None,
        'win_rate':sum(r>0 for r in returns)/n if n else None,
        'max_close_marked_drawdown':max_dd,'exposure_bar_fraction':exposed/len(bars) if bars else 0,
        'turnover_sides':2*n,'ambiguous_bars':ambiguity_count,'gap_exits':gap_exits,
        'mean_planned_rr':sum(t['planned_rr'] for t in trades)/n if n else None,
        'mean_fill_rr':sum(t['fill_rr'] for t in trades)/n if n else None,
        'total_gap_slippage_dollars':sum(t['gap_slippage_dollars'] for t in trades),
        'skipped_no_reward':skipped_reward,'cancelled_before_trigger':cancelled,'expired':expired,
        'ignored_while_busy':ignored_busy,'ignored_short_setups':ignored_short,
        'end_of_data_mark_not_fill':incomplete_mark,'cost_bps_per_side':cost_bps,
        'cost_model':'adverse entry/exit price friction; includes assumed spread/slippage, excludes unmodeled fees',
        'limits':['OHLC cannot reveal intrabar sequence; stop-first conservative.',
                  'No historical quotes, borrow, liquidity, market impact or actual fills.',
                  'RTH close fixed at 16:00 New York; early-close days require externally filtered policy/calendar.',
                  'Missing bars force next-observed-open exit; EOF mark is not an executable fill.',
                  'Return is a fixed-policy research estimate, not pattern accuracy or a guarantee.'],
    }}


SPLITS = {
    'development':('2026-08-17','2026-09-30','chronological_development'),
    'validation':('2026-10-01','2026-10-23','chronological_validation'),
    'frozen_evaluation':('2026-10-26','2026-11-16','fixed_config_historical_evaluation_not_pristine_after_inspection'),
    'known_case_2026_11_17':('2026-11-17','2026-11-17','known_case_not_blind'),
}


def evaluate_splits(bars, config=None, cost_grid=(0,1,3,5)):
    """Fixed-date slices, same frozen config, no search/selection or parameter fit."""
    bars=_validated(bars)
    if bars and bars[0].timeframe=='D': raise ValueError('legacy policy is intraday only')
    result={'splits':{},'config':asdict(config or Config()),
            'method':'fixed chronological partitions; no parameter tuning performed by this function',
            'data_scope':'2026-08-17 through 2026-11-17; known case separate from prior three calendar months'}
    for name,(start,end,label) in SPLITS.items():
        subset=[b for b in bars if start<=parse_time(b.time).astimezone(NY).date().isoformat()<=end]
        replay=run_replay(subset,config)
        scenarios={str(c):evaluate(subset,replay['events'],cost_bps=c) for c in cost_grid}
        result['splits'][name]={'start':start,'end':end,'label':label,'bars':len(subset),
            'status':'observed_data_only' if subset else 'no_data',
            'replay_summary':replay['summary'],'cost_scenarios':scenarios}
    return result
