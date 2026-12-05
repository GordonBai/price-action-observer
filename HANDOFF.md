# PA Copilot 集成与下一步开发交接

更新于 2026-12-05。分支 `feat/quant-copilot-v08`。

## 当前状态

这是继续整体重构的起点。四个 Antigravity worker 的功能提交均已合入，Monitor 界面也在其历史中。`6126668` 修正知识映射、目标越价后的风险收益比和高周期数据对齐。`3571e46` 修正数据时效、审计触发时序与组合资金分配。

## 代码入口

- 先读[第二阶段重构计划](docs/plans/2026-12-05-pa-copilot-refactor.md)。
- 上游结构见 [structures.py](pa_lens/structures.py)，决策摘要见 [context_summary.py](pa_lens/context_summary.py)，审计与成交模拟分别见 [audit.py](pa_lens/audit.py) 和 [portfolio_eval.py](pa_lens/portfolio_eval.py)。

## 接手建议

优先复现 2026-11-20 SOXL 空头 `range_breakout` 的负目标价。组合评估的 `_valid_setup_geometry` 拒绝该事件，审计的 `_resolve_trigger_path` 却可记为 `censored_after_trigger`。用合成 bar 建立覆盖两条路径的用例，统一价格有限、为正及多空方向约束。验收时保留原始 PA 观察，标明几何无效，并核对该事件从可执行样本和已触发审计分母中排除。另加有效多空镜像用例，确认正常事件的分类保持一致。

## 本地验证

在克隆后的仓库根目录运行，使用 Python 3.11 或更新版本。

```sh
git switch feat/quant-copilot-v08
./setup-venv.sh
.venv/bin/python -m unittest discover -s tests
.venv/bin/python knowledge/kb.py validate
.venv/bin/python knowledge/kb.py render --check
```

交接时完整测试套件通过 422 项。知识库数据校验和索引一致性检查也已通过。
