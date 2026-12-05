"""Local research dashboard and authenticated closed-bar ingress.

The listener is not a market feed. A recent submitted bar is not proof of an
independently verified live feed. No brokerage or order API is implemented.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from importlib.metadata import version
import math
import re
import sqlite3
import threading
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
from uuid import uuid4
from zoneinfo import ZoneInfo

from .context_summary import RECENT_RESOLUTION_BARS, summarize_stream
from .core import Bar, Engine, ENGINE_VERSION
from .decision_packet import (build_packet, canonical_json, decision_trigger, live_bar_reason,
                              live_market_status, normalize_position, quote_telemetry_at,
                              thread_market_snapshot)
from .presentation import PresentationProjector
from .journal_identity import COMPATIBLE_CORE_MIGRATIONS, COMPATIBLE_KNOWLEDGE_MIGRATIONS
from .journal_lock import JournalLock
from .jev import DEFAULT_MODEL, judge, typesafe_transport, unavailable, validate_recorded_result
from .timeframes import calendar, is_daily_fresh
from . import trade_threads, thread_monitor, thread_decisions
from .thread_decision_worker import ThreadDecisionRuntime

MAX_BODY = 65536
MAX_STREAMS = 64
# Pin the engine sources loaded by this process, not unrelated documentation commits.
_code_hash = hashlib.sha256()
for _name in ('core.py', 'advanced.py', 'observations.py', 'structures.py', 'explanations.py', 'presentation.py', 'service.py', 'feed.py', 'journal_lock.py', 'analytics.py', 'timeframes.py', 'robinhood.py', 'rh_runtime.py', 'provider_indicators.py', 'native_runtime.py', 'native_interpretation.py', 'context_summary.py', 'governance.py', 'news.py', 'decision_packet.py', 'jev.py', 'replay.py', 'trade_threads.py', 'thread_monitor.py', 'thread_decisions.py', 'thread_decision_worker.py', 'thread_dashboard.py', 'thread_recompute.py'):
    _path = Path(__file__).with_name(_name)
    if _path.exists():
        _code_hash.update(_name.encode() + b'\0' + _path.read_bytes())
CORE_SHA256 = _code_hash.hexdigest()
_ET = ZoneInfo('America/New_York')
_SIMULATED_EVIDENCE_MODES = frozenset({'public_time_simulated', 'synthetic'})
_EVIDENCE_RECEIPT_FIELDS = ('batch', 'received_at', 'transport_rtt_ms', 'created_to_received_ms')


def _strict_loads(raw):
    def reject(value):
        raise ValueError('nonfinite JSON value')
    return json.loads(raw, parse_constant=reject)


def _iso(value):
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')
    return value


def _datetime(value):
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        raise ValueError('timestamp must have a timezone')
    return dt.astimezone(timezone.utc)


def _decision_clock():
    return datetime.now(timezone.utc)


def _evidence_time(value):
    if isinstance(value, str):
        value = _datetime(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError('evidence timestamp must have a timezone')
    return value.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def _evidence_stream_key(value):
    if (not isinstance(value, (list, tuple)) or len(value) != 3 or
            any(not isinstance(part, str) or not part for part in value)):
        raise ValueError('evidence stream key must be (source, symbol, timeframe)')
    return tuple(value)


def _stream_freshness(last_dt, now, timeframe):
    age = (now - last_dt).total_seconds()
    seconds = int(timeframe) * 60 if timeframe.isdigit() else 86400
    if age < -5:
        return 'FUTURE', age
    if timeframe == 'D':
        try:
            return ('RECENT' if is_daily_fresh(last_dt, now) else 'STALE'), age
        except ValueError:
            pass
    return ('STALE' if age > max(120, seconds * 2) else 'RECENT'), age


def normalize(payload, webhook=False):
    if not isinstance(payload, dict):
        raise ValueError('expected a JSON object')
    if payload.get('bar_closed', True) is not True or payload.get('final', True) is not True:
        raise ValueError('only final closed bars are accepted')
    if webhook:
        if payload.get('schema') != 'ai-agent-lens/v1':
            raise ValueError('expected ai-agent-lens/v1 schema')
        candle = payload.get('candle')
        if not isinstance(candle, dict):
            raise ValueError('missing candle')
        data = {key: candle.get(key) for key in ('open','high','low','close','volume')}
        data.update({key: payload.get(key) for key in ('symbol','timeframe','time')})
        data['source'] = 'tradingview'
    else:
        data = {key: payload[key] for key in ('symbol','timeframe','time','open','high','low','close') if key in payload}
        data.update(volume=payload.get('volume', 0), source=payload.get('source', 'manual'))
    for key in ('symbol', 'timeframe', 'source'):
        value = data.get(key)
        if not isinstance(value, str) or not value or len(value) > 128 or any(ord(c) < 32 for c in value):
            raise ValueError(f'invalid {key}')
    try:
        return Bar.from_dict(data)
    except (TypeError, KeyError, OverflowError) as exc:
        raise ValueError('invalid bar fields') from exc


class Journal:
    """One transactional SQLite journal; stream engines are rebuilt on restart.

    Corrections are rejected rather than silently rewriting the historical
    signal tape. Import revised data into a separate research database.
    """
    def __init__(self, db_path, config=None, display_config=None):
        self.config = config
        self.display_config=PresentationProjector(**({'min_priority':3,**(display_config or {})})).snapshot()['config']
        self.lock = threading.RLock()
        self.conn = None
        self._file_lock = None
        self._news_status = {'connection': 'disabled'}
        self._thread_runtime = thread_monitor.ThreadMonitorRuntime(self)
        self._thread_jev = ThreadDecisionRuntime(self)
        self._thread_source_provenance = {}
        self._decision_worker = None
        self._decision_run_id = uuid4().hex
        self._decision_transport = None
        self._decision_model = DEFAULT_MODEL
        self._decision_position = None
        self._decision_enabled = False
        self._decision_stopping = False
        self._decision_in_flight = 0
        try:
            if str(db_path) != ':memory:':
                db_path = Path(db_path).expanduser().resolve()
                self._file_lock = JournalLock(db_path)
            self._initialize(db_path, config)
        except BaseException:
            self.close()
            raise

    def _initialize(self, db_path, config):
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        if self._file_lock is not None:
            self._file_lock.verify(db_path)
        self.conn.execute('PRAGMA journal_mode=WAL')
        self.conn.execute('''CREATE TABLE IF NOT EXISTS bars (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL, timeframe TEXT NOT NULL, source TEXT NOT NULL,
            time TEXT NOT NULL, payload TEXT NOT NULL, received_at TEXT NOT NULL,
            historical_import INTEGER,
            UNIQUE(symbol,timeframe,source,time))''')
        columns = {column[1] for column in self.conn.execute('PRAGMA table_info(bars)')}
        if 'historical_import' not in columns:
            self.conn.execute('ALTER TABLE bars ADD COLUMN historical_import INTEGER')
        self.conn.execute("""CREATE TABLE IF NOT EXISTS synthetic_bar_visibility (
            bar_seq INTEGER PRIMARY KEY REFERENCES bars(seq), known_at TEXT NOT NULL)""")
        self.conn.execute('''CREATE TABLE IF NOT EXISTS observation_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL, timeframe TEXT NOT NULL, source TEXT NOT NULL,
            time TEXT NOT NULL, kind TEXT NOT NULL, original TEXT, incoming TEXT NOT NULL,
            received_at TEXT NOT NULL, last_received_at TEXT NOT NULL,
            fingerprint TEXT NOT NULL UNIQUE, after_bar_seq INTEGER NOT NULL, occurrences INTEGER NOT NULL DEFAULT 1)''')
        self.conn.execute('''CREATE TABLE IF NOT EXISTS transport (
            source TEXT NOT NULL, symbol TEXT NOT NULL, timeframe TEXT NOT NULL,
            status TEXT NOT NULL, checked_at TEXT NOT NULL, rows INTEGER NOT NULL,
            error TEXT, rtt_ms REAL, PRIMARY KEY(source,symbol,timeframe))''')
        transport_cols = {row[1] for row in self.conn.execute('PRAGMA table_info(transport)')}
        if 'rtt_ms' not in transport_cols:
            self.conn.execute('ALTER TABLE transport ADD COLUMN rtt_ms REAL')
        self.conn.execute('''CREATE TABLE IF NOT EXISTS quote_telemetry (
            symbol TEXT PRIMARY KEY,
            bid REAL NOT NULL, ask REAL NOT NULL, mid REAL NOT NULL,
            spread REAL NOT NULL, spread_bps REAL NOT NULL,
            transport_rtt_ms REAL, checked_at TEXT NOT NULL)''')
        self.conn.execute('CREATE TABLE IF NOT EXISTS native_snapshots (id INTEGER PRIMARY KEY AUTOINCREMENT, slot_key TEXT NOT NULL, payload TEXT NOT NULL, after_bar_seq INTEGER NOT NULL)')
        self.conn.execute('CREATE INDEX IF NOT EXISTS native_slot_index ON native_snapshots(slot_key,id)')
        self.conn.execute('CREATE TABLE IF NOT EXISTS acquisitions (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, payload TEXT NOT NULL, after_bar_seq INTEGER NOT NULL)')
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS evidence (
                id INTEGER PRIMARY KEY,
                kind TEXT NOT NULL, scope TEXT NOT NULL, symbol TEXT,
                scope_key TEXT NOT NULL, source TEXT NOT NULL,
                original_id TEXT NOT NULL, version TEXT NOT NULL,
                event_at TEXT NOT NULL, received_at TEXT NOT NULL, mode TEXT NOT NULL,
                stream_source TEXT, stream_timeframe TEXT, payload TEXT NOT NULL,
                UNIQUE(kind,source,scope_key,original_id,version)
            )""")
        self.conn.execute("""
            CREATE INDEX IF NOT EXISTS evidence_scope_cutoff ON evidence(scope_key, received_at, event_at)
        """)
        self.conn.execute("""
            CREATE INDEX IF NOT EXISTS evidence_news_lineage
            ON evidence(source, original_id, event_at)
            WHERE kind='news' AND scope='symbol'
        """)
        self.conn.execute("""
            CREATE INDEX IF NOT EXISTS evidence_stream_quote ON
                evidence(kind, scope_key, stream_source, stream_timeframe, received_at)
        """)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS market_attempts (
                kind TEXT NOT NULL, scope_key TEXT NOT NULL, stream_source TEXT NOT NULL,
                stream_timeframe TEXT NOT NULL, received_at TEXT NOT NULL, evidence_id INTEGER NOT NULL,
                PRIMARY KEY(kind, scope_key, stream_source, stream_timeframe, received_at, evidence_id)
            ) WITHOUT ROWID
        """)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS decision_packets (
                packet_id TEXT PRIMARY KEY, source TEXT NOT NULL, symbol TEXT NOT NULL,
                timeframe TEXT NOT NULL, position_key TEXT NOT NULL, mode TEXT NOT NULL,
                as_of TEXT NOT NULL, trigger_key TEXT NOT NULL, run_id TEXT NOT NULL,
                packet TEXT NOT NULL, jev TEXT NOT NULL
            )
        """)
        self.conn.execute("""
            CREATE INDEX IF NOT EXISTS decision_packet_slot ON decision_packets(
                source, symbol, timeframe, position_key, mode, as_of DESC
            )
        """)
        trade_threads.initialize_thread_ledger(self.conn)
        thread_monitor.initialize_monitor(self.conn)
        thread_decisions.initialize_thread_decisions(self.conn)
        self.conn.execute('CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        identity = {'exchange_calendars_version': version('exchange-calendars'), 'config_hash': Engine(config).config_hash,
                    'engine_version': ENGINE_VERSION, 'core_sha256': CORE_SHA256,
                    'knowledge_sha256': Engine(config).snapshot()['knowledge_version'],
                    'display_config':json.dumps(self.display_config,sort_keys=True)}
        saved = dict(self.conn.execute('SELECT key,value FROM metadata'))
        if saved:
            saved_core = saved.get('core_sha256')
            saved_knowledge = saved.get('knowledge_sha256')
            target_knowledge = identity['knowledge_sha256']
            if (saved_core, CORE_SHA256) in COMPATIBLE_CORE_MIGRATIONS:
                saved['core_sha256'] = CORE_SHA256
                if (saved_knowledge, target_knowledge) in COMPATIBLE_KNOWLEDGE_MIGRATIONS:
                    saved['knowledge_sha256'] = target_knowledge
            if any(saved.get(key) != value for key, value in identity.items()):
                raise ValueError('journal rule/config/code identity differs or is missing; use a new database')
            if saved_core != CORE_SHA256:
                self.conn.execute("UPDATE metadata SET value=? WHERE key='core_sha256'", (CORE_SHA256,))
                if saved_knowledge != target_knowledge:
                    self.conn.execute("UPDATE metadata SET value=? WHERE key='knowledge_sha256'",
                                      (target_knowledge,))
                self.conn.execute("""
                    UPDATE evidence SET scope_key='simulated:' || scope_key
                    WHERE mode IN (?,?) AND scope_key NOT LIKE 'simulated:%'
                    """, tuple(sorted(_SIMULATED_EVIDENCE_MODES)))
                self.conn.execute("""
                    INSERT OR IGNORE INTO market_attempts
                    SELECT kind, scope_key, stream_source, stream_timeframe, received_at, id FROM evidence
                    WHERE kind IN ('quote','level2') AND scope_key LIKE 'symbol:%'
                          AND stream_source IS NOT NULL AND stream_timeframe IS NOT NULL
                    """)
        if not saved and self.conn.execute('SELECT COUNT(*) FROM bars').fetchone()[0]:
            raise ValueError('legacy journal has no code identity; use a new database')
        self.conn.executemany('INSERT OR IGNORE INTO metadata(key,value) VALUES(?,?)', identity.items())
        self.identity = identity
        self.conn.commit()
        self.streams = {}
        self._acquisition_flags = {}
        self._coverage_starts = {}
        self._quote_telemetry = {}
        self._last_quotes_rtt_ms = None
        self._last_quotes_checked_at = None
        for (raw,) in self.conn.execute('SELECT payload FROM acquisitions ORDER BY id'):
            self._remember_acquisition(json.loads(raw))
        for row in self.conn.execute(
            'SELECT symbol,bid,ask,mid,spread,spread_bps,transport_rtt_ms,checked_at FROM quote_telemetry'
        ):
            self._quote_telemetry[row[0]] = {
                'bid': row[1], 'ask': row[2], 'mid': row[3], 'spread': row[4],
                'spread_bps': row[5], 'transport_rtt_ms': row[6], 'checked_at': row[7],
            }
            if row[6] is not None and (self._last_quotes_checked_at is None or row[7] >= self._last_quotes_checked_at):
                self._last_quotes_rtt_ms = row[6]
                self._last_quotes_checked_at = row[7]
        self._rebuild()

    def _new(self):
        return {'engine': Engine(self.config), 'bars': deque(maxlen=300),
                'target_parents': deque(maxlen=RECENT_RESOLUTION_BARS),
                'display':PresentationProjector(**self.display_config), 'events': deque(maxlen=500), 'bar_count': 0, 'received_at': None}

    def _apply(self, data, received_at, bar_seq=None):
        key = (data['symbol'], data['timeframe'], data['source'])
        stream = self.streams.setdefault(key, self._new())
        events = self._update_stream(stream, data)
        # Do not mutate engine-owned or already published historical objects.
        if bar_seq is None:
            bar_seq = self.conn.execute('SELECT COALESCE(MAX(seq),0)+1 FROM bars').fetchone()[0]
        known_at_receipt = self.conn.execute(
            'SELECT 1 FROM observation_audit WHERE symbol=? AND timeframe=? AND source=? AND after_bar_seq<? LIMIT 1',
            (*key, bar_seq)).fetchone()
        if known_at_receipt:
            events = [{**event, 'data_quality': ('DATA_QUALITY_UNKNOWN' if event.get('data_quality')=='DATA_QUALITY_UNKNOWN' else 'known_revision_or_late_data'),
                       'data_quality_flags': sorted(set(event.get('data_quality_flags',[])+[event.get('data_quality','INTERPOLATION_UNSPECIFIED'),'known_revision_or_late_data'])),
                       'interpretation_basis': 'first_received_bars_not_recomputed'}
                      for event in events]
        self._append_stream_events(stream, events)
        stream['received_at'] = received_at
        return events

    @staticmethod
    def _update_stream(stream, data):
        engine = stream['engine']
        pending_targets = tuple(engine.projections)
        events = engine.update(Bar.from_dict(data))
        closed_targets = {event['parent_id'] for event in events if event['family'] == 'measured_move'}
        # The engine removes a projection when it emits a terminal child. Keep its
        # actual confirmation for the five-bar resolution window, including on rebuild.
        stream['target_parents'].append({
            event['id']: event for event in pending_targets if event['id'] in closed_targets
        })
        stream['bars'].append(data)
        stream['bar_count'] += 1
        return events

    @staticmethod
    def _append_stream_events(stream, events):
        stream['events'].extend(events)
        stream['display'].update(events)

    def replay_bars(self, cutoff):
        """Read first versions with explicit simulated or observed visibility."""
        with self.lock:
            rows = self.conn.execute("""
                SELECT seq, payload, received_at, historical_import, v.known_at FROM bars
                LEFT JOIN synthetic_bar_visibility v ON v.bar_seq=bars.seq
                WHERE substr(time,1,19)<=? ORDER BY seq
                """, (_iso(cutoff)[:19],)).fetchall()
            legacy = self._legacy_historical_receipts() if any(row[3] is None for row in rows) else {}
        streams = {}
        for seq, raw, receipt, historical, assumed in rows:
            bar = json.loads(raw)
            closed = _datetime(bar['time'])
            if closed > cutoff:
                continue
            source, symbol, timeframe = key = (bar['source'], bar['symbol'], bar['timeframe'])
            received = _datetime(receipt)
            if historical is None:
                historical = source.startswith('synthetic') or any(
                    lower < seq <= upper and received >= acquired
                    for lower, upper, acquired in legacy.get((source, symbol, timeframe, closed), ()))
            visibility = 'synthetic' if historical and source.startswith('synthetic') else (
                'historical_reconstruction' if historical else 'observed')
            known = _datetime(assumed) if assumed else closed if historical else max(closed, received)
            streams.setdefault(key, []).append((bar, known, receipt if assumed or not historical else None,
                                                 visibility))
        return streams

    def _legacy_historical_receipts(self):
        """Recognize old Robinhood backfills by their exact acquisition manifests."""
        records = self.conn.execute('SELECT payload,after_bar_seq FROM acquisitions ORDER BY id').fetchall()
        boundaries = [seq for _, seq in records]
        boundaries.append(self.conn.execute('SELECT COALESCE(MAX(seq),0) FROM bars').fetchone()[0])
        matches = {}
        for index, (raw, lower) in enumerate(records):
            acquisition = json.loads(raw)
            source = acquisition['source']
            if not source.startswith('robinhood:'):
                continue
            acquired = _datetime(acquisition['received_at'])
            requested = _datetime(acquisition['cutoff'])
            if requested.astimezone(_ET).date() >= acquired.astimezone(_ET).date():
                continue
            upper = boundaries[index + 1]
            for item in acquisition['bar_provenance']:
                closed = _datetime(item['time'])
                if closed <= requested:
                    key = (source, item['symbol'], acquisition['timeframe'], closed)
                    matches.setdefault(key, []).append((lower, upper, acquired))
        return matches

    def _rebuild(self):
        self.streams = {}
        for seq, text, received_at in self.conn.execute('SELECT seq,payload,received_at FROM bars ORDER BY seq'):
            self._apply(json.loads(text), received_at, seq)

    def ingest(self, payload, webhook=False, *, historical_import=False, synthetic_known_at=None):
        bar = normalize(payload, webhook)
        data = {key: _iso(getattr(bar, key)) for key in
                ('symbol','timeframe','time','open','high','low','close','volume','source')}
        # Normalize identity timestamps even if core preserves an equivalent offset.
        data['time'] = _iso(_datetime(data['time']))
        if synthetic_known_at is not None:
            synthetic_known_at = _evidence_time(synthetic_known_at)
            if (webhook or not historical_import or not data['source'].startswith('synthetic') or
                    _datetime(synthetic_known_at) < _datetime(data['time'])):
                raise ValueError('simulated bar visibility requires synthetic historical import after close')
        encoded = json.dumps(data, sort_keys=True, separators=(',', ':'), allow_nan=False)
        key = (data['symbol'], data['timeframe'], data['source'])
        now_dt = datetime.now(timezone.utc)
        if (_datetime(data['time']) - now_dt).total_seconds() > 5:
            raise ValueError('future close time rejected; submit only completed bars')
        now = _iso(now_dt)
        with self.lock:
            if key not in self.streams and len(self.streams) >= MAX_STREAMS:
                raise ValueError('stream limit reached (64); use a separate journal')
            existing = self.conn.execute("""SELECT payload, v.known_at FROM bars
                LEFT JOIN synthetic_bar_visibility v ON v.bar_seq=bars.seq
                WHERE symbol=? AND timeframe=? AND source=? AND time=?""", (*key, data['time'])).fetchone()
            if existing:
                if json.loads(existing[0]) != data or existing[1] != synthetic_known_at:
                    raise ValueError('bar revision rejected; use separate corrected-history database')
                return {'ok': True, 'duplicate': True, 'events': []}
            last = self.conn.execute('SELECT time FROM bars WHERE symbol=? AND timeframe=? AND source=? ORDER BY seq DESC LIMIT 1', key).fetchone()
            if last and _datetime(data['time']) <= _datetime(last[0]):
                raise ValueError('out-of-order bar rejected')
            try:
                events = self._apply(data, now)
                inserted = self.conn.execute(
                    'INSERT INTO bars(symbol,timeframe,source,time,payload,received_at,historical_import)'
                    ' VALUES(?,?,?,?,?,?,?)', (*key, data['time'], encoded, now, int(historical_import)))
                if synthetic_known_at is not None:
                    self.conn.execute('INSERT INTO synthetic_bar_visibility VALUES (?,?)',
                                      (inserted.lastrowid, synthetic_known_at))
                if not historical_import and not data['source'].startswith('synthetic'):
                    self._queue_thread_wake('bar', symbol=data['symbol'], event_ref=inserted.lastrowid,
                                           known_at=max(now_dt, _datetime(data['time'])), payload=data)
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                self._rebuild()
                raise
            return {'ok': True, 'duplicate': False, 'events': events}

    def ingest_observation(self, payload, *, historical_import=False):
        """Feed ingestion: quarantine valid corrections without rewriting the tape.

        Quarantine is sticky across restarts. Review/replay corrected data in a
        separate journal; this API never automatically resolves an audit entry.
        Only the normalized bar whitelist is persisted, never transport secrets.
        """
        bar = normalize(payload)
        data = {key: _iso(getattr(bar, key)) for key in
                ('symbol','timeframe','time','open','high','low','close','volume','source')}
        data['time'] = _iso(_datetime(data['time']))
        now_dt = datetime.now(timezone.utc)
        if (_datetime(data['time']) - now_dt).total_seconds() > 5:
            raise ValueError('future close time rejected; submit only completed bars')
        key = (data['symbol'], data['timeframe'], data['source'])
        with self.lock:
            existing = self.conn.execute(
                'SELECT payload FROM bars WHERE symbol=? AND timeframe=? AND source=? AND time=?',
                (*key, data['time'])).fetchone()
            original = json.loads(existing[0]) if existing else None
            last = self.conn.execute(
                'SELECT time FROM bars WHERE symbol=? AND timeframe=? AND source=? ORDER BY seq DESC LIMIT 1',
                key).fetchone()
            kind = ('revision' if existing and original != data else
                    'late_arrival' if not existing and last and
                    _datetime(data['time']) <= _datetime(last[0]) else None)
            if kind is None:
                result = self.ingest(data, historical_import=historical_import)
                quality = self._data_quality(key)
                return {**result, 'quarantined': False,
                        'data_quality': quality['interpretation_status']}
            audit = dict(symbol=data['symbol'], timeframe=data['timeframe'], source=data['source'],
                         time=data['time'], kind=kind, original=original, incoming=data)
            canonical = json.dumps(audit, sort_keys=True, separators=(',', ':'), allow_nan=False)
            fingerprint = hashlib.sha256(canonical.encode()).hexdigest()
            now = _iso(now_dt)
            prior = self.conn.execute(
                'SELECT id,received_at,occurrences FROM observation_audit WHERE fingerprint=?',
                (fingerprint,)).fetchone()
            try:
                if prior:
                    self.conn.execute(
                        'UPDATE observation_audit SET occurrences=occurrences+1,last_received_at=? WHERE fingerprint=?',
                        (now, fingerprint))
                    audit_id, received_at, count = prior
                    count += 1
                else:
                    cursor = self.conn.execute(
                        'INSERT INTO observation_audit(symbol,timeframe,source,time,kind,original,incoming,received_at,last_received_at,fingerprint,after_bar_seq) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                        (*key, data['time'], kind,
                         json.dumps(original, sort_keys=True) if original is not None else None,
                         json.dumps(data, sort_keys=True, allow_nan=False), now, now, fingerprint,
                         self.conn.execute('SELECT COALESCE(MAX(seq),0) FROM bars').fetchone()[0]))
                    audit_id, received_at, count = cursor.lastrowid, now, 1
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise
            audit.update(id=audit_id, received_at=received_at, last_received_at=now,
                         fingerprint=fingerprint, occurrences=count)
            return {'ok': True, 'quarantined': True, 'duplicate': bool(prior),
                    'events': [], 'audit': audit, 'data_quality': 'known_revision_or_late_data'}

    def record_transport(self, source, symbol, status, checked_at, rows, error=None, timeframe='1', rtt_ms=None):
        """Record response health separately from quote freshness. Never store exceptions."""
        if status not in ('success', 'empty', 'error'):
            raise ValueError('invalid transport status')
        if isinstance(rows, bool) or not isinstance(rows, int) or rows < 0:
            raise ValueError('invalid transport rows')
        if rtt_ms is not None:
            if isinstance(rtt_ms, bool) or not isinstance(rtt_ms, (int, float)) or not math.isfinite(rtt_ms) or rtt_ms < 0:
                raise ValueError('invalid transport rtt_ms')
            rtt_ms = round(float(rtt_ms), 2)
        for value in (source, symbol, timeframe):
            if not isinstance(value, str) or not value or len(value)>128 or any(ord(c)<32 for c in value):
                raise ValueError('invalid transport stream')
        checked_at = _iso(_datetime(_iso(checked_at)))
        with self.lock:
            self.conn.execute(
                """INSERT INTO transport(source,symbol,timeframe,status,checked_at,rows,error,rtt_ms)
                   VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(source,symbol,timeframe) DO UPDATE SET
                   status=excluded.status,checked_at=excluded.checked_at,rows=excluded.rows,
                   error=excluded.error,rtt_ms=excluded.rtt_ms
                   WHERE excluded.checked_at>=transport.checked_at""",
                (source,symbol,timeframe,status,checked_at,rows,'transport_error' if status=='error' else None,rtt_ms))
            self.conn.commit()

    def _transport(self):
        return [dict(source=row[0],symbol=row[1],timeframe=row[2],status=row[3],
                     checked_at=row[4],last_response_rows=row[5],error=row[6],
                     transport_rtt_ms=row[7])
                for row in self.conn.execute(
                    'SELECT source,symbol,timeframe,status,checked_at,rows,error,rtt_ms FROM transport ORDER BY source,symbol,timeframe')]

    def record_quote_telemetry(self, telemetry, *, rtt_ms=None, checked_at=None):
        """Persist latest quote spread telemetry separately from closed OHLC bars."""
        if not isinstance(telemetry, dict):
            raise ValueError('quote telemetry must be a dict')
        if rtt_ms is not None:
            if isinstance(rtt_ms, bool) or not isinstance(rtt_ms, (int, float)) or not math.isfinite(rtt_ms) or rtt_ms < 0:
                raise ValueError('invalid quote rtt_ms')
            rtt_ms = round(float(rtt_ms), 2)
        checked_at = _iso(_datetime(_iso(checked_at))) if checked_at is not None else _iso(datetime.now(timezone.utc))
        rows = []
        for symbol, item in telemetry.items():
            if not isinstance(symbol, str) or not symbol or len(symbol) > 128 or any(ord(c) < 32 for c in symbol):
                raise ValueError('invalid quote symbol')
            if not isinstance(item, dict):
                raise ValueError('invalid quote telemetry entry')
            vals = {}
            for field in ('bid', 'ask', 'mid', 'spread', 'spread_bps'):
                value = item.get(field)
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                    raise ValueError(f'invalid quote {field}')
                if field in ('bid', 'ask', 'mid') and value <= 0:
                    raise ValueError(f'invalid quote {field}')
                if field in ('spread', 'spread_bps') and value < 0:
                    raise ValueError(f'invalid quote {field}')
                vals[field] = float(value)
            if vals['ask'] < vals['bid']:
                raise ValueError('invalid quote ask < bid')
            rows.append((symbol, vals['bid'], vals['ask'], vals['mid'], vals['spread'], vals['spread_bps'], rtt_ms, checked_at))
        with self.lock:
            if rtt_ms is not None and (self._last_quotes_checked_at is None or checked_at >= self._last_quotes_checked_at):
                self._last_quotes_rtt_ms = rtt_ms
                self._last_quotes_checked_at = checked_at
            for row in rows:
                self.conn.execute(
                    """INSERT INTO quote_telemetry(symbol,bid,ask,mid,spread,spread_bps,transport_rtt_ms,checked_at)
                       VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(symbol) DO UPDATE SET
                       bid=excluded.bid,ask=excluded.ask,mid=excluded.mid,spread=excluded.spread,
                       spread_bps=excluded.spread_bps,transport_rtt_ms=excluded.transport_rtt_ms,
                       checked_at=excluded.checked_at
                       WHERE excluded.checked_at>=quote_telemetry.checked_at""",
                    row,
                )
            self.conn.commit()
            for row in self.conn.execute(
                'SELECT symbol,bid,ask,mid,spread,spread_bps,transport_rtt_ms,checked_at FROM quote_telemetry'
            ):
                self._quote_telemetry[row[0]] = {
                    'bid': row[1], 'ask': row[2], 'mid': row[3], 'spread': row[4],
                    'spread_bps': row[5], 'transport_rtt_ms': row[6], 'checked_at': row[7],
                }

    def news_prior_versions(self, event):
        """Find scoped versions of the same provider article across Journal restarts."""
        cutoff = _evidence_time(event['event_at'])
        with self.lock:
            rows = self.conn.execute("""
                SELECT id,symbol,source,original_id,version,event_at,received_at,mode,payload
                FROM evidence WHERE kind='news' AND scope='symbol'
                  AND source=? AND original_id=? AND event_at<=?
                """, (event['source'], str(event['original_id']), cutoff)).fetchall()
        return [dict(id=row[0], symbol=row[1], source=row[2], original_id=row[3], version=row[4],
                     event_at=row[5], received_at=row[6], mode=row[7], payload=json.loads(row[8]))
                for row in rows]

    def _news_version_key(self, identity):
        # Older journals used the provider's verbatim timestamp as the version
        # key. Keep their evidence IDs stable when a canonical resend arrives.
        from .news import canonical_news_version

        legacy = self.conn.execute("""
            SELECT version, payload FROM evidence
            WHERE kind=? AND source=? AND scope_key=? AND original_id=?
            """, identity[:4])
        for version, payload in legacy:
            raw = json.loads(payload).get('raw', {})
            if version == identity[4]:
                return version
            if not isinstance(raw, dict) or 'version' in raw or raw.get('updated_at', raw.get('created_at')) != version:
                continue
            try:
                if canonical_news_version(version) == identity[4]:
                    return version
            except (ValueError, OverflowError):
                continue
        return identity[4]

    def _record_market_attempt(self, kind, scope_key, stream_source, stream_timeframe, received_at, ident):
        if kind in ('quote', 'level2') and scope_key.startswith('symbol:') and stream_source is not None:
            self.conn.execute("INSERT OR IGNORE INTO market_attempts VALUES (?,?,?,?,?,?)",
                              (kind, scope_key, stream_source, stream_timeframe, received_at, ident))

    def append_evidence(self, record):
        """Append a provider version once and keep its earliest observed receipt."""
        kind, scope, source = (record[key] for key in ('kind', 'scope', 'source'))
        original_id, version = (record[key] for key in ('original_id', 'version'))
        symbol = record.get('symbol')
        mode = record['mode']
        if any(not isinstance(value, str) or not value for value in (kind, source, mode)):
            raise ValueError('invalid evidence kind, source or mode')
        if any(type(value) not in (int, str) or not str(value) for value in (original_id, version)):
            raise ValueError('invalid evidence original ID or version')
        if scope == 'symbol' and isinstance(symbol, str) and symbol:
            scope_key = f'symbol:{symbol}'
        elif scope == 'shared' and symbol is None:
            scope_key = 'shared'
        else:
            raise ValueError('evidence needs a symbol scope or an explicit shared scope')
        if mode in _SIMULATED_EVIDENCE_MODES:
            scope_key = f'simulated:{scope_key}'
        stream_source = stream_timeframe = None
        if record.get('stream_key') is not None:
            stream_source, stream_symbol, stream_timeframe = _evidence_stream_key(record['stream_key'])
            if stream_symbol != symbol:
                raise ValueError('evidence stream key and symbol differ')
        event_at = _evidence_time(record['event_at'])
        received_at = _evidence_time(record['received_at'])
        if not isinstance(record['payload'], dict):
            raise ValueError('evidence payload must be a dict')
        payload = record['payload']
        serialized = json.dumps(payload, sort_keys=True, allow_nan=False)
        identity = kind, source, scope_key, str(original_id), str(version)
        with self.lock, self.conn:
            if kind == 'news' and isinstance(payload.get('raw'), dict) and 'version' not in payload['raw']:
                identity = (*identity[:4], self._news_version_key(identity))
            inserted = self.conn.execute("""
                INSERT INTO evidence(kind, source, scope_key, original_id, version, scope,
                                     symbol, event_at, received_at, mode, stream_source, stream_timeframe, payload)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(kind,source,scope_key,original_id,version) DO NOTHING
                """, (*identity, scope, symbol, event_at, received_at, mode, stream_source, stream_timeframe, serialized))
            if inserted.rowcount:
                id_ = inserted.lastrowid
                self._record_market_attempt(kind, scope_key, stream_source, stream_timeframe, received_at, id_)
                if mode not in _SIMULATED_EVIDENCE_MODES and kind in ('news', 'quote') and event_at <= received_at:
                    receipt = dict(record, id=id_, original_id=identity[3], version=identity[4],
                                   event_at=event_at, received_at=received_at)
                    self._queue_thread_wake(kind, symbol=symbol or '', event_ref=id_, known_at=received_at,
                                           payload=receipt if kind == 'news' else {'source': stream_source})
                return id_
            existing = self.conn.execute("""
                SELECT id, event_at, received_at, payload FROM evidence
                WHERE kind=? AND source=? AND scope_key=? AND original_id=? AND version=?
                """, identity).fetchone()
            id_, saved_event_at, saved_received_at, saved_payload = existing
            self._record_market_attempt(kind, scope_key, stream_source, stream_timeframe, received_at, id_)
            if received_at < saved_received_at and event_at == saved_event_at:
                previous = json.loads(saved_payload)
                # A resend can improve receipt provenance without revising the event version.
                immutable = {key: value for key, value in previous.items() if key not in _EVIDENCE_RECEIPT_FIELDS}
                incoming = {key: value for key, value in payload.items() if key not in _EVIDENCE_RECEIPT_FIELDS}
                if kind == 'news':
                    from .news import canonical_news_version

                    for fields in (immutable, incoming):
                        try:
                            fields.update({key: canonical_news_version(fields[key])
                                           for key in ('created_at', 'updated_at') if key in fields})
                        except (ValueError, OverflowError):
                            pass
                        raw = fields.get('raw')
                        if isinstance(raw, dict):
                            try:
                                fields['raw'] = {
                                    key: canonical_news_version(value) if key in ('created_at', 'updated_at') else value
                                    for key, value in raw.items()
                                }
                            except (ValueError, OverflowError):
                                pass
                    if 'holdings_coverage' not in immutable:
                        # Older normalizers omitted these derived fields. Keep
                        # the matching symbols, dates and holdings source in
                        # the comparison, along with the provider's raw data.
                        incoming.pop('holdings_coverage', None)
                        matches = incoming.get('relevance')
                        if isinstance(matches, list):
                            incoming['relevance'] = [
                                {key: value for key, value in match.items() if key != 'coverage'}
                                if isinstance(match, dict) and match.get('basis') == 'constituent' else match
                                for match in matches
                            ]
                if immutable == incoming:
                    self.conn.execute("""
                        UPDATE evidence SET received_at=?, mode=?, payload=? WHERE id=?
                        """, (received_at, mode, serialized, id_))
            return id_

    def evidence_at(self, stream_key, as_of, *, include_shared=False, lane='observed'):
        """Read versions in one evidence lane with event and receipt at or before the cutoff."""
        if lane not in ('observed', 'simulated'):
            raise ValueError('evidence lane must be observed or simulated')
        return self._evidence_at(stream_key, as_of, include_shared, lane)

    def replay_news_at(self, stream_key, as_of):
        """Read simulated news by assumed visibility, retaining its real import time."""
        return self._evidence_at(stream_key, as_of, False, 'replay_news')

    def _evidence_at(self, stream_key, as_of, include_shared, lane, *, since=None):
        source, symbol, timeframe = _evidence_stream_key(stream_key)
        cutoff = _evidence_time(as_of)
        lower = _evidence_time(since) if since is not None else None
        prefix = '' if lane == 'observed' else 'simulated:'
        guard = 'received_at<=?'
        order = 'received_at'
        if lane == 'replay_news':
            order = "json_extract(payload, '$.assumed_visible_at')"
            guard = f"kind='news' AND {order}>=event_at AND {order}<=?"
        with self.lock:
            rows = self.conn.execute(f"""
                SELECT id, kind, scope, symbol, source, original_id, version, event_at, received_at,
                       mode, stream_source, stream_timeframe, payload
                FROM evidence
                WHERE scope_key IN (?,?)
                  AND (stream_source IS NULL OR (stream_source=? AND stream_timeframe=?))
                  AND event_at<=? AND (? IS NULL OR event_at>=?) AND {guard}
                ORDER BY {order}, event_at, id
                """, (f'{prefix}symbol:{symbol}', f'{prefix}shared' if include_shared else None,
                      source, timeframe, cutoff, lower, lower, cutoff)).fetchall()
        return [
            dict(id=id_, kind=kind, scope=scope, symbol=symbol, source=source, original_id=original_id,
                 version=version, event_at=event_at, received_at=received_at, mode=mode,
                 stream_key=(stream_source, symbol, stream_timeframe) if stream_source else None,
                 payload=json.loads(payload))
            for id_, kind, scope, symbol, source, original_id, version, event_at, received_at,
                mode, stream_source, stream_timeframe, payload in rows
        ]

    def record_news_status(self, event):
        """Project the latest news transport observations for the running service."""
        with self.lock:
            self._news_status.update(event)

    def append_thread_event(self, event, *, expected_revision):
        with self.lock:
            revision = trade_threads.append_thread_event(self.conn, event, expected_revision=expected_revision)
            if event.get('mode', 'manual') == 'manual':
                current = self.conn.execute("""
                    SELECT e.operation_id,e.effective_at,e.recorded_at FROM trade_thread_events e
                    JOIN trade_thread_operation_ids a ON a.event_seq=e.seq WHERE a.operation_id=?
                    """, (event['operation_id'],)).fetchone()
                with self.conn:
                    self._queue_thread_wake('ledger', symbol=event['symbol'], event_ref=current[0],
                                           known_at=max(current[1:]), payload={})
            return revision

    def thread_at(self, thread_id, *, as_of):
        with self.lock:
            return trade_threads.thread_at(self.conn, thread_id, as_of=as_of)

    def threads_at(self, *, as_of):
        with self.lock:
            return trade_threads.threads_at(self.conn, as_of=as_of)

    def thread_market_at(self, symbol, *, as_of, mode='observed', source_provenance=None,
                         timeframes=None, lookback_sessions=12, tape=None):
        """Read one shared, cutoff-aware tape without mutating the Journal."""
        cutoff = _datetime(_evidence_time(as_of))
        if mode not in ('observed', 'replay'):
            raise ValueError('thread market mode must be observed or replay')
        if tape not in (None, 'observed', 'synthetic', 'historical'):
            raise ValueError('invalid Thread market tape')
        if type(lookback_sessions) is not int or lookback_sessions < 1:
            raise ValueError('lookback_sessions must be a positive integer')
        schedule = calendar()
        session = schedule.date_to_session(cutoff.astimezone(_ET).date().isoformat(), direction='previous')
        index = schedule.sessions.get_loc(session)
        first = schedule.sessions[max(0, index + 1 - lookback_sessions)]
        start = _iso(schedule.session_open(first).to_pydatetime())
        stamp = _evidence_time(cutoff)
        observed_scope = f'symbol:{symbol}' if tape != 'synthetic' else None
        simulated_scope = f'simulated:symbol:{symbol}' if mode == 'replay' and tape in (None, 'synthetic') else None
        with self.lock:
            rows = self.conn.execute("""
                SELECT seq, payload, received_at, historical_import, v.known_at FROM bars
                LEFT JOIN synthetic_bar_visibility v ON v.bar_seq=bars.seq
                WHERE symbol=? AND substr(time,1,19) BETWEEN ? AND ? ORDER BY seq
                """, (symbol, start[:19], stamp[:19])).fetchall()
            legacy = self._legacy_historical_receipts() if any(row[3] is None for row in rows) else {}
            quotes = self.conn.execute("""
                SELECT e.id,e.source,e.stream_source,e.event_at,e.received_at,e.mode,e.payload,
                       (SELECT MAX(a.received_at) FROM market_attempts a
                        WHERE a.kind='quote' AND a.scope_key=e.scope_key AND a.stream_source=e.stream_source
                          AND a.stream_timeframe=e.stream_timeframe AND a.evidence_id=e.id AND a.received_at<=?),
                       e.stream_timeframe
                FROM evidence e
                WHERE e.kind='quote' AND e.scope_key IN (?,?) AND e.stream_source IS NOT NULL
                  AND e.event_at BETWEEN ? AND ? AND e.received_at<=?
                """, (stamp, observed_scope, simulated_scope, _evidence_time(start), stamp, stamp)).fetchall()
        bars = []
        if tape == 'synthetic':
            quotes = [row for row in quotes if row[5] == 'synthetic']
        for seq, raw, receipt, historical, assumed in rows:
            if assumed and mode != 'replay':
                continue
            row = json.loads(raw)
            source = row['source']
            synthetic = source.startswith('synthetic')
            if (synthetic and tape in ('observed', 'historical')) or (not synthetic and tape == 'synthetic'):
                continue
            if historical is None:
                closed = _datetime(row['time'])
                matches = legacy.get((source, symbol, row['timeframe'], closed), ())
                observed = _datetime(receipt)
                historical = source.startswith('synthetic') or any(
                    lower < seq <= upper and observed >= acquired for lower, upper, acquired in matches)
            if historical and tape == 'observed':
                continue
            visibility = ('synthetic' if synthetic else 'historical_reconstruction') if historical else 'observed'
            bars.append(dict(row, id=f'bar:{seq}', received_at=receipt, visibility=visibility,
                             assumed_visible_at=assumed))
        provenance = self._thread_source_provenance if source_provenance is None else source_provenance
        market = thread_market_snapshot(symbol, bars, quotes, as_of=cutoff, mode=mode,
                                        streams=provenance, timeframes=timeframes,
                                        coverage_start=start)
        return dict(market, tape=tape) if tape is not None else market

    def configure_thread_monitor(self, *, source_provenance=None, live=False):
        """Configure exact price bases and optionally run the durable receipt worker."""
        with self.lock:
            self._thread_source_provenance = source_provenance or {}
            if live:
                self._thread_runtime.start()

    def _queue_thread_wake(self, kind, *, symbol, event_ref, known_at, payload):
        if thread_monitor.enqueue_wake(self.conn, kind, symbol=symbol, event_ref=event_ref,
                                       known_at=known_at, payload=payload):
            self._thread_runtime.ready.set()

    def drain_thread_monitor(self, *, as_of=None):
        """Process a bounded batch of actual receipts, retaining queued work on interruption."""
        def market_at(symbol, *, as_of):
            return self.thread_market_at(symbol, as_of=as_of, tape='observed',
                                         source_provenance=self._thread_source_provenance)

        with self.lock:
            processed = thread_monitor.drain_wakes(self.conn, as_of=as_of or datetime.now(timezone.utc),
                                                   market_at=market_at, on_signals=self._thread_jev.archive_rules)
        if processed:
            self.kick_thread_decisions()
        return processed

    def configure_thread_decisions(self, *, thread_ids=(), sources=(), transport=None, model=None):
        """Enable private Thread shadow inference for explicitly authorized IDs and sources."""
        self._thread_jev.start(thread_ids=thread_ids, sources=sources, transport=transport, model=model)

    def kick_thread_decisions(self):
        self._thread_jev.ready.set()

    def archived_thread_decision_at(self, thread_id, *, as_of, state_id=None, signal=None, market=None,
                                    include_recomputed=False):
        with self.lock:
            if signal is None:
                thread = self.thread_at(thread_id, as_of=as_of)
                if thread is None or (state_id is not None and state_id != thread['state_id']):
                    return None
                lane, tape = thread_monitor.thread_market_selection(thread, 'observed')
                market = self.thread_market_at(thread['symbol'], as_of=as_of, mode=lane, tape=tape)
                signal = self.thread_signals_at(thread_id, as_of=as_of, market=market)
            return thread_decisions.thread_decision_at(self.conn, thread_id, as_of=as_of, state_id=state_id,
                                                       signal=signal, market=market,
                                                       include_recomputed=include_recomputed)

    def build_thread_packet_at(self, thread_id, *, as_of, mode, source_provenance=None):
        """Assemble the runtime's causal packet locally, without write or provider call."""
        if mode not in ('live', 'replay', 'synthetic'):
            raise ValueError('invalid Thread decision assembly mode')
        lane = 'observed' if mode == 'live' else 'replay'
        with self.lock:
            thread = self.thread_at(thread_id, as_of=as_of)
            if thread is None:
                return None
            market_mode, tape = thread_monitor.thread_market_selection(thread, lane)
            market = self.thread_market_at(thread['symbol'], as_of=as_of, mode=market_mode, tape=tape,
                                           source_provenance=source_provenance)
            signal = self.thread_signals_at(thread_id, as_of=as_of, mode=lane, market=market)
            return self._thread_jev._market_packet(thread, signal, market, mode=mode)

    def thread_market_observations(self, stream, *, as_of, include_synthetic=False):
        with self.lock:
            return thread_decisions.thread_market_observations_at(
                self.conn, stream, as_of=as_of, include_synthetic=include_synthetic)

    def thread_signals_at(self, thread_id, *, as_of, mode='observed', source_provenance=None, market=None):
        """Read this Thread's causal rules and news through the same shared market snapshot."""
        with self.lock:
            thread = self.thread_at(thread_id, as_of=as_of)
            if thread is None:
                return None
            lane, tape = thread_monitor.thread_market_selection(thread, mode)
            if market is None or (tape is not None and (market.get('tape') != tape or market['mode'] != lane)):
                market = self.thread_market_at(thread['symbol'], as_of=as_of, mode=lane, tape=tape,
                                               source_provenance=source_provenance)
            return thread_monitor.signals_at(self.conn, thread_id, as_of=as_of, market_at=None,
                                             mode=mode, market=market)

    def thread_work_items(self, *, mode='observed', thread_id=None, status=None):
        with self.lock:
            return thread_monitor.work_items(self.conn, mode=mode, thread_id=thread_id, status=status)

    def claim_thread_work(self, *, as_of, mode='observed', lease_seconds=60, thread_ids=None):
        with self.lock:
            return thread_monitor.claim_work(self.conn, as_of=as_of, mode=mode, lease_seconds=lease_seconds,
                                             thread_ids=thread_ids)

    def finish_thread_work(self, work_id, claim_token, *, as_of, retry_at=None, detail=None):
        with self.lock:
            return thread_monitor.finish_work(self.conn, work_id, claim_token, as_of=as_of,
                                              retry_at=retry_at, detail=detail)

    def named_news_issuers_at(self, as_of):
        """Public issuer tags explicitly named in open Thread plans visible at receipt."""
        result = {}
        with self.lock:
            for thread in trade_threads.threads_at(self.conn, as_of=as_of):
                risk = thread['plan'].get('interruption_policy', {}).get('leadership_risk')
                if risk and thread['status'] == 'open':
                    result.setdefault(thread['symbol'], set()).update(risk['issuers'])
        return result

    def monitored_news_symbols(self):
        with self.lock:
            return tuple(sorted({symbol for symbol, *_ in self.streams} | {
                symbol for (symbol,) in self.conn.execute('SELECT DISTINCT symbol FROM trade_thread_events')
            }))

    def configure_decisions(self, *, enabled=False, position=None, transport=None, model=None):
        """Enable the server-side model explicitly for this Journal's lifetime."""
        if position is not None:
            position = normalize_position(position, position['symbol'])
        with self.lock:
            if self._decision_worker is not None:
                raise ValueError('decision worker is already configured')
            self._decision_position = position
            self._decision_enabled = enabled
            self._decision_model = model if model is not None else DEFAULT_MODEL
            self._decision_transport = (transport if transport is not None else typesafe_transport()) if enabled else None
            if self._decision_transport is not None:
                self._decision_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='pa-jev')

    def _decision_position_for(self, symbol, position):
        default = self._decision_position
        if position is None and default and default['symbol'] == symbol:
            position = default
        return normalize_position(position, symbol)

    def position_presets(self, symbol):
        flat = normalize_position(None, symbol)
        preset = self.decision_position(symbol)
        return {'flat': flat, **({'sample-long': preset} if preset['geometry_valid'] else {})}

    def has_stream(self, key):
        source, symbol, timeframe = key
        with self.lock:
            return (symbol, timeframe, source) in self.streams

    def decision_position(self, symbol):
        """Read the configured local scenario for the exact symbol."""
        with self.lock:
            return self._decision_position_for(symbol, None)

    def _decision_result(self, row, *, historical=False):
        if row is None:
            return None
        raw_packet, raw_jev, run_id = row
        packet = json.loads(raw_packet)
        result = validate_recorded_result(packet, json.loads(raw_jev))
        if result['status'] == 'pending' and run_id != self._decision_run_id:
            result = unavailable('worker_interrupted')
        if result['status'] == 'live' and (run_id != self._decision_run_id or historical):
            result['status'] = 'cached'
        return dict(packet=packet, jev=result)

    def _decision_record(self, packet_id):
        return self.conn.execute("""
            SELECT packet, jev, run_id FROM decision_packets WHERE packet_id=?
        """, (packet_id,)).fetchone()

    def decision_for_packet(self, packet_id):
        """Read a specific archived packet and model result, including late responses."""
        with self.lock:
            return self._decision_result(self._decision_record(packet_id))

    def latest_decision(self, stream_key, *, as_of=None, position=None, mode=None):
        """Read the latest exact stream/position slot visible at the requested cutoff."""
        source, symbol, timeframe = _evidence_stream_key(stream_key)
        if mode not in (None, 'live', 'replay', 'synthetic'):
            raise ValueError('invalid decision mode')
        cutoff = _evidence_time(as_of) if as_of is not None else None
        with self.lock:
            key = canonical_json(self._decision_position_for(symbol, position))
            row = self.conn.execute("""
                SELECT packet, jev, run_id FROM decision_packets
                WHERE source=? AND symbol=? AND timeframe=? AND position_key=?
                    AND (mode=? OR (? IS NULL AND mode<>'synthetic'))
                    AND (? IS NULL OR as_of<=?)
                ORDER BY as_of DESC, rowid DESC LIMIT 1
            """, (source, symbol, timeframe, key, mode, mode, cutoff, cutoff)).fetchone()
            output = self._decision_result(row, historical=cutoff is not None)
            if output is not None and cutoff is not None and output['packet']['mode'] == 'live':
                responded = output['jev'].get('responded_at')
                if responded is None or responded > cutoff:
                    output['jev'] = unavailable('no_model_response_at_cutoff')
            return output

    def archive_for_replay(self, key, replay_packet):
        """Find a frozen live packet with the same cutoff, position and evidence."""
        cutoff = replay_packet['as_of']
        with self.lock:
            rows = self.conn.execute("""
                SELECT packet, jev, run_id FROM decision_packets
                WHERE source=? AND symbol=? AND timeframe=? AND position_key=? AND mode='live' AND as_of=?
                ORDER BY rowid DESC
                """, (*key, canonical_json(replay_packet['position']), cutoff)).fetchall()
            for row in rows:
                archived = json.loads(row[0])
                if any(archived[field] != replay_packet[field] for field in (
                        'schema_version', 'instrument', 'technicals', 'quote', 'level2', 'pa',
                        'evidence_index', 'action_setups', 'fallback')):
                    continue
                if ({field: value for field, value in archived['news'].items() if field != 'connection'} !=
                    {field: value for field, value in replay_packet['news'].items() if field != 'connection'}):
                    continue
                result = self._decision_result(row, historical=True)
                responded = result['jev'].get('responded_at')
                if responded is None or _evidence_time(responded) > cutoff:
                    result['jev'] = unavailable('no_model_response_at_cutoff')
                return result
        return None

    def live_decision_status(self, key, packet, *, as_of=None):
        """Project present feed health and expiration without rewriting the frozen record."""
        source, symbol, timeframe = key
        as_of = as_of if as_of is not None else _decision_clock()
        cutoff = _evidence_time(as_of)
        attempts = {}
        with self.lock:
            connection = self._news_status['connection']
            tape = self.streams.get((symbol, timeframe, source))
            last_close = tape['bars'][-1]['time'] if tape else None
            record = self.conn.execute("""
                SELECT status, checked_at FROM transport WHERE source=? AND symbol=? AND timeframe=?
                """, key).fetchone()
            if record and _datetime(record[1]) > as_of:
                record = None
            for kind in ('quote', 'level2'):
                row = self.conn.execute("""
                    SELECT e.id, e.source, e.event_at, a.received_at, e.mode, e.payload
                    FROM market_attempts a JOIN evidence e ON e.id=a.evidence_id
                    WHERE a.kind=? AND a.scope_key=? AND a.stream_source=? AND a.stream_timeframe=? AND a.received_at<=?
                          AND e.stream_source=a.stream_source AND e.stream_timeframe=a.stream_timeframe
                    ORDER BY a.received_at DESC, e.event_at DESC, e.id DESC LIMIT 1
                    """, (kind, f'symbol:{symbol}', source, timeframe, cutoff)).fetchone()
                if row:
                    ident, provider, event_at, received_at, mode, payload = row
                    attempts[kind] = dict(id=ident, source=provider, event_at=event_at, received_at=received_at,
                                          mode=mode, payload=json.loads(payload), symbol=symbol)
        status = dict(as_of=cutoff, news_connection=connection,
                      market_transport=record[0] if record else 'unknown',
                      market_transport_checked_at=record[1] if record else None)
        current_market = live_market_status(attempts, as_of)
        offline = status['market_transport'] == 'error'
        invalidated = []
        for kind, item in current_market.items():
            if offline and item['status'] == 'available':
                item.update(status='unavailable', reason='transport_error')
            frozen = packet[kind] if packet else {}
            item['matches_packet'] = item['status'] == frozen.get('status') == 'available' and all(
                item.get(field) == frozen.get(field) for field in ('id', 'event_at'))
            if frozen.get('status') == 'available' and not item['matches_packet']:
                invalidated.append(item['reason'] or 'new_market_evidence_since_packet')
        if packet is None:
            return dict(status, **current_market, decision='unavailable', reason='no_decision_for_position')
        bar = packet['technicals']
        packet_close = bar['last_closed_at']
        changed = last_close != (_iso(_datetime(packet_close)) if packet_close else None)
        bars_reason = live_bar_reason(packet_close, timeframe, as_of)
        reason = ('transport_error' if offline else 'new_bar_since_packet' if changed else
                  invalidated[0] if invalidated else bars_reason or bar['reason'])
        current = ('stale' if offline or changed or invalidated or (reason and bar['status'] == 'available') else
                   'unavailable' if reason else 'current')
        return dict(status, **current_market, bars_reason=bars_reason, decision=current, reason=reason)

    def decision_depth(self, packet):
        """Read the exact archived ladder referenced by an authorized decision packet."""
        ref = packet['level2']['snapshot_ref']
        if ref is None:
            return None
        instrument = packet['instrument']
        with self.lock:
            row = self.conn.execute("""
                SELECT payload FROM evidence WHERE id=? AND kind='level2' AND
                    symbol=? AND stream_source=? AND stream_timeframe=?
            """, (ref['evidence_id'], instrument['symbol'], instrument['source'],
                  instrument['timeframe'])).fetchone()
        if row is None:
            return None
        payload = json.loads(row[0])
        if payload.get('snapshot_sha256') != ref['sha256'] or 'raw' not in payload:
            return None
        raw = payload['raw']
        return dict(ref, bids=raw.get('bids'), asks=raw.get('asks'))

    def evaluate_decision(self, stream, *, as_of, mode='live', position=None, news=None, allow_model=True):
        """Freeze one stream and queue an optional model call without blocking ingress."""
        key = (stream['source'], stream['symbol'], stream['timeframe'])
        since = _datetime(_evidence_time(as_of)) - timedelta(days=1)
        with self.lock:
            position = self._decision_position_for(stream['symbol'], position)
            rows = self._evidence_at(key, as_of, False, 'observed', since=since)
            if mode == 'replay':
                rows += self._evidence_at(key, as_of, False, 'replay_news', since=since)
            elif mode == 'synthetic':
                rows += self._evidence_at(key, as_of, False, 'simulated', since=since)
            # News can be read from the same view already used by the caller.
            if news is not None:
                rows = [row for row in rows if row['kind'] != 'news'] + list(news)
            packet = build_packet(dict(stream, rule_identity=self.identity,
                                       news_connection=self._news_status['connection']),
                                  rows, position, as_of=as_of, mode=mode)
            position_key = canonical_json(position)
            trigger = decision_trigger(packet)
            can_submit = self._decision_worker is not None and not self._decision_stopping
            if mode == 'live':
                previous = self.conn.execute("""
                    SELECT packet, jev, run_id, as_of, trigger_key FROM decision_packets
                    WHERE source=? AND symbol=? AND timeframe=? AND position_key=? AND mode='live'
                    ORDER BY as_of DESC, rowid DESC LIMIT 1
                """, (*key, position_key)).fetchone()
                if previous:
                    result = self._decision_result(previous[:3])
                    setup_retry = can_submit and result['jev'].get('reason') in (
                        'jev_disabled', 'jev_not_configured', 'worker_queue_full')
                    if packet['as_of'] < previous[3] or (trigger == previous[4] and not setup_retry):
                        return result
            record = self._decision_result(self._decision_record(packet['packet_id']), historical=mode == 'replay')
            if record is not None:
                return record
            if mode == 'replay' and (not self._decision_enabled or not allow_model):
                return dict(packet=packet, jev=unavailable('no_cached_model_decision'))
            if can_submit and self._decision_in_flight < 16:
                result = dict(unavailable(None), status='pending')
            else:
                if can_submit:
                    reason = 'worker_queue_full'
                else:
                    reason = 'jev_not_configured' if self._decision_enabled else 'jev_disabled'
                result = unavailable(reason)
            if mode == 'replay' and result['status'] == 'unavailable':
                return dict(packet=packet, jev=result)
            with self.conn:
                self.conn.execute("""
                    INSERT INTO decision_packets (
                        packet_id, source, symbol, timeframe, position_key, mode, as_of,
                        trigger_key, run_id, packet, jev
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                """, (packet['packet_id'], *key, position_key, mode, packet['as_of'], trigger,
                      self._decision_run_id, canonical_json(packet), canonical_json(result)))
            if result['status'] == 'pending':
                self._decision_in_flight += 1
                self._decision_worker.submit(self._judge_decision, packet)
            return dict(packet=packet, jev=result)

    def _judge_decision(self, packet):
        # Network activity never holds or acquires the Journal lock.
        result = judge(packet, transport=self._decision_transport, model=self._decision_model)
        with self.lock:
            try:
                with self.conn:
                    self.conn.execute('UPDATE decision_packets SET jev=? WHERE packet_id=? AND run_id=?',
                                      (canonical_json(result), packet['packet_id'], self._decision_run_id))
            finally:
                self._decision_in_flight -= 1

    def stop_decisions(self, *, cancel_pending=False):
        with self.lock:
            worker = self._decision_worker
            self._decision_stopping = True
        if worker is not None:
            worker.shutdown(wait=True, cancel_futures=cancel_pending)
        with self.lock:
            if worker is not None and self._decision_worker is worker:
                self._decision_worker = None
                self._decision_in_flight = 0
                with self.conn:
                    self.conn.execute("""
                        UPDATE decision_packets SET jev=? WHERE run_id=? AND json_extract(jev,'$.status')='pending'
                    """, (canonical_json(unavailable('worker_stopped')), self._decision_run_id))
            self._decision_stopping = False

    def _stream_quote_telemetry(self, source, symbol, timeframe, cutoff, session_date, legacy):
        row = self.conn.execute("""
            SELECT id, source, event_at, received_at, mode, payload FROM evidence
            WHERE kind='quote' AND scope_key=? AND stream_source=? AND stream_timeframe=?
              AND event_at<=? AND received_at<=? AND event_at<=received_at
            ORDER BY received_at DESC, event_at DESC, id DESC LIMIT 1
            """, (f'symbol:{symbol}', source, timeframe, cutoff, cutoff)).fetchone()
        if row:
            id_, provider, event_at, received_at, mode, raw = row
            if any(_datetime(stamp).astimezone(_ET).date() != session_date for stamp in (event_at, received_at)):
                return None, None
            payload = json.loads(raw)
            spread = payload.get('quote_spread_telemetry')
            if payload.get('status') == 'available' and spread:
                key = (source, symbol, timeframe)
                evidence = dict(id=id_, kind='quote', scope='symbol', source=provider, symbol=symbol,
                                stream_key=key, event_at=event_at, received_at=received_at,
                                mode=mode, payload=payload)
                diagnostic = dict(spread, checked_at=received_at, transport_rtt_ms=payload.get('transport_rtt_ms'))
                return diagnostic, quote_telemetry_at((evidence,), key, cutoff)
            return None, None
        if legacy and _datetime(legacy['checked_at']).astimezone(_ET).date() == session_date:
            has_provenance = self.conn.execute("""
                SELECT 1 FROM evidence WHERE kind='quote' AND scope_key=? AND stream_source IS NOT NULL LIMIT 1
                """, (f'symbol:{symbol}',)).fetchone()
            if not has_provenance:
                return legacy, None
        return None, None

    def record_native(self, record):
        # Snapshots are separate observations, never retroactively attached to PA events.
        with self.lock:
            seq=self.conn.execute('SELECT COALESCE(MAX(seq),0) FROM bars').fetchone()[0]
            cursor=self.conn.execute('INSERT INTO native_snapshots(slot_key,payload,after_bar_seq) VALUES(?,?,?)',
                (record['slot_key'],json.dumps(record,sort_keys=True,allow_nan=False),seq))
            self.conn.commit()
            return cursor.lastrowid

    def native_snapshot(self, limit=640):
        items=[]
        count=self.conn.execute('SELECT COUNT(DISTINCT slot_key) FROM native_snapshots').fetchone()[0]
        for ident,raw,seq in self.conn.execute('SELECT id,payload,after_bar_seq FROM native_snapshots WHERE id IN (SELECT MAX(id) FROM native_snapshots GROUP BY slot_key) ORDER BY id DESC LIMIT ?', (limit,)):
            item=dict(id=ident,after_bar_seq=seq,**json.loads(raw))
            item['point_count']=len(item['points']);item['points']=item['points'][-20:]
            item['points_truncated']=item['point_count']>20
            item['batch_count']=len(item['batches']);item['batches']=item['batches'][:10]
            item['batches_truncated']=item['batch_count']>10
            items.append(item)
        return dict(items=items,slot_count=count,limit=limit,truncated=count>limit,
                    notice='Native values inform current indicator context, never historical PA events. Source quality/warmup unknown; latest does not mean fresh.')

    def record_acquisition(self, evidence):
        """Persist normalized request/provenance, not credentials or raw transport errors."""
        required = {'source','symbols','timeframe','received_at','cutoff','status','quality','batches','bar_provenance'}
        if not isinstance(evidence,dict) or set(evidence)!=required:
            raise ValueError('invalid acquisition evidence')
        if evidence['status'] not in ('DATA_QUALITY_UNKNOWN','NO_USABLE_BARS','PARTIAL_DATA','ELIGIBLE_OBSERVATIONS'):
            raise ValueError('invalid acquisition status')
        encoded=json.dumps(evidence,sort_keys=True,allow_nan=False)
        with self.lock:
            seq=self.conn.execute('SELECT COALESCE(MAX(seq),0) FROM bars').fetchone()[0]
            cursor=self.conn.execute('INSERT INTO acquisitions(source,payload,after_bar_seq) VALUES(?,?,?)',
                                     (evidence['source'],encoded,seq))
            self.conn.commit()
            self._remember_acquisition(evidence)
            return cursor.lastrowid

    def _remember_acquisition(self, item):
        for symbol in item['symbols']:
            key=(symbol,item['timeframe'],item['source'])
            self._acquisition_flags.setdefault(key,set()).add(item['status'])
            starts=[b['request']['start_time'] for b in item['batches']
                    if symbol in b.get('request',{}).get('symbols',[]) and 'start_time' in b['request']]
            if starts:
                self._coverage_starts.setdefault(key,min(starts,key=_datetime))

    def coverage_start(self, symbol, timeframe, source):
        return self._coverage_starts.get((symbol,timeframe,source))

    def _acquisitions(self, limit=10):
        result=[]
        for row in self.conn.execute('SELECT id,payload FROM acquisitions ORDER BY id DESC LIMIT ?', (limit,)):
            item=dict(id=row[0],**json.loads(row[1]))
            item['provenance_count']=len(item['bar_provenance'])
            item['bar_provenance']=item['bar_provenance'][:20]
            item['batches_count']=len(item['batches']);item['batches']=item['batches'][:10]
            for field in ('interpolated_opens','interpolation_omitted_opens','interpolation_unknown_opens'):
                item['quality'].pop(field,None)
            item['snapshot_truncated']=True
            result.append(item)
        return result

    def _acquisition_status(self, key=None):
        # Sticky, incrementally cached quality. Detailed evidence remains in SQLite.
        statuses=set(self._acquisition_flags.get(key,set())) if key else set().union(*self._acquisition_flags.values())
        if key and key[2].endswith(':accept_unknown'):
            statuses.add('DATA_QUALITY_UNKNOWN')
        if key is None and any(k[2].endswith(':accept_unknown') for k in self.streams):
            statuses.add('DATA_QUALITY_UNKNOWN')
        for status in ('DATA_QUALITY_UNKNOWN','PARTIAL_DATA','NO_USABLE_BARS'):
            if status in statuses:return status
        return None

    def _data_quality(self, key=None):
        where = ' WHERE symbol=? AND timeframe=? AND source=?' if key else ''
        rows = self.conn.execute(
            'SELECT kind,COUNT(*),SUM(occurrences) FROM observation_audit' + where + ' GROUP BY kind',
            key or ()).fetchall()
        counts = {kind: count for kind, count, _ in rows}
        total = sum(counts.values())
        observations = sum(count for _, _, count in rows)
        acquisition_status=self._acquisition_status(key)
        return {'acquisition_status':acquisition_status, 'interpretation_status': 'known_revision_or_late_data' if total else 'no_known_quarantine',
                'interpretation_basis': 'first_received_bars_not_recomputed',
                'status': 'DATA_REVIEW_REQUIRED' if total else (acquisition_status or 'NO_QUARANTINED_OBSERVATIONS'),
                'quarantined_count': total, 'revision_count': counts.get('revision', 0),
                'late_arrival_count': counts.get('late_arrival', 0),
                'observation_count': observations, 'duplicate_count': observations-total,
                'policy': 'preserve_original_tape; review_corrected_history_separately'}

    def _select_htf_stream(self, symbol, timeframe, source, prepared, latest_dt, now):
        if not timeframe.isdigit():
            return None
        cur_minutes = int(timeframe)
        cur_prefix = source.split(':', 1)[0]
        candidates = []
        for (sym, tf, src), cand in prepared.items():
            if sym != symbol or (sym, tf, src) == (symbol, timeframe, source):
                continue
            if not cand['bars']:
                continue
            if tf == 'D':
                tier, tf_rank = 2, 1440
            elif tf.isdigit() and int(tf) > cur_minutes:
                tf_val = int(tf)
                tier = 1 if tf_val >= 60 else 0
                tf_rank = tf_val
            else:
                continue
            compat = int(src.split(':', 1)[0] == cur_prefix)
            ready_rank = int(cand['readiness'] == 'READY_FOR_RESEARCH')
            fresh_rank = int(cand['freshness'] == 'RECENT')
            candidates.append((
                (int(tier > 0), compat, tier, tf_rank, ready_rank, fresh_rank, cand['bar_count']),
                cand,
            ))
        if not candidates:
            return None
        # A source can look ready until it is cut back to the local close.
        # Prefer the highest-ranked usable prefix and retain a diagnostic if none qualify.
        fallback = None
        for _, candidate in sorted(candidates, key=lambda pair: pair[0], reverse=True):
            projected = self._htf_at_close(candidate, latest_dt, now)
            if projected['ready'] and projected['freshness'] == 'RECENT':
                return projected
            if fallback is None:
                fallback = projected
        return fallback

    def _htf_at_close(self, chosen, latest_dt, now):
        htf_bars = list(chosen['bars'])
        htf_events = list(chosen['events'])
        htf_state = chosen['state']
        htf_native = chosen['native_interpretation']
        htf_freshness = chosen['freshness']
        htf_readiness = chosen['readiness']
        htf_last_close = chosen['last_bar_close']
        if _datetime(htf_last_close) > latest_dt:
            causal_bars = [b for b in htf_bars if _datetime(b['time']) <= latest_dt]
            if not causal_bars:
                return {
                    'symbol': chosen['symbol'],
                    'timeframe': chosen['timeframe'],
                    'source': chosen['source'],
                    'htf_source': chosen['source'],
                    'freshness': htf_freshness,
                    'readiness': 'WARMUP',
                    'ready': False,
                    'last_bar_close': None,
                    'bar_count': 0,
                    'bars': [],
                    'events': [],
                    'state': {'context': 'warmup'},
                    'native_interpretation': {'status': 'NOT_REQUESTED'},
                    'data_quality': chosen['data_quality'],
                }
            engine = Engine(self.config)
            causal_events = []
            for bar_data in causal_bars:
                causal_events.extend(engine.update(Bar.from_dict(bar_data)))
            htf_bars = causal_bars
            htf_events = causal_events[-500:]
            htf_state = engine.snapshot()
            htf_native = {'status': 'NOT_REQUESTED'}
            htf_last_close = causal_bars[-1]['time']
            htf_freshness, _ = _stream_freshness(_datetime(htf_last_close), now, chosen['timeframe'])
            warm = htf_state.get('bars_in_segment', 0) >= engine.config.min_history
            htf_readiness = htf_freshness if htf_freshness != 'RECENT' else ('READY_FOR_RESEARCH' if warm else 'WARMUP')
            if chosen['readiness'] in ('TRANSPORT_ERROR', 'DATA_REVIEW_REQUIRED', 'DATA_QUALITY_UNKNOWN', 'PARTIAL_DATA', 'NO_USABLE_BARS'):
                htf_readiness = chosen['readiness']
        return {
            'symbol': chosen['symbol'],
            'timeframe': chosen['timeframe'],
            'source': chosen['source'],
            'htf_source': chosen['source'],
            'freshness': htf_freshness,
            'readiness': htf_readiness,
            'ready': htf_readiness == 'READY_FOR_RESEARCH',
            'last_bar_close': htf_last_close,
            'bar_count': len(htf_bars),
            'bars': htf_bars,
            'events': htf_events,
            'state': htf_state,
            'native_interpretation': htf_native,
            'data_quality': chosen['data_quality'],
        }

    def snapshot(self, now=None, *, focus_bars=None, include_native_context=True, edge_baseline=None):
        now = now or datetime.now(timezone.utc)
        with self.lock:
            result = []
            transport = self._transport()
            transport_by_key = {(t['symbol'], t['timeframe'], t['source']): t for t in transport}
            from .native_interpretation import interpret
            native=self.native_snapshot()
            observation_seq=self.conn.execute('SELECT COALESCE(MAX(seq),0) FROM bars').fetchone()[0]
            prepared = {}
            quote_cutoff = _evidence_time(now)
            stream_counts = Counter(symbol for symbol, _, _ in self.streams)
            quote_map = {symbol: dict(quote) for symbol, quote in self._quote_telemetry.items()
                         if _datetime(quote['checked_at']) <= now}
            for (symbol, timeframe, source), stream in self.streams.items():
                last = stream['bars'][-1]
                last_dt = _datetime(last['time'])
                freshness, age = _stream_freshness(last_dt, now, timeframe)
                state = stream['engine'].snapshot()
                warm = state.get('bars_in_segment', 0) >= stream['engine'].config.min_history
                readiness = freshness if freshness != 'RECENT' else ('READY_FOR_RESEARCH' if warm else 'WARMUP')
                quality = self._data_quality((symbol, timeframe, source))
                stream_transport = transport_by_key.get((symbol, timeframe, source))
                if stream_transport and stream_transport['status'] == 'error':
                    readiness = 'TRANSPORT_ERROR'
                if quality['acquisition_status']:
                    readiness = quality['acquisition_status']
                if quality['quarantined_count']:
                    readiness = 'DATA_REVIEW_REQUIRED'
                native_interp = (interpret(last, native['items'], now, observation_seq, bar_quality=quality)
                                 if include_native_context else {'status': 'NOT_REQUESTED'})
                target_parents = {
                    parent_id: parent for batch in stream['target_parents'] for parent_id, parent in batch.items()
                }
                qt, rule_quote = self._stream_quote_telemetry(
                    source, symbol, timeframe, quote_cutoff, last_dt.astimezone(_ET).date(),
                    quote_map.get(symbol) if stream_counts[symbol] == 1 else None,
                )
                prepared[(symbol, timeframe, source)] = dict(
                    native_interpretation=native_interp, data_quality=quality, symbol=symbol, timeframe=timeframe, source=source,
                    bar_count=stream['bar_count'], bars=list(stream['bars']), events=list(stream['events']),
                    target_parents=target_parents, display=stream['display'].snapshot(), state=state,
                    last_bar_close=last['time'], last_dt=last_dt, received_at=stream['received_at'],
                    age_seconds=round(age, 2), freshness=freshness, readiness=readiness, ready=readiness == 'READY_FOR_RESEARCH',
                    transport_rtt_ms=stream_transport['transport_rtt_ms'] if stream_transport else None,
                    quote_telemetry=qt, rule_quote=rule_quote,
                )
            for key, item in prepared.items():
                symbol, timeframe, source = key
                htf_stream = self._select_htf_stream(symbol, timeframe, source, prepared, item['last_dt'], now)
                summary_args = (
                    item['bars'], item['events'], item['state'], item['native_interpretation'],
                )
                summary_options = dict(focus_bars=focus_bars, target_parents=item['target_parents'],
                                       stream_readiness=item['readiness'], htf_stream=htf_stream,
                                       edge_baseline=edge_baseline)
                summary = summarize_stream(*summary_args, **summary_options, quote_telemetry=item['rule_quote'])
                brief = summary['decision_brief']
                if item['rule_quote'] and brief['stance'] == 'WAIT_NO_EDGE' and any(
                        (setup.get('quote_feasibility') or {}).get('cost_warning')
                        for setup in brief['setups_evaluated']):
                    base = summarize_stream(*summary_args, **summary_options)
                    brief['stance_without_quote'] = base['decision_brief']['stance']
                result.append(dict(
                    native_interpretation=item['native_interpretation'], data_quality=item['data_quality'],
                    symbol=symbol, timeframe=timeframe, source=source,
                    positions=list(self.position_presets(symbol)),
                    bar_count=item['bar_count'], bars=item['bars'], events=item['events'],
                    summary=summary, display=item['display'], state=item['state'],
                    last_bar_close=item['last_bar_close'], received_at=item['received_at'],
                    age_seconds=item['age_seconds'], freshness=item['freshness'],
                    readiness=item['readiness'], ready=item['ready'],
                    transport_rtt_ms=item['transport_rtt_ms'], quote_telemetry=item['quote_telemetry'],
                ))
            ready = bool(result) and all(s['ready'] for s in result)
            readiness = 'WAITING_FOR_DATA' if not result else ('READY_FOR_RESEARCH' if ready else 'NOT_READY')
            quality = self._data_quality()
            if any(t['status']=='error' for t in transport):
                ready, readiness = False, 'TRANSPORT_ERROR'
            if quality['acquisition_status']:
                ready, readiness = False, quality['acquisition_status']
            if quality['quarantined_count']:
                ready, readiness = False, 'DATA_REVIEW_REQUIRED'
            return {'dashboard_mode':'live', 'native_indicators':self.native_snapshot(), 'acquisitions':self._acquisitions(), 'transport': transport, 'data_quality': quality, 'mode': 'research_only', 'live_verified': False, 'ready': ready, 'readiness': readiness,
                    'quote_telemetry': quote_map, 'news_status': dict(self._news_status),
                    **({'quotes_rtt_ms': self._last_quotes_rtt_ms} if self._last_quotes_checked_at and _datetime(self._last_quotes_checked_at) <= now else {}),
                    'rule_identity': dict(self.identity), 'streams': result,
                    'notice': 'Robinhood 主动只读获取；默认接受省略 interpolated 字段的原始K线并记录 INTERPOLATION_OMITTED 溯源（显式 interpolated=true 或无效标记一律拒绝；可用 --strict-interpolation 严格拒绝省略）。本地 EMA/RSI 独立计算，不等于供应商指标。日线时间为 XNYS 交易日实际收盘时刻（常规 16:00 ET / 提前收盘日 13:00 ET）。存在隔离修订或迟到数据时，解释基于首次接收版K线且未重算，须另库复核，不应依赖其结构判断。接收器不是行情供应商；RECENT仅表示K线符合当前时段/日历新鲜度，不代表已验证实时报价。'}

    def health(self, now=None):
        result = self.snapshot(now)
        streams = [{key: stream[key] for key in ('symbol','timeframe','source','bar_count','last_bar_close','received_at','age_seconds','freshness','readiness','ready','data_quality','transport_rtt_ms','quote_telemetry')} for stream in result['streams']]
        status = 'WAITING_FOR_DATA' if not streams else ('RECENT_INPUT' if all(s['freshness']=='RECENT' for s in streams) else 'STALE')
        out = {'native_indicators':result['native_indicators'], 'acquisitions':result['acquisitions'], 'transport': result['transport'], 'data_quality': result['data_quality'], 'status': status, 'live_verified': False, 'ready': result['ready'], 'readiness': result['readiness'], 'quote_telemetry': result['quote_telemetry'], 'rule_identity': result['rule_identity'], 'streams': streams, 'notice': result['notice']}
        out['news_status'] = result['news_status']
        if 'quotes_rtt_ms' in result:
            out['quotes_rtt_ms'] = result['quotes_rtt_ms']
        return out

    def close(self):
        self._thread_runtime.stop()
        self._thread_jev.stop()
        self.stop_decisions(cancel_pending=True)
        with self.lock:
            try:
                if self.conn is not None:
                    self.conn.close()
                    self.conn = None
            finally:
                if self._file_lock is not None:
                    # Sidecars persist to prevent a second lock domain.
                    self._file_lock.close()
                    self._file_lock = None


