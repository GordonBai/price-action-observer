"""Timestamped equity news from Alpaca and local replay inputs."""
from datetime import date, datetime, timedelta, timezone
from http.client import HTTPSConnection, HTTPException
import json
import os
import re
from threading import Lock, Thread
from time import monotonic
from urllib.parse import urlencode
from zoneinfo import ZoneInfo


_STREAM_URL = 'wss://stream.data.alpaca.markets/v1beta1/news'
_ET = ZoneInfo('America/New_York')
_SIMULATED_MODES = {'public_time_simulated', 'synthetic'}
_TIMESTAMP = re.compile(r'(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}0*))?(Z|[+-]\d{2}:\d{2})')
_SYMBOL = re.compile(r'[A-Z0-9][A-Z0-9.-]{0,15}')
_MACRO = {
    'us_employment': re.compile(r'\b(?:non[ -]?farm payrolls?|employment situation|U\.S\. (?:jobs report|payrolls)|BLS jobs report)\b', re.I),
    'us_inflation': re.compile(r'\b(?:U\.S\. (?:CPI|PCE|inflation)|core PCE price index)\b', re.I),
    'us_monetary_policy': re.compile(r'\b(?:FOMC|federal reserve|fed rate (?:decision|cut|hike))\b', re.I),
}


def _now():
    return datetime.now(timezone.utc)


def parse_holdings(snapshots):
    """Validate a list of dated QQQ holdings snapshots prepared by the caller."""
    if not isinstance(snapshots, list):
        raise ValueError('holdings must be a list of dated snapshots')
    result = []
    for item in snapshots:
        try:
            start = date.fromisoformat(item['effective_from'])
            end = date.fromisoformat(item['effective_through'])
            symbols, source, coverage = (item[key] for key in ('symbols', 'source', 'coverage'))
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError('holdings require effective dates, symbols, source and coverage') from exc
        if end < start or coverage not in ('partial', 'complete') or not isinstance(source, str) or not source.strip():
            raise ValueError('invalid holdings dates, coverage or source')
        if not isinstance(symbols, list) or not symbols or any(
                not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol) for symbol in symbols):
            raise ValueError('holdings symbols must be nonempty uppercase ticker strings')
        result.append((start, end, frozenset(symbols), source, coverage))
    result.sort(key=lambda snapshot: snapshot[0])
    if any(right[0] <= left[1] for left, right in zip(result, result[1:])):
        raise ValueError('holdings effective date ranges must not overlap')
    return tuple(result)


_DEMO_HOLDINGS = parse_holdings([{
    'effective_from': '2026-12-02',
    'effective_through': '2026-12-05',
    'symbols': ['AAPL', 'NVDA', 'MSFT', 'AMZN', 'AVGO'],
    'source': 'https://companiesmarketcap.com/invesco-qqq-trust/holdings/',
    'coverage': 'partial',
}])


def load_holdings(path):
    with open(path, encoding='utf-8') as file:
        return parse_holdings(json.load(file))


def _timestamp(value):
    match = _TIMESTAMP.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise ValueError('news requires an RFC3339 timestamp')
    wall, fraction, offset = match.groups()
    second = datetime.fromisoformat(wall + offset).astimezone(timezone.utc)
    return second, int((fraction or '').rstrip('0').ljust(9, '0'))


def canonical_news_version(value):
    """Normalize the offset while retaining the provider's submicrosecond identity."""
    second, nanos = _timestamp(value)
    base = second.isoformat(timespec='seconds').removesuffix('+00:00')
    fraction = f'.{nanos:09d}'.rstrip('0') if nanos else ''
    return base + fraction + 'Z'


