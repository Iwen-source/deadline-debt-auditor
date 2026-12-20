# 验证矩阵与复跑方法

本文件说明已经验证的行为及证据边界。测试数量和告警数量都不是准确率；真实项目仍需要验证输入范围与具体业务入口。

## 行为回归

| 类别 | 正例与反例 | 可复跑入口 |
| --- | --- | --- |
| 跨模块前端请求 | 别名导入、re-export、wrapper、三个不同目录/变量/预算变体；请求覆盖与默认值隔离 | `tests/e2e/test_frontend_semantics.py` |
| 词法与控制流 | 变量遮蔽、复合赋值、对象分支、短路请求、死代码；普通批次不能当失败重试 | `tests/e2e/test_frontend_adversarial.py` |
| 重试条件 | 有界 429 循环、一次回调重调、动态次数、可证明退避；无关 POST 不继承重试 | 同上及 `test_extractor_regressions.py` |
| 共享 Feign | 直接/传递依赖、逐模块版本、全限定类型、静态常量、组合注册注解、配置类、遮蔽与歧义 | `tests/e2e/test_java_module_binding.py` |
| 路由关系 | 方法/路径过滤、动态或未匹配目标、重复端口、重叠路由、复杂谓词与枚举预算 | `tests/unit/test_request_routing.py`、`test_review_routing.py` |
| 结论可信度 | 未知链不给精确参数，独立已知链仍可计算；配置事实不因无关未知消失 | `tests/unit/test_analysis_integrity.py`、`test_release_review.py` |
| CLI 与 Diff | 实际报告文件、退出码、逐环境比较、解析退化、不确认虚假解决、调用身份稳定 | `tests/e2e/test_golden_fixtures.py`、`test_workflow_regressions.py`、`test_frontend_semantics.py` |
| 原生解析器稳定性 | 独立进程解析大型 Java/JS/TS，遍历节点与行号并触发 GC；不兼容核心版本提前报错 | `tests/unit/test_native_parser_lifecycle.py` |
| 非中文控制台 | ASCII / CP1252 管道下仍能输出 UTF-8 中文状态；独立执行对照不依赖系统区域设置 | `tests/unit/test_cli_encoding.py` |

先用回归复现原来的失败，再实现修复。负例审查曾检出新解析器中的遮蔽、对象突变、循环误判、等待误判等问题，并保留了能再次检出这些行为的测试。没有把全部输入改为 UNKNOWN 作为通过条件。

本机 Windows 重复业务项目扫描曾在 Tree-sitter 0.25.2 上出现原生访问异常；0.26.1 的对照重复扫描未复现，运行依赖因此固定为 0.26.1，并增加跨平台 CI 与独立进程稳定性检查。此记录说明已观察到的版本差异，不声称确认了上游 C 扩展的全部崩溃原因。

## 独立执行对照

### 前端

`tests/integration/request_oracle.py` 创建三个名称、目录和预算不同的匿名项目，运行 CLI，再用 Node 与真实 axios 执行同一份项目源码。逐请求比较路径、方法、timeout、尝试次数和目标关联。

网络由受控 adapter 替代，真实 axios 的配置合并及源代码控制流仍会执行。它不测量真实网络延迟，不是生产压测。

```powershell
python tests/integration/request_oracle.py .dda/runtime/node_modules/axios
```

axios 包的安装命令见 README。原有 `axios_retry.mjs` 另验证固定库版本的共享预算、重置预算、POST 网络错误和 Retry-After 行为。

### Java

`tests/integration/shared-feign` 是真实 Maven 多模块项目：`shared-api` 打成独立 jar，`consumer` 通过 `@EnableFeignClients` 装配并构造注入接口。在两个独立 Spring Context 中分别设置调用方参数，真实 Feign 向 Client 传递的 `Request.Options` 为 500/1400ms 与 900/2800ms。

Client 只合成网络响应以避免访问外网；注册、装配、配置绑定和 Feign 调用路径是真实框架代码。该对照不验证生产网络和全版本兼容。

```powershell
./tests/integration/shared-feign/run.ps1
```

原有 `tests/integration/spring` 保留 Resilience4j AOP 对照。

