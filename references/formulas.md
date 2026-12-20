# 计算模型与假设

## 候选链与执行作用域

工具按服务声明和可识别调用点建立候选链。服务 A 声明 B 的 FeignClient 只能证明潜在依赖；不同业务入口、串并行和分支仍需核对。多个下游会分别展开候选路径，不将这些路径相加来承诺完整接口耗时。

可识别的 Resilience4j 注解方法各自形成候选边，关联到实际识别的 Endpoint。两个独立方法各尝试 3 次，不表示一次请求会嵌套尝试 9 次。只有配置实例、没有注解等启用证据时，不向 Feign 边自动挂载重试。跨类嵌套、AOP 代理与动态装饰器尚需运行时证据。

前端使用 Tree-sitter 解析 JS/TS/Vue script；按词法作用域、import/export 和调用上下文追踪实例，具体请求分别应用覆盖。`request_scope` 不包含行号或预算值，修改 timeout / 重试不应把原请求变成新请求；同一 wrapper 的不同调用上下文分别保留。有限求值不会执行被审查项目代码。

Maven 模块和运行服务分别索引。共享 Feign 根据依赖可见性、注册、注入和接收者调用关联到实际使用方；全限定类型名只在该使用方可见范围内判定冲突。未知目标不自动连接第一个网关或唯一服务。前端到网关按请求方法/路径匹配，重叠路由、未支持谓词保留候选及缺口。

## 嵌套等待、双口径拆分与共享预算

调用层是嵌套等待关系。本模型把**慢服务端对齐口径**与**墙钟上界口径**拆开计算并分别呈现，避免将建连超时（`connect`）重复计入与被调方工作时长 `W(callee)` 的对齐比较：

- **慢服务端对齐口径（僵尸时长与 `BUDGET_OVERFLOW` 判定使用）**：被调方在 TCP 建连完成后才开始执行 `W(callee)`，`connect_actual` 未知时按 ≈0 处理。响应上限 `response_cap(e)` 不含 `connect`，僵尸时长与预算溢出均按 `W(callee)` 与 `response_cap(e)` 对齐比较。
- **墙钟上界口径（单次尝试最坏等待使用）**：建连接近耗满 `connect` 后成功、随后响应耗满 `read/response` 的最坏墙钟耗时，`cap_wall(e) = min(connect + read, ...)`。
- **连不上场景（单独标注）**：建连耗满 `connect_cap(e)` 即失败，服务端未收到请求，僵尸工作为 `0`。

> **与旧口径的差异说明**：旧版本将 `cap = connect + read` 直接用于 `zombie = max(0, W − cap)` 与 `W > cap` 判定，导致僵尸系统性低估 `connect` 时长，且当 `W` 落在 `(read, connect + read]`（或网关未配 `connect` 落到默认 30s）时漏报 `BUDGET_OVERFLOW`。现改为双口径拆分，禁止混用。

```text
response_cap(e) = min(read/response, 生效的 total_per_attempt / extra_caps, 共享总预算)
cap_wall(e)     = min(connect + read/response, 生效的 total_per_attempt / extra_caps, 共享总预算)
                  axios: timeout（显式 0 表示未设有限上限；无独立 connect）

attempt_aligned(e) = response_cap(e)                              # 无内部耗时输入的叶服务，按 A1 慢失败
                   = min(response_cap(e), W_aligned(callee))      # 其他情况
attempt_wall(e)    = cap_wall(e)                                  # 无内部耗时输入的叶服务
                   = min(cap_wall(e), connect + min(response_cap(e), W_wall(callee)))

obs_k              = N_k × obs_(k-1) + B_k                        # 对齐口径与墙钟口径分别从内向外展开
Obs(e)             = min(obs_aligned_final, deadline)             # 慢服务端对齐口径（connect_actual ≈ 0）
Obs_wall(e)        = min(obs_wall_final, deadline)                # 墙钟上界口径

W(DB)              = hikari_wait + statement_timeout
W(Redis)           = redis_command_timeout
W_wall(SVC)        = local_ms + Σ ops(resource) × W(resource) + Obs_wall(下一跳)
W_aligned(SVC)     = local_ms + Σ ops(resource) × W(resource) + Obs(下一跳)

模型耗时(对齐)     = Obs(入口边)                                  # 直接从 SVC 起算时另加入口服务本地与资源耗时
墙钟上界           = Obs_wall(入口边)
潜在放大           = Π N(e)
剩余工作估算(僵尸) = max(0, W_wall(callee) − response_cap(e))     # 假设取消未传播；BUDGET_OVERFLOW 判 W_wall(callee) > response_cap(e)
```

