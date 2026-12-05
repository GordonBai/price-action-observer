"""Explicit, receipt-driven shadow inference for an allowlisted set of Threads."""

import logging
import threading
from datetime import datetime, timedelta, timezone
from time import monotonic

from . import thread_decisions as decisions
from . import thread_monitor
from .jev import DEFAULT_MODEL, _TransportFailure, typesafe_transport


def _clock():
    return datetime.now(timezone.utc)


def _event_modes(conn, thread_id, as_of):
    return {row[0] for row in conn.execute("""
        SELECT DISTINCT json_extract(e.payload, '$.mode') FROM trade_thread_events e
        JOIN trade_thread_revisions r ON e.seq=r.event_seq
        WHERE r.thread_id=? AND e.effective_at<=? AND e.recorded_at<=?
        """, (thread_id, decisions._stamp(as_of), decisions._stamp(as_of)))}


def _material_stream(signal, thread, market):
    rule = signal['price_rule']
    condition = rule.get('conditions', {}).get('entry_confirmation', {})
    triggered = {'review_hard_stop': 'hard_stop', 'review_structure': 'structural_invalidation',
                 'setup_invalidated': 'structural_invalidation'}
    name = triggered.get(signal['rule_signal'])
    if name:
        condition = rule.get('conditions', {}).get(name, {})
    fact = ((signal.get('hard_boundary') or {}).get('evidence') or condition.get('observed')
            or rule.get('reference') or {})
    source = fact.get('source')
    frame = (fact.get('input_timeframe') or fact.get('stream_timeframe') or fact.get('timeframe'))
    if not frame:
        # A quote clock binds an exact source. Use only that source's own
        # received stream if there is no aligned price bar for its frame.
        quote = (market['quotes'].get(source, {}).get('latest') or {})
        frame = quote.get('stream_timeframe')
    reference = rule.get('reference') or {}
    if not frame and reference.get('source') == source:
        frame = reference.get('input_timeframe') or reference.get('timeframe')
    return dict(symbol=thread['symbol'], source=source, timeframe=frame,
                decision_tf=fact.get('timeframe') or thread['plan']['decision_tf'])


def _policy_allows(request, sources, market):
    state = request['state']
    if state['mode'] != 'live':
        return False
    cutoff = decisions._time(state['as_of'])
    evidence = list(decisions.projection_evidence(state, market))
    if not evidence:
        return False
    for row in evidence:
        source = row.get('stream_source') or row.get('source')
        if source not in sources or not decisions.observed_fact_at(row, cutoff):
            return False
        if row.get('kind') == 'news':
            # Dated local holdings and industry joins are legitimate for
            # deterministic routing. They lack a live outbound provenance.
            named = set(state.get('thread', {}).get('named_public_issuers', ()))
            for item in row.get('exposure', ()):
                if item.get('basis') in {'direct', 'symbol_scope', 'us_macro'}:
                    continue
                if (item.get('basis') != 'plan_issuer' or set(item) != {'basis', 'symbols'}
                        or not item['symbols'] or not set(item['symbols']) <= named):
                    return False
    return True


def _call(transport, request, *, now):
    start = monotonic()
    requested = now()
    response = None
    reason = None
    try:
        response = transport(request)
    except _TransportFailure as exc:
        reason = str(exc)
    except TimeoutError:
        reason = 'model_timeout'
    except Exception:
        reason = 'provider_unavailable'
    elapsed = monotonic() - start
    responded = max(now(), requested + timedelta(seconds=elapsed))
    return response, reason, dict(requested_at=decisions._stamp(requested),
                                 responded_at=decisions._stamp(responded),
                                 elapsed_ms=round(elapsed * 1000, 3), requested_model=request['model'])


