# deadline-debt-auditor

确定性的 Spring Cloud + Vue 超时链债务审计 Skill（`v1.0.0`）。

扫描仓库中的 `axios`、`axios-retry`、Spring Cloud Gateway、OpenFeign、Resilience4j、LoadBalancer/Ribbon/Hystrix、HikariCP、MyBatis 与 Redis 超时/重试配置，按自底向上嵌套区间模型计算**用户感知最坏耗时、重试放大倍数、僵尸工作时长**，输出带 `file:line` 证据的 Markdown 与 JSON 报告。

## 快速使用

```bash
# 全仓扫描（可选 --profile / --all-profiles / --extra-config / --slo）
python scripts/dda.py scan <repo> --out <repo>/.dda/report

# 查看单链/单边公式推导与证据
python scripts/dda.py explain <repo> --chain <chain_id>
python scripts/dda.py explain <repo> --edge <ClientName>

# 与 Git 基线对比
python scripts/dda.py diff <repo> --base HEAD --out <repo>/.dda/report
```

## 测试

```bash
python -m pytest -q
```

## 目录

- `SKILL.md`：Agent 触发条件、标准工作流与解读纪律
- `scripts/dda.py` 与 `scripts/dda/`：CLI 与确定性审计引擎（Python 3.10+，PyYAML 可选）
- `references/`：计算模型、规则手册与框架默认值表
- `tests/`：单元、规则与端到端黄金测试