axios-retry 的 `shouldResetTimeout` 默认 false，所有尝试和退避共享 timeout；true 表示每次尝试重置。共享 deadline 下，实际可执行尝试次数取决于耗时和错误条件，模型保留潜在次数区间，不声称乘积一定发生。动态 reset 设置和混合自定义拦截器会提示未解析。

`read/response-timeout` 按响应等待处理。持续滴答字节、DNS、多地址连接、排队及驱动内部行为未完整建模；因此该结果不能当作任意运行条件下的严格墙钟上界。

## 次数口径

总尝试次数 N 包含首次请求；以下换算仍以策略实际启用和匹配错误条件为前提。

| 组件 | 配置口径 | 换算 | 方法范围 |
| --- | --- | --- | --- |
| Resilience4j Retry | max-attempts 含首次 | N = max-attempts | 已关联的方法 / Endpoint |
| Feign Retryer.Default | maxAttempts 含首次 | N = maxAttempts | 按已识别客户端策略 |
| Gateway Retry | retries 不含首次 | N = retries + 1 | 默认 GET，可显式配置 |
| LoadBalancer / Ribbon | 同实例 S、换实例 K | N = (1+S) × (1+K) | 取决于实际实现与配置 |
| axios-retry | retries 不含首次 | N = retries + 1 | 默认 5xx 仅覆盖幂等方法；符合条件的网络错误也可能覆盖 POST 等方法；动态条件保守处理 |
| 有界失败重试循环 / 一次重调回调 | 可证明的具体调用上下文 | 条件次数区间 [1,N] | 保留状态码、停止条件与退避证据；普通批次循环不等同于失败重试 |

## 区间与证据

| 来源 | 运算区间 | 解读 |
| --- | --- | --- |
| 显式字面量或表中已核实默认值 x | [x, x] | 在当前输入和适用条件下使用 |
| 占位符默认值 `${X:2s}` | [2000, 2000] | 记录 PLACEHOLDER_DEFAULT |
| 未解析时长、未核实默认时长 | [0, ∞] | UNKNOWN，不能证明有限上限 |
| 动态未知次数、未核实默认次数 | [1, ∞] | UNKNOWN，不使用人为上限 5 |
| 明确不限制等待 | [∞, ∞] | UNBOUNDED，与无法解析区分 |

未核实默认值保留候选值及来源作为证据，但不作为精确事实计算。MyBatis 未显式配置语句超时时，表中记录的候选默认行为也需要结合驱动验证。

预算比较：`inner.lo > cap.hi` 且相关关系、作用域及耗时证据完整时，在当前模型下确定触发；否则当 `inner.hi > cap.lo` 时保留可能线索。`gate_eligible` 区分是否具备阻断依据。确定性描述模型判断，不代表线上故障已经发生。

未知按因果范围传播：预算比较依赖下游工作与有效等待；重试次数事实主要依赖关联、次数和重试作用域，不能被无关 SQL 等待未知抹掉。未知重试使用 `[1,∞]`，不能仅用 N=1 替换未知包装层来证明预算可行。

## 扫描有效性

报告 `scan_status` 与风险严重度分开：无有效候选范围为 unsupported；未解析、盲区、降级、环路或深度 / 数量截断为 partial；其余为 complete。partial / unsupported 最少返回 1，不能将没有解析到问题当作配置安全。

字段已知比例仅计算已进入模型的字段（无任何叶子来源时为 `null` / 报告显示“无数据”，不再显示 100%）；报告另列解析错误、默认值依赖和盲区数量，它们都不是业务覆盖率或准确率。

## 预算求解

SLO 必须为正整数毫秒。求解器优先收敛重叠重试，原本 N=1 的调用不会被自动增加重试。建议计入退避和开销、可用的 p99 下限，并使用同一计算器回代；资源与本地耗时保持现状，不能假定尚未实施的资源优化已经生效。

