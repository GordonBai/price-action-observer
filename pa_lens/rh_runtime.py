"""Active read-only acquisition: provider evidence is separate from local analysis."""
from collections import Counter
from dataclasses import asdict, replace
from datetime import datetime, timezone, timedelta
import inspect
import json
import math
from pathlib import Path
import time
from zoneinfo import ZoneInfo
from .core import Bar
from .robinhood import INTERVAL_MINUTES, RobinhoodError, _hash, _time


def source_identity(interval, bounds='regular', adjustment_type='split', strict_interpolation=False):
    if type(strict_interpolation) is not bool:
        raise ValueError('strict_interpolation must be a boolean')
    period='15minute-derived-5minute' if interval=='15minute' else interval
    return f'robinhood:{period}:{bounds}:{adjustment_type}'+(':strict_interpolation' if strict_interpolation else '')


def quality_status(quality):
    if quality.get('strict_interpolation') and quality.get('interpolation_omitted') and not quality.get('emitted'):
        return 'NO_USABLE_BARS'
    if quality.get('interpolation_unknown', 0):
        return 'DATA_QUALITY_UNKNOWN'
    if not quality.get('emitted', 0):
        return 'NO_USABLE_BARS'
    if (quality.get('strict_interpolation') and quality.get('interpolation_omitted')) or any(
            quality.get(k) for k in ('invalid','interpolated','missing_results','no_usable_symbols','out_of_range','incomplete_derived_buckets')):
        return 'PARTIAL_DATA'
    return 'ELIGIBLE_OBSERVATIONS'