_DECISION_FIELDS = frozenset({'symbol', 'timeframe', 'source', 'as_of', 'position', 'depth', 'known'})
_SHA256 = re.compile(r'[0-9a-f]{64}')
_CUTOFF = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})')


def _get_query(query, fields):
    params = parse_qs(query, keep_blank_values=True, strict_parsing=True,
                      max_num_fields=len(fields), errors='strict')
    if any(name not in fields or len(values) != 1 or not 1 <= len(values[0]) <= 128 or
           any(ord(c) < 32 or ord(c) == 127 for c in values[0])
           for name, values in params.items()):
        raise ValueError('invalid query parameters')
    return {name: values[0] for name, values in params.items()}


def _query_cutoff(query, replay):
    value = query.get('as_of')
    if value is not None and not _CUTOFF.fullmatch(value):
        raise ValueError('as_of must be an RFC3339 timestamp with timezone')
    if replay is None:
        if value is not None:
            raise ValueError('as_of requires serve --replay-session')
        return None
    return replay.cutoff(_datetime(value) if value is not None else None)


def _dashboard_decision(journal, query, replay):
    try:
        key = _evidence_stream_key([query[field] for field in ('source', 'symbol', 'timeframe')])
    except KeyError:
        raise ValueError('source, symbol and timeframe are required') from None
    selection = query.get('position', 'flat')
    if selection not in ('flat', 'sample-long'):
        raise ValueError('position must be flat or sample-long')
    for name in ('depth', 'known'):
        if name in query and not _SHA256.fullmatch(query[name]):
            raise ValueError(f'{name} must be a SHA-256 identifier')
    cutoff = _query_cutoff(query, replay)
    if not (replay.has_stream(key) if replay else journal.has_stream(key)):
        return 404, {'error': 'stream not found'}
    position = journal.position_presets(key[1]).get(selection)
    if position is None:
        raise ValueError('sample-long requires a complete local position preset for this symbol')
    packet_id = query.get('depth')
    result = (replay.decision(key, cutoff, position) if replay else
              journal.latest_decision(key, position=position, mode='live'))
    if packet_id:
        if replay is None:
            archived = journal.decision_for_packet(packet_id)
            packet = archived['packet'] if archived else None
            if packet is not None:
                instrument = packet['instrument']
                matches = tuple(instrument[field] for field in ('source', 'symbol', 'timeframe')) == key
                if not (matches and packet['mode'] == 'live' and packet['position'] == position):
                    packet = None
        else:
            packet = result['packet'] if result['packet']['packet_id'] == packet_id else None
        if packet is None:
            return 404, {'error': 'decision not found at selection'}
        return 200, {'packet_id': packet_id, 'depth': journal.decision_depth(packet)}
    if result is None:
        result = {'packet': None, 'jev': None}
    live_status = None
    if replay is None:
        live_status = journal.live_decision_status(key, result['packet'])
        result = {**result, 'live_status': live_status}
    # Compare stable current status along with the frozen packet and model result.
    packet_version = result['packet']['packet_id'] if result['packet'] is not None else None
    stable_status = {name: value for name, value in live_status.items() if name != 'as_of'} if live_status else None
    version = hashlib.sha256(canonical_json([packet_version, result['jev'], result.get('recomputed_at'),
                                             stable_status]).encode()).hexdigest()
    if query.get('known') == version:
        return 200, {'version': version, 'unchanged': True, **({'live_status': live_status} if live_status else {})}
    return 200, {**result, 'version': version}


