# 框架默认值表（references/defaults.md）

> 数据源：`scripts/dda/data/defaults.json`。
> `corroborated` 是当前数据表的核实标记，不代表已验证所有版本和客户端实现。`unverified` 条目只保留候选数值及来源，不能据此证明精确上限。
>
> 未核实默认时长按 UNKNOWN `[0, ∞]` 计算；未核实默认次数按 `[1, ∞]`。报告记录来源、未解析项和未核实默认值数量，扫描至少为 partial。请优先补充实际生效配置，或核实对应版本的官方行为。
>
> 下表“默认值”是记录值；其中 unverified 的数字或 null 不表示引擎把它当作已确认事实。

| ID | 默认值 | 单位 | 状态 | 说明 |
|---|---|---|---|---|
| `axios.timeout` | `0`（无上限） | ms | corroborated | `0` 表示不设客户端超时 |
| `axios-retry.retries` | `3` | count | corroborated | 不含首次调用（总尝试 `N=4`） |
| `axios-retry.retryDelay` | `0` | ms | corroborated | 默认 `noDelay`，但会遵守动态 Retry-After，静态上界未知 |
| `axios-retry.methods` | `GET,HEAD,OPTIONS,PUT,DELETE` | methods | corroborated | 这是默认 5xx 分支的幂等方法范围；默认网络错误分支也可能重试 POST 等其他方法 |
| `axios-retry.exponentialDelay.base` | `100` | ms | corroborated | 已核对 4.5.0：`2^retryCount × 100ms`，含 0–20% 抖动，另遵守 Retry-After |
| `openfeign.retryer` | `1` | count | corroborated | Spring Cloud OpenFeign 默认 `Retryer.NEVER_RETRY` |
| `feign.options.connect` | `10000` | ms | corroborated | `feign.Request.Options()` 默认建连超时（仅经 `feign-core:13.2.1` 字节码核实，其余版本未逐一核实） |
| `feign.options.read` | `60000` | ms | corroborated | `feign.Request.Options()` 默认读超时（仅经 `feign-core:13.2.1` 字节码核实，其余版本未逐一核实） |
| `feign.retryer-default.period` | `100` | ms | corroborated | `Retryer.Default()` 起始退避（仅经 `feign-core:13.2.1` 字节码核实，其余版本未逐一核实） |
| `feign.retryer-default.maxPeriod` | `1000` | ms | corroborated | `Retryer.Default()` 最大退避（仅经 `feign-core:13.2.1` 字节码核实，其余版本未逐一核实） |
| `feign.retryer-default.maxAttempts` | `5` | count | corroborated | `Retryer.Default()` 含首次调用（仅经 `feign-core:13.2.1` 字节码核实，其余版本未逐一核实） |
| `resilience4j.retry.max-attempts` | `3` | count | corroborated | 含首次调用 |
| `resilience4j.retry.wait-duration` | `500` | ms | corroborated | 固定退避默认 500ms |
| `resilience4j.retry.exponential-backoff-multiplier` | `2` | factor | unverified | 指数退避默认乘数 |
| `resilience4j.retry.randomized-wait-factor` | `0.5` | factor | unverified | 随机抖动默认因子 |
| `resilience4j.timelimiter.timeout-duration` | `1000` | ms | corroborated | 默认 1s |
| `openfeign.circuitbreaker.timelimiter` | `1000` | ms | unverified | 开启 `openfeign.circuitbreaker.enabled=true` 时的默认 TimeLimiter |
| `gateway.httpclient.connect-timeout` | `30000` | ms | corroborated | Reactor Netty 默认建连超时 30s |
| `gateway.httpclient.response-timeout` | `null`（无上限） | ms | unverified | 默认不限制响应时长 |
| `gateway.retry.retries` | `3` | count | corroborated | 不含首次调用（总尝试 `N=4`） |
| `gateway.retry.methods` | `GET` | methods | corroborated | 默认仅重试 `GET` |
| `gateway.retry.backoff` | `0` | ms | corroborated | 默认不开启退避 |
| `loadbalancer.retry.enabled` | `true` | bool | corroborated | 默认开启；classpath 含 spring-retry 时生效，显式 `enabled=false` 才关闭 |
| `loadbalancer.retry.max-retries-on-same-service-instance` | `0` | count | corroborated | 同实例默认不重试 |
| `loadbalancer.retry.max-retries-on-next-service-instance` | `1` | count | corroborated | 默认换实例重试 1 次（启用重试时） |
| `loadbalancer.retry.retry-on-all-operations` | `false` | bool | corroborated | `false` 时仅重试 `GET` |
| `ribbon.ConnectTimeout` | `1000` | ms | unverified | 旧栈 Ribbon 默认建连超时 |
| `ribbon.ReadTimeout` | `1000` | ms | unverified | 旧栈 Ribbon 默认读超时 |
| `ribbon.MaxAutoRetries` | `0` | count | unverified | 同实例重试次数 |
| `ribbon.MaxAutoRetriesNextServer` | `1` | count | unverified | 换实例重试次数 |
| `hikari.connection-timeout` | `30000` | ms | corroborated | 获取数据库连接池连接的最大等待时间 |
| `redis.lettuce.timeout` | `60000` | ms | corroborated | Lettuce 默认命令超时 60s |
| `mybatis.default-statement-timeout` | `null`（无上限） | ms | unverified | 未设置时由 JDBC 驱动决定，通常无上限 |
| `hystrix.timeout` | `1000` | ms | unverified | 旧栈 Hystrix 默认线程隔离超时 |


## 使用与维护

默认 `isNetworkOrIdempotentRequestError` 区分错误类型：幂等方法的 5xx 响应可重试，符合条件的网络错误不局限于幂等方法，POST 断开也可能重试。不能将 methods 记录值理解为整个默认策略的方法白名单。

axios-retry 的 `shouldResetTimeout` 未设置时按 false 处理，共享整个生命周期预算；显式 true 才按每次重置处理。参见 [axios-retry 配置说明](https://github.com/softonic/axios-retry#options)。

默认表只维护当前提取器实际使用的字段。核实条目时记录对应组件版本、实现与官方来源；无法确认的行为保留 unverified。显式配置仍需符合框架约束与单位，不能因为能解析数字就视为运行时生效。

相关官方资料：[OpenFeign](https://docs.spring.io/spring-cloud-openfeign/reference/spring-cloud-openfeign.html)、[Resilience4j](https://resilience4j.readme.io/docs/getting-started-3)、[MyBatis](https://mybatis.org/mybatis-3/configuration.html)。这些文档不能替代所用版本的运行时验收。
