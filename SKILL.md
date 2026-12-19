---
name: deadline-debt-auditor
description: Audits timeout and retry budgets across a Spring Cloud + Vue call chain (axios, axios-retry, Spring Cloud Gateway, OpenFeign, Resilience4j, Spring Cloud LoadBalancer/Ribbon, HikariCP, MyBatis, Redis). Deterministically computes worst-case user latency, retry amplification, and zombie work duration with file:line evidence, and solves per-layer budgets from an end-to-end SLO. Use BEFORE modifying any timeout, retry, backoff, circuit-breaker, or TimeLimiter setting (e.g., "调大 Feign 超时", "加个重试", "接口超时了"), when investigating 504 Gateway Timeout / 雪崩 / 重试风暴 / 重复下单 / 重复扣款, or when evaluating microservice stability of a Spring Cloud repository.
---

# deadline-debt-auditor（超时链债务审计）

## 何时必须触发

1. **改配置前**：准备修改任一层的超时、重试、退避、熔断或 `TimeLimiter` 配置（axios、Gateway、Feign、Resilience4j、LoadBalancer/Ribbon、Hikari、MyBatis、Redis）。
2. **故障排查**：排查 `504 Gateway Timeout`、接口偶发超时、重试风暴打爆下游、非幂等写接口重复下单/扣款。
3. **稳定性接手评估 / PR 门禁**：接手 Spring Cloud + Vue 微服务仓库盘点超时债务，或在修改配置后对比回归。

## 标准工作流（改前先算 → 确认后改 → 改后 Diff）

1. **运行全仓扫描**（脚本只读，仅写入 `--out` 目录）：
   ```bash
   python <skill_dir>/scripts/dda.py scan <repo> --out <repo>/.dda/report
   ```
   - 指定环境：`--profile prod`；不确定环境时用 `--all-profiles` 生成多环境对比表。
   - 有本地导出的 Nacos 快照目录：加 `--extra-config <dir>`。
   - 需要按目标耗时反推每层预算建议：加 `--slo <毫秒>`（如 `--slo 3000`）。

2. **定位目标链路与推导算式**：
   - 先读 `<out>/report.md` 的「扫描概览与覆盖率」「结论摘要」「问题清单」。
   - 查看单条链或单条调用边的完整公式推导与源码证据：
     ```bash
     python <skill_dir>/scripts/dda.py explain <repo> --chain <chain_id>
     python <skill_dir>/scripts/dda.py explain <repo> --edge <ClientName>
     ```

3. **向用户汇报并确认修改方案**：
   - 给出受影响链路、当前**用户感知最坏耗时**、**重试放大倍数**、**僵尸工作时长**及对应 `file:line` 证据。
   - 按下方「修复原则」给出各层联动配比建议，**经用户确认后再修改业务配置文件**。

4. **改完后运行 Diff 复核**：
   ```bash
   python <skill_dir>/scripts/dda.py diff <repo> --base HEAD --out <repo>/.dda/report
   ```
   将 `<out>/diff.md` 中的链路指标前后变化与消除/新增问题附在答复中作为验收证据。

## 解读纪律（严禁违背）

- **UNKNOWN 不等于没问题**：当结果区间含「无上限」或链路完整度 `< 80%` 时，必须明确告知用户“静态配置不完整”，并列出报告第 7 节的前 5 项未解析项。
- **区分确定与可能**：`certainty: POSSIBLE`（报告标 `[可能]`）的问题必须表述为“可能触发（取决于未解析配置）”，不得表述为确定故障。
- **主动声明静态盲区**：若报告第 7 节检出 `RestTemplate`、`WebClient`、Java DSL 网关路由（`RouteLocatorBuilder`）、远程 Nacos 导入或 Sentinel 依赖，必须提醒用户人工核对对应盲区。
- **服务级潜在链说明**：当前按服务级依赖建链（假设 A5），若报告提示 `含兄弟调用(下界)`，说明同一服务存在多个下游 FeignClient，单接口串行调多个下游时实际耗时可能更高。

## 修复原则

1. **预算自顶向下收敛**：内层整体最坏耗时（`N × 单次上限 + 总退避`）应 `< 外层单次上限 × 0.9`，杜绝外层已 504 放弃而内层仍在跑的僵尸工作。
2. **全链路重试只留一层**：默认保留离故障点最近的客户端层重试，前端与网关层自动重试设为关闭（`N = 1`）。
3. **写操作先幂等后重试**：`POST` / `PATCH` 等非幂等接口在未实现 `Idempotency-Key` + 服务端去重前，严禁开启任何层的自动重试。
4. **重试必带指数退避与抖动**：开启指数退避与随机抖动（jitter），禁止 `0ms` 立即重试。
5. **消灭无上限等待**：所有出站 HTTP 调用必须显式设置 `connect` 与 `read/response` 超时；MyBatis 必须设置 `default-statement-timeout`（注意单位是**秒**）。
6. **禁止单点盲目调大超时**：调大任意内层超时或增加重试前，必须同步核验所有上游层的剩余预算。

## 退出码约定

- `0`：通过（无 `≥ --fail-on` 且无 `≥ MED` 的未抑制问题）
- `1`：警告（存在 `< --fail-on` 但 `≥ MED` 的未抑制问题）
- `2`：阻断（存在 `≥ --fail-on` 的未抑制问题，或 `diff` 违反 `--slo`）
- `3`：工具错误（路径不存在、参数非法或内部异常）

## 参考手册

- 嵌套计算模型、区间算术与假设 A1–A7：[references/formulas.md](references/formulas.md)
- 12 条判定规则、误报边界与修复配置示例：[references/rules.md](references/rules.md)
- 框架默认值表与核实状态说明：[references/defaults.md](references/defaults.md)
