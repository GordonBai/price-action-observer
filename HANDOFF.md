# 量化审计与组合评估开发交接

更新于 2026-12-05。分支 `swarm-quant-eval-7df11471`。

## 当前状态

`261329e` 增加条件化事后审计、`audit-edge`、多标的共享资金评估与期权估值。交接时另存 `ff04706`，包含本 worktree 待提交的回归测试。看涨期权上界用例使用价格 101、现货 100 来验证异常。

## 代码入口

- 从 [audit.py](pa_lens/audit.py) 和 [replay.py](pa_lens/replay.py) 查看事件如何进入条件统计。
- [portfolio_eval.py](pa_lens/portfolio_eval.py) 包含组合、卖空、期权与抽样评估。[test_audit.py](tests/test_audit.py) 和 [test_portfolio_eval.py](tests/test_portfolio_eval.py) 包含本次保存的回归用例。

## 接手建议

本分支保留早期审计口径。比较结果前，先查集成分支 `3571e46` 的已触发样本分母和同一时点共享现金规则。迁移测试时逐例核对，集成分支的波动率来源已改由引擎提供。

本分支的功能提交 `261329e` 已进入 [feat/quant-copilot-v08](https://github.com/GordonBai/price-action-observer/tree/feat/quant-copilot-v08)。需要其他模块配合的改动，建议从该集成分支新建开发分支。

## 本地验证

在克隆后的仓库根目录运行，使用 Python 3.11 或更新版本。

```sh
git switch swarm-quant-eval-7df11471
./setup-venv.sh
.venv/bin/python -m unittest tests.test_audit tests.test_portfolio_eval tests.test_replay tests.test_cli
```

交接时上述定向测试通过 46 项。
