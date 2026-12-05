# PA 引擎开发交接

更新于 2026-12-05。分支 `swarm-pa-engine-67862977`。

## 当前状态

`e807de0` 和 `06409c9` 更新市场周期判断、波动率与相对成交量、跨交易日上下文，以及结构的触发、失效和目标价。回放每根 bar 时，只应使用当时已经可见的数据。

## 代码入口

- 基础状态与特征见 [core.py](pa_lens/core.py)、[analytics.py](pa_lens/analytics.py) 和 [advanced.py](pa_lens/advanced.py)。
- 结构事件及解释见 [structures.py](pa_lens/structures.py)、[observations.py](pa_lens/observations.py) 和 [explanations.py](pa_lens/explanations.py)。

## 接手建议

修改形态时用截断历史与完整回放对照同一时点的事件，再核对多空镜像、跨日边界和跳空越过目标的情况。跨模块的价格几何问题见集成分支交接。

本分支的功能提交 `06409c9` 已进入 [feat/quant-copilot-v08](https://github.com/GordonBai/price-action-observer/tree/feat/quant-copilot-v08)。需要其他模块配合的改动，建议从该集成分支新建开发分支。

## 本地验证

在克隆后的仓库根目录运行，使用 Python 3.11 或更新版本。

```sh
git switch swarm-pa-engine-67862977
./setup-venv.sh
.venv/bin/python -m unittest tests.test_core tests.test_advanced tests.test_observations tests.test_structures tests.test_explanations
```

交接时上述定向测试通过 96 项。