def _finite_positive(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def compute_quote_spread_telemetry(raw_records):
    """Extract per-symbol {bid, ask, mid, spread, spread_bps} from raw quote records."""
    telemetry = {}
    for row in raw_records or ():
        if not isinstance(row, dict):
            continue
        quote = row.get('quote') if isinstance(row.get('quote'), dict) else row
        symbol = quote.get('symbol')
        if not isinstance(symbol, str) or not symbol:
            continue
        bid = _finite_positive(quote.get('bid_price') if 'bid_price' in quote else quote.get('bid'))
        ask = _finite_positive(quote.get('ask_price') if 'ask_price' in quote else quote.get('ask'))
        if bid is None or ask is None or ask < bid:
            continue
        mid = (bid + ask) / 2.0
        spread = ask - bid
        spread_bps = (spread / mid) * 10000.0 if mid > 0 else None
        if spread_bps is None or not math.isfinite(spread_bps):
            continue
        telemetry[symbol] = {
            'bid': round(bid, 8),
            'ask': round(ask, 8),
            'mid': round(mid, 8),
            'spread': round(spread, 8),
            'spread_bps': round(spread_bps, 4),
        }
    return telemetry


def _record_transport(journal, source, symbol, status, checked_at, rows, *, timeframe, rtt_ms):
    try:
        sig = inspect.signature(journal.record_transport)
        accepts_rtt = 'rtt_ms' in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        accepts_rtt = False
    if accepts_rtt:
        journal.record_transport(source, symbol, status, checked_at, rows, timeframe=timeframe, rtt_ms=rtt_ms)
    else:
        journal.record_transport(source, symbol, status, checked_at, rows, timeframe=timeframe)


def _append_market_evidence(journal, kind, source, symbol, timeframe, payload, received_at, event_at=None):
    # A provider without a timestamp can only attest to what the adapter received.
    event_at = event_at or received_at
    return journal.append_evidence({
        'kind': kind, 'scope': 'symbol', 'symbol': symbol, 'source': 'robinhood',
        'stream_key': (source, symbol, timeframe),
        'original_id': f'{source}/{timeframe}/{event_at}',
        'version': _hash(payload.get('raw', payload.get('error'))),
        'event_at': event_at, 'received_at': received_at, 'mode': 'live', 'payload': payload,
    })


def _persist_quotes(journal, source, timeframe, quote_result, spreads, rtt_ms):
    for row in quote_result.raw_records:
        quote = row['quote']
        symbol = quote['symbol']
        batch = next(batch for batch in quote_result.batches if symbol in batch['request']['symbols'])
        venue_times = {}
        for field in ('venue_bid_time', 'venue_ask_time', 'venue_last_trade_time', 'venue_last_non_reg_trade_time'):
            try:
                venue_times[field] = _time(quote.get(field))
            except ValueError:
                continue
        # Timestamp the complete response by the latest event it contains.
        event_at = max(venue_times.values()).isoformat() if venue_times else None
        spread = spreads.get(symbol)
        payload = {
            'raw': row, 'batch': batch, 'event_at': event_at, 'quote_spread_telemetry': spread,
            'transport_rtt_ms': rtt_ms,
            'status': 'available' if spread else 'unavailable',
            'reason': None if spread else 'invalid_or_absent_bid_ask',
            'timestamp_basis': 'provider' if event_at else 'receipt',
        }
        _append_market_evidence(journal, 'quote', source, symbol, timeframe, payload, batch['received_at'], event_at)
    for batch in quote_result.batches:
        for symbol in batch.get('missing_symbols', ()):
            payload = dict(status='unavailable', reason='provider_quote_not_returned', batch=batch,
                           transport_rtt_ms=rtt_ms)
            _append_market_evidence(journal, 'quote', source, symbol, timeframe, payload, batch['received_at'])


def _persist_books(journal, source, timeframe, result):
    for symbol, book in result['books'].items():
        _append_market_evidence(journal, 'level2', source, symbol, timeframe,
                                book, book['received_at'], book['event_at'])
    for symbol, error in result['errors'].items():
        payload = {**error, 'status': 'unavailable', 'reason': 'provider_error', 'event_at': None}
        _append_market_evidence(journal, 'level2', source, symbol, timeframe, payload,
                                error['batch']['received_at'])


def acquire(provider, journal, symbols, start, end, *, interval='minute', bounds='regular',
            adjustment_type='split', strict_interpolation=False, capture_dir=None, include_quotes=False,
            include_level2=False, historical_import=False):
    if capture_dir:
        path=Path(capture_dir).expanduser().resolve()
        # Captures may contain licensed market data: never place in a tracked tree.
        repo=Path(__file__).resolve().parents[1]
        if path==repo or (repo in path.parents and repo/'local_data' not in (path,*path.parents)):
            raise ValueError('captures inside project must use ignored local_data/')
    source=source_identity(interval,bounds,adjustment_type,strict_interpolation)
    timeframe='15' if interval=='15minute' else str(INTERVAL_MINUTES.get(interval, 'D'))
    actual_interval='5minute' if interval=='15minute' else interval
    if interval=='15minute' and bounds!='regular':raise ValueError('derived 15minute requires regular bounds')
    fetch_started=time.perf_counter()
    try:
        result=provider.fetch(symbols,start,end,interval=actual_interval,bounds=bounds,
                              adjustment_type=adjustment_type,strict_interpolation=strict_interpolation)
    except (RobinhoodError,ValueError):
        fetch_rtt_ms=round((time.perf_counter()-fetch_started)*1000.0,2)
        failed_at=datetime.now(timezone.utc)
        for symbol in symbols:
            _record_transport(journal,source,symbol,'error',failed_at,0,timeframe=timeframe,rtt_ms=fetch_rtt_ms)
        raise
    fetch_rtt_ms=round((time.perf_counter()-fetch_started)*1000.0,2)
    if interval=='15minute':result=aggregate_fifteen(result)
    received=datetime.now(timezone.utc).isoformat()
    status=quality_status(result.quality)
    evidence=dict(source=result.source,symbols=list(symbols),timeframe=timeframe,received_at=received,
                  cutoff=result.cutoff,status=status,quality=result.quality,batches=list(result.batches),
                  bar_provenance=list(result.bar_provenance))
    acquisition_id=journal.record_acquisition(evidence)
    counts=dict(ingested=0,duplicates=0,quarantined=0)
    for bar in result.bars:
        item=journal.ingest_observation(asdict(bar), historical_import=historical_import)
        if item['quarantined']:counts['quarantined']+=1
        elif item['duplicate']:counts['duplicates']+=1
        else:counts['ingested']+=1
    for symbol in symbols:
        rows=sum(b.symbol==symbol for b in result.bars)
        _record_transport(journal,result.source,symbol,'success' if rows else 'empty',received,rows,timeframe=timeframe,rtt_ms=fetch_rtt_ms)
    quotes=None
    quotes_rtt_ms=None
    quote_spread_telemetry={}
    if include_quotes:
        # Quotes are evidence only, never replacement OHLC or indicator inputs.
        quotes_started=time.perf_counter()
        try:
            q=provider.quotes(symbols)
        except RobinhoodError:
            failed_at = datetime.now(timezone.utc).isoformat()
            for symbol in symbols:
                payload = dict(status='unavailable', reason='provider_error')
                _append_market_evidence(journal, 'quote', result.source, symbol, timeframe, payload, failed_at)
            raise
        quotes_rtt_ms=round((time.perf_counter()-quotes_started)*1000.0,2)
        quote_spread_telemetry=compute_quote_spread_telemetry(q.raw_records)
        _persist_quotes(journal, result.source, timeframe, q, quote_spread_telemetry, quotes_rtt_ms)
        quotes=dict(raw_records=q.raw_records,batches=q.batches,quality=q.quality,
                    freshness='PROVIDER_TIMESTAMPS_NOT_INDEPENDENTLY_VERIFIED',
                    transport_rtt_ms=quotes_rtt_ms,
                    quote_spread_telemetry=quote_spread_telemetry)
        if hasattr(journal, 'record_quote_telemetry'):
            for batch in q.batches:
                spreads = {symbol: quote_spread_telemetry[symbol] for symbol in batch['request']['symbols']
                           if symbol in quote_spread_telemetry}
                journal.record_quote_telemetry(spreads, rtt_ms=quotes_rtt_ms, checked_at=batch['received_at'])
    level2 = None
    if include_level2:
        level2 = provider.price_books(symbols)
        _persist_books(journal, result.source, timeframe, level2)
    if capture_dir:
        path.mkdir(parents=True,exist_ok=True)
        capture={**evidence,'raw_records':result.raw_records,'bars':[asdict(b) for b in result.bars],
                 'transport_rtt_ms':fetch_rtt_ms,'provider_quotes':quotes,'provider_level2':level2,
                 'provider_indicators':'NOT_REQUESTED'}
        (path/f'acquisition-{acquisition_id}-{datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")}.json').write_text(
            json.dumps(capture,ensure_ascii=False,indent=2),encoding='utf-8')
    omitted_by_symbol = Counter(row['symbol'] for row in result.bar_provenance
                                if row['interpolation'] == 'omitted')
    return dict(acquisition_id=acquisition_id,source=result.source,status=status,quality=result.quality,
                omitted_emitted_by_symbol=dict(omitted_by_symbol),
                transport_rtt_ms=fetch_rtt_ms,
                **({'quotes_rtt_ms': quotes_rtt_ms} if quotes_rtt_ms is not None else {}),
                quote_spread_telemetry=quote_spread_telemetry,
                **counts,provider_quotes=quotes,provider_level2=level2,provider_indicators='NOT_REQUESTED',live_verified=False,
                notice='Local EMA/RSI and PA observations are not provider indicators or verified predictive signals.')


def aggregate_fifteen(result):
    """Only complete 09:30 ET-anchored RTH triples; never fill absent input bars."""
    if not result.source.startswith('robinhood:5minute:regular:'):
        raise ValueError('derived 15minute requires regular five-minute input')
    source=result.source.replace(':5minute:',':15minute-derived-5minute:',1)
    groups={}; provenance={(p['symbol'],p['time']):p for p in result.bar_provenance}
    for bar in result.bars:
        closed=datetime.fromisoformat(bar.time.replace('Z','+00:00'))
        opened=(closed-timedelta(minutes=5)).astimezone(ZoneInfo('America/New_York'))
        minute=opened.hour*60+opened.minute-570
        if not 0<=minute<390 or minute%5 or opened.second or opened.microsecond:
            continue
        bucket=opened.replace(hour=9,minute=30,second=0,microsecond=0)+timedelta(minutes=(minute//15)*15)
        groups.setdefault((bar.symbol,bucket),[]).append(bar)
    bars=[];out_provenance=[];incomplete=0
    for (symbol,opened),parts in sorted(groups.items()):
        parts.sort(key=lambda b:b.time)
        expected=[(opened+timedelta(minutes=m)).astimezone(timezone.utc) for m in (5,10,15)]
        if len(parts)!=3 or [datetime.fromisoformat(b.time.replace('Z','+00:00')) for b in parts]!=expected:
            incomplete+=1;continue
        # Calendar validates regular-session close, including scheduled early closes.
        from .timeframes import calendar
        label=opened.date().isoformat()
        if not calendar().is_session(label) or expected[-1]>calendar().session_close(label).to_pydatetime():
            incomplete+=1;continue
        closed=expected[-1].isoformat()
        bars.append(Bar(symbol,'15',closed,parts[0].open,max(b.high for b in parts),min(b.low for b in parts),parts[-1].close,sum(b.volume for b in parts),source))
        inputs=[provenance[(b.symbol,b.time)] for b in parts]
        unknown=any(p['quality']=='DATA_QUALITY_UNKNOWN' for p in inputs)
        omitted=any(p['quality']=='INTERPOLATION_OMITTED' for p in inputs)
        bar_quality='DATA_QUALITY_UNKNOWN' if unknown else ('INTERPOLATION_OMITTED' if omitted else 'INTERPOLATION_EXPLICIT_FALSE')
        bar_interp='unknown' if unknown else ('omitted' if omitted else 'explicit_false')
        out_provenance.append(dict(symbol=symbol,time=closed,opened_at=opened.astimezone(timezone.utc).isoformat(),
            session_date=label,derived_from='5minute',input_bar_closes=[b.time for b in parts],
            input_provenance=inputs,quality=bar_quality,interpolation=bar_interp))
    quality=dict(result.quality,source_bars_emitted=result.quality['emitted'],emitted=len(bars),
                 incomplete_derived_buckets=incomplete,derived_from='5minute',
                 derived_unknown_emitted=sum(p['quality']=='DATA_QUALITY_UNKNOWN' for p in out_provenance),
                 derived_omitted_emitted=sum(p['quality']=='INTERPOLATION_OMITTED' for p in out_provenance),
                 source_quality_count_unit='five_minute_input_bars',derived_count_unit='fifteen_minute_bars')
    quality['no_usable_symbols']=sorted({row['symbol'] for row in result.raw_records}-{bar.symbol for bar in bars})
    return replace(result,bars=tuple(bars),bar_provenance=tuple(out_provenance),source=source,quality=quality)


def next_poll_delay(now, interval, settle_seconds=10):
    """Next 09:30 ET-anchored intraday grid or XNYS daily session close plus settling delay.

    This scheduling helper does not assert a provider's actual publication latency.
    """
    import math
    if not math.isfinite(settle_seconds) or not 0<=settle_seconds<=300:
        raise ValueError('settle seconds must be 0..300')
    if interval=='day':
        from .timeframes import next_daily_close
        return next_daily_close(now,settle_seconds)
    seconds=900 if interval=='15minute' else INTERVAL_MINUTES[interval]*60
    stamp=now.timestamp()
    origin=now.astimezone(ZoneInfo('America/New_York')).replace(hour=9,minute=30,second=0,microsecond=0).timestamp()
    boundary=origin+(math.floor((stamp-origin-settle_seconds)/seconds)+1)*seconds+settle_seconds
    return max(0,boundary-stamp)


def poll_start(end, interval, lookback_minutes, last_closes, expected_streams=None, coverage_start=None):
    """Consistent aligned overlap, clamped to the first requested coverage boundary."""
    import math
    overlap=timedelta(days=7) if interval=='day' else timedelta(minutes=lookback_minutes)
    if not last_closes or (expected_streams is not None and len(last_closes)<expected_streams):
        start=end-(timedelta(days=180) if interval=='day' else overlap)
    else:
        oldest=min(datetime.fromisoformat(t.replace('Z','+00:00')) for t in last_closes)
        start=min(end-overlap,oldest-overlap)
    seconds=86400 if interval=='day' else 900 if interval=='15minute' else INTERVAL_MINUTES[interval]*60
    origin=0 if interval=='day' else start.astimezone(ZoneInfo('America/New_York')).replace(hour=9,minute=30,second=0,microsecond=0).timestamp()
    start=datetime.fromtimestamp(origin+math.floor((start.timestamp()-origin)/seconds)*seconds,timezone.utc)
    if coverage_start:
        start=max(start,datetime.fromisoformat(coverage_start.replace('Z','+00:00')))
    return start


def poll_windows(journal, symbols, end, interval, lookback_minutes, source, explicit_start=None):
    """Group symbols with equal ranges; new symbols never widen existing histories."""
    timeframe='15' if interval=='15minute' else str(INTERVAL_MINUTES.get(interval,'D'))
    groups={}
    for symbol in symbols:
        stream=journal.streams.get((symbol,timeframe,source))
        closes=[stream['bars'][-1]['time']] if stream else []
        start=explicit_start if explicit_start is not None else poll_start(end,interval,lookback_minutes,closes,
                     coverage_start=journal.coverage_start(symbol,timeframe,source))
        groups.setdefault(start,[]).append(symbol)
    return [(names,start) for start,names in groups.items()]