def _ceil_datetime(timestamp):
    second, nanos = timestamp
    return second + timedelta(microseconds=(nanos + 999) // 1000)


def _time(value):
    if isinstance(value, datetime) and value.utcoffset() is not None:
        return value.astimezone(timezone.utc)
    return _ceil_datetime(_timestamp(value))


def _stamp(value):
    return _time(value).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def normalize_news(message, *, source, received_at, mode, holdings=_DEMO_HOLDINGS,
                   symbol='QQQ', exposures=None, include_unmatched=False, named_issuers=()):
    """Return the version in one listing's evidence scope when exposure is established."""
    if not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol):
        raise ValueError('invalid monitored news symbol')
    if not isinstance(message, dict) or mode not in {'live', 'backfill', 'recorded', *_SIMULATED_MODES}:
        raise ValueError('invalid news message or mode')
    original_id = message.get('id')
    headline = message.get('headline')
    publisher = message.get('source')
    if type(original_id) not in (str, int) or not str(original_id):
        raise ValueError('news requires an original ID')
    if any(not isinstance(item, str) or not item.strip() for item in (headline, publisher, source)):
        raise ValueError('news requires headline, publisher and transport source')
    json.dumps(message, allow_nan=False)
    created_value = message.get('created_at')
    updated_value = message.get('updated_at', created_value)
    created = _timestamp(created_value)
    updated = _timestamp(updated_value)
    received = _time(received_at)
    if updated < created:
        raise ValueError('news update precedes creation')
    version = message.get('version', canonical_news_version(updated_value))
    if type(version) not in (str, int) or not str(version).strip():
        raise ValueError('invalid news version')
    symbols = message.get('symbols', [])
    if not isinstance(symbols, list) or any(not isinstance(s, str) for s in symbols):
        raise ValueError('news symbols must be a list of strings')
    symbols = sorted({symbol.upper() for symbol in symbols})
    relevance = []
    if symbol in symbols:
        relevance.append({'basis': 'direct', 'symbols': [symbol]})
    named = sorted(set(named_issuers).intersection(symbols) - {symbol})
    if named:
        relevance.append({'basis': 'plan_issuer', 'symbols': named})
    event_date = created[0].astimezone(_ET).date()
    coverage = {'coverage': 'unavailable'}
    for start, end, members, holdings_source, coverage_label in holdings if symbol == 'QQQ' else ():
        if start <= event_date <= end:
            coverage = dict(coverage=coverage_label, effective_from=str(start),
                            effective_through=str(end), source=holdings_source)
            matched = sorted(members.intersection(symbols))
            if matched:
                relevance.append({'basis': 'constituent', 'symbols': matched, 'as_of': str(start),
                                  'holdings_source': holdings_source, 'coverage': coverage_label})
            break
    for basis, snapshots in (exposures or {}).get(symbol, {}).items():
        for start, end, members, mapping_source, coverage_label in snapshots:
            matched = sorted(members.intersection(symbols))
            if start <= event_date <= end and matched:
                relevance.append(dict(basis=basis, symbols=matched, as_of=str(start),
                                      mapping_source=mapping_source, coverage=coverage_label))
                break
    for topic, pattern in _MACRO.items():
        match = pattern.search(headline)
        if match:
            relevance.append({'basis': 'us_macro', 'topic': topic, 'matched_text': match[0]})
    if not relevance and not include_unmatched:
        return None
    simulated = mode in _SIMULATED_MODES
    if 'assumed_visible_at' in message and not simulated:
        raise ValueError('assumed news visibility requires a simulated mode')
    assumed = _timestamp(message.get('assumed_visible_at', updated_value)) if simulated else None
    if assumed is not None and assumed < updated:
        raise ValueError('assumed visibility precedes the news version')
    latency = None
    if mode == 'live' and updated == created and received >= _ceil_datetime(created):
        latency = (received - created[0]) / timedelta(milliseconds=1) - created[1] / 1_000_000
    fields = ('event_family', 'event_kind', 'origin_id', 'source_role', 'claim_id', 'credibility',
              'strength', 'direction', 'thesis_effect', 'correction', 'withdrawn',
              'expectation', 'expectation_source', 'review_condition', 'expires_at',
              'origin_version', 'origin_published_at', 'canonical_url')
    metadata = {key: message[key] for key in fields if key in message}
    return dict(kind='news', scope='symbol', symbol=symbol, source=source, original_id=original_id,
                version=version, event_at=_stamp(_ceil_datetime(updated)), received_at=_stamp(received),
                mode=mode, payload=dict(headline=headline, publisher=publisher, symbols=symbols,
                                        created_at=canonical_news_version(created_value),
                                        updated_at=canonical_news_version(updated_value),
                                        assumed_visible_at=_stamp(_ceil_datetime(assumed)) if assumed is not None else None,
                                        created_to_received_ms=latency, relevance=relevance, holdings_coverage=coverage,
                                        macro=message.get('macro'), **metadata,
                                        raw={key: value for key, value in message.items() if key != 'T'}))


