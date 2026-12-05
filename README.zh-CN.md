# PA Agent

[English](README.md)

PA Agent 是一个在本地运行的决策辅助工具，用于复核人工管理的美股与 ETF 交易计划。它处理已收盘的 K 线，记录每个决策时点可见的证据，并展示这些证据如何影响计划。交易由你自行判断和执行。内置规则无需模型密钥即可运行。

**交易线程（Trade Thread）** 跟踪一套计划从建立、持仓管理到结束的全过程。每条线程分别保存交易逻辑、触发条件、失效位、保护止损位、目标位和人工记录的操作。两条线程可以使用同一行情源，并因计划不同而得出不同结论。你可以在仪表板里查看各线程的证据、时点和判断依据。

## 运行模拟演示

在 macOS 或 Linux 上安装 Python 3.11 或更高版本，然后在仓库根目录运行以下命令。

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

打开[中文仪表板](http://127.0.0.1:8081/)或[英文仪表板](http://127.0.0.1:8081/?lang=en)，输入终端显示的令牌。可通过 **中文 / English** 菜单切换语言。该令牌用于本地仪表板的身份验证，请妥善保管。

演示会为同一个 GOOGL 标的生成模拟 K 线、报价、新闻以及两套计划。在回放中切换日内突破线程与波段线程，比较两个时点。美东时间 **10:05:20**，一根延迟送达的已收盘 K 线变为可见。**10:15:20**，波段计划触发保护条件复核。整个回放在本地运行，只使用生成的模拟数据，无需数据供应商凭据或模型密钥。在终端按 Ctrl-C 可停止服务。

## 接入行情与资讯

- **Robinhood** 是受支持的行情 K 线、报价和原生技术指标的主要来源。读取实时数据需要可用的 `codex` 程序、已授权的 Robinhood MCP 连接，以及兼容的 Robinhood trading infra 源码检出。通过 `--infra-root` 指定该检出的根目录。该检出须在 `src/trading_execution/transport.py` 中提供 `CodexMarketTransport`。[Robinhood 配置与数据约定](docs/ROBINHOOD.md)
- **Alpaca** 可通过 `--news alpaca` 在使用 Robinhood K 线时额外提供股票新闻流。独立命令 `poll-alpaca` 可显式选用 Alpaca 的一分钟 K 线。两种用法均需设置 `APCA_API_KEY_ID`、`APCA_API_SECRET_KEY`，并拥有适用的数据权限。一分钟 K 线轮询支持 `--feed sip` 或 `--feed iex`。Robinhood 请求失败时，工具会显示错误并保留所选 K 线来源。
- **本地历史数据** 可按标准 JSONL 或 CSV 格式交给 `replay` 回放，也可用 `swing --input` 从文件进行一次日线扫描。使用 K 线收盘时间戳。如果输入采用开盘时间戳，可向 `replay` 传入显式转换参数。[数据包规范](docs/PACKET_SCHEMA.md)

在终端中将 `RH_INFRA` 设置为 Robinhood trading infra 检出的根目录。交互向导可配置实时轮询和日线扫描。

```sh
python -m pa_lens wizard
```

也可以直接执行两轮轮询，并沿用本地仪表板令牌。

```sh
python -m pa_lens poll-robinhood --infra-root "$RH_INFRA" \
  --symbols SPY --interval 5minute --bounds regular --count 2 \
  --output text --db local_data/spy-live.sqlite3 --serve-port 8080
```

轮询期间可打开[实时仪表板](http://127.0.0.1:8080/?lang=en)。用 `--serve-port` 在采集进程内启动仪表板，使两者共享同一数据库和写入进程。仪表板令牌至少需要 16 个字符。请将令牌、供应商密钥、私有输入与数据库保存在版本控制之外。[终端与向导指南](docs/TERMINAL_MONITOR.md)

## 可选的 Jev 复核

Jev 是 TypeSafe 提供的模型复核功能。启用时，在服务端环境中设置 `JEV_PROVIDER=typesafe` 和 TypeSafe 签发的 `JEV_API_KEY`。可选的 `JEV_MODEL` 默认为 `jev-latest`。使用 `poll-robinhood --jev` 启用实时行情复核。使用 `serve --replay-session YYYY-MM-DD --jev` 重新计算历史判断，系统会另行记录重算时间。

对实时交易线程启用 Jev 时，分别通过 `--thread-jev THREAD_ID` 和 `--thread-jev-source SOURCE` 指定确切的线程和允许使用的证据来源。这些选项授权向 TypeSafe 发送符合条件的上下文。关闭 Jev 或服务不可用时，内置规则仍可运行。[Jev 配置](docs/ROBINHOOD.md#optional-jev-decisions)

## 导入与评估自己的计划

使用 `python -m pa_lens` 的 `thread-import EVENTS.jsonl --db JOURNAL.sqlite3` 命令导入人工记录的操作。为人工事件填写实际生效时间 `effective_at`，由数据库记录接收时间。回放时，迟录的操作从接收时点起可见。[操作台账示例](examples/pa/synthetic_thread_ledger.jsonl)

使用 `benchmark-replay` 比较计入交易成本的价格基准与已有的归档判断，使用 `evaluate-thread-decisions` 将已保存的判断与冻结后的盲评标签进行比较。[离线评估指南](docs/THREAD_EVALUATION.md)

## 测试与许可证

```sh
python -m unittest discover -s tests -v
```

测试使用本地数据和模拟的供应商调用。PA Agent 是一款辅助决策的研究工具。交易前请独立核实行情数据和交易判断。

PA Agent 基于 roan-maverick 的 AI Agent Lens 开发，并在 MIT 许可证中保留上游版权声明。[AI Agent Lens](https://github.com/roan-maverick/tradingview-indicator-for-ai-agents) · [MIT 许可证](LICENSE)
