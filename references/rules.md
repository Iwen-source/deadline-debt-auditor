# 判定规则、误报说明与修复手册（references/rules.md）

| 规则 ID | 默认严重度 | 触发条件 | 需要核对的边界 | 标准修复方式 |
|---|---|---|---|---|
| `BUDGET_OVERFLOW` | HIGH（可能时 MED） | 调用边 `W(callee) > cap(e)`，上游超时放弃后下游继续占用线程与连接（僵尸工作） | 服务级潜在链将低频后台批量 Feign 接口拼入前台网关路由 | 先砍掉内层多余重试，再按 `内层总最坏 < 外层 cap × 0.9` 自顶向下配平超时 |
| `UNBOUNDED_WAIT` | 出站 HIGH（未核实默认 POSSIBLE 时 MED）/ 资源 MED | 出站调用或资源等待无上限（`UNBOUNDED`）、依赖 `≥ 30000ms` 的框架默认值，或未显式配置超时且落到未核实框架默认（`POSSIBLE`，`gate_eligible=false`） | 极少数内部长任务专门依赖 60s 默认读超时 | 显式设置 `connectTimeout`、`readTimeout`、网关 `response-timeout` 与 MyBatis `default-statement-timeout` |
| `RETRY_AMPLIFICATION` | MED（`≥ 2×阈值` 时 HIGH） | 整条链总尝试放大倍数 `> 4x`（可在 `.dda.yml` 调整 `thresholds.amplification`） | 候选路径未必在一次请求中发生；共享 deadline、错误条件和取消可能减少实际次数 | 通常优先保留一层有限重试，结合错误条件、幂等和容量选择次数 |
| `MULTI_LAYER_RETRY` | MED | 同一路径跨层重试（如前端 + Feign）或同一调用边叠加多种重试（如 R4j + LoadBalancer + Feign Retryer） | 前端仅针对断网离线做极少量重试（可在 `.dda.yml` 带 `reason` 抑制） | 关闭前端、网关、LoadBalancer 的重叠重试，只保留离故障点最近的一层 |
| `NON_IDEMPOTENT_RETRY` | HIGH | `POST` / `PATCH` 写操作路径上存在生效重试（`N > 1`），服务端去重未被工具确认；客户端标记不自动消除告警 | 业务在 Service 层用订单号唯一索引做了幂等，但未体现在 Feign Header/注解上（核实业务保证后使用带理由的 `suppress`；`idempotency_markers` 只影响候选证据） | 关闭写接口重试；必须重试时先加上 `Idempotency-Key` 请求头与服务端去重 |
| `NO_BACKOFF_JITTER` | 无退避 MED / 无抖动 LOW / 无退避配置项机制 INFO | 开启重试但退避为 `0ms`（立即重试），或未开启随机抖动（jitter）；LoadBalancer/Ribbon 等本身无退避配置项的机制降为 `INFO` | 已有客户端限速、有限总预算或特定错误策略需要另行核对 | 评估并配置指数退避（起步 100–500ms、乘数 2）并开启随机抖动；LoadBalancer/Ribbon 如需退避请改由 Resilience4j 控制 |
| `INEFFECTIVE_TIMELIMITER` | HIGH | `@TimeLimiter` 标注在返回普通同步对象或 `void` 的方法上 | 轻量类型识别不替代实际 AOP 验证；自定义切面需要核查 | 改为返回 `CompletableFuture<T>`，或删除 `@TimeLimiter` 改用 Feign `read-timeout` |
| `HIDDEN_DEFAULT_TIMELIMITER` | MED | `spring.cloud.openfeign.circuitbreaker.enabled=true` 且未配 `timelimiter`，检测隐藏 TimeLimiter；未核实默认 1s 时保留 UNKNOWN，不能断言精确截断 | 团队有意依赖全局 1s 熔断超时，只是忘记删掉 5s 的 `read-timeout` | 显式配置 `resilience4j.timelimiter.configs.default.timeout-duration` 与 Feign 超时对齐 |
| `UNIT_SUSPICIOUS` | MED | 秒级属性填了 `≥ 300`（如 `default-statement-timeout: 3000`），或毫秒/无单位 Duration 填了 `1–10` | 极长离线报表 SQL 真需要 600 秒 | MyBatis `default-statement-timeout` 填秒（如 `3`）；Spring `Duration` 一律带单位（如 `3s`、`500ms`） |
| `CONNECT_READ_IMBALANCE` | LOW（未核实默认时 `POSSIBLE`） | 只配了 `read` 没配 `connect`（落到 10s/30s 默认，或未核实默认候选值 ≥5s/≥read 时报 `POSSIBLE`），或 `connect ≥ read` | 跨公网高延迟链路刻意调大建连超时 | 内网 `connect-timeout` 设为 `200–1000ms`，明显小于 `read-timeout` |
| `CALL_CYCLE` | MED | 服务级 Feign 依赖图存在环路 `A → B → A` | A 调 B 的查询接口、B 调 A 的通知接口，实际请求链并不递归 | 确认业务链路无同步递归回调；建议通过公共基础服务或事件解耦双向 Feign 依赖 |
| `FRONTEND_BYPASS_GATEWAY` | INFO | 仓库存在网关，但前端 axios `baseURL` 直连某个后端微服务端口 | 本地调试残留或独立管理后台直连 | 生产环境统一走网关路由 |