## 真实项目独立实测对账（2026-12-20，含基线与复测对照）

- **目标项目**：`cloud-hospital-ct-workbench` @ `8497400`（真实多模块 Spring Boot 3.2.4 / Spring Cloud 2023.0.1 + Vue 3 / axios 项目，含 `hospital-platform` 5 个微服务 + `ct-workbench` 1 个后端 + 2 个前端）
- **运行命令**：`python scripts/dda.py scan E:\项目\cloud-hospital-ct-workbench --out <仓外目录>`（只读扫描，未修改目标仓）
- **对账方法**：**100% 全量逐条核对**（非抽样），基线 127 条与复测 222 条的逐条 `file:line` 判定、以及先不看工具报告的独立 `git grep` 反向查漏清单均已入仓：[cloud-hospital-checklist.md](audits/cloud-hospital-checklist.md)。

### 新旧实测对比

| 指标 | 基线（v1.3.0 @ `a956aba`） | 复测（v1.4.0） | 变化说明 |
|---|---|---|---|
| `scan_status` / `exit_code` | `partial` / `1` | `partial` / `2` | `6fb7eca` 将 OpenFeign 默认值升为 `corroborated` 后，`appointment-service` 5 条 Feign `UNBOUNDED_WAIT` 由 `POSSIBLE` 升为 `HIGH/DEFINITE` 并触发门禁 `2`（基线扫描早于 `6fb7eca`） |
| 崩溃 / 解析错误 | 0 / 0 | 0 / 0 | 稳定无回归 |
| 前端请求绑定（共 473 条） | `RESOLVED` 25 / `INFERRED` 0 / **`UNKNOWN` 448 (94.7%)** | `RESOLVED` 25 / `INFERRED` 293 / **`UNKNOWN` 155 (32.8%)** | 通过仓内 `gateway-service` 路由表 `Path` 谓词唯一匹配 293 条 `/api/v1/**`（标 `INFERRED`，不触发阻断），`UNKNOWN` 下降 **61.9 个百分点** |
| Finding 总数 | 127 | 222 | 293 条前端请求拼通网关后暴露 146 条此前被 `UNKNOWN` 遮蔽的真实 `BUDGET_OVERFLOW` + 2 条去重后的服务级 `CALL_CYCLE` |
| **真问题数** | 64（上一轮粗粒度记 56；本轮逐条核实发现 `Login.vue:283` 8 条 `loginWithRetry` 为真实 POST 重试） | **212 (95.5%)** | 9× Hikari/Redis + 5× Feign `UNBOUNDED_WAIT`(DEFINITE) + 173× `BUDGET_OVERFLOW` + 2× `CALL_CYCLE` + 15× 429 `NO_BACKOFF_JITTER` + 8× `Login.vue:283` |
| **误报数 / 误报率** | 63 / 49.6%（上一轮粗粒度记 71 / 55.9%） | **10 / 4.5%** | 清除 53 条误报（`try/catch` UI helper 与 `for...of` 候选遍历全归零），**低于 `< 20%` 推广门槛** |

### 判定规则变更与剩余项逐类归因

