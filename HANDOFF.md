# PA 知识库开发交接

更新于 2026-12-05。分支 `swarm-kb-researcher-0c782c1d`。

## 当前状态

`ec8c36c` 将知识库从 44 张扩至 56 张概念卡，共 29 个来源，并更新覆盖审计和索引。知识卡描述的形态及其探测器实现程度可分别在卡片与覆盖审计中核对。

## 代码入口

- 编辑 [concepts.json](knowledge/concepts.json)，使用 [kb.py](knowledge/kb.py) 校验并生成 [INDEX.md](knowledge/INDEX.md)。
- [COVERAGE_AUDIT.md](knowledge/COVERAGE_AUDIT.md) 记录覆盖边界，[test_knowledge.py](tests/test_knowledge.py) 检查知识库约束。

## 接手建议

新增或修改卡片时，标明来源与综合判断，检查普通楔形和抛物线楔形的区分。需要把卡片接入引擎时，先查集成分支 `6126668` 的映射修正。

本分支的功能提交 `ec8c36c` 已进入 [feat/quant-copilot-v08](https://github.com/GordonBai/price-action-observer/tree/feat/quant-copilot-v08)。需要其他模块配合的改动，建议从该集成分支新建开发分支。

## 本地验证

在克隆后的仓库根目录运行，使用 Python 3.11 或更新版本。

```sh
git switch swarm-kb-researcher-0c782c1d
./setup-venv.sh
.venv/bin/python -m unittest tests.test_knowledge
.venv/bin/python knowledge/kb.py validate
.venv/bin/python knowledge/kb.py render --check
```

交接时上述定向测试通过 38 项。知识库数据校验和索引一致性检查也已通过。