所有规则均以扫描范围和模型假设为前提。`DEFINITE` 描述模型条件成立，`POSSIBLE` 表示未知输入影响结论；不要把潜在放大直接写成已发生重试风暴。请求头候选证据按 Endpoint 保存，普通 requestId 不作为幂等保证。

调用目标、请求作用域或控制条件存在缺口时，受影响的结论附 `assumptions` 且 `gate_eligible=false`，不触发风险退出码 2。独立已知事实保留：例如明确配置的写重试不依赖 SQL 耗时已知。报告为 `partial` 也不等于全部规则失效。

## 修复配置示例

以下为不同服务的独立文件，参数仅用于说明写法。需要按真实链路、资源耗时、SLO 与框架版本配平，不能直接当作通用生产参数。Resilience4j 配置实例不等于调用已启用，仍需对应的注解 / 装饰器和幂等证据。

网关 `gateway/src/main/resources/application.yml`：

```yaml
# Spring Cloud Gateway
spring:
  cloud:
    gateway:
      httpclient:
        connect-timeout: 500
        response-timeout: 3500ms

```

调用方 `order-service/src/main/resources/application.yml`：

```yaml
# OpenFeign；启用重试前先核对幂等、错误范围与容量
spring:
  cloud:
    openfeign:
      client:
        config:
          default:
            connect-timeout: 300
            read-timeout: 1200
resilience4j:
  retry:
    configs:
      default:
        max-attempts: 2
        wait-duration: 200ms
        enable-exponential-backoff: true
        exponential-backoff-multiplier: 2
        enable-randomized-wait: true
        randomized-wait-factor: 0.3

```

资源服务 `product-service/src/main/resources/application.yml`：

```yaml
# 连接池等待、SQL 和 Redis 命令等待
spring:
  datasource:
    hikari:
      connection-timeout: 500
  data:
    redis:
      timeout: 200ms
mybatis:
  configuration:
    default-statement-timeout: 1   # 注意：单位为秒
```

## 诊断类条目（非 12 条风险规则）

以下条目出现在报告 `findings`/`unresolved` 中，用于披露输入与配置问题，本身不按风险规则门禁（`CONFIG_WARN`/`INVALID_SUPPRESS` 为 INFO）：

| ID | 含义 |
|---|---|
| `INVALID_SUPPRESS` | `.dda.yml` suppress 无效：缺 `reason`、规则名未知或字段类型错误，抑制未生效 |
| `CONFIG_WARN` | `.dda.yml` 未知字段/阈值键，或门禁相关覆盖（thresholds/suppress/exclude）已影响结论 |
| `ALIAS_CONFLICT` | 同一别名/目标存在冲突声明，无法唯一解析 |
| `UNMAPPED_EXTRA_CONFIG` | 显式提供的外部快照未匹配到任何服务，未参与计算 |
| `MULTI_DATASOURCE` | 多数据源场景，资源等待需逐数据源核对 |
| `BLINDSPOT` | 未建模客户端/机制（RestTemplate、WebClient、Sentinel、@CircuitBreaker fallback、本地 spring.config.import、Gateway MVC 近似提取等），相关结论降级 |
| `PARSE_ERROR` / `UNIT_ERROR` / `PLACEHOLDER` | 配置解析、单位或占位符无法确定，相关值按 UNKNOWN 处理 |
| `SKIPPED_SYMLINK` / `SKIPPED_DIR` / `SKIPPED_LARGE_FILE` | 仓外链接、产物名目录或超大文件被跳过并留痕，扫描不完整 |
| `UNVERIFIED_DEFAULT` / `REMOTE_CONFIG` / `UNKNOWN_VERSION` | 默认值未核实、远程配置未提供快照、框架版本未识别 |
