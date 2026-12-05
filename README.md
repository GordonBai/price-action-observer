<div align="center">
<h1>Price Action Lens</h1>
<p>Causal chart observations. Native indicator context. Explanations you can audit.</p>

![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue.svg)
![Research preview](https://img.shields.io/badge/Status-Research_preview-orange.svg)

**English** · [简体中文](README.zh-CN.md)

[Overview](#overview) · [Quick start](#quick-start) · [Daily swing scan](#daily-swing-scan) · [Indicators](#native-indicators-and-price-structures) · [Dashboard](#replay-and-dashboard) · [Architecture](#architecture) · [Evidence](#verification-and-limits)
</div>

## Overview
A read-only **Robinhood MCP market observer**, extended from [AI Agent Lens](https://github.com/roan-maverick/tradingview-indicator-for-ai-agents). It processes completed candles sequentially, identifies a research subset of Brooks-inspired price-action structures, and explains observations in Chinese with evidence and uncertainty.

- **Terminal monitor:** Market / Native Indicators / Price Action / Data Quality panels, with a New York clock and explicit freshness.
- **Native-first context:** matching Robinhood indicators for the current closed bar, with explicit availability and provenance.
- **Price structures:** double tops/bottoms, neckline confirmation, measured moves, inside/outside bars, breakout observations and documented heuristic lifecycle rules.
- **Replay and inspection:** causal event tape, restartable SQLite journals, chart hover and historical event focus.
- **56 source-grounded knowledge cards**, not 56 fully implemented detectors. No invented win probabilities: `probability=null`.

This is not an order executor, a complete Brooks-course implementation, or a verified profitable strategy. The code allowlist contains only equity history, quotes and technical-indicator reads. No account/order tools, credential copying or automatic alternate data source. Upstream Pine and MIT notices are preserved; see the [original README](docs/UPSTREAM_README.md), [research audit](docs/research/source_audit.md) and [coverage matrix](docs/COVERAGE.md).

## Quick start
### 1. Prepare the environment
On macOS or Linux, run these commands from the repository root with **Python 3.11+** installed. The setup script creates this checkout’s `.venv` and installs its dependencies from `requirements.txt`. To select a specific interpreter on first setup, use `./setup-venv.sh python3.13`.

```bash
./setup-venv.sh
. .venv/bin/activate
python -m unittest discover -s tests -v
```

The test suite, synthetic replay and `swing --input` all run in this environment with just this repository. Live Robinhood reads additionally require the following:
1. A working `codex` executable and an **already authorized official Robinhood MCP connection**.
2. A compatible checkout of the public Robinhood trading infra repository. The observer’s Python loads `CodexMarketTransport` from that checkout’s `src/trading_execution/transport.py`. [Robinhood trading infra](https://github.com/GordonBai/robinhood-trading-infra)
3. Its path, supplied in the wizard or through `--infra-root`. For examples below:

```bash
export RH_INFRA="$HOME/robinhood-trading-infra"
```

Offline synthetic replay needs no Robinhood authorization. [Provider contract and supported setup](docs/ROBINHOOD.md).

### 2. Choose a workflow in the wizard
```bash
python -m pa_lens wizard
```

On macOS, double-click [`Start-Monitor.command`](Start-Monitor.command) to launch the wizard using this checkout’s virtual environment. Choose `monitor` for ongoing polling (default: NVDA, 5m, regular session, 30 seconds, 10 rounds) or `swing` for a one-shot daily scan. Both preview the command and require confirmation. Enter `q`, EOF or Ctrl-C to cancel setup. The wizard requires a TTY. [Terminal and wizard guide](docs/TERMINAL_MONITOR.md)

### 3. Or run a bounded command directly
```bash
python -m pa_lens poll-robinhood --infra-root "$RH_INFRA" \
  --symbols NVDA --interval 5minute --bounds regular \
  --poll-seconds 30 --count 2 --output tui \
  --db local_data/nvda-monitor.sqlite3
```

Robinhood bars with an omitted `interpolated` marker are eligible by default and retain `INTERPOLATION_OMITTED` provenance. Explicit `true` and malformed markers are rejected. Use `--strict-interpolation` to exclude omissions too. `--accept-unknown` remains a deprecated compatibility flag on fetch/poll. Use `--output text` for full details or `--output jsonl` for scripts. Each monitor process needs its own journal. Code or configuration changes can require a new journal.

The TUI clock redraws each second **without fetching new data**. Human-readable clock, pull, receipt, bar and event times use New York dates and **EST/EDT**. In narrow terminals, the TUI can omit the date from pull and receipt times on the same New York calendar day as the clock. Stored timestamps and JSONL remain UTC. A moving clock is not a fresh quote. Bootstrap history, retained old bars and newly observed events are distinguished. `--align-close --settle-seconds 10` aligns later requests to interval boundaries; the first request is immediate. These are getter polls, not an exchange push stream or an unattended-service guarantee.

## Daily swing scan

```bash
python -m pa_lens swing --infra-root "$RH_INFRA" --symbols SPY QQQ NVDA --output text
python -m pa_lens swing --input daily-bars.jsonl --focus-bars 25
```

The live scan requests 250 calendar days of regular, split-adjusted XNYS history by default and highlights structures within the latest 25 trading bars. Offline JSONL/CSV accepts completed `D` bars, scans all input streams by default and accepts `--symbols` to select tickers. The journal defaults to memory. The report shows regime, lifecycle state and structural reference coordinates with `probability=None`. Output defaults to text on a terminal and JSONL when piped. [Swing options and input](docs/ROBINHOOD.md#daily-swing-observations-and-local-indicators)

## Native indicators and price structures
### Current native-first interpretation
Supported intraday Robinhood intervals automatically request **EMA20, VWAP, ATR14, RSI14 and classic pivots**. Regular daily fetch/poll and live swing request **EMA20, ATR14, RSI14 and MACD (12, 26, 9)**. Use `--no-native-context` to skip those requests.

Context requires matching symbol, period, bounds, adjustment, actual parameters and the latest candle's effective close. EMA9 cannot replace EMA20. Missing, partial, undefined, failed, mismatched or stale evidence is explicitly unavailable. Value age and receipt age are separate; the intraday freshness threshold is `max(120 seconds, 2 × interval)`. Daily bars and indicators age by the XNYS calendar with a two-hour post-close grace period. Known bar revisions/late arrivals block comparison against the uncorrected original close. Source quality and warmup remain unknown.

Pure candle structures remain independent. Local EMA20/RSI14/mean-TR values are diagnostic, not substitutes. Local `ema_gap` / `ema_first_return` events remain in the audit tape as `LOCAL_DIAGNOSTIC` but are excluded from primary grouping. Current native context is generated at snapshot time; historical focus never backfills it from later receipts.

### All 18 types, with parameters and multiple outputs
```bash
python -m pa_lens fetch-robinhood --infra-root "$RH_INFRA" --symbols SOXL \
  --interval 5minute --start 2026-11-18T14:30:00Z --end 2026-11-18T17:20:00Z \
  --native-indicators all --native-output last:3 \
  --db local_data/native-historical-demo.sqlite3
```

This is a **fixed historical example**, not a current quote. `all` explicitly requests EMA20 and merges the context requests, remaining 18 calls for one symbol batch. EMA9 and other parameter sets remain configurable through [`examples/native-indicators.json`](examples/native-indicators.json) and `--native-config`. Outputs support `latest`, `last:N` and `series`; MACD, channels, Supertrend and pivots retain all columns, signed values and nulls. One request's failure does not conceal successful siblings.

`--native-window-start` fixes the calculation start. Different input windows can produce different EMA/MACD values; snapshots are not stitched into historical truth. Requested/returned parameters, window, effective/receipt times and quality remain visible. **Native 15m is unsupported**: a separately requested 5m native series is labeled 5m and cannot fill 15m PA context. All 18 are accessible evidence; this does **not** mean all 18 are pattern rules. [Detailed contract](docs/ROBINHOOD.md).

## Replay and Dashboard
### Offline replay
```bash
python -m pa_lens replay examples/pa/synthetic_double_bottom.jsonl --out local_data/demo
python -m pa_lens mm --a 100 --b 110 --c 105
python knowledge/kb.py search "双底"
```

The example is synthetic, not SOXL or trading-performance evidence. `replay` produces JSON reports and event tapes, **not a live subscription or automatically generated HTML page**. Inputs must be one chronological stream. Canonical `time` is bar **close/availability** time; documented legacy open-time formats require an explicit adapter. No silent sorting, filling or mixing of sources.

### Browser inspection, separate from the TUI
The monitor does not open a browser by default. A saved offline Replay Dashboard is a historical snapshot, not live monitoring. For an authenticated local panel alongside a collector, set your own random `PA_LENS_TOKEN` (at least 16 characters) and add `--serve-port 8080` to that **same process**. Open `http://127.0.0.1:8080/` and enter the token. Alternatively, `serve --db ...` can open a compatible journal when no collector owns it; never start two writers on one DB.

The primary native summary appears above the chart; full provenance is expandable and local diagnostics are at the bottom. Hover, tap or Tab-focus a candle for exact OHLC, period and UTC/New York times. Gold PA markers reflect the **currently visible event list** and are placed at `observed_at`, not earlier pivot anchors or new buy/sell decisions. Historical focus hides future bars, markers and current native context. Daily tooltips show the XNYS session date alongside the stored timestamp. Older offline files may use midnight UTC on the following day. Enter/Space reads a focused item; Escape dismisses its hint.

Priority 3, the default, includes developing double tops, double bottoms and other structural candidates. The display groups events by bar and applies a 15-minute cooldown per family, status and direction. `--display-min-priority 2` also shows candidates such as a developing failed failure; `--display-cooldown-minutes 0` disables cooldown. Raw events remain available. These are editorial display controls, not confidence scores.

## Data quality and timing boundaries
| Topic | Contract |
|---|---|
| Interpolation | Omitted flags are eligible with provenance by default. Explicit `true` and malformed flags are excluded. Strict mode also excludes omissions. |
| Revisions / late arrivals | Original tape is preserved; changed/late observations are quarantined. Readiness degrades, not silently recomputed history. |
| Daily swing | XNYS session calendar, continuity across weekends/holidays, reset on missing expected sessions. Regular daily bars close at the actual XNYS close, typically **16:00 ET** and **13:00 ET** on scheduled early closes. |
| Derived 15m | Native 5m inputs; only complete contiguous same-session triples anchored at09:30 New York. No filled gaps, cross-day buckets or false native15m indicators. Daily/derived15m require regular bounds. |
| Provider limits | History availability is not guaranteed by chunking. An old August minute probe was entirely interpolated and unusable. |
| Source separation | Robinhood is the default active source. Legacy Alpaca imports and explicitly selected TradingView/Alpaca interfaces remain compatibility paths, never automatic fallback. |
| Public server | Development HTTP server is local only. No secure public TradingView relay is deployed; never put secrets in TradingView URLs/messages or expose this server directly. |

`/health` and `/snapshot` require authentication. RECENT means timestamp recency, not verified feed quality. Standard OHLC cannot establish intrabar execution order, fills or profitability. [Migration/background](docs/MIGRATION_V05.md) · [Observation audit protocol](docs/AUDIT_PROTOCOL.md).

## Architecture
```mermaid
flowchart LR
  A[Robinhood read-only history] --> B[Validate closed bars / provenance]
  B --> C[Causal candle structures]
  B --> J[SQLite original tape and revision audit]
  N[Robinhood native indicators] --> S[Separate receipt/window snapshots]
  S --> I[Matching current native context]
  J --> I
  C --> E[Chinese explanations / event tape]
  E --> P[Stream summary]
  I --> P
  P --> T[Terminal monitor and daily swing scan]
  I --> V[Local dashboard]
  E --> V
  R[Explicit offline replay] --> C
```

| Path | Responsibility |
|---|---|
| `wizard.py` / `terminal_monitor.py` | Structured launch, terminal presentation and independent clock |
| `context_summary.py` / `swing.py` | Shared regime, setup lifecycle and reference levels for the monitor and daily scanner |
| `robinhood.py` / `rh_runtime.py` | Read-only acquisition, normalization, coverage and quality |
| `provider_indicators.py` / `native_runtime.py` / `native_interpretation.py` | Native contracts, independent snapshots, current-only context |
| `core.py` / `observations.py` / `advanced.py` / `structures.py` | Causal structure approximations and lifecycle |
| `analytics.py` / `timeframes.py` | Local diagnostics and daily calendar semantics |
| `service.py` / `dashboard.html` | Journal, authentication, health and browser inspection |
| `replay.py` / `audit.py` | Replay, observation audit and separate legacy policy experiments |
| `knowledge/` / `docs/research/` | Source cards, counterexamples and reading/coverage boundaries |
| `tests/` / `docs/reports/` | Regression tests and actual verification reports |
| `ai-agent-lens.pine` | Preserved upstream TradingView indicator |

Python modules in the table live under `pa_lens/`.

## Verification and limits
The P1 terminal and swing release passed 355 tests, including the Chrome dashboard test. Coverage includes mixed-format daily timestamps, revision quarantine, and measured-move resolutions after the original breakout has aged out of the display window.

Earlier acceptance reports cover the following releases and datasets.

- [Global workspace review](docs/reports/GLOBAL_REVIEW.md):317 tests,316 passed/1 optional Chromium skip; knowledge, build and synthetic-replay checks.
- [Interactive wizard, independent clock and New York-time correction](docs/reports/INTERACTIVE_CLOCK_ACCEPTANCE.md): bounded real NVDA tests; final documented correction suite316 tests,315 passed/1 optional skip.
- [Chart hover and separate TUI](docs/reports/HOVER_TUI_ACCEPTANCE.md): actual replay hover plus bounded after-hours SOXL polling; GUI access limitations disclosed.
- [Native-first v0.7](docs/reports/NATIVE_FIRST_V07_ACCEPTANCE.md): actual default EMA20/RSI14 path and current-interpretation boundaries.
- [All18 native acceptance](docs/reports/NATIVE_INDICATORS_V06_ACCEPTANCE.md) and [browser inspection](docs/reports/NATIVE_INDICATORS_V06_BROWSER.md).
- [Robinhood v0.5](docs/reports/ROBINHOOD_V05_ACCEPTANCE.md): earlier source migration, daily/15m and revision checks.

**Do not conflate historical windows.** The final user-requested SOXL daily replay covered **2026-08-18–2026-11-17:65 sessions**. The earlier v0.5 experiment started **August17:66 sessions** (SOXL and QQQ). Prior Alpaca SIP minute replay is a third, separate dataset, not proof of Robinhood minute coverage. Raw market data and private replay artifacts are not redistributed.

November17 was already inspected: it is a known case, not blind out-of-sample. Passing tests and prefix invariance establish software behavior, not human-labeled pattern accuracy or profitability. Accuracy/precision/recall remain unestablished; overlapping events are not independent predictions. [Coverage](docs/COVERAGE.md) lists subjective/unimplemented concepts. [v0.4 evidence](docs/reports/V04_VALIDATION.md) and the [v0.1 policy experiment](docs/reports/VALIDATION.md) are historical, not current accuracy claims. Bounded polling does not establish unattended uptime; an earlier temporary supervisor overran its intended stop, disclosed in the v0.7 report.

## Contributing
Add a source-grounded card and negative examples, write failing tests, implement causally, verify prefix invariance and update coverage. Do not import incompatible licenses, future-looking rules, credentials or restricted raw market data. No automatic orders/account access.

## License and disclaimer
MIT; upstream copyright remains in [LICENSE](LICENSE). Independent research software, not affiliated with Al Brooks, Brooks Trading Course, TradingView, Alpaca or Robinhood. Educational use only, not investment advice or a profitability guarantee.