class ThreadDecisionRuntime:
    def __init__(self, journal):
        self.journal = journal
        self.ready = threading.Event()
        self.stop_requested = False
        self.worker = None
        self.transport = None
        self.model = DEFAULT_MODEL
        self.thread_ids = frozenset()
        self.sources = frozenset()

    def start(self, *, thread_ids, sources, transport=None, model=None):
        if self.worker is not None:
            raise ValueError('Thread Jev worker is already configured')
        self.thread_ids = frozenset(thread_ids)
        self.sources = frozenset(sources)
        if not self.thread_ids:
            return
        if not self.sources:
            raise ValueError('Thread Jev requires sources explicitly allowed for transmission')
        self.model = model if model is not None else DEFAULT_MODEL
        if not isinstance(self.model, str) or not decisions._MODEL.fullmatch(self.model):
            raise ValueError('invalid Thread Jev model')
        self.transport = transport if transport is not None else typesafe_transport()
        if self.transport is not None:
            self.worker = threading.Thread(target=self._run, name='pa-thread-jev', daemon=True)
            self.worker.start()

    def stop(self):
        self.stop_requested = True
        self.ready.set()
        if self.worker is not None:
            self.worker.join()
            self.worker = None

    def _run(self):
        while not self.stop_requested:
            self.ready.clear()
            try:
                if self.run_one():
                    continue
            except Exception as exc:
                # Do not log payloads, private source identifiers or vendor bodies.
                logging.getLogger(__name__).error('Thread Jev worker failed (%s)', type(exc).__name__)
            # A finite timeout recovers claims left leased by an interrupted worker.
            self.ready.wait(timeout=2)

    def _market_packet(self, thread, signal, market, *, mode, previous=None):
        stream = _material_stream(signal, thread, market)
        context = None
        if stream['source'] and stream['timeframe']:
            cutoff = decisions._time(signal['as_of'])
            key = stream['source'], stream['symbol'], stream['timeframe']
            observations = self.journal.thread_market_observations(
                key, as_of=cutoff, include_synthetic=mode == 'synthetic')
            context = decisions.thread_market_context(market, stream, as_of=cutoff, mode=mode,
                                                      observations=observations, config=self.journal.config)
        return decisions.compile_thread_packet(signal, thread, mode=mode, stream=stream,
                                               market_context=context, previous=previous, market=market,
                                               ledger_modes=_event_modes(self.journal.conn, thread['thread_id'],
                                                                         signal['as_of']))

    def archive_rules(self, emitted, *, as_of, market_at):
        """Store rule visibility on observed wakes, independently of model opt-in."""
        journal = self.journal
        for thread_id in dict.fromkeys(item['thread_id'] for item in emitted):
            thread = journal.thread_at(thread_id, as_of=as_of)
            if thread is None:
                continue
            market = market_at(thread['symbol'], as_of=as_of)
            signal = journal.thread_signals_at(thread_id, as_of=as_of, market=market)
            if signal is None:
                continue
            mode = {'synthetic': 'synthetic', 'historical_import': 'replay'}.get(thread['opened']['mode'], 'live')
            context = decisions.thread_context_key(signal)
            previous = journal.conn.execute("""
                SELECT json_extract(packet,'$.context_key'),json_extract(packet,'$.rule_provenance')
                FROM thread_decisions_v2
                WHERE thread_id=? AND mode=? AND as_of<=? ORDER BY as_of DESC,available_at DESC LIMIT 1
                """, (thread_id, mode, decisions._stamp(as_of))).fetchone()
            packet = self._market_packet(thread, signal, market, mode=mode)
            if previous == (context, packet['rule_provenance']):
                continue
            decisions.record_thread_decision(journal.conn, packet, available_at=max(_clock(), decisions._time(as_of)),
                                             reason='hard_rule_priority' if packet['hard_priority'] else 'rule_only')

    def run_one(self):
        """Process at most one opted-in observed work claim."""
        journal = self.journal
        if not self.transport or self.stop_requested:
            return False
        with journal.lock:
            now = _clock()
            item = journal.claim_thread_work(as_of=now, thread_ids=self.thread_ids)
            if item is None:
                return False
            packet, request = self._prepare(item, now)
            if request is None:
                return True
        response, error, audit = _call(self.transport, request, now=_clock)
        with journal.lock, thread_monitor._transaction(journal.conn):
            responded = decisions._time(audit['responded_at'])
            validate_at = max(_clock(), responded)
            thread_id = packet['thread_id']
            current = journal.thread_at(thread_id, as_of=validate_at)
            signal, market = None, None
            if current and current['state_id'] == packet['state_id']:
                market = journal.thread_market_at(current['symbol'], as_of=validate_at, tape='observed')
                signal = journal.thread_signals_at(thread_id, as_of=validate_at, market=market)
            if error:
                result = decisions.unavailable_thread_choice(error, **audit)
            else:
                result = decisions.resolve_thread_choice(response, request, current_revision=current, now=responded)
                result |= audit
            committed = max(_clock(), validate_at)
            selection = result.get('selection')
            if selection:
                latest = ()
                if packet['fact_commitments']['liquidity']:
                    stream = packet['stream']
                    latest = journal.thread_market_observations(
                        (stream['source'], stream['symbol'], stream['timeframe']), as_of=validate_at)
                reason = decisions.cited_fact_status(packet | {'jev': result}, signal, market=market,
                                                      market_observations=latest)
                expires = selection.get('valid_until')
                if reason is None and expires and committed > decisions._time(expires):
                    reason = 'market_evidence_expired'
                if reason:
                    result = decisions.unavailable_thread_choice(reason, **audit)
            if not self._finish(item, as_of=committed, reason=result['reason']):
                stale = result['reason'] or 'work_claim_lost'
                result = decisions.unavailable_thread_choice(stale, **audit)
            decisions.finish_thread_decision(journal.conn, packet, result, available_at=committed, response=response)
        return True

    def _finish(self, item, *, as_of, reason):
        return self.journal.finish_thread_work(item['work_id'], item['claim_token'], as_of=as_of, detail=reason)

    def _prepare(self, item, now):
        journal = self.journal
        work = item['signal']
        thread_id = work['thread_id']
        thread = journal.thread_at(thread_id, as_of=now)
        if thread is None or thread['state_id'] != work['state_id']:
            self._finish(item, as_of=now, reason='work_ledger_state_changed')
            return None, None
        market = journal.thread_market_at(thread['symbol'], as_of=now, tape='observed')
        signal = journal.thread_signals_at(thread_id, as_of=now, market=market)
        if item['hard'] or decisions.thread_has_hard_priority(signal):
            self._finish(item, as_of=now, reason='hard_rule_priority')
            return None, None
        context = decisions.thread_context_key(signal)
        if journal.conn.execute("""
            SELECT 1 FROM thread_decisions_v2 WHERE thread_id=? AND state_id=? AND mode='live'
            AND json_extract(packet,'$.context_key')=? AND request IS NOT NULL
            AND json_extract(result,'$.status')!='pending'
            LIMIT 1
            """, (thread_id, thread['state_id'], context)).fetchone():
            self._finish(item, as_of=now, reason='decision_context_unchanged')
            return None, None
        prior = decisions.thread_decision_at(journal.conn, thread_id, as_of=now)
        previous = None
        if (prior and prior['mode'] == 'live' and prior['provenance']['rule'] == 'observed'
                and prior['provenance']['jev'] == 'recorded'):
            current_stream = _material_stream(signal, thread, market)
            scopes = set(prior.get('projected_sources') or ())
            same_stream = all(current_stream[key] == prior['stream'][key] for key in ('source', 'symbol', 'timeframe'))
            if same_stream and prior['state_id'] == thread['state_id'] and scopes and scopes <= self.sources:
                previous = {'packet_id': prior['packet_id'], 'as_of': prior['as_of'],
                            'rule_action': prior['rule']['action']}
        packet = self._market_packet(thread, signal, market, mode='live', previous=previous)
        reason, request = None, None
        try:
            request = decisions.build_thread_request(packet, thread, packet['candidates'], model=self.model)
        except ValueError:
            reason = 'invalid_thread_projection'
        if request:
            if len(request['state']['candidates']) < 2:
                request, reason = None, 'no_eligible_model_candidate'
            elif (_event_modes(journal.conn, thread_id, now) != {'manual'}
                    or not _policy_allows(request, self.sources, market)):
                request, reason = None, 'model_source_not_authorized'
        available = max(now, _clock())
        with thread_monitor._transaction(journal.conn):
            interrupted = decisions.unavailable_thread_choice('worker_interrupted',
                                                              available_at=decisions._stamp(available))
            journal.conn.execute("""
                UPDATE thread_decisions_v2 SET result=? WHERE work_id=?
                  AND json_extract(result,'$.status')='pending'
                """, (decisions.canonical_json(interrupted), item['work_id']))
            decisions.record_thread_decision(journal.conn, packet, available_at=available, work_id=item['work_id'],
                                             request=request, reason=reason)
            if request is None:
                self._finish(item, as_of=available, reason=reason)
        return packet, request