def load_exposures(path):
    """Read date-effective holdings and industry peer mappings for monitored listings."""
    with open(path, encoding='utf-8') as file:
        raw = json.load(file)
    if not isinstance(raw, dict):
        raise ValueError('news exposures must be keyed by monitored symbol')
    result = {}
    for symbol, mappings in raw.items():
        if (not _SYMBOL.fullmatch(symbol) or not isinstance(mappings, dict)
                or not set(mappings) <= {'holding', 'industry'}):
            raise ValueError('invalid news exposure symbol or mapping')
        result[symbol] = {basis: parse_holdings(snapshots) for basis, snapshots in mappings.items()}
    return result


def release_origin(event):
    """Return the durable origin used to group versions of one release."""
    payload = event['payload']
    if payload.get('lineage_origin'):
        return tuple(payload['lineage_origin'])
    explicit = payload.get('origin_id')
    if isinstance(explicit, str) and explicit.strip():
        return 'origin', explicit.strip()
    raw = payload.get('raw')
    url = payload.get('canonical_url') or (raw.get('url') if isinstance(raw, dict) else None)
    if isinstance(url, str) and url.strip():
        return 'url', url.strip().split('#', 1)[0].split('?', 1)[0]
    publisher = payload.get('publisher')
    publisher = publisher.strip() if isinstance(publisher, str) and publisher.strip() else event['source']
    return 'publisher', publisher.casefold(), str(event['original_id'])


def _publication_order(event):
    updated = event['payload'].get('updated_at') or event['event_at']
    version = str(event['version'])
    key = (0, int(version)) if version.isascii() and version.isdecimal() and len(version) < 25 else (1, version)
    return _timestamp(updated), key


def _available(event):
    return (event['payload'].get('assumed_visible_at') if event['mode'] in _SIMULATED_MODES
            else event['received_at'])


def _previous_scopes(event, candidates):
    visible = _available(event)
    order = _publication_order(event)
    previous = {}
    for candidate in candidates:
        assumed = candidate['mode'] in _SIMULATED_MODES
        if assumed != (event['mode'] in _SIMULATED_MODES) or (assumed and candidate['mode'] != event['mode']):
            continue
        known = _available(candidate)
        if (not known or not _time(candidate['event_at']) <= _time(known) <= _time(visible)
                or str(candidate['version']) == str(event['version']) or _publication_order(candidate) >= order):
            continue
        symbol = candidate['symbol']
        if symbol not in previous or _publication_order(candidate) > _publication_order(previous[symbol]):
            previous[symbol] = candidate
    return previous


def _lineage_metadata(previous):
    payload = previous['payload']
    return dict(lineage_origin=list(release_origin(previous)),
                lineage_family=payload.get('lineage_family') or payload.get('event_family'))


