"""Small, read-only workbench projections over the Thread ledger and market tape."""
from functools import lru_cache
import json
from threading import RLock

from .core import parse_time
from .decision_packet import canonical_json, live_bar_reason, live_market_status
from .thread_monitor import thread_market_selection
from .thread_recompute import thread_recomputation_at
from .timeframes import PLAN_TIMEFRAMES, plan_timeframe

_BAR_FIELDS = ('id', 'source', 'timeframe', 'open', 'high', 'low', 'close', 'volume',
               'known_at', 'received_at', 'visibility', 'origin', 'eligible_for_confirmation')
_NEWS_FIELDS = ('headline', 'urgency', 'thesis_effect', 'reason', 'confidence', 'governance', 'correction',
                'scope_withdrawn', 'scope_added_on_revision',
                'expectation', 'expectation_source', 'surprise', 'review_condition')
_WINDOW = 64


def _select(row, fields):
    return {name: row[name] for name in fields if name in row}


def _candle_bar(row):
    return _select(row, _BAR_FIELDS) | {'time': row['closed_at']}


def _evidence_key(ident):
    return f'evidence:{ident}' if type(ident) is int else ident


def _ledger_changes(conn, symbol, cutoff):
    rows = conn.execute("""
        SELECT r.thread_id,e.operation_id,e.type,e.effective_at,e.recorded_at,r.shares,
               json_extract(e.payload, '$.side'),json_extract(e.payload, '$.price_usd'),r.revision
        FROM trade_thread_events e JOIN trade_thread_revisions r ON r.event_seq=e.seq
        WHERE e.symbol=? AND e.effective_at<=? AND e.recorded_at<=?
        ORDER BY max(e.effective_at,e.recorded_at) DESC,e.seq DESC,r.thread_id LIMIT 80
    """, (symbol, cutoff, cutoff))
    return [dict(id=f'{thread_id}:{operation}', kind=kind, thread_id=thread_id,
                 as_of=max(effective, recorded), effective_at=effective, recorded_at=recorded,
                 shares=shares, side=side, price_usd=price, revision=revision)
            for thread_id, operation, kind, effective, recorded, shares, side, price, revision in rows]


def _register_sample(evidence, sample, group, role):
    if not sample:
        return None
    ident = sample['id']
    row = evidence.setdefault(ident, {**sample, 'groups': [], 'roles': []})
    if group not in row['groups']:
        row['groups'].append(group)
    if role not in row['roles']:
        row['roles'].append(role)
    return ident


def _news_version(conn, ref, *, route=None):
    ident = ref['evidence_id']
    row = conn.execute("""
        SELECT json_extract(payload, '$.headline'),json_extract(payload, '$.created_at'),
               json_extract(payload, '$.updated_at'),
               json_extract(payload, '$.raw.summary')
        FROM evidence WHERE id=? AND kind='news'
        """, (ident,)).fetchone()
    return ref | dict(id=_evidence_key(ident), kind='news', headline=row[0] if row else None,
                      created_at=row[1] if row else None, updated_at=row[2] if row else None,
                      summary=row[3] if row else None,
                      **(_select(route, _NEWS_FIELDS[1:]) if route else {}))


def _rule_evidence(conn, signal):
    prices = signal['price_rule']
    evidence, changes = {}, []
    for kind, condition in prices['conditions'].items():
        supports = condition['status'] == ('met' if kind == 'entry_confirmation' else 'clear')
        direction = 'support' if supports else 'risk'
        if not condition.get('newer_gap'):
            _register_sample(evidence, condition.get('observed'), direction, kind)
    boundaries = {row['id']: row for row in prices['barriers'] + signal['prior_hard_boundaries']}
    for boundary in sorted(boundaries.values(), key=lambda row: (row['known_at'], row['id']))[-12:]:
        ident = _register_sample(evidence, boundary['evidence'], 'risk', boundary['kind'])
        changes.append(_select(boundary, ('id', 'kind', 'thread_id', 'level_usd', 'gap_across_level'))
                       | dict(as_of=boundary['known_at'], evidence_id=ident))
    hard = signal['hard_boundary']
    if hard:
        _register_sample(evidence, hard['evidence'], 'risk', 'hard_stop')
    proposal = prices['proposed_stop']
    if proposal:
        swing = proposal['swing']
        _register_sample(evidence, dict(id=swing['bar_id'], kind='bar_close', field='low',
                         timeframe=swing['timeframe'], source=swing['source'], value_usd=swing['price'],
                         event_at=swing['pivot_at'], known_at=swing['known_at'],
                         confirmed_at=swing['confirmed_at']), 'context', 'candidate_stop')
        changes.append(dict(id='candidate:' + swing['bar_id'], kind='candidate_stop',
                            thread_id=signal['thread_id'], as_of=swing['known_at'],
                            level_usd=proposal['level_usd'], evidence_id=swing['bar_id']))
    for family in signal['active_news'][:6]:
        for item in family['versions'][:6]:
            ref = item['evidence']
            version = _news_version(conn, ref, route=item)
            version['family_id'] = family['family_id']
            version['family_effect'] = family['thesis_effect']
            old_versions = sorted(item['supersedes'], key=lambda old: (old['known_at'], old['evidence_id']))
            version['version_rank'] = len(old_versions) + 1
            version['supersedes'] = [dict(_news_version(conn, old), version_rank=index)
                                     for index, old in enumerate(old_versions, 1)][-6:]
            version['price_reaction'] = _select(item['price_reaction'], ('spread_bps', 'quote_status', 'reason'))
            group = {'supports': 'support', 'challenges': 'risk'}.get(item['thesis_effect'], 'context')
            _register_sample(evidence, version, group, 'news')
            changes.append(dict(id=version['id'], kind='news', as_of=ref['known_at'],
                                evidence_id=version['id'], correction=item['correction'],
                                headline=item['headline']))
            changes.extend(dict(id=old['id'], kind='news', as_of=old['known_at'],
                                evidence_id=old['id'], headline=old['headline'])
                           for old in version['supersedes'])
    return list(evidence.values()), changes


