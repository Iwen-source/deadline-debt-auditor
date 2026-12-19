# 计算模型与假设

## 候选链与执行作用域

工具按服务声明和可识别调用点建立候选链。服务 A 声明 B 的 FeignClient 只能证明潜在依赖；不同业务入口、串并行和分支仍需核对。多个下游会分别展开候选路径，不将这些路径相加来承诺完整接口耗时。

可识别的 Resilience4j 注解方法各自形成候选边，关联到实际识别的 Endpoint。两个独立方法各尝试 3 次，不表示一次请求会嵌套尝试 9 次。只有配置实例、没有注解等启用证据时，不向 Feign 边自动挂载重试。跨类嵌套、AOP 代理与动态装饰器尚需运行时证据。

前端实例按文件作用域区分；无法关联的跨模块实例引用进入未解析清单。静态提取不会完整执行 JavaScript 模块或 Spring 容器。

## 嵌套等待与共享预算

调用层是嵌套等待关系。本模型的单次等待取已识别上限与被调方工作估算的较小值，不把前端、网关和 Feign 的超时简单串行相加。

```text
cap(e)       = min(所有已识别且生效的单次上限、共享总预算)
               Feign / Ribbon: connect + read
               Gateway: connect + response
               生效的 TimeLimiter / Hystrix: 对应超时
               axios: timeout（显式 0 表示未设有限上限）

attempt(e)   = cap(e)                    # 无内部耗时输入的叶服务，按慢失败假设
             = min(cap(e), W(callee))    # 其他情况

obs_0        = attempt(e)
obs_k        = N_k × obs_(k-1) + B_k    # 同一候选作用域上的已应用策略，从内向外
Obs(e)       = min(obs_final, deadline)  # 存在共享总预算时

W(DB)        = hikari_wait + statement_timeout
W(Redis)     = redis_command_timeout
W(SVC)       = local_ms + Σ ops(resource) × W(resource) + Obs(下一跳)

模型耗时     = Obs(入口边)
             # 直接从 SVC 起算时，另加入入口服务本地与资源耗时
潜在放大     = Π N(e)
剩余工作估算 = max(0, W(callee) − cap(e))  # 假设取消未传播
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

## 区间与证据

| 来源 | 运算区间 | 解读 |
| --- | --- | --- |
| 显式字面量或表中已核实默认值 x | [x, x] | 在当前输入和适用条件下使用 |
| 占位符默认值 `${X:2s}` | [2000, 2000] | 记录 PLACEHOLDER_DEFAULT |
| 未解析时长、未核实默认时长 | [0, ∞] | UNKNOWN，不能证明有限上限 |
| 动态未知次数、未核实默认次数 | [1, ∞] | UNKNOWN，不使用人为上限 5 |
| 明确不限制等待 | [∞, ∞] | UNBOUNDED，与无法解析区分 |

未核实默认值保留候选值及来源作为证据，但不作为精确事实计算。MyBatis 未显式配置语句超时时，表中记录的候选默认行为也需要结合驱动验证。

预算比较：`inner.lo > cap.hi` 在当前模型下确定触发；否则当 `inner.hi > cap.lo` 时可能触发。确定性描述模型判断，不代表线上故障已经发生。

## 扫描有效性

报告 `scan_status` 与风险严重度分开：无有效候选范围为 unsupported；未解析、盲区、降级、环路或深度 / 数量截断为 partial；其余为 complete。partial / unsupported 最少返回 1，不能将没有解析到问题当作配置安全。

字段已知比例仅计算已进入模型的字段；报告另列解析错误、默认值依赖和盲区数量，它们都不是业务覆盖率或准确率。

## 预算求解

SLO 必须为正整数毫秒。求解器优先收敛重叠重试，原本 N=1 的调用不会被自动增加重试。建议计入退避和开销、可用的 p99 下限，并使用同一计算器回代；资源与本地耗时保持现状，不能假定尚未实施的资源优化已经生效。

`CANDIDATE` 表示当前模型约束下得到候选，`INFEASIBLE` 表示不能满足当前约束；JSON 保留 `feasible` 兼容字段，并提供回代耗时。无有限下限证明时不能承诺业务可行。所有结果 `runtime_verified=false`，需要实际延迟、容量和取消行为验收。

## 假设 A1–A7

- A1：慢失败场景，每次尝试耗尽本层 cap 或被调方模型工作时长。
- A2：read / response 按单次响应等待；慢速流式响应不在模型内。
- A3：未配置本地 CPU 耗时按 0ms，可用 `.dda.yml` 的 local_ms 补充。
- A4：每种关联资源默认访问 1 次，可用 local_ops 覆盖。
- A5：服务级候选依赖，真实入口、分支与串并行需要核对。
- A6：剩余工作假设取消未传播、下游继续执行；各框架和驱动可能不同。
- A7：Resilience4j 默认切面顺序 Retry 在外、TimeLimiter 在内；自定义切面及代理行为需要复核。
