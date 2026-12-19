# 框架默认值表（references/defaults.md）

> 数据源：`scripts/dda/data/defaults.json`。
> `corroborated` 表示已与官方文档/多源资料交叉核实；`unverified` 表示版本间可能存在差异，脚本引用该默认值时会在证据 `note` 中自动标注「默认值未核实」。

| ID | 默认值 | 单位 | 状态 | 说明 |
|---|---|---|---|---|
| `axios.timeout` | `0`（无上限） | ms | corroborated | `0` 表示不设客户端超时 |
| `axios-retry.retries` | `3` | count | corroborated | 不含首次调用（总尝试 `N=4`） |
| `axios-retry.retryDelay` | `0` | ms | corroborated | 默认 `noDelay` |
| `axios-retry.methods` | `GET,HEAD,OPTIONS,PUT,DELETE` | methods | corroborated | 默认 `isNetworkOrIdempotentRequestError` |
| `axios-retry.exponentialDelay.base` | `100` | ms | unverified | `2^retryCount × 100ms`，含约 20% 抖动 |
| `openfeign.retryer` | `1` | count | corroborated | Spring Cloud OpenFeign 默认 `Retryer.NEVER_RETRY` |
| `feign.options.connect` | `10000` | ms | unverified | `feign.Request.Options` 默认建连超时 |
| `feign.options.read` | `60000` | ms | unverified | `feign.Request.Options` 默认读超时 |
| `feign.retryer-default.period` | `100` | ms | unverified | `Retryer.Default()` 起始退避 |
| `feign.retryer-default.maxPeriod` | `1000` | ms | unverified | `Retryer.Default()` 最大退避 |
| `feign.retryer-default.maxAttempts` | `5` | count | unverified | `Retryer.Default()` 含首次调用 |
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
