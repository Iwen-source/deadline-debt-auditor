# 判定规则、误报说明与修复手册（references/rules.md）

| 规则 ID | 默认严重度 | 触发条件 | 常见误报场景 | 标准修复方式 |
|---|---|---|---|---|
| `BUDGET_OVERFLOW` | HIGH（可能时 MED） | 调用边 `W(callee) > cap(e)`，上游超时放弃后下游继续占用线程与连接（僵尸工作） | 服务级潜在链将低频后台批量 Feign 接口拼入前台网关路由 | 先砍掉内层多余重试，再按 `内层总最坏 < 外层 cap × 0.9` 自顶向下配平超时 |
| `UNBOUNDED_WAIT` | 出站 HIGH / 资源 MED | 出站调用或资源等待无上限（`UNBOUNDED`），或依赖 `≥ 30000ms` 的框架默认值 | 极少数内部长任务专门依赖 60s 默认读超时 | 显式设置 `connectTimeout`、`readTimeout`、网关 `response-timeout` 与 MyBatis `default-statement-timeout` |
| `RETRY_AMPLIFICATION` | MED（`≥ 2×阈值` 时 HIGH） | 整条链总尝试放大倍数 `> 4x`（可在 `.dda.yml` 调整 `thresholds.amplification`） | 无（放大倍数超过 4 倍在下游抖动时极易引发重试风暴） | 全链路只保留一层重试，总尝试次数控制在 `2–3` 次 |
| `MULTI_LAYER_RETRY` | MED | 同一路径跨层重试（如前端 + Feign）或同一调用边叠加多种重试（如 R4j + LoadBalancer + Feign Retryer） | 前端仅针对断网离线做极少量重试（可在 `.dda.yml` 带 `reason` 抑制） | 关闭前端、网关、LoadBalancer 的重叠重试，只保留离故障点最近的一层 |
| `NON_IDEMPOTENT_RETRY` | HIGH | `POST` / `PATCH` 写操作路径上存在生效重试（`N > 1`），且未发现幂等键/幂等注解证据 | 业务在 Service 层用订单号唯一索引做了幂等，但未体现在 Feign Header/注解上（可配置 `idempotency_markers` 或 `suppress`） | 关闭写接口重试；必须重试时先加上 `Idempotency-Key` 请求头与服务端去重 |
| `NO_BACKOFF_JITTER` | 无退避 MED / 无抖动 LOW | 开启重试但退避为 `0ms`（立即重试），或未开启随机抖动（jitter） | 无 | 配置指数退避（起步 100–500ms、乘数 2）并开启随机抖动 |
| `INEFFECTIVE_TIMELIMITER` | HIGH | `@TimeLimiter` 标注在返回普通同步对象或 `void` 的方法上 | 无（Resilience4j `@TimeLimiter` 切面对同步返回类型不生效） | 改为返回 `CompletableFuture<T>`，或删除 `@TimeLimiter` 改用 Feign `read-timeout` |
| `HIDDEN_DEFAULT_TIMELIMITER` | MED | `spring.cloud.openfeign.circuitbreaker.enabled=true` 且未配 `timelimiter`，默认 `1s` 截断了更大的 Feign `read-timeout` | 团队有意依赖全局 1s 熔断超时，只是忘记删掉 5s 的 `read-timeout` | 显式配置 `resilience4j.timelimiter.configs.default.timeout-duration` 与 Feign 超时对齐 |
| `UNIT_SUSPICIOUS` | MED | 秒级属性填了 `≥ 300`（如 `default-statement-timeout: 3000`），或毫秒/无单位 Duration 填了 `1–10` | 极长离线报表 SQL 真需要 600 秒 | MyBatis `default-statement-timeout` 填秒（如 `3`）；Spring `Duration` 一律带单位（如 `3s`、`500ms`） |
| `CONNECT_READ_IMBALANCE` | LOW | 只配了 `read` 没配 `connect`（落到 10s/30s 默认），或 `connect ≥ read` | 跨公网高延迟链路刻意调大建连超时 | 内网 `connect-timeout` 设为 `200–1000ms`，明显小于 `read-timeout` |
| `CALL_CYCLE` | MED | 服务级 Feign 依赖图存在环路 `A → B → A` | A 调 B 的查询接口、B 调 A 的通知接口，实际请求链并不递归 | 确认业务链路无同步递归回调；建议通过公共基础服务或事件解耦双向 Feign 依赖 |
| `FRONTEND_BYPASS_GATEWAY` | INFO | 仓库存在网关，但前端 axios `baseURL` 直连某个后端微服务端口 | 本地调试残留或独立管理后台直连 | 生产环境统一走网关路由 |

## 修复配置速查

```yaml
# 网关（Spring Cloud Gateway）
spring:
  cloud:
    gateway:
      httpclient:
        connect-timeout: 500
        response-timeout: 3500ms

# 下游调用方（OpenFeign + Resilience4j，单层重试 + 指数退避 + 抖动）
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

# 资源层（Hikari + MyBatis + Redis）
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
