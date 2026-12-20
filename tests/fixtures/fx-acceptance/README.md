# fx-acceptance（按验收期望表重构）

本目录按验收期望表参数重构，非原始开工包文件；用于 CI 锁定核心 5 个数值指标（5500 / 3000 / 2500 / 6000 / 6）及 `≠ 7500` 校验。

- Gateway: `connect-timeout: 500`, `response-timeout: 3s`
- Order -> Product Feign: `connect-timeout: 500`, `read-timeout: 1000`, Resilience4j `max-attempts: 3`, `wait-duration: 500ms`
- Frontend: `axios` `timeout: 10000`, `axios-retry` `retries: 1`, `retryDelay: () => 0`, `shouldResetTimeout: true`