def _news_records(message, *, source, received_at, mode, holdings, symbols, exposures, prior_records,
                  named_issuers_at=None):
    visible = message.get('assumed_visible_at') or message.get('updated_at') or message.get('created_at')
    named = named_issuers_at(visible if mode in _SIMULATED_MODES else received_at) if named_issuers_at else {}
    def normalize(symbol):
        return normalize_news(message, source=source, received_at=received_at, mode=mode,
                              holdings=holdings, symbol=symbol, exposures=exposures,
                              include_unmatched=prior_records is not None, named_issuers=named.get(symbol, ()))

    records = {symbol: normalize(symbol) for symbol in dict.fromkeys((*symbols, *named))}
    if prior_records is None:
        yield from (record for record in records.values() if record is not None)
        return
    exemplar = next(iter(records.values()), None)
    if exemplar is None:
        return
    previous = _previous_scopes(exemplar, prior_records(exemplar))
    for symbol in previous:
        if symbol not in records:
            records[symbol] = normalize(symbol)
    inherited = _lineage_metadata(max(previous.values(), key=_publication_order)) if previous else {}
    for symbol, record in records.items():
        payload = record['payload']
        former = previous.get(symbol)
        if former:
            prior_payload = former['payload']
            lost_direct = (symbol in prior_payload.get('symbols', ())
                           and symbol not in payload['symbols'])
            came_from_withdrawn_scope = prior_payload.get('scope_withdrawn') and symbol not in payload['symbols']
            if not payload['relevance'] and prior_payload.get('scope_withdrawn'):
                continue
            payload.update(_lineage_metadata(former))
            if not payload['relevance'] or lost_direct or came_from_withdrawn_scope:
                payload.update(scope_withdrawn=True, supersedes_scope_version={
                    key: former[key] for key in ('source', 'original_id', 'version', 'event_at', 'received_at')
                })
            yield record
        elif payload['relevance']:
            if inherited:
                payload.update(inherited, scope_added_on_revision=True)
            yield record


def load_news_file(path, on_record, *, holdings=_DEMO_HOLDINGS, symbols=('QQQ',), exposures=None,
                   prior_records=None, named_issuers_at=None):
    """Import JSONL with the normal provider fields, defaulting to published-time replay."""
    from collections import defaultdict

    records = []
    staged = defaultdict(list)

    def previous(event):
        key = event['source'], str(event['original_id'])
        return staged[key] + (list(prior_records(event)) if prior_records is not None else [])

    with open(path, encoding='utf-8') as file:
        for line_number, line in enumerate(file, 1):
            if not line.strip():
                continue
            try:
                message = json.loads(line)
                source = message.pop('via', 'local')
                mode = message.pop('mode', 'public_time_simulated')
                if mode not in _SIMULATED_MODES:
                    raise ValueError('JSONL is only for simulated or synthetic imports')
                message.pop('received_at', None)
                editions = list(_news_records(message, source=source, received_at=_now(), mode=mode,
                                              holdings=holdings, symbols=symbols, exposures=exposures,
                                              prior_records=previous, named_issuers_at=named_issuers_at))
                for record in editions:
                    staged[source, str(record['original_id'])].append(record)
                records.extend(editions)
            except (AttributeError, TypeError, ValueError, OverflowError, RecursionError) as exc:
                raise ValueError(f'invalid news JSONL at line {line_number}') from exc
    for record in records:
        on_record(record)
    return len(records)


class _ProviderError(Exception):
    def __init__(self, reason):
        self.reason = reason


def _auth_reason(code):
    if code in (401, 402):
        return 'authentication_failed'
    if code in (403, 409):
        return 'insufficient_subscription'
    return None


def _rest_page(params, credentials):
    conn = HTTPSConnection('data.alpaca.markets', timeout=3)
    try:
        conn.request('GET', '/v1beta1/news?' + urlencode(params), headers=credentials)
        response = conn.getresponse()
        if response.status == 429:
            raise _ProviderError('rest_rate_limited')
        if 500 <= response.status < 600:
            raise _ProviderError('rest_unavailable')
        if response.status != 200:
            raise _ProviderError(_auth_reason(response.status) or 'rest_error')
        body = response.read(4_000_001)
        received_at = _now()
        if len(body) > 4_000_000:
            raise _ProviderError('rest_response_too_large')
        batch = json.loads(body)
        articles = batch['news']
        token = batch.get('next_page_token')
        if not isinstance(articles, list) or (token is not None and not isinstance(token, str)):
            raise ValueError('invalid REST news envelope')
        return articles, token, received_at
    except (OSError, HTTPException):
        raise _ProviderError('rest_transport_error') from None
    except (ValueError, KeyError, AttributeError, TypeError, RecursionError):
        raise _ProviderError('rest_invalid_response') from None
    finally:
        conn.close()


