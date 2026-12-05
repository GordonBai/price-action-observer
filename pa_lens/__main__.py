"""Command line for local research; never sends orders."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sys
from .core import project_equal_leg


def _thread_jev_arguments(parser):
    parser.add_argument('--thread-jev', action='append', default=[], metavar='THREAD_ID',
                        help='allow shadow Jev for this exact live Thread; repeat for each authorized Thread')
    parser.add_argument('--thread-jev-source', action='append', default=[], metavar='SOURCE',
                        help='allow transmission from this exact market/news source; repeat for each source')


def _validate_thread_jev(parser, args, *, historical):
    threads = getattr(args, 'thread_jev', ())
    sources = getattr(args, 'thread_jev_source', ())
    if threads and historical:
        parser.error('--thread-jev is available only for observed live Thread work')
    if bool(threads) != bool(sources):
        parser.error('--thread-jev and --thread-jev-source must be supplied together')


def main(argv=None):
    parser=argparse.ArgumentParser(description='Causal PA research tools; no order execution')
    sub=parser.add_subparsers(dest='command',required=True)
    sub.add_parser('wizard',help='interactive read-only monitor or daily swing setup; requires TTY')
    from .swing import add_arguments,run_swing
    add_arguments(sub.add_parser('swing',help='one-shot research scan of closed XNYS daily bars'))
    mm=sub.add_parser('mm',help='manual AB=CD projection (no automatic anchor selection)')
    for name in ('a','b','c'):mm.add_argument('--'+name,type=float,required=True)
    serve=sub.add_parser('serve',help='local authenticated ingestion and dashboard; needs PA_LENS_TOKEN')
    serve.add_argument('--enable-tradingview',action='store_true',help='explicitly enable query-secret ingress using separate PA_LENS_TV_TOKEN');serve.add_argument('--host',default='127.0.0.1');serve.add_argument('--port',type=int,default=8080);serve.add_argument('--db',default='local_data/lens.sqlite3')
    serve.add_argument('--news-file', help='private JSONL of published-time or synthetic equity news')
    serve.add_argument('--news-symbols', nargs='+', help='additional exact equity listings to scope imported news')
    serve.add_argument('--news-exposures', help='private JSON of dated holding or industry exposure mappings')
    serve.add_argument('--thread-provenance', help='private JSON of price bases by exact market source')
    serve.add_argument('--news-holdings', help='private JSON of date-effective QQQ holdings snapshots')
    serve.add_argument('--replay-session', metavar='YYYY-MM-DD', help='replay the selected XNYS session')
    serve.add_argument('--thread-replay-anchors', metavar='PATH', help='JSON navigation points for the replay session')
    serve.add_argument('--synthetic-bars', metavar='PATH', help='import a synthetic canonical bar fixture into an empty replay journal')
    serve.add_argument('--jev', action='store_true', help='explicitly allow historical Jev recomputation')
    _thread_jev_arguments(serve)
    serve.add_argument('--position-file', help='private JSON of one local flat or long position scenario')
    ledger = sub.add_parser('thread-import', help='import manually recorded trade operations from JSONL')
    ledger.add_argument('input', metavar='EVENTS.jsonl')
    ledger.add_argument('--db', required=True, help='path to the local SQLite journal')
    rep=sub.add_parser('replay',help='replay canonical JSONL/CSV bars; close timestamps required')
    rep.add_argument('--open-time-minutes',type=int,help='explicit adapter for bar-open timestamp field');rep.add_argument('input');rep.add_argument('--out',default='local_data/replay');rep.add_argument('--cost-bps',type=float,default=3)
    bench = sub.add_parser('benchmark-replay', help='offline next-open price and archived Thread comparison')
    bench.add_argument('input', metavar='BARS')
    bench.add_argument('--start', required=True, help='inclusive opening time of the measured window')
    bench.add_argument('--end', required=True, help='exclusive opening time of the measured window')
    bench.add_argument('--cost-bps', type=float, default=10, help='primary cost per side (default: 10 bp)')
    bench.add_argument('--open-time-minutes', type=int, help='explicit adapter for a bar-open timestamp field')
    bench.add_argument('--db', help='read-only SQLite decision archive')
    bench.add_argument('--thread-id', help='exact Thread ID in the decision archive')
    paired = sub.add_parser('evaluate-thread-decisions', help='score archived predictions against frozen blind labels')
    paired.add_argument('input', metavar='CASES')
    paired.add_argument('--output', required=True, metavar='REPORT')
    ev=sub.add_parser('evaluate',help='legacy hypothetical policy experiment, NOT observation accuracy; not the default evaluation')
    ev.add_argument('input');ev.add_argument('--open-time-minutes',type=int);ev.add_argument('--out',default='local_data/evaluation')
    ae=sub.add_parser('audit-edge',help='post-hoc ATR-normalized excursion & conditional edge attribution (not live probability)')
    ae.add_argument('input')
    ae.add_argument('--open-time-minutes',type=int,help='explicit adapter for bar-open timestamp field')
    ae.add_argument('--horizon',type=int,default=20,help='post-hoc forward bars horizon (default: 20)')
    ae.add_argument('--min-samples',type=int,default=10,help='minimum group samples before low_sample_warning (default: 10)')
    ae.add_argument('--out',help='optional output directory or .json path for conditional edge summary')
    ae.add_argument('--format',choices=('json','text'),default='json',help='stdout format (default: json)')
    poll=sub.add_parser('poll-alpaca',help='LEGACY explicit opt-in: poll completed 1-minute Alpaca bars; credentials/entitlement required')
    poll.add_argument('--symbol',default='SOXL');poll.add_argument('--feed',choices=['sip','iex'],default='sip')
    poll.add_argument('--db',default='local_data/alpaca-v02.sqlite3');poll.add_argument('--once',action='store_true')
    poll.add_argument('--poll-seconds',type=float,default=15);poll.add_argument('--lookback-minutes',type=int,default=120)
    poll.add_argument('--serve-port',type=int,help='optional same-process localhost panel using PA_LENS_TOKEN')
    for name in ('fetch-robinhood','poll-robinhood'):
        rh=sub.add_parser(name,help='primary read-only Robinhood MCP acquisition; no fallback')
        if name=='poll-robinhood':
            rh.add_argument('--news', choices=['alpaca'], help='one server-side Alpaca equity news stream')
            rh.add_argument('--news-exposures', help='private JSON of dated holding or industry exposure mappings')
            rh.add_argument('--thread-provenance', help='private JSON of price bases by exact market source')
            rh.add_argument('--news-holdings', help='private JSON of date-effective QQQ holdings snapshots')
            rh.add_argument('--jev', action='store_true', help='explicitly enable TypeSafe Jev review')
            _thread_jev_arguments(rh)
            rh.add_argument('--position-file', help='private JSON of one local flat or long position scenario')
            rh.add_argument('--output',choices=['tui','text','jsonl'],help='terminal format: TUI on request, text on a TTY, JSONL when piped')
        rh.add_argument('--symbols',nargs='+',default=['SOXL'])
        rh.add_argument('--start',required=name=='fetch-robinhood',help='RFC3339 range start; poll default uses lookback')
        rh.add_argument('--end',required=name=='fetch-robinhood',help='RFC3339 fixed end; poll default is now')
        rh.add_argument('--interval',choices=['minute','5minute','10minute','15minute','30minute','hour','4hour','day'],default='minute')
        rh.add_argument('--bounds',choices=['regular','extended','trading','24_5','24_7','hyper_trading'],default='regular')
        rh.add_argument('--adjustment',choices=['none','split','all'],default='split')
        rh.add_argument('--strict-interpolation',action='store_true',help='reject bars that omit the interpolated marker')
        rh.add_argument('--accept-unknown',action='store_true',help='deprecated no-op: omitted interpolated markers are accepted by default')
        rh.add_argument('--infra-root',help='existing installed Robinhood trading infra; never copies credentials')
        rh.add_argument('--codex-binary',default='codex');rh.add_argument('--timeout',type=float,default=30)
        rh.add_argument('--db',default='local_data/robinhood-v07.sqlite3')
        rh.add_argument('--capture-dir',help='optional private capture; inside project only local_data/')
        rh.add_argument('--no-native-context',action='store_true',help='disable automatic native context requests; no local fallback')
        rh.add_argument('--native-indicators',help='extra native types; interval context pack is automatic unless --no-native-context')
        rh.add_argument('--native-config',help='JSON list of type/parameters/interval/output objects')
        rh.add_argument('--native-output',default='latest',help='series, latest, or last:N')
        rh.add_argument('--native-interval',help='explicit provider interval, independent of PA period; required override for PA15m')
        rh.add_argument('--native-window-start',help='fixed RFC3339 warmup input start; defaults to first acquisition start')
        rh.add_argument('--quotes',action='store_true',help='separate raw quote evidence, never OHLC replacement')
        rh.add_argument('--level2',action='store_true',help='capture current order-book snapshots as separate evidence')
        rh.add_argument('--align-close',action='store_true',help='wait for interval-close grid plus settle delay between polls')
        rh.add_argument('--settle-seconds',type=float,default=10)
        rh.add_argument('--once',action='store_true');rh.add_argument('--count',type=int,help='bounded poll iterations')
        rh.add_argument('--poll-seconds',type=float,default=30);rh.add_argument('--lookback-minutes',type=int,default=120)
        rh.add_argument('--serve-port',type=int,help='same-process authenticated localhost panel')
        rh.add_argument('--display-min-priority',type=int,choices=range(4),default=3)
        rh.add_argument('--display-cooldown-minutes',type=float,default=15)
    for command in (serve,poll):
        command.add_argument('--display-min-priority',type=int,choices=range(4),default=3)
        command.add_argument('--display-cooldown-minutes',type=float,default=15)
    args=parser.parse_args(argv)
    try:
        if args.command=='wizard':
            from .wizard import run_wizard
            run_wizard(main)
        elif args.command=='swing':
            return run_swing(args,parser)
        elif args.command in ('fetch-robinhood','poll-robinhood'):
            _run_robinhood(args,parser)
        elif args.command=='mm':print(json.dumps(project_equal_leg(args.a,args.b,args.c),ensure_ascii=False))
        elif args.command=='poll-alpaca':
            from .feed import AlpacaFeed,Poller,FeedError
            from .service import Journal,make_server
            import time,threading
            if not 5<=args.poll_seconds<=3600:parser.error('--poll-seconds must be 5..3600')
            feed=AlpacaFeed(os.environ.get('APCA_API_KEY_ID'),os.environ.get('APCA_API_SECRET_KEY'),args.feed)
            token=os.environ.get('PA_LENS_TOKEN','')
            if args.serve_port is not None and len(token)<16:parser.error('PA_LENS_TOKEN needs at least 16 characters for --serve-port')
            Path(args.db).parent.mkdir(parents=True,exist_ok=True)
            journal=Journal(args.db,display_config={'min_priority':args.display_min_priority,'cooldown_minutes':args.display_cooldown_minutes});poller=Poller(feed,journal,args.symbol,args.lookback_minutes);server=None
            if args.serve_port is not None:
                server=make_server(journal,token,port=args.serve_port)
                threading.Thread(target=server.serve_forever,daemon=True).start()
            try:
                while True:
                    try:print(json.dumps(poller.poll(),ensure_ascii=False),flush=True)
                    except (FeedError, ValueError) as ex:
                        print(json.dumps({'status':'FEED_ERROR','error':'Provider/ingestion validation failed; original journal preserved; inspect local audit and retry.','live_verified':False}),file=sys.stderr,flush=True)
                        if args.once:raise ValueError(str(ex))
                    if args.once:break
                    time.sleep(args.poll_seconds)
            except KeyboardInterrupt:pass
            finally:
                if server:server.shutdown();server.server_close()
                journal.close()
        elif args.command == 'benchmark-replay':
            _run_benchmark_replay(args, parser)
        elif args.command == 'evaluate-thread-decisions':
            from .thread_evaluation import evaluate_thread_decisions

            report = evaluate_thread_decisions(args.input)
            output = Path(args.output)
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')
            print(json.dumps({'output': str(output), 'rollout': report['rollout']['status']}, ensure_ascii=False))
        elif args.command == 'thread-import':
            import sqlite3
            from .trade_threads import import_thread_events

            db = Path(args.db).expanduser().resolve()
            db.parent.mkdir(parents=True, exist_ok=True)
            try:
                with closing(sqlite3.connect(db)) as conn:
                    result = import_thread_events(conn, args.input)
            except sqlite3.Error as exc:
                raise ValueError(f'could not write to thread ledger: {exc}') from exc
            print(json.dumps(result, ensure_ascii=False))
        elif args.command=='serve':
            token=os.environ.get('PA_LENS_TOKEN','')
            if len(token)<16:parser.error('PA_LENS_TOKEN must be set to a secret of at least 16 characters')
            from .service import Journal,make_server
            from .decision_packet import load_position
            from .timeframes import daily_close
            from .thread_monitor import load_source_provenance
            provenance = load_source_provenance(args.thread_provenance) if args.thread_provenance else None
            _validate_thread_jev(parser, args, historical=args.replay_session)
            if args.jev and not args.replay_session:
                parser.error('--jev on serve requires --replay-session')
            if args.synthetic_bars and not args.replay_session:
                parser.error('--synthetic-bars requires --replay-session')
            if args.thread_replay_anchors and not args.replay_session:
                parser.error('--thread-replay-anchors requires --replay-session')
            anchors = (json.loads(Path(args.thread_replay_anchors).read_text(encoding='utf-8'))
                       if args.thread_replay_anchors else None)
            if args.replay_session:
                daily_close(args.replay_session)
                if args.enable_tradingview:
                    parser.error('--replay-session does not accept TradingView ingress')
            position = load_position(args.position_file) if args.position_file else None
            Path(args.db).parent.mkdir(parents=True,exist_ok=True)
            tv_token=os.environ.get('PA_LENS_TV_TOKEN') if args.enable_tradingview else None
            if args.enable_tradingview and (not tv_token or len(tv_token)<16 or tv_token==token):parser.error('PA_LENS_TV_TOKEN must be separate and at least 16 characters')
            journal=Journal(args.db,display_config={'min_priority':args.display_min_priority,'cooldown_minutes':args.display_cooldown_minutes})
            server = None
            try:
                journal.configure_decisions(enabled=args.jev, position=position, model=os.environ.get('JEV_MODEL'))
                if args.synthetic_bars:
                    from dataclasses import asdict
                    from .replay import load_bars
                    if journal.streams:
                        raise ValueError('--synthetic-bars requires an empty journal')
                    bars = load_bars(args.synthetic_bars)
                    if not bars or any(not bar.source.startswith('synthetic') for bar in bars):
                        raise ValueError('--synthetic-bars requires explicitly synthetic bar sources')
                    for bar in bars:
                        journal.ingest(asdict(bar), historical_import=True)
                if args.news_file:
                    symbols = ('QQQ', *journal.monitored_news_symbols(), *(args.news_symbols or ()))
                    options = _news_options(args, symbols)
                    from .news import load_news_file

                    count = load_news_file(args.news_file, journal.append_evidence,
                                           prior_records=journal.news_prior_versions, named_issuers_at=journal.named_news_issuers_at, **options)
                    journal.record_news_status({'connection': 'replay', 'imported_records': count})
                journal.configure_thread_decisions(thread_ids=args.thread_jev, sources=args.thread_jev_source,
                                                   model=os.environ.get('JEV_MODEL'))
                journal.configure_thread_monitor(source_provenance=provenance, live=not args.replay_session)
                server = make_server(journal, token, host=args.host, port=args.port, tv_token=tv_token,
                                     replay_session=args.replay_session, replay_models=args.jev,
                                     thread_replay_anchors=anchors)
                status = (f'XNYS replay for {args.replay_session}' if args.replay_session
                          else 'waiting for authenticated closed bars. NOT a verified live feed.')
                print(f'Local research service: http://{args.host}:{server.server_port}; {status}', flush=True)
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                if server:
                    server.server_close()
                journal.close()
        else:
            from .replay import load_bars,run_replay,evaluate,evaluate_splits
            bars=list(load_bars(args.input,open_time_minutes=args.open_time_minutes))
            if args.command=='audit-edge':
                _run_audit_edge(args,bars)
                return
            if args.command=='evaluate':
                result=evaluate_splits(bars);out=Path(args.out);out.mkdir(parents=True,exist_ok=True)
                (out/'evaluation.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
                summary={k:{'bars':v['bars'],'scenarios':{c:r['summary'] for c,r in v['cost_scenarios'].items()}} for k,v in result['splits'].items()}
                (out/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
                print(json.dumps({'output':str(out),'splits':list(result['splits'])}));return
            result=run_replay(bars)
            out=Path(args.out);out.mkdir(parents=True,exist_ok=True)
            (out/'result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
            (out/'events.jsonl').write_text(''.join(json.dumps(e,ensure_ascii=False)+'\n' for e in result['events']),encoding='utf-8')
            print(json.dumps({'output':str(out),'summary':result['summary']},ensure_ascii=False))
    except (ValueError,OSError) as ex:parser.error(str(ex))


def _run_benchmark_replay(args, parser):
    import hashlib
    from .replay import load_bars
    from .replay_benchmarks import benchmark_replay, read_benchmark_archive

    if (args.db is None) != (args.thread_id is None):
        parser.error('--db and --thread-id must be supplied together')
    bars = load_bars(args.input, open_time_minutes=args.open_time_minutes)
    decisions, archive = (), {'status': 'no_archive_requested'}
    if args.db is not None:
        decisions, archive = read_benchmark_archive(args.db, thread_id=args.thread_id, bars=bars,
                                                    start=args.start, end=args.end)
    report = benchmark_replay(bars, start=args.start, end=args.end, cost_bps=args.cost_bps, decisions=decisions)
    with Path(args.input).open('rb') as tape:
        report['input_file_sha256'] = hashlib.file_digest(tape, 'sha256').hexdigest()
    report['archive'] = archive
    print(json.dumps(report, ensure_ascii=False, allow_nan=False))


def _format_audit_edge_text(payload):
    edge = payload['conditional_edge']
    lines = [
        f"Audit Edge Summary ({edge['evidence_role']})",
        f"input={payload['input']} bars={payload['bars']} events={payload['events']} "
        f"horizon={payload['horizon']} min_samples={payload['min_samples']} "
        f"prefix_checks_passed={payload['prefix_checks_passed']}",
        f"groups={edge['group_count']}",
    ]
    for g in edge['groups']:
        rate = f"{g['target_before_stop_rate']:.3f}" if g['target_before_stop_rate'] is not None else 'None'
        triggered_rate = g['triggered_target_before_stop_rate']
        triggered = f'{triggered_rate:.3f}' if triggered_rate is not None else 'None'
        mfe = f"{g['mfe_atr_p50']:.2f}" if g['mfe_atr_p50'] is not None else 'None'
        mae = f"{g['mae_atr_p50']:.2f}" if g['mae_atr_p50'] is not None else 'None'
        end = f"{g['end_return_atr_p50']:.2f}" if g['end_return_atr_p50'] is not None else 'None'
        warn = ' [LOW_SAMPLE]' if g['low_sample_warning'] else ''
        if g['trigger_path_low_sample_warning']:
            warn += ' [LOW_TRIGGER_SAMPLE]'
        lines.append(
            f"  {g['family']}:{g['status']} dir={g['direction']} ctx={g['context']} "
            f"vol={g['volatility_regime']} n={g['n']} mfe_p50={mfe} mae_p50={mae} "
            f"end_p50={end} barrier_tgt_first={rate} triggered_resolved_n={g['trigger_path_resolved_n']} "
            f"triggered_tgt_first={triggered}{warn}"
        )
    return '\n'.join(lines)


def _run_audit_edge(args, bars):
    from .audit import audit_bars, summarize_conditional_edge

    audit = audit_bars(bars, horizon=args.horizon)
    edge = summarize_conditional_edge(audit['events'], min_samples=args.min_samples)
    payload = {
        'schema': 'pa-lens/audit-edge-v1',
        'input': str(args.input),
        'bars': audit['summary']['bars'],
        'events': audit['summary']['event_count'],
        'horizon': args.horizon,
        'min_samples': args.min_samples,
        'prefix_checks_passed': audit['summary']['prefix_consistency']['passed'],
        'audit_summary': audit['summary'],
        'conditional_edge': edge,
    }
    if args.out:
        out_path = Path(args.out)
        if out_path.suffix.lower() == '.json':
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        else:
            out_path.mkdir(parents=True, exist_ok=True)
            (out_path / 'audit_edge.json').write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8',
            )
            (out_path / 'edge_summary.json').write_text(
                json.dumps(edge, ensure_ascii=False, indent=2) + '\n', encoding='utf-8',
            )
            (out_path / 'audit_summary.json').write_text(
                json.dumps(audit['summary'], ensure_ascii=False, indent=2) + '\n', encoding='utf-8',
            )
        payload['output'] = str(out_path)
    if args.format == 'text':
        print(_format_audit_edge_text(payload))
    else:
        print(json.dumps(payload, ensure_ascii=False))

def _news_options(args, symbols):
    from .news import load_exposures, load_holdings

    options = {'symbols': tuple(dict.fromkeys(symbols))}
    holdings_path = getattr(args, 'news_holdings', None)
    if holdings_path:
        options['holdings'] = load_holdings(holdings_path)
    exposures_path = getattr(args, 'news_exposures', None)
    if exposures_path:
        options['exposures'] = load_exposures(exposures_path)
    return options


def _run_robinhood(args,parser):
    from datetime import datetime,timedelta,timezone
    from .robinhood import open_robinhood,RobinhoodError,_time,_symbols,_options,INTERVAL_MINUTES
    from .rh_runtime import acquire,next_poll_delay,poll_start,poll_windows,source_identity
    from .service import Journal,make_server
    from .decision_packet import load_position
    from .thread_monitor import load_source_provenance
    from .terminal_monitor import TerminalMonitor,TuiClock,terminal_output
    from .native_runtime import native_specs,validate_native,acquire_native,restore_native_start,context_specs
    import math,time,threading
    symbols_requested = _symbols(args.symbols)
    _options('5minute' if args.interval=='15minute' else args.interval,args.bounds,args.adjustment)
    if args.interval=='15minute' and args.bounds!='regular':parser.error('derived 15minute requires regular bounds')
    next_poll_delay(datetime.now(timezone.utc),args.interval,args.settle_seconds)
    if not math.isfinite(args.poll_seconds) or not 5<=args.poll_seconds<=3600:parser.error('--poll-seconds must be 5..3600')
    if args.count is not None and not 1<=args.count<=10000:parser.error('--count must be 1..10000')
    if not 1<=args.lookback_minutes<=525600:parser.error('--lookback-minutes must be 1..525600')
    if not math.isfinite(args.timeout) or not 0<args.timeout<=300:parser.error('--timeout must be 0..300 seconds')
    if args.start:_time(args.start)
    if args.end:_time(args.end)
    if args.start and args.end and _time(args.start)>=_time(args.end):parser.error('start must precede end')
    configuration=None
    if args.native_config:
        config_path=Path(args.native_config)
        if config_path.stat().st_size>65536:parser.error('native config exceeds 64 KiB')
        configuration=json.loads(config_path.read_text(encoding='utf-8'))
    specs=native_specs(args.native_indicators,configuration,args.native_interval or args.interval,args.native_output)
    specs=context_specs(specs,interval=args.native_interval or args.interval,enabled=not args.no_native_context,bounds=args.bounds)
    native_start=_time(args.native_window_start) if args.native_window_start else (_time(args.start) if args.start else None)
    validation_end=_time(args.end) if args.end else datetime.now(timezone.utc)
    validation_start=native_start or validation_end-timedelta(days=180)
    validate_native(args.symbols,validation_start,validation_end,specs,args.bounds,args.adjustment)
    token=os.environ.get('PA_LENS_TOKEN','')
    if args.serve_port is not None and len(token)<16:parser.error('PA_LENS_TOKEN needs at least 16 characters for --serve-port')
    position_path = getattr(args, 'position_file', None)
    position = load_position(position_path) if position_path else None
    jev_enabled = getattr(args, 'jev', False)
    if position is not None and position['symbol'] not in symbols_requested:
        parser.error('--position-file symbol must be among --symbols')
    _validate_thread_jev(parser, args, historical=args.end)
    if jev_enabled and args.end:
        parser.error('historical Jev requests use serve --replay-session --jev')
    Path(args.db).parent.mkdir(parents=True,exist_ok=True)
    journal=Journal(args.db,display_config={'min_priority':args.display_min_priority,'cooldown_minutes':args.display_cooldown_minutes})
    server=None
    news_worker = None
    news_stop = threading.Event()
    output=terminal_output(getattr(args,'output',None),sys.stdout) if args.command=='poll-robinhood' else 'jsonl'
    terminal=TerminalMonitor(args.symbols) if output in ('text','tui') else None
    source=source_identity(args.interval,args.bounds,args.adjustment,args.strict_interpolation)
    tui=TuiClock(sys.stdout,source=source,symbols=args.symbols,fixed_end=bool(args.end)) if output=='tui' else None
    decision_symbol = position['symbol'] if position is not None else 'QQQ'
    provenance_path = getattr(args, 'thread_provenance', None)
    provenance = load_source_provenance(provenance_path) if provenance_path else None
    decisions_active = args.command == 'poll-robinhood' and not args.end and decision_symbol in symbols_requested
    last_decision_stream = {}

    def evaluate_presets(stream, when):
        symbol = stream['symbol']
        scenarios = list(journal.position_presets(symbol).values())
        configured = journal.decision_position(symbol)
        if configured['side'] == 'long' and configured not in scenarios:
            scenarios.append(configured)
        return [journal.evaluate_decision(stream, as_of=when, position=scenario)
                for scenario in scenarios]

    def publish_decisions(current, when):
        results = []
        for stream in current['streams']:
            if stream['symbol'] == decision_symbol and stream['source'] == source:
                last_decision_stream[stream['timeframe']] = stream
                results.extend(evaluate_presets(stream, when))
        return results

    try:
        journal.configure_thread_decisions(thread_ids=getattr(args, 'thread_jev', ()),
                                           sources=getattr(args, 'thread_jev_source', ()),
                                           model=os.environ.get('JEV_MODEL'))
        journal.configure_thread_monitor(source_provenance=provenance,
                                         live=args.command == 'poll-robinhood' and not args.end)
        if decisions_active:
            journal.configure_decisions(enabled=jev_enabled, position=position, model=os.environ.get('JEV_MODEL'))
        if specs and native_start is None:
            saved_start=restore_native_start(journal,args.symbols,specs,args.bounds,args.adjustment)
            if saved_start:native_start=_time(saved_start)
        if args.serve_port is not None:
            server=make_server(journal,token,port=args.serve_port)
            threading.Thread(target=server.serve_forever,daemon=True).start()
        if getattr(args, 'news', None) == 'alpaca':
            from .news import run_news_stream

            news_options = _news_options(args, ('QQQ', *symbols_requested, *journal.monitored_news_symbols()))
            news_options['prior_records'] = journal.news_prior_versions
            news_options['named_issuers_at'] = journal.named_news_issuers_at

            def accept_news(record):
                with journal.lock:
                    if not news_stop.is_set():
                        journal.append_evidence(record)
                        if decisions_active and record.get('symbol') == decision_symbol:
                            now = datetime.now(timezone.utc)
                            for stream in last_decision_stream.values():
                                evaluate_presets(stream, now)

            def news_status(event):
                journal.record_news_status(event)
                if event['status_event'] in ('configuration', 'subscribed', 'disconnected', 'rejected', 'backfill_retry', 'backfill'):
                    print(json.dumps({'news_status': event}), file=sys.stderr, flush=True)

            news_worker = threading.Thread(target=run_news_stream, args=(accept_news, news_status, news_stop),
                                           kwargs=news_options, daemon=True)
            news_worker.start()
        if tui:tui.start()
        # Context closes the owned app-server on errors or interruption; no auth UI.
        with open_robinhood(infra_root=args.infra_root,binary=args.codex_binary,timeout=args.timeout) as provider:
            iterations=0
            while True:
                now=datetime.now(timezone.utc)
                end=min(_time(args.end),now) if args.end else now
                if tui:tui.status('PULLING',pull_started=now)
                windows=poll_windows(journal,args.symbols,end,args.interval,args.lookback_minutes,source,
                                     explicit_start=_time(args.start) if args.start else None)
                receipts=[]
                try:
                    for symbols,start in windows:
                        result=acquire(provider,journal,symbols,start,end,interval=args.interval,bounds=args.bounds,
                            adjustment_type=args.adjustment,strict_interpolation=args.strict_interpolation,capture_dir=args.capture_dir,include_quotes=args.quotes,
                            include_level2=args.level2, historical_import=bool(args.end))
                        if specs:result['provider_indicators']='SEPARATE_NATIVE_REQUESTS_FOLLOW'
                        if terminal:receipts.append((symbols,result))
                        else:print(json.dumps(result,ensure_ascii=False),flush=True)
                except (RobinhoodError,ValueError):
                    # Fail visibly, not indefinite silent retries or alternate providers.
                    raise ValueError('Robinhood acquisition/validation failed; inspect local health/audit. No fallback was used.') from None
                if specs:
                    if native_start is None:
                        timeframe='15' if args.interval=='15minute' else ('D' if args.interval=='day' else str(INTERVAL_MINUTES[args.interval]))
                        coverage=[journal.coverage_start(symbol,timeframe,source) for symbol in args.symbols]
                        native_start=min([_time(t) for t in coverage if t]+[start for _,start in windows])
                    native=acquire_native(provider,journal,args.symbols,native_start,end,specs,bounds=args.bounds,
                        adjustment_type=args.adjustment,capture_dir=args.capture_dir)
                    if not terminal:print(json.dumps({'native_indicators':native,'pa_interval':args.interval,'native_input_window_start':native_start.isoformat(),
                        'notice':'Native values inform current indicator context only; pure candle patterns and historical events are unchanged. Warmup/source quality unknown; not calibrated signals.'},ensure_ascii=False),flush=True)
                displayed_at=datetime.now(timezone.utc)
                current=journal.snapshot(now=displayed_at)
                if decisions_active:
                    with journal.lock:
                        decisions = publish_decisions(current, datetime.now(timezone.utc))
                    if not terminal and (jev_enabled or position_path):
                        print(json.dumps({'decisions': [
                            dict(packet_id=item['packet']['packet_id'], jev=item['jev'],
                                 fallback=item['packet']['fallback']) for item in decisions
                        ]}, ensure_ascii=False), flush=True)
                if terminal:
                    view=terminal.view(current,receipts,now=displayed_at,source=source,
                                       fixed_end=bool(args.end),native_enabled=bool(specs))
                    if tui:tui.publish(view)
                    else:print(view['text'],flush=True)
                else:print(json.dumps({'native_pa_context':[{'symbol':s['symbol'],'timeframe':s['timeframe'],**s['native_interpretation']} for s in current['streams'] if s['symbol'] in args.symbols and s['source']==source]},ensure_ascii=False),flush=True)
                iterations+=1
                if args.command=='fetch-robinhood' or args.once or (args.count and iterations>=args.count):
                    if tui:tui.status('DONE')
                    break
                delay=next_poll_delay(datetime.now(timezone.utc),args.interval,args.settle_seconds) if args.align_close else args.poll_seconds
                time.sleep(delay)
    except RobinhoodError as exc:
        if tui:tui.status('ERROR')
        raise ValueError(str(exc)) from None
    except (ValueError,OSError):
        if tui:tui.status('ERROR')
        raise
    except KeyboardInterrupt:
        if tui:tui.status('STOPPED')
    finally:
        news_stop.set()
        if news_worker is not None:
            news_worker.join(timeout=8)
        if tui:
            tui.close()
            print(flush=True)
        if server:server.shutdown();server.server_close()
        if decisions_active and (args.once or args.count):
            journal.stop_decisions()
        journal.close()

if __name__=='__main__':main()