def make_server(journal, token, host='127.0.0.1', port=8080, tv_token=None, *, replay_session=None,
                replay_models=False, thread_replay_anchors=None):
    if not isinstance(token, str) or not token.strip():
        raise ValueError('set PA_LENS_TOKEN before starting authenticated ingress')
    if '\n' in token or '\r' in token:
        raise ValueError('invalid token')

    if tv_token is not None:
        if not isinstance(tv_token, str) or not tv_token.strip() or any(c in tv_token for c in ('\n','\r')):
            raise ValueError('TradingView token must be nonempty and single-line')
        if hmac.compare_digest(tv_token.encode(), token.encode()):
            raise ValueError('TradingView token must differ from the data API token')

    replay = None
    if replay_session is not None:
        if tv_token is not None:
            raise ValueError('replay does not accept TradingView ingress')
        from .replay import DashboardReplay
        replay = DashboardReplay(journal, replay_session, thread_anchors=thread_replay_anchors)
        if replay_models:
            replay.queue_anchor_models()
    from .thread_dashboard import ThreadDashboard
    threads = ThreadDashboard(journal, replay)

    class Handler(BaseHTTPRequestHandler):
        server_version = 'PriceActionLens/0.1'
        def setup(self):
            super().setup()
            self.connection.settimeout(10)

        def _reply(self, status, value, content_type='application/json; charset=utf-8'):
            data = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(data)

        def _auth(self):
            expected = ('Bearer ' + token).encode()
            supplied = self.headers.get('Authorization', '').encode()
            if not hmac.compare_digest(expected, supplied):
                self._reply(401, {'ok': False, 'error': 'bearer token required'})
                return False
            return True

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path == '/':
                return self._reply(200, Path(__file__).with_name('dashboard.html').read_bytes(), 'text/html; charset=utf-8')
            if url.path in ('/thread-dashboard.css', '/thread-dashboard.js'):
                name = url.path[1:]
                mime = 'text/css' if name.endswith('.css') else 'text/javascript'
                return self._reply(200, Path(__file__).with_name(name).read_bytes(), mime + '; charset=utf-8')
            if not self._auth():
                return
            try:
                if url.path == '/decision':
                    query = _get_query(url.query, _DECISION_FIELDS)
                    return self._reply(*_dashboard_decision(journal, query, replay))
                if url.path in ('/threads', '/thread-decision'):
                    detail = url.path == '/thread-decision'
                    fields = {'thread_id'} if detail else {'symbol', 'selected_thread'}
                    query = _get_query(url.query, fields | {'as_of', 'timeframe'})
                    if detail and 'thread_id' not in query:
                        raise ValueError('thread_id is required')
                    now = _decision_clock()
                    value = query.pop('as_of', None)
                    if value is not None and not _CUTOFF.fullmatch(value):
                        raise ValueError('as_of must be an RFC3339 timestamp with timezone')
                    cutoff = _datetime(value) if value is not None else None
                    if replay:
                        cutoff = replay.cutoff(cutoff)
                    elif cutoff is None:
                        cutoff = now
                    elif cutoff > now:
                        raise ValueError('as_of must be at or before the current time')
                    data = threads.read(as_of=cutoff, now=now, **query)
                    if data is None:
                        return self._reply(404, {'ok': False, 'error': 'thread or symbol not found at cutoff'})
                    return self._reply(200, data)
                if url.path in ('/health', '/snapshot'):
                    query = _get_query(url.query, {'as_of'})
                    if replay:
                        cutoff = _query_cutoff(query, replay)
                        data = replay.snapshot(cutoff) if url.path == '/snapshot' else replay.health(cutoff)
                    else:
                        _query_cutoff(query, None)
                        data = journal.snapshot() if url.path == '/snapshot' else journal.health()
                    return self._reply(200, data)
            except (ValueError, OverflowError) as exc:
                return self._reply(400, {'ok': False, 'error': str(exc)})
            except sqlite3.Error:
                return self._reply(503, {'ok': False, 'error': 'journal unavailable'})
            return self._reply(404, {'ok': False, 'error': 'not found'})

        def do_POST(self):
            url = urlsplit(self.path)
            path = url.path
            if path == '/tradingview':
                if tv_token is None:
                    return self._reply(404, {'ok': False, 'error': 'route disabled'})
                values = parse_qs(url.query, keep_blank_values=True).get('token', [])
                if len(values) != 1 or not hmac.compare_digest(values[0].encode(), tv_token.encode()):
                    return self._reply(401, {'ok': False, 'error': 'TradingView token required'})
            elif not self._auth():
                return
            if replay is not None:
                return self._reply(405, {'ok': False, 'error': 'replay dashboard is read-only'})
            if path not in ('/bar', '/webhook', '/tradingview'):
                return self._reply(404, {'ok': False, 'error': 'not found'})
            if self.headers.get('Transfer-Encoding'):
                return self._reply(400, {'ok': False, 'error': 'transfer encoding not supported'})
            try:
                length = int(self.headers.get('Content-Length', '0'))
            except ValueError:
                return self._reply(400, {'ok': False, 'error': 'invalid content length'})
            if length > MAX_BODY:
                return self._reply(413, {'ok': False, 'error': 'body too large'})
            if length <= 0:
                return self._reply(400, {'ok': False, 'error': 'empty body'})
            if self.headers.get_content_type() != 'application/json':
                return self._reply(415, {'ok': False, 'error': 'application/json required'})
            try:
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError('incomplete body')
                result = journal.ingest(_strict_loads(raw), webhook=path in ('/webhook', '/tradingview'))
            except (ValueError, TypeError, KeyError, UnicodeError) as exc:
                return self._reply(400, {'ok': False, 'error': str(exc)})
            except sqlite3.Error:
                return self._reply(503, {'ok': False, 'error': 'journal unavailable'})
            return self._reply(200, result)

        def log_message(self, *args):
            pass  # Do not log authorization or arbitrary query strings.

    return ThreadingHTTPServer((host, port), Handler)