def _backfill(start, end, credentials, emit, report, stop_event):
    """Recover one gap, retrying the same page while the stream continues."""
    token = None
    count = rejected = retries = 0
    reason = None
    gap = dict(backfill_from=_stamp(start), backfill_through=_stamp(end))
    report('backfill_started', backfill_state='fetching', backfill_reason=None,
           backfill_records_received=0, backfill_records_rejected=0, backfill_retries=0, **gap)
    for _ in range(10):
        if stop_event.is_set():
            return
        params = dict(start=gap['backfill_from'], end=gap['backfill_through'], sort='asc', limit=50)
        if token:
            params['page_token'] = token
        for delay in (0.5, 1, 2, None):
            try:
                articles, token, received_at = _rest_page(params, credentials)
                reason = None
                break
            except _ProviderError as exc:
                reason = exc.reason
                if delay is None or reason not in ('rest_rate_limited', 'rest_unavailable', 'rest_transport_error'):
                    break
                retries += 1
                report('backfill_retry', backfill_state='retrying', backfill_reason=reason,
                       backfill_records_received=count, backfill_records_rejected=rejected,
                       backfill_retries=retries, **gap)
                if stop_event.wait(delay):
                    return
        if reason:
            break
        for article in articles:
            if stop_event.is_set():
                return
            received = emit(article, received_at, 'backfill')
            if received is None:
                rejected += 1
            else:
                count += received
        if not token:
            break
    if reason is None:
        reason = 'page_limit' if token else ('invalid_articles' if rejected else None)
    report('backfill', backfill_state='partial' if reason else 'complete', backfill_reason=reason,
           backfill_records_received=count, backfill_records_rejected=rejected, backfill_retries=retries, **gap)