def _jev(journal, thread, signal, market):
    # The archive is checked against the current causal rule even when the
    # account ledger revision has stayed unchanged.
    archived = journal.archived_thread_decision_at(
        thread['thread_id'], as_of=signal['as_of'], state_id=thread['state_id'], signal=signal, market=market)
    if archived is None:
        return dict(status='unavailable', reason='no_archived_model_at_cutoff')
    return _select(archived['jev'], ('status', 'reason', 'selection', 'responded_at', 'model',
                  'requested_model', 'confidence', 'elapsed_ms', 'available_at')) | dict(
                      source=archived['provenance']['jev'], decision_as_of=archived['as_of'],
                      available_at=archived['available_at'], cited_evidence=archived['cited_evidence'])


def _decision(journal, thread, market, cutoff, mode, ledger):
    signal = journal.thread_signals_at(thread['thread_id'], as_of=cutoff, mode=mode, market=market)
    prices = signal['price_rule']
    evidence, changes = _rule_evidence(journal.conn, signal)
    plan = thread['plan']
    levels = []
    if prices['price_basis']['numeric_comparisons_allowed'] and thread['status'] == 'open':
        if thread['side'] == 'long' and thread['active_stop_usd'] is not None:
            levels.append(dict(kind='active_stop', price=thread['active_stop_usd']))
        if prices['proposed_stop']:
            levels.append(dict(kind='candidate_stop', price=prices['proposed_stop']['level_usd']))
        if plan['entry_confirmation'] and plan['structural_invalidation']:
            levels.append(dict(kind='setup_invalidation', price=plan['structural_invalidation']['level_usd']))
    row = _select(thread, ('thread_id', 'symbol', 'revision', 'plan_revision', 'position_revision',
                           'state_id', 'status', 'side', 'allocated_shares', 'average_cost_usd',
                           'opened', 'confirmed', 'currency', 'active_stop_usd'))
    row.update(as_of=signal['as_of'], market_snapshot_id=market['snapshot_id'],
               market_tape=market.get('tape'), availability_mode=signal['availability_mode'],
               plan=plan, rule=signal['rule_signal'], urgency=signal['urgency'],
               conditions=prices['conditions'], price_basis=prices['price_basis'], levels=levels,
               proposal_reason=prices['proposal_reason'], hard_boundary=signal['hard_boundary'],
               expiry=signal['expiry'], evidence=evidence, jev=_jev(journal, thread, signal, market),
               latest_ledger_change=next((item for item in ledger if item['thread_id'] == thread['thread_id']), None))
    if mode == 'replay' and thread['opened']['mode'] == 'synthetic':
        row['recomputed_jev'] = thread_recomputation_at(
            journal.conn, thread['thread_id'], as_of=cutoff, state_id=thread['state_id'], signal=signal)
    return row, changes


