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

## 匿名多模块项目定向回归观察（v1.3.0 → v1.4.0）

> 说明：以下为作者在单一内部多模块 Spring Boot 3.2 / Spring Cloud 2023 + axios 项目上的脱敏前后对照记录（原始仓库名称、提交号、文件路径与逐条清单不公开入仓）。单项目样本仅用于定位误报模式与验证规则改进方向，**不能作为通用准确率或误报率指标**。

### 规则与绑定改进点（v1.4.0）

1. **收紧 `callback-retry`（`js_analyzer/retry.py`）**：仅当 `try`/`catch` 以相同参数重调同一高阶回调且该回调本身实际发出 HTTP 请求时，才对该回调调用点挂载 `callback-retry`；避免 `try`/`catch` 共用普通 UI/状态辅助函数污染整个 `try` 块。
2. **收紧 `loop-retry`（`js_analyzer/retry.py`）**：`for...of`/`for...in` 遍历候选 ID 或多地址故障转移，以及无重试信号的下标遍历加空 `catch`，不再判为 `loop-retry`。
3. **网关路由表自动推断 + `CALL_CYCLE` 环路去重**：前端相对路径唯一匹配仓内 Spring Cloud Gateway 具体 `Path` 谓词（排除 `/**` 等根通配）时标为 `INFERRED`（不用于门禁阻断）；`CALL_CYCLE` 提取真实环路后缀去重，避免多个前端入口重复刷屏同一服务环。
4. **纯 JDBC 服务 MyBatis 误标修正（`extractors/resources.py`）**：仅声明 `spring-boot-starter-jdbc`、无 MyBatis 依赖的服务不再误标 `mybatis.default-statement-timeout`（仍保留 JDBC 语句超时 `UNKNOWN`）。

### 该样本暴露的已知边界

- **`try/catch` 同参降级误报**：当 `try` 内某分支与 `catch` 降级分支恰好以相同参数调用同一业务函数时，静态规则仍可能将其识别为 `callback-retry`。
- **无法静态绑定的前端请求**：动态拼接 URL 表达式、非网关直连相对路径与外部独立服务路径会保持 `UNKNOWN`（不凭空造边），由报告第 7 节输出 `.dda.yml` `frontend_targets` 模板供按需补充。
- **未支持客户端**：JDK `HttpClient`、Sentinel 等会以 `BLINDSPOT` 诚实提示，不纳入预算计算。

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

2026-12-27 仓库审计新增回归覆盖：混合 HTTP 方法的完整下游链与互斥 Endpoint 重试、Feign 时间单位与接口继承、默认扫描范围、Maven 通配排除、axios 可调用入口及 defaults 快照、分层列表覆盖与显式环境优先级、YAML 展开预算、配置类型和敏感输出。插件打包回归在目录链接下也要保持实际安装路径一致。

资源零超时根据上游实现分别建模：[HikariCP 5.1.0 的 setConnectionTimeout](https://github.com/brettwooldridge/HikariCP/blob/HikariCP-5.1.0/src/main/java/com/zaxxer/hikari/HikariConfig.java) 将 0 转换为 `Integer.MAX_VALUE` 毫秒；[JDBC Statement.setQueryTimeout](https://docs.oracle.com/en/java/javase/17/docs/api/java.sql/java/sql/Statement.html#setQueryTimeout(int)) 的 0 表示不设置查询超时；[Lettuce Futures.awaitOrCancel](https://github.com/redis/lettuce/blob/main/src/main/java/io/lettuce/core/internal/Futures.java) 在超时值为 0 时跳过有时限的等待。这里描述模型等待上限，不表示真实请求一定会等待到上限。

Feign 父接口泛型参数替换、无法唯一解析的父接口与继承冲突保留明确分析缺口。Spring profile include/group/default 未完整展开时会提示 `BLINDSPOT`。`scan --slo` 的求解建议和 `diff --slo` 的变更门禁采用 README 中说明的不同契约。

当前分析是有界静态解释，不能完整理解任意 JS 程序、反射、所有框架装饰器、动态注入和配置中心最终状态。Maven profiles / 外部父模型、动态 setter、复杂循环及未支持客户端可能需要人工补证据。

`complete` 只表示已完成受支持输入的扫描。发布或集成时应同时检查正例检出、误报、未解析项、证据和真实执行对照，不能只看测试总数或“没有 HIGH”。
