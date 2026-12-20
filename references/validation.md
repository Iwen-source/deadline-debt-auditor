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

## 真实项目独立实测对账（2026-12-20）

- **目标项目**：`cloud-hospital-ct-workbench` @ `8497400`（真实多模块 Spring Boot 3.2.4 / Spring Cloud 2023.0.1 + Vue 3 / axios 项目，含 `hospital-platform` 5 个微服务 + `ct-workbench` 1 个后端 + 2 个前端）
- **运行命令**：`python scripts/dda.py scan E:\项目\cloud-hospital-ct-workbench --out <仓外目录>`（未修改目标仓）
- **原始扫描结果**：`scan_status=partial`，`exit_code=1`，`schema_version=1.3`，0 崩溃 / 0 解析错误；识别 6 个服务、2 个前端、484 条边（显式超时 456/484）、473 条前端请求（25 条已绑定目标、448 条因相对路径 `/api` 未配置 `frontend_targets` 目标为 `UNKNOWN`，占比 **94.7%**）、4 项盲区（`ct-rebuild-backend`/`ct-service` 的 JDK `HttpClient`，`appointment-service`/`auth-service` 的 Sentinel）。
- **127 条 Finding 逐类对账结果**：

| 分类 | 数量 | 占比 | 具体内容与源码证据锚点 | 归因 |
|---|---:|---:|---|---|
| **真问题** | **56** | **44.1%** | 9× `UNBOUNDED_WAIT`(DEFINITE, gate=True)：5 服务未配 Hikari 超时默认 30s + 4 服务未配 Redis 超时默认 60s；5× `UNBOUNDED_WAIT`(POSSIBLE)：`appointment-service` OpenFeign 未配超时；27× `BUDGET_OVERFLOW`(POSSIBLE)：前端 `20s` < 网关 `120s` + 下游默认资源；15× `NO_BACKOFF_JITTER`(LOW, `loop-retry`)：`client.js:80` / `features/ct/api/client.js:131` 真实 429 重试循环无抖动 | 配置与手算完全吻合 |
| **误报：callback-retry** | **51** | **40.2%** | 24× `NO_BACKOFF_JITTER` + 14× `MULTI_LAYER_RETRY` + 13× `NON_IDEMPOTENT_RETRY`（如 `ScheduleManage.vue:1641-1665`、`TriageAssistantPanel.vue:327-347`、`ct-workbench/frontend/src/stores/settings.js:127-143`） | **前端控制流提取器误判**：将普通 `try/catch` 本地降级或错误提示误判为 `callback-retry`（N=1–2） |
| **误报：loop-retry 与次生放大** | **20** | **15.7%** | 8× `NO_BACKOFF_JITTER`(MED) + 4× `MULTI_LAYER_RETRY`(LOW) + 8× `RETRY_AMPLIFICATION`(MED)（`HomeMedicalRecord.vue:842-871`、`workstation.js:242-252`） | **前端控制流提取器误判**：将候选 ID 遍历与多地址 `/health` 故障转移循环误判为失败重试 `loop-retry` |
| **合计** | **127** | **100%** | **误报率 = 71 / 127 = 55.9%**（所有 71 条误报均为 `POSSIBLE` 且 `gate_eligible=False`，未导致退出码 2） | — |

- **反向查漏报**：
  - **P0 级真问题漏报**：**0 条**（Hikari 30s、Redis 60s、Feign 无超时、前端 20s < 网关 120s 预算溢出均已检出；JDK `HttpClient` 与 Sentinel 均已报 `BLINDSPOT`）。
  - **结构性未覆盖**：448 条相对路径 `/api` 请求未提供 `.dda.yml` `frontend_targets`，未能与网关及下游拼成完整端到端链（已知设计边界）。
  - **提取器小盲区**：`ct-rebuild-backend` 与 `ct-service` 仅使用 `spring-boot-starter-jdbc`（无 MyBatis 依赖），但 `resources.py:20-37` 仍为其 `db` 节点附加了 `mybatis.default-statement-timeout` UNKNOWN。
- **硬性判定结论**：误报率 `55.9%` **未达到 `< 20%` 推广门槛**；上述 3 类提取器盲区已如实写入 README 已知限制，后续优化以本记录为回归基线。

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