def run_news_stream(on_record, on_status, stop_event, *, holdings=_DEMO_HOLDINGS,
                    symbols=('QQQ',), exposures=None, prior_records=None, named_issuers_at=None):
    """Run the single Alpaca feed; report state transitions with no secret fields."""
    def report(status_event, **fields):
        on_status(dict(source='alpaca', status_event=status_event, checked_at=_stamp(_now()), **fields))

    credentials = {name: os.environ.get(name.replace('-', '_'))
                   for name in ('APCA-API-KEY-ID', 'APCA-API-SECRET-KEY')}
    if any(not value or '\r' in value or '\n' in value for value in credentials.values()):
        report('configuration', connection='unavailable', reason='credentials_missing_or_invalid')
        return
    try:
        import websocket
    except ImportError:
        report('configuration', connection='unavailable', reason='websocket_client_missing')
        return

    websocket.enableTrace(False)

    emission_lock = Lock()

    def emit(article, received_at, mode):
        # The websocket and gap-recovery thread share one publication lineage.
        with emission_lock:
            try:
                records = list(_news_records(article, source='alpaca', received_at=received_at, mode=mode,
                                             holdings=holdings, symbols=symbols, exposures=exposures,
                                             prior_records=prior_records, named_issuers_at=named_issuers_at))
            except (ValueError, TypeError, OverflowError, RecursionError):
                report('invalid_article', invalid_article_mode=mode)
                return None
            count = 0
            for record in records:
                if stop_event.is_set():
                    break
                on_record(record)
                count += 1
            return count

    backfill = None
    gap_start = None
    gap_through = None
    attempt = 0
    while not stop_event.is_set():
        socket = None
        last_contact = _now()
        reason = 'stream_disconnected'
        permission_failure = False
        attempt += 1
        report('connecting', connection='connecting', reason=None, attempt=attempt,
               subscribed_at=None, first_message_at=None, last_transport_at=None)
        try:
            socket = websocket.create_connection(_STREAM_URL, timeout=3, http_proxy_timeout=3,
                                                 header=credentials, redirect_limit=0)
            socket.settimeout(1)
            authenticated = subscribed = first_message = False
            deadline = monotonic() + 8
            next_ping = monotonic() + 10
            while not stop_event.is_set():
                try:
                    opcode, frame = socket.recv_data(control_frame=True)
                except websocket.WebSocketTimeoutException:
                    opcode, frame = None, None
                received = _now()
                if opcode == websocket.ABNF.OPCODE_CLOSE:
                    break
                if monotonic() >= deadline:
                    raise _ProviderError('heartbeat_timeout' if subscribed else 'subscription_timeout')
                if subscribed and monotonic() >= next_ping:
                    socket.ping()
                    next_ping = monotonic() + 10
                if opcode in (websocket.ABNF.OPCODE_PONG, websocket.ABNF.OPCODE_PING) and subscribed:
                    last_contact = received
                    deadline = monotonic() + 30
                    report('heartbeat', last_transport_at=_stamp(received))
                if opcode == websocket.ABNF.OPCODE_TEXT:
                    messages = json.loads(frame)
                    if not isinstance(messages, list):
                        raise _ProviderError('invalid_stream_envelope')
                    for message in messages:
                        if not isinstance(message, dict):
                            report('invalid_article', invalid_article_mode='live')
                            continue
                        kind = message.get('T')
                        if kind == 'error':
                            reason = _auth_reason(message.get('code'))
                            permission_failure = reason is not None
                            raise _ProviderError(reason or 'stream_rejected')
                        if kind == 'success' and message.get('msg') == 'authenticated' and not authenticated:
                            authenticated = True
                            socket.send(json.dumps({'action': 'subscribe', 'news': ['*']}))
                        channels = message.get('news')
                        if kind == 'subscription' and authenticated and isinstance(channels, list) and '*' in channels and not subscribed:
                            subscribed = True
                            gap_through = received
                            report('subscribed', connection='live', subscribed_at=_stamp(received), last_transport_at=_stamp(received))
                        if kind == 'n' and subscribed:
                            if not first_message:
                                report('first_message', first_message_at=_stamp(received))
                                first_message = True
                            emit(message, received, 'live')
                            report('message', last_message_at=_stamp(received), last_transport_at=_stamp(received))
                    if subscribed:
                        last_contact = received
                        deadline = monotonic() + 30
                if subscribed and gap_start and (backfill is None or not backfill.is_alive()):
                    backfill = Thread(target=_backfill, args=(gap_start, max(gap_start, gap_through), credentials,
                                                              emit, report, stop_event),
                                      name='alpaca-news-backfill', daemon=True)
                    backfill.start()
                    gap_start = None
        except websocket.WebSocketBadStatusException as exc:
            reason = _auth_reason(exc.status_code) or 'stream_handshake_failed'
            permission_failure = _auth_reason(exc.status_code) is not None
        except _ProviderError as exc:
            reason = exc.reason
        except (websocket.WebSocketException, OSError, ValueError, TypeError, RecursionError):
            reason = 'stream_disconnected'
        finally:
            if socket is not None:
                socket.shutdown()
        if permission_failure:
            report('rejected', connection='unavailable', reason=reason)
            break
        if stop_event.is_set():
            report('stopped', connection='stopped', reason=None)
            break
        gap_start = gap_start or last_contact
        report('disconnected', connection='disconnected', reason=reason, disconnected_at=_stamp(_now()))
        if stop_event.wait(2):
            report('stopped', connection='stopped', reason=None)
            break
    if backfill is not None:
        backfill.join(timeout=4)
