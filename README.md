<div align="center">
<h1>PA Agent</h1>
<p>A trading agent that remembers why you entered a position and flags the evidence that changes your plan.</p>

[![Tests](https://github.com/GordonBai/price-action-observer/actions/workflows/tests.yml/badge.svg?branch=PA-Agent)](https://github.com/GordonBai/price-action-observer/actions/workflows/tests.yml?query=branch%3APA-Agent)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue.svg)
[![MIT license](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**English** · [简体中文](README.zh-CN.md)

[Overview](#overview) · [Demo](#demo) · [Quick start](#quick-start) · [Architecture](#architecture) · [Live use](#live-use) · [Evaluation](#evaluation)

</div>

## Overview

At 10:05 a.m., GOOGL breaks below a day trader’s breakout level. A swing trader who bought it last week sees the same candle. Should both reconsider their positions? PA Agent gives each plan its own **Trade Thread**. Each thread remembers the trader’s thesis, fills, cost basis, timeframe and exit conditions, and checks new evidence against those commitments.

Built for the **Markets & Trading** track at the December 5, 2026 Agentic Finance Hack in New York, PA Agent gives the trader control over what the agent can do. Its job is to monitor the market and review the plan as evidence changes. The agent can flag a failed setup, surface a news event that challenges the thesis, or call for a protective exit review. Its evidence is visible in the dashboard. The trader controls the position and places every order. [Organizer’s event brief](https://luma.com/financehack)

| Capability | What the trader sees |
| --- | --- |
| Price action across timeframes | Completed candles, candidate and confirmed structures, and the specific close or price level that matters to the selected plan. [Structure guide](docs/STRUCTURES.md) |
| News and liquidity | Timestamped headlines, corrections, bid/ask spreads and available Level 2 snapshots. Each thread applies its own rules for which events deserve attention. [Market data guide](docs/ROBINHOOD.md) |
| Optional AI review | TypeSafe’s Jev receives a structured JSON snapshot and chooses among rule-approved responses, including abstaining. The dashboard keeps the rule result available alongside the model review. [Jev setup](docs/ROBINHOOD.md#optional-jev-decisions) |
| Auditable replay | Select a moment, switch plans and inspect the evidence each could use at that time. A late candle or news correction appears when it becomes available. [Replay guide](docs/ROBINHOOD.md#replay-two-trade-plans-on-one-googl-tape) |

## Demo

![PA Agent dashboard replaying two GOOGL plans on the same synthetic market data](docs/images/trade-threads.png)

The bundled replay follows **A**, a 100-share swing position bought at **$100** a week earlier, and **B**, a five-minute breakout trade. All prices, news and fills in this example are synthetic. These are the built-in rules’ observations.

| Replay clock (New York) | A · Swing | B · Intraday |
| --- | --- | --- |
| 10:01:05 | A simulated rate announcement arrives and stays in the background for this plan. | The same news calls for immediate attention under the intraday plan’s interruption policy. |
| 10:05:19 | The position remains open with a $95 protective level. | B holds 20 shares. The last available five-minute close still supports the breakout. |
| 10:05:20 | The daily thesis still holds under the plan’s rules. | The delayed five-minute close of **$98.80** arrives, below the **$99** invalidation level. The agent flags the failed breakout. |
| 10:15:20 | A five-minute close at **$93.50** triggers a protective review. The ledger still shows 100 shares. | The thread is flat following the trader’s recorded sale at 10:08. |

In the dashboard, select **B** at 10:05:20 and click the **$98.80** evidence row. The chart focuses the candle that caused the change. Switch to **A** to inspect its stop against the same market snapshot. [Demo ledger](examples/pa/synthetic_thread_ledger.jsonl)

## Quick start

From a macOS or Linux terminal with Python 3.11+, clone the hackathon branch and run the demo. It works without provider credentials or a model key.

```sh
git clone --branch PA-Agent --single-branch https://github.com/GordonBai/price-action-observer.git
cd price-action-observer
./setup-venv.sh
. .venv/bin/activate
```

```sh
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

Open the local replay and enter the token printed in your terminal. The link opens the 10:05:20 example. Use the timeline to step back one second or jump to the protective review. Press Ctrl-C in the terminal to stop the server. [Open the English demo](http://127.0.0.1:8081/?lang=en&symbol=GOOGL&thread_id=B&as_of=2026-12-04T15%3A05%3A20Z)

To review these same simulated events with **Jev**, stop the server, set `JEV_PROVIDER=typesafe` and a TypeSafe-issued `JEV_API_KEY`, then run `python -m examples.pa.thread_demo_jev --dir "$demo_dir/with-jev"`. This sends the synthetic cases to TypeSafe. Set `demo_dir="$demo_dir/with-jev"` and rerun the `serve` command above. The dashboard labels these responses as retrospective model reviews.

## Architecture

```mermaid
flowchart TD
    market["Robinhood MCP · bars, indicators, quotes and depth"] --> journal
    news["Alpaca · optional equity news"] --> journal
    plan["Trader · plans and recorded fills"] --> journal
    journal["SQLite journal · timestamped evidence and plan revisions"] --> rules
    rules["Price action and risk rules for each Trade Thread"] --> view
    rules --> packet["Structured JSON with evidence and permitted responses"]
    packet --> jev["Optional Jev review"]
    jev --> validate["Check choice, evidence, and plan revision"]
    validate --> view["Dashboard · rule result, model status and cited evidence"]
    view --> trader["Trader reviews and acts"]
```

The market snapshot is shared. Each thread applies its own clock and conditions. A swing thesis can use a daily close while its protective stop uses a five-minute close. For a live Jev review, the operator explicitly authorizes the thread and evidence sources. If the response is unavailable, stale or invalid, the deterministic rule result remains visible. [Thread evaluation contract](docs/THREAD_EVALUATION.md)

## Live use

Robinhood MCP is the default source for U.S. equity and ETF prices. Live access requires the `codex` executable, an authorized Robinhood MCP connection and a compatible local checkout containing `src/trading_execution/transport.py` with `CodexMarketTransport`. Set `RH_INFRA` to that checkout’s path. In the environment prepared above, start a bounded two-poll session with the command below.

```sh
python -m pa_lens poll-robinhood --infra-root "$RH_INFRA" \
  --symbols SPY --interval 5minute --bounds regular --count 2 \
  --quotes --level2 --output text --db local_data/spy-live.sqlite3 --serve-port 8080
```

- **Dashboard and daily scans.** Open the local dashboard while the collector is running. For an interactive setup or daily swing scan, run `python -m pa_lens wizard`. [Live dashboard](http://127.0.0.1:8080/?lang=en) · [Terminal guide](docs/TERMINAL_MONITOR.md)
- **News.** Add `--news alpaca` and supply `APCA_API_KEY_ID` and `APCA_API_SECRET_KEY` with news access. Robinhood continues to supply the price data. [Provider setup](docs/ROBINHOOD.md)
- **Trade Threads and Jev.** Import manually recorded operations with `python -m pa_lens thread-import EVENTS.jsonl --db JOURNAL.sqlite3`. To enable live Jev review, set `JEV_PROVIDER=typesafe` and `JEV_API_KEY`, then add `--thread-jev THREAD_ID` and `--thread-jev-source SOURCE` to the poller for each thread and evidence source you authorize. [Ledger example](examples/pa/synthetic_thread_ledger.jsonl) · [Model configuration](docs/ROBINHOOD.md#optional-jev-decisions)

## Evaluation

Run a software check and a costed benchmark with the bundled fixture:

```sh
python -m unittest discover -s tests -v
python knowledge/kb.py validate
python -m pa_lens benchmark-replay examples/pa/synthetic_double_bottom.jsonl \
  --start 2026-11-17T14:30:00Z --end 2026-11-17T14:44:00Z --cost-bps 10
```

For a strategy comparison, supply a longer tape with indicator warmup. Baselines include cash, buy-and-hold, EMA, Donchian, MACD and RSI. The benchmark also reports a hindsight upper bound under the same trade budget. To evaluate the news and Jev path, supply the archived thread decisions for the same window. The short bundled fixture demonstrates replay mechanics. [Benchmark methodology](docs/THREAD_EVALUATION.md) · [Price action knowledge base](knowledge/README.md)

## License

PA Agent builds on roan-maverick’s AI Agent Lens and preserves its MIT attribution. [MIT license](LICENSE) · [Upstream project](https://github.com/roan-maverick/tradingview-indicator-for-ai-agents)