class ThreadDashboard:
    def __init__(self, journal, replay):
        self.journal, self.replay = journal, replay
        self.lock = RLock()
        self.frozen_market = lru_cache(maxsize=16)(self._build_market)

    def _build_market(self, symbol, cutoff, selection, provenance):
        mode, tape = selection
        return self.journal.thread_market_at(symbol, as_of=cutoff, mode=mode, tape=tape,
                                             source_provenance=json.loads(provenance))

    def read(self, *, as_of, now, symbol=None, timeframe='5m', thread_id=None, selected_thread=None):
        from .service import _evidence_time

        timeframe = plan_timeframe(timeframe)
        mode = 'replay' if self.replay else 'observed'
        stamp = _evidence_time(as_of)
        journal = self.journal
        with self.lock, journal.lock:
            threads = journal.threads_at(as_of=stamp)
            if thread_id is not None:
                selected = next((row for row in threads if row['thread_id'] == thread_id), None)
                if selected is None:
                    return None
                symbol = selected['symbol']
                threads = [selected]
            symbols = sorted({row['symbol'] for row in threads})
            symbol = symbol or next(iter(symbols), None)
            payload = dict(as_of=stamp, mode=mode, symbol=symbol, symbols=symbols, threads=[])
            if symbol not in symbols:
                return payload if symbol is None else None
            threads = [thread for thread in threads if thread['symbol'] == symbol]
            selected = next((row for row in threads if row['thread_id'] == selected_thread), threads[0])
            selections = {thread['thread_id']: thread_market_selection(thread, mode) for thread in threads}
            selected_market = selections[selected['thread_id']]
            provenance = canonical_json(journal._thread_source_provenance)
            # Share each tape across the plans that see it at this cutoff.
            read_market = self.frozen_market if self.replay else self._build_market
            markets = {key: read_market(symbol, stamp, key, provenance)
                       for key in dict.fromkeys(selections.values())}
            market = markets[selected_market]
            ledger = _ledger_changes(journal.conn, symbol, stamp)
            changes = {row['id']: row for row in ledger if selections.get(row['thread_id']) == selected_market}
            for thread in threads:
                key = selections[thread['thread_id']]
                row, rows = _decision(journal, thread, markets[key], stamp, mode, ledger)
                payload['threads'].append(row)
                if key == selected_market:
                    changes.update((item['id'], item) for item in rows)

            frame = market['frames'][timeframe]
            last = frame['last_bar'] or {}
            window = frame['bars'][-_WINDOW:]
            # Always include the exact older condition/pivot time when a
            # supported timeframe can show it in the same bounded response.
            wanted = {ref['id'] for row in payload['threads'] for ref in row['evidence']
                      if selections[row['thread_id']] == selected_market and ref.get('timeframe') == timeframe}
            before = [bar for bar in frame['bars'][:-_WINDOW] if bar['id'] in wanted][-16:]
            chart = dict(timeframe=timeframe, timeframes=list(PLAN_TIMEFRAMES),
                         market_snapshot_id=market['snapshot_id'], market_tape=market.get('tape'),
                         source=last.get('source'), bars=[_candle_bar(bar) for bar in before + window],
                         gap_reason=(frame['gaps'][-1]['reason'] if frame['gaps'] and
                                     frame['gaps'][-1]['closed_at'] > last.get('closed_at', '') else None))
            key = (last.get('source'), symbol, last.get('input_timeframe'))
            available = all(key)
            status = {}
            if available and selected_market[1] == 'synthetic':
                attempts = {row['kind']: row for row in journal.thread_market_observations(
                    key, as_of=as_of, include_synthetic=True) if row['kind'] in ('quote', 'level2')}
                status = live_market_status(attempts, as_of)
            elif available:
                status = journal.live_decision_status(key, None, as_of=as_of)
            freshness = live_bar_reason(last.get('closed_at'), PLAN_TIMEFRAMES[timeframe], now) if not self.replay else None
            market_ref = dict(id=market['snapshot_id'], source=last.get('source'),
                              price_basis=last.get('price_basis'), timeframe=timeframe,
                              latest_close=last.get('close'), close_at=last.get('closed_at'),
                              known_at=last.get('known_at'), received_at=last.get('received_at'),
                              visibility=last.get('visibility', []), freshness_reason=freshness,
                              chart_gap_reason=chart['gap_reason'],
                              transport=status.get('market_transport', 'unknown') if not self.replay else 'replay',
                              transport_checked_at=status.get('market_transport_checked_at') if not self.replay else None,
                              news_connection=journal._news_status['connection'] if not self.replay else 'replay',
                              quote=status.get('quote') or {'status': 'unavailable', 'reason': 'no_observation_at_cutoff'},
                              level2=status.get('level2') or {'status': 'unavailable', 'reason': 'no_observation_at_cutoff'})
            synthetic = any(tag.startswith('synthetic') for tag in market_ref['visibility'])
            synthetic |= selected['opened']['mode'] == 'synthetic'
            payload |= dict(market_snapshot_id=market['snapshot_id'], market=market_ref,
                            selected_thread=selected['thread_id'],
                            synthetic=synthetic, chart=chart,
                            timeline=sorted(changes.values(), key=lambda row: (row['as_of'], row['id']), reverse=True)[:60])
            if self.replay:
                payload['replay'] = self.replay.thread_navigation
            if thread_id is not None:
                only = payload['threads'][0]
                return only | dict(mode=mode, chart=chart, market=market_ref, synthetic=synthetic,
                                   timeline=[item for item in payload['timeline']
                                             if item.get('thread_id') in (None, thread_id)])
            return payload
