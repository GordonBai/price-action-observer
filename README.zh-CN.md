<div align="center">
<h1>PA Agent</h1>
<p>为日内和波段交易者持续跟踪建仓理由，在新证据影响交易计划时提醒复核。</p>

[![测试状态](https://github.com/GordonBai/price-action-observer/actions/workflows/tests.yml/badge.svg?branch=PA-Agent)](https://github.com/GordonBai/price-action-observer/actions/workflows/tests.yml?query=branch%3APA-Agent)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue.svg)
[![MIT 许可证](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

[English](README.md) · **简体中文**

[项目概览](#项目概览) · [效果展示](#效果展示) · [快速开始](#快速开始) · [系统架构](#系统架构) · [接入实盘数据](#接入实盘数据) · [评估方法](#评估方法)

</div>

## 项目概览

上午 10:05，GOOGL 跌破了日内突破策略的关键价位。如果你上周就已建仓，这根 K 线也足以推翻你的波段计划吗？PA Agent 为每份计划建立独立的**交易线程（Trade Thread）**。线程记住建仓理由、成交、成本、观察周期和退出条件，持续检查新行情和新闻是否改变了原先的判断。

本项目面向 2026 年 12 月 5 日纽约 **Agentic Finance Hack** 的 **Markets & Trading** 赛道。主办方关心金融 Agent 应该获得多大权限。PA Agent 把盯盘和复核交易条件交给 Agent：它能识别突破失效、指出哪条新闻动摇了建仓理由，或提示检查保护性止损。每次提醒都能在仪表板上查看依据，仓位调整和下单由交易者决定。[主办方活动说明](https://luma.com/financehack)

| 功能 | 交易者能看到什么 |
| --- | --- |
| 多周期价格行为分析 | 查看已收盘的 K 线，区分形态候选与确认，追溯选中计划所依据的收盘价或关键价位。[结构说明](docs/STRUCTURES.md) |
| 新闻与流动性 | 查看新闻及其更正、买卖价差和可用的 Level 2 盘口快照。每份计划分别判断哪些事件值得立即关注。[市场数据说明](docs/ROBINHOOD.md) |
| 可选的 AI 复核 | TypeSafe 的 Jev 读取结构化 JSON，在规则允许的候选项中选择，也可以放弃判断。仪表板同时保留原始规则结果。[Jev 配置](docs/ROBINHOOD.md#optional-jev-decisions) |
| 可追溯的回放 | 在同一时刻切换计划，查看各自当时可用的证据。迟到的 K 线和后续更正的新闻，到达后才进入判断。[回放说明](docs/ROBINHOOD.md#replay-two-trade-plans-on-one-googl-tape) |

## 效果展示

![PA Agent 仪表板用同一段 GOOGL 模拟行情回放两份计划](docs/images/trade-threads.png)

示例中，**A** 是一周前以 **100 美元**买入 100 股的波段仓，**B** 是按五分钟收盘确认突破的日内交易。下表是内置规则的实际输出，行情、新闻和成交均为合成数据。

| 回放时刻（纽约时间） | A · 波段计划 | B · 日内计划 |
| --- | --- | --- |
| 10:01:05 | 收到模拟利率公告。按这份计划，消息只作为背景。 | 同一则消息命中日内计划设定的条件，需立即关注。 |
| 10:05:19 | 仍持仓，保护位为 95 美元。 | B 持有 20 股，此时可见的最近一根五分钟收盘仍支持突破。 |
| 10:05:20 | 按日线判断，持仓理由依然成立。 | 迟到的五分钟收盘价 **98.80 美元**已可见，低于 **99 美元**失效位，Agent 标记突破失效。 |
| 10:15:20 | 收到五分钟收盘价 **93.50 美元**，触发保护性止损复核。持仓记录仍是 100 股。 | 交易者已在 10:08 记录卖出，此时为空仓。 |

打开回放，在 10:05:20 选择 **B**，点击 **$98.80** 的证据行，图表会定位到触发判断的那根 K 线。切换至 **A**，即可在同一份行情快照上检查它自己的保护条件。[演示交易记录](examples/pa/synthetic_thread_ledger.jsonl)

## 快速开始

在装有 Python 3.11 或更新版本的 macOS 或 Linux 终端中，克隆黑客松分支。这个演示可以离线运行，无需行情账户或模型密钥。首次安装依赖需要联网。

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

打开本地回放，输入终端打印的令牌。下面的链接直接定位到 10:05:20，可以退回一秒比较证据，也可以跳到保护性止损复核时刻。按 Ctrl-C 停止服务。[打开中文演示](http://127.0.0.1:8081/?lang=zh-CN&symbol=GOOGL&thread_id=B&as_of=2026-12-04T15%3A05%3A20Z)

要用 **Jev** 复核同一组模拟事件，先停止服务，设置 `JEV_PROVIDER=typesafe` 和 TypeSafe 签发的 `JEV_API_KEY`，再执行 `python -m examples.pa.thread_demo_jev --dir "$demo_dir/with-jev"`。这会将合成样例发送给 TypeSafe。设置 `demo_dir="$demo_dir/with-jev"` 后重新运行上面的 `serve` 命令，仪表板会将返回结果标记为事后模型复核。

## 系统架构

```mermaid
flowchart TD
    market["Robinhood MCP · K 线、指标、报价与盘口"] --> journal
    news["Alpaca · 可选的美股新闻"] --> journal
    plan["交易者 · 计划与人工记录的成交"] --> journal
    journal["SQLite 日志 · 带时间戳的证据与计划版本"] --> rules
    rules["每份交易计划的价格行为与风险规则"] --> view
    rules --> packet["结构化 JSON · 可用证据与允许的候选动作"]
    packet --> jev["可选的 Jev 复核"]
    jev --> validate["校验选择、证据与计划版本"]
    validate --> view["仪表板 · 规则结果、模型状态与证据出处"]
    view --> trader["交易者复核并操作"]
```

线程共享行情快照，各自使用计划规定的判断周期。一笔波段仓可以按日线收盘检查建仓理由，同时用五分钟收盘监测保护位。在线启用 Jev 时，需要明确授权可发送的线程和数据来源。如果模型不可用、结果过期或校验失败，仍可查看规则判断。[线程评估说明](docs/THREAD_EVALUATION.md)

## 接入实盘数据

美股和 ETF 的默认价格来源是 Robinhood MCP。在线读取需要可运行的 `codex`、已授权的 Robinhood MCP 连接，以及包含 `src/trading_execution/transport.py` 和 `CodexMarketTransport` 的兼容本地适配器。将 `RH_INFRA` 设为适配器仓库路径，在上面准备好的环境中运行以下命令，可轮询两次并打开本地仪表板服务。

```sh
python -m pa_lens poll-robinhood --infra-root "$RH_INFRA" \
  --symbols SPY --interval 5minute --bounds regular --count 2 \
  --quotes --level2 --output text --db local_data/spy-live.sqlite3 --serve-port 8080
```

- **仪表板与日线扫描。** 在轮询运行期间打开本地页面。如需交互式配置或日线波段扫描，运行 `python -m pa_lens wizard`。[实时仪表板](http://127.0.0.1:8080/?lang=zh-CN) · [终端指南](docs/TERMINAL_MONITOR.md)
- **新闻。** 在命令中加入 `--news alpaca`，并设置拥有新闻访问权限的 `APCA_API_KEY_ID` 和 `APCA_API_SECRET_KEY`。价格数据继续由 Robinhood 提供。[供应商配置](docs/ROBINHOOD.md)
- **交易线程与 Jev。** 用 `python -m pa_lens thread-import EVENTS.jsonl --db JOURNAL.sqlite3` 导入人工记录的操作。要启用在线 Jev 复核，设置 `JEV_PROVIDER=typesafe` 和 `JEV_API_KEY`，并在轮询命令中用 `--thread-jev THREAD_ID` 和 `--thread-jev-source SOURCE` 逐项指定允许发送的线程和来源。[交易记录示例](examples/pa/synthetic_thread_ledger.jsonl) · [模型配置](docs/ROBINHOOD.md#optional-jev-decisions)

## 评估方法

下面的命令会运行测试、检查知识库，并用仓库自带样本运行含交易成本的基准比较。

```sh
python -m unittest discover -s tests -v
python knowledge/kb.py validate
python -m pa_lens benchmark-replay examples/pa/synthetic_double_bottom.jsonl \
  --start 2026-11-17T14:30:00Z --end 2026-11-17T14:44:00Z --cost-bps 10
```

比较策略表现时，应使用更长的行情序列并为指标保留预热窗口。基准包括持有现金、买入并持有、EMA 均线、唐奇安通道、MACD 和 RSI，另有相同交易次数限制下的事后收益上界。评估包含新闻和 Jev 的路径时，还需要提供同一窗口已归档的线程决策。仓库里的短样本用于复现回放机制。[基准计算方法](docs/THREAD_EVALUATION.md) · [价格行为知识库](knowledge/README.md)

## 许可证

PA Agent 基于 roan-maverick 的 AI Agent Lens 开发，并保留上游 MIT 版权声明。[MIT 许可证](LICENSE) · [上游项目](https://github.com/roan-maverick/tradingview-indicator-for-ai-agents)
