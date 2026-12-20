# fx-acceptance-raw（原始形态证据边界场景，按验收说明重构）

本目录用于锁定证据诚实度（非原始开工包文件）：
- 无 `@FeignClient` 接口、无 `@Retry` 注解（仅有 Resilience4j 实例配置），不凭空建边或挂载重试；
- 前端采用相对地址 `/api` 与手写响应拦截器重试，目标保持 UNKNOWN、重试次数保持 `[1, ∞]`；
- `payment-service` 仅含配置段，无客户端调用边；
- 扫描结果必须为 `partial` 并报告对应 gap。
