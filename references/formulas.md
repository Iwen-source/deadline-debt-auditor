# 计算模型与建模假设（references/formulas.md）

## 1. 为什么用自底向上嵌套模型

调用链中，前端 axios、网关、Feign、数据库并不是先后串行执行的 4 个独立阶段，而是**外层包裹内层的嵌套等待关系**。外层到达自身的单次超时上限后会主动断开连接，因此调用方单次尝试观察到的最大等待时间不会超过本层 `cap`。串行相加仅适用于**同一服务在一次请求内先后访问多个本地资源（DB、Redis）或多个兄弟下游**。

## 2. 核心公式

对调用边 $e = (\text{caller} \to \text{callee})$ 与方法类 $m \in \{\text{IDEMPOTENT}, \text{NON\_IDEMPOTENT}\}$：

```text
cap(e)        = min( 本边所有生效的单次尝试上限 )
                - Feign / Ribbon:     connect + read
                - Gateway:            connect + response
                - Resilience4j TL:    timeout-duration（仅异步返回类型生效）
                - OpenFeign CB TL:    断路器开启时的 TimeLimiter（未配默认 1000ms）
                - Hystrix:            timeoutInMilliseconds（启用时）
                - axios:              timeout（0 表示无上限 ∞）

attempt(e)    = cap(e)                     （当 callee 为无内部资源配置的叶服务，按 A1 慢失败取 cap）
              = min( cap(e), W(callee) )   （其余情况）

Obs(e, m)     = 同一边多层重试从内向外逐层套用：
                obs_0 = attempt(e)
                obs_k = N_k(m) × obs_{k-1} + B_k(m)

W(DB)         = hikari_connection_timeout + mybatis_statement_timeout（未设 → ∞）
W(Redis)      = redis_command_timeout
W(SVC)        = local_ms(SVC) + Σ_{res} ops(res) × W(res) + Obs(下一跳边, m)

用户感知最坏   = Obs(入口边, m)（若无前端/网关直接从 SVC 起算，则加上入口 SVC 本地与资源耗时）
重试放大倍数   = Π_{e ∈ path} N(e, m)
僵尸工作时长   = max(0, W(callee) − cap(e))
并发重复份数   = min( N(e, m), max(1, ceil( W(callee) / (cap(e) + 首轮退避) )) )
```

## 3. 重试次数口径归一化

所有提取器统一将配置换算为**总尝试次数 $N$（含首次请求）**：

| 组件 | 原始属性含义 | 换算公式 | 默认方法范围 |
|---|---|---|---|
| Resilience4j Retry | `max-attempts`（含首次） | `N = max-attempts` | 全部方法 |
| Feign `Retryer.Default` | `maxAttempts`（含首次） | `N = maxAttempts` | 全部方法 |
| Spring Cloud Gateway `Retry` | `retries`（不含首次） | `N = retries + 1` | 仅 `GET` |
| LoadBalancer / Ribbon | 同实例 `S`、换实例 `K`（均不含首次） | `N = (1 + S) × (1 + K)` | `retry-on-all-operations=true` 时全部，否则仅 `GET` |
| `axios-retry` | `retries`（不含首次） | `N = retries + 1` | 默认 `GET/HEAD/OPTIONS/PUT/DELETE`（幂等方法） |

## 4. 区间算术（UNKNOWN 与无上限）

所有时长与次数用闭区间 `[lo, hi]`（`hi` 可为 `∞`）运算，禁止将未知配置当作 `0`：

- 显式字面量 / 框架默认值 `x`：`[x, x]`
- 占位符默认值 `${X:2s}`：`[2000, 2000]`（标记 `PLACEHOLDER_DEFAULT`）
- 无法解析的占位符或动态代码：时长 `[0, ∞]`，次数 `[1, unknown_attempts_max]`（默认 `[1, 5]`）
- 明确无上限（如 `axios.timeout=0`、未设 SQL 语句超时）：`[∞, ∞]`（标记 `UNBOUNDED`）

规则区间比较：
- **确定触发（DEFINITE）**：`inner.lo > cap.hi`
- **可能触发（POSSIBLE）**：`inner.hi > cap.lo` 且不满足确定触发（严重度自动降一级）

## 5. 建模假设 A1–A7

- **A1** 最坏情况取“下游慢失败”：每次尝试均耗尽本层 `cap` 或被调方最坏工作时长。
- **A2** `read/response-timeout` 视为单次尝试响应等待上限；持续滴答字节的慢速流式响应不在模型内。
- **A3** 服务本地 CPU 计算耗时默认 `0ms`，可在 `.dda.yml` 的 `local_ms` 中配置。
- **A4** 单次请求对每个关联资源（DB/Redis）默认访问 `1` 次，可在 `.dda.yml` 的 `local_ops` 覆盖。
- **A5** 服务级潜在链：服务 A 声明指向 B 的 `@FeignClient` 即视为 A 的入口可能调用 B（保守上估）。
- **A6** Servlet 同步线程模型下，上游超时断开不会自动中断下游线程（僵尸工作成立前提）。
- **A7** Resilience4j 默认切面顺序 `Retry` 在外、`TimeLimiter` 在内，`TimeLimiter` 作用于单次尝试。
