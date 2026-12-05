# PA Agent

[简体中文](README.zh-CN.md)

PA Agent is a local decision-support tool for reviewing manually managed U.S. equity and ETF trade plans. It processes completed candles, records the evidence available at each decision point, and shows how that evidence relates to the plan. You review and execute trades yourself. The built-in rules work without a model key.

A **Trade Thread** follows one plan from setup through position management and close. Each thread keeps its own thesis, trigger, invalidation level, protective stop, target, and manually recorded operations. Two threads can use the same market feed and reach different conclusions because their plans differ. The dashboard lets you inspect the evidence, timing, and reasoning for each thread.

## Run the synthetic demo

From the repository root on macOS or Linux, with Python 3.11 or later:

```sh
./setup-venv.sh
. .venv/bin/activate

demo_dir="$(mktemp -d)"
python -m examples.pa.thread_demo --dir "$demo_dir"
export PA_LENS_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
printf 'Dashboard token: %s\n' "$PA_LENS_TOKEN"
python -m pa_lens serve --port 8081 \
  --db "$demo_dir/synthetic-googl.sqlite3" \
  --replay-session 2026-12-04 \
  --thread-provenance "$demo_dir/market-provenance.json" \
  --thread-replay-anchors "$demo_dir/replay-anchors-2026-12-04.json"
```

Open the [English dashboard](http://127.0.0.1:8081/?lang=en) or the [Chinese dashboard](http://127.0.0.1:8081/) and enter the token printed in your terminal. Use the **中文 / English** selector to switch languages. The token authenticates your local dashboard session. Keep it private.

The demo generates simulated candles, quotes, news, and two plans for the same GOOGL ticker. Use the replay controls and compare the intraday breakout and swing threads at **10:05:20 ET**, when a delayed completed bar becomes visible, and **10:15:20 ET**, when the swing plan reaches a protective review. The replay runs locally using only the generated inputs, with no provider credentials or model key. Press Ctrl-C in the terminal to stop the server.

## Connect market data

- **Robinhood** is the primary source for supported market bars, quotes, and native indicators. Live reads require a working `codex` executable, an already authorized Robinhood MCP connection, and a compatible Robinhood trading infra checkout. Supply its root via `--infra-root`. The checkout must provide `CodexMarketTransport` in `src/trading_execution/transport.py`. [Robinhood setup and data contract](docs/ROBINHOOD.md)
- **Alpaca** can supply an optional equity news stream alongside Robinhood bars via `--news alpaca`. A separate `poll-alpaca` command explicitly selects Alpaca for one-minute bars. Both require `APCA_API_KEY_ID`, `APCA_API_SECRET_KEY`, and the applicable data entitlement. The one-minute poller accepts `--feed sip` or `--feed iex`. A Robinhood failure is surfaced to the operator, and the selected bar source stays fixed.
- **Local history** can be supplied as canonical JSONL or CSV for `replay`, and `swing --input` supports a one-shot daily scan from a file. Use bar close timestamps, or pass the explicit open-time adapter to `replay`. [Packet schema](docs/PACKET_SCHEMA.md)

Set `RH_INFRA` to the root of your Robinhood trading infra checkout in the shell. The wizard provides an interactive setup for live polling and daily scans:

```sh
python -m pa_lens wizard
```

For a direct two-poll check with the same local dashboard token:

```sh
python -m pa_lens poll-robinhood --infra-root "$RH_INFRA" \
  --symbols SPY --interval 5minute --bounds regular --count 2 \
  --output text --db local_data/spy-live.sqlite3 --serve-port 8080
```

While the poller is running, open the [live dashboard](http://127.0.0.1:8080/?lang=en). Run the dashboard inside the collector with `--serve-port` so both share the journal without a second writer. Use a dashboard token of at least 16 characters. Keep tokens, provider keys, private inputs, and journals out of version control. [Terminal and wizard guide](docs/TERMINAL_MONITOR.md)

## Optional Jev review

Jev is a TypeSafe model review layer. To opt in, supply `JEV_PROVIDER=typesafe` and a TypeSafe-issued `JEV_API_KEY` in the server environment. `JEV_MODEL` is optional and defaults to `jev-latest`. The live market review uses `poll-robinhood --jev`. Historical recomputation uses `serve --replay-session YYYY-MM-DD --jev` and records its own recomputation time.

For a live Trade Thread, enable Jev by naming the exact thread and the permitted evidence sources using `--thread-jev THREAD_ID` and `--thread-jev-source SOURCE`. These options authorize sending eligible context to TypeSafe. The rules remain available when Jev is disabled or unavailable. [Jev settings](docs/ROBINHOOD.md#optional-jev-decisions)

## Import and evaluate your own plans

Use `thread-import EVENTS.jsonl --db JOURNAL.sqlite3` with `python -m pa_lens` to import manually recorded operations. Attach the actual `effective_at` to manual events and let the journal assign the receipt time. During replay, a late entry becomes visible at its recorded receipt time. [Example event ledger](examples/pa/synthetic_thread_ledger.jsonl)

Use `benchmark-replay` to compare costed price baselines with available archived decisions, and `evaluate-thread-decisions` to compare saved decisions with frozen blind labels. [Offline evaluation guide](docs/THREAD_EVALUATION.md)

## Tests and license

```sh
python -m unittest discover -s tests -v
```

The tests use local fixtures and mocked provider calls. PA Agent is a research tool for decision support. Verify market data and any decisions independently before trading.

PA Agent builds on roan-maverick’s AI Agent Lens and preserves the upstream copyright in the MIT license. [AI Agent Lens](https://github.com/roan-maverick/tradingview-indicator-for-ai-agents) · [MIT License](LICENSE)
