# Monitor 界面开发交接

更新于 2026-12-05。分支 `codex/monitor-ui-refresh`。

## 当前状态

从 `b27b473` 到 `755a2d2` 的改动覆盖浏览器 Dashboard 和终端四面板。轮询时保留焦点，展示行情时间和数据质量，在窄终端中保留 MACD 延续信息与最近一次记录的收盘价。

## 代码入口

- 浏览器布局和轮询逻辑见 [dashboard.html](pa_lens/dashboard.html)。
- 终端布局见 [terminal_monitor.py](pa_lens/terminal_monitor.py)，本地启动入口是 [Start-Monitor.command](Start-Monitor.command)。

## 接手建议

适合复现 UI 基线。修改轮询或布局时，用 80 列和 120 列分别检查价格、时间及质量标记。涉及新版 Copilot 决策摘要时从集成分支开始，那里已有引擎和服务端字段。

本分支的功能提交 `755a2d2` 已进入 [feat/quant-copilot-v08](https://github.com/GordonBai/price-action-observer/tree/feat/quant-copilot-v08)。需要其他模块配合的改动，建议从该集成分支新建开发分支。

## 本地验证

在克隆后的仓库根目录运行，使用 Python 3.11 或更新版本。

```sh
git switch codex/monitor-ui-refresh
./setup-venv.sh
.venv/bin/python -m unittest tests.test_panel tests.test_terminal_monitor tests.test_wizard tests.test_service
```

交接时上述定向测试通过 69 项。
