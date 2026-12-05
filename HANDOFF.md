# Copilot 管线开发交接

更新于 2026-12-05。分支 `swarm-copilot-pipeline-d12bf3b8`。

## 当前状态

`7cd5624` 接入 `decision_brief`，`6af68e3` 对齐 PA 引擎与量化评估的字段。摘要组合高周期背景、多空依据和交易可行性，再交给 Dashboard 与终端展示。

## 代码入口

- 从 [context_summary.py](pa_lens/context_summary.py) 的摘要生成逻辑追到 [service.py](pa_lens/service.py) 和 [rh_runtime.py](pa_lens/rh_runtime.py)。
- 两个展示入口是 [dashboard.html](pa_lens/dashboard.html) 和 [terminal_monitor.py](pa_lens/terminal_monitor.py)。

## 接手建议

独立复现时覆盖缺少高周期数据、报价或历史基准的输入。继续开发数据过期处理和高周期对齐时，先读集成分支的 `6126668`、`3571e46`，其中已经修过使用未来数据与旧数据仍给出候选提示的问题。

本分支的功能提交 `6af68e3` 已进入 [feat/quant-copilot-v08](https://github.com/GordonBai/price-action-observer/tree/feat/quant-copilot-v08)。需要其他模块配合的改动，建议从该集成分支新建开发分支。

## 本地验证

在克隆后的仓库根目录运行，使用 Python 3.11 或更新版本。

```sh
git switch swarm-copilot-pipeline-d12bf3b8
./setup-venv.sh
.venv/bin/python -m unittest tests.test_context_summary tests.test_panel tests.test_service tests.test_rh_runtime tests.test_swing tests.test_terminal_monitor
```

交接时上述定向测试通过 113 项。