1. **收紧 `callback-retry`（`js_analysis.py`）**：改为仅当 `try`/`catch` 以相同参数重调同一高阶回调且该回调本身实际发出 HTTP 请求时，才仅对该回调调用点挂载 `callback-retry`；不再因 `try`/`catch` 共用 UI/状态 helper（如 `ScheduleManage.vue:1641-1665`、`TriageAssistantPanel.vue:327-347`、`settings.js:127-143`）污染整个 `try` 块。
2. **收紧 `loop-retry`（`js_analysis.py`）**：`for...of`/`for...in` 遍历候选 ID 或多地址故障转移（`HomeMedicalRecord.vue:842-871`、`workstation.js:242-252`）及无重试信号的下标遍历+空 `catch` 不再判为 `loop-retry`。
3. **网关路由表自动推断 + `CALL_CYCLE` 环路去重**：前端相对路径唯一匹配仓内 Gateway 具体 `Path` 谓词时标为 `INFERRED`（不用于门禁阻断）；`CALL_CYCLE` 提取真实环路后缀去重（避免 127 条前端入口重复刷屏同一 `appointment-service <-> clinical-service` 环）。
4. **纯 JDBC 服务 MyBatis 误标修正（`resources.py`）**：`ct-rebuild-backend` 与 `ct-service` 仅有 `spring-boot-starter-jdbc`、无 MyBatis 依赖，不再误标 `mybatis.default-statement-timeout`（仍诚实保留 JDBC 语句超时 `UNKNOWN`）。
5. **剩余 10 条误报归因**：全部集中在 `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:779-785`（2× `NON_IDEMPOTENT_RETRY` + 8× `NO_BACKOFF_JITTER`），原因为 `try` 的 `else` 分支与 `catch` 降级分支均调用了 `createDraftRecord(appointmentId)` / `loadCtContext()`，被静态判为同参重调。
6. **剩余 155 条 `UNKNOWN` 前端请求归因**：
   - **107 条（69.0%）动态 URL 表达式**：`hospital-frontend` 88 条 + `ct-rebuild-frontend` 19 条，URL 来自运行时变量/拼接，静态不可求值；
   - **20 条（12.9%）非网关 `/api/...` 相对路径**：`ct-rebuild-frontend` 18 条 + `hospital-frontend` 2 条，目标为独立后端而非 `gateway-service` 路由表前缀；
   - **28 条（18.1%）裸服务路径或外部 Python 服务路径**：如 `/clinical-service/...` (9)、`/trame/...` (6)、`/health` (4) 等。
   - 以上 155 条均未凭空造边，报告第 7 节自动输出 `.dda.yml` `frontend_targets` 可复制引导模板。
7. **反向查漏结论口径**：基于独立 `git grep` 清单（见 [cloud-hospital-checklist.md](audits/cloud-hospital-checklist.md) 表 A），在工具已支持且已覆盖的配置范围（Gateway / OpenFeign / Hikari / Redis / MyBatis / axios 及手写重试）内**未发现 P0 级漏报**；未覆盖部分为已报 `BLINDSPOT` 的 JDK `HttpClient`（2 服务）与 Sentinel（2 服务），以及上述 155 条 `UNKNOWN` 目标前端请求。

## 项目抽样核对（作者自述，未经独立复核）

> 说明：以下为作者在 1.2 改造期间的自述抽样记录，尚未经过独立第三方复跑复核，仅作参考。

1.2 改造还对以下固定提交做了只读扫描与源码抽样，没有运行这些项目的业务服务或上传其配置：

| 项目 | 提交 | 核对内容及边界 |
| --- | --- | --- |
| [RuoYi-Cloud](https://github.com/yangzongzhuan/RuoYi-Cloud/tree/d01367ce058c61be017d746089547bd56b46e816) | `d01367c` | 共享 Feign、常量服务名、组合注册注解及真实使用方；远程配置仍需快照 |
| [vue-element-admin](https://github.com/PanJiaChen/vue-element-admin/tree/6858a9ad67483025f6a9432a926beb9327037be3) | `6858a9a` | jsconfig 别名、请求封装、5秒默认值、Vue JSX；生产相对地址不凭空绑定后端 |
| [Spring Petclinic Microservices](https://github.com/spring-petclinic/spring-petclinic-microservices/tree/68549f192d730d9967c6fcde58cdcbb1ffb07e8c) | `68549f1` | Gateway 新配置前缀、显式 POST 重试；Config Server 和 WebClient 缺口必须保留 |

另有完整本地业务项目复验，原始源码、环境快照及原始报告不纳入公开测试夹具。匿名用例保留了通用语言和模块结构，未包含业务名称特判。

## 已知边界

当前分析是有界静态解释，不能完整理解任意 JS 程序、反射、所有框架装饰器、动态注入和配置中心最终状态。Maven profiles / 外部父模型、动态 setter、复杂循环及未支持客户端可能需要人工补证据。

`complete` 只表示已完成受支持输入的扫描。发布或集成时应同时检查正例检出、误报、未解析项、证据和真实执行对照，不能只看测试总数或“没有 HIGH”。