`CANDIDATE` 表示当前模型约束下得到候选，`INFEASIBLE` 表示不能满足当前约束。`INSUFFICIENT_EVIDENCE` 表示受影响链的关系、超时或策略等尚未确定，此时不提供精确配置、最小可行 SLO 或伪造回代值；独立已知链仍可求解。JSON 保留 `feasible` 兼容字段及 `analysis_gaps`。所有结果 `runtime_verified=false`，需要实际延迟、容量和取消行为验收。

求解器包含三处经验近似（均在输出 `resource_notes` 中明示）：
1. 建议配置中的 `connect/read` 拆分采用经验启发式 `connect = min(500ms, cap / 5)`、`read = cap - connect`；
2. 中间服务同时包含本地资源与下游调用时，按 `30% / 70%` 经验比例划分预算池；
3. 模型回代保留原边 `extra_caps` 与共享 `total_deadline` 结构，并将重试收敛为单层候选重试，属于静态近似。

## 假设 A1–A7

- A1：慢失败场景，每次尝试耗尽本层 cap 或被调方模型工作时长。
- A2：read / response 按单次响应等待；慢速流式响应不在模型内。
- A3：未配置本地 CPU 耗时按 0ms，可用 `.dda.yml` 的 local_ms 补充。
- A4：每种关联资源默认访问 1 次并按串行求和估算（对并行或二选一分支为上界假设），可用 `local_ops` 覆盖；未显式配置 Redis 超时时暂按 Lettuce 默认 60s 假设（客户端未确认时在告警中标注）；动态多数据源与 Hikari 实际启用状态需结合运行时核对。
- A5：服务级候选依赖，真实入口、分支与串并行需要核对。
- A6：剩余工作假设取消未传播、下游继续执行；各框架和驱动可能不同。
- A7：Resilience4j 默认切面顺序 Retry 在外、TimeLimiter 在内；自定义切面及代理行为需要复核。

## 验收对账与示例差异

仓库提供 `tests/fixtures/fx-acceptance`（按验收期望表参数重构，非原始开工包文件）与 `tests/e2e/test_acceptance.py` 锁定五项核心指标：

| 指标 | 验收期望 | 当前实测 | 口径说明 |
|---|---|---|---|
| Feign 层调用方等待 | 5500 ms | 5500 ms | 墙钟上界口径 `observed_wall`：`3 × (500 + 1000) + 2 × 500` |
| 网关返回 504 时刻 | 3000 ms | 3000 ms | 慢服务端对齐口径 `observed`：`response-timeout = 3000ms` |
| 网关僵尸时长 | 2500 ms | 2500 ms | 对齐口径 `W_wall(order) − response_cap(gw) = 5500 − 3000` |
| 用户总等待 | 6000 ms | 6000 ms | 对齐口径 `user_worst`：`2 × 3000`（墙钟上界 `user_worst_wall = 7000ms`） |
| 重试放大倍数 | 6x | 6x | 前端 `2` × Resilience4j `3`（均按总尝试次数归一化） |
| 串行求和防错 | ≠ 7500 ms | 6000 ms / 7000 ms | 嵌套模型不产生串行求和 7500ms |

原始形态场景 `tests/fixtures/fx-acceptance-raw`（无 `@FeignClient` / 无 `@Retry` 注解、前端相对地址 `/api` 与手写拦截器重试）按证据规则保持 `UNKNOWN` 与 `partial` 缺口，不放宽规则编造边或次数上限。

### `fx-basic` 与验收场景的差异说明

`tests/fixtures/fx-basic` 为功能回归夹具，与验收场景有四处差异，其输出数字不应与验收表混引：

1. 网关 `connect-timeout` 为 `1000ms`（验收为 `500ms`），故 `user_worst_wall` 为 `[8000, 10000]ms`；
2. 前端使用 `axios-retry` 默认 `retryDelay`（`Retry-After` 未知）且默认 `shouldResetTimeout: false`（共享 10s 预算），故 `user_worst` 为 `[6000, 10000]ms`、放大为 `3–6x`；
3. `product-service` Redis 写了占位符默认值 `${REDIS_TIMEOUT:2s}`（验收无配置）；
4. 补齐了 `@FeignClient` / `@Retry` 注解与完整注册代码以验证完整建链路径。
