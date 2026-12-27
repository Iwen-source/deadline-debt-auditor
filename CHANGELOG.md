# Changelog

本文件记录 `deadline-debt-auditor` 的重要版本变更，遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 风格。

## [1.5.0] - 2026-12-27

### 安全
- 报告、JSON、Markdown、diff 与 `--dump-stage` 全面密钥脱敏；前端 `.env` 未引用变量不再登记为证据进入报告。
- YAML 锚点/合并键展开增加预算上限（facts/节点/深度），超限降级为 `PARSE_ERROR` 而非 OOM；配置文件、`.dda.yml`、`pom.xml`、`package.json` 增加大小上限。
- 默认报告目录改为不可预测随机后缀；写报告拒绝跟随目录/文件符号链接。
- Markdown 用户派生文本转义，防表格破坏与标题/链接注入。

### 修复
- 超时 `0` 按组件语义处理（Feign/Gateway/Ribbon/Redis/MyBatis 为无上限，Resilience4j wait-duration 为合法 0，其余未知并留痕），不再把 0 当 0ms 假安全；`MICROSECONDS`/`NANOSECONDS` 不再误读为秒。
- 建链方法类只约束入口边，下游异方法边不再截断/丢失；不同 Endpoint 的重试策略不再误嵌套相乘；`UNBOUNDED_WAIT` 考虑 TimeLimiter 等更小有效上限。
- 前端 `src/` 下 `build/out/dist/coverage` 等业务目录不再静默跳过；被剪枝的产物名目录含源码时留痕降级。
- Gateway MVC（`spring.cloud.gateway.server.webmvc`）近似提取并标盲区，不再静默零路由；路由下标缺口留痕。
- LoadBalancer 重试按框架默认（spring-retry 在 classpath 时默认开启）建模，显式 `enabled=false` 才关闭。
- 全局 `axios({...})` 调用识别；`axios.create` 继承创建时刻的全局 defaults；Vite `resolve.alias` 解析；`import.meta.env.PROD/DEV`、`NODE_ENV` 按 frontend-mode 求值。
- 占位符环境变量优先于配置文件；高优先级配置列表整表替换；`on-profile` 列表写法；profile 的 include/default/group/环境变量来源；本地 `spring.config.import` 留痕降级。
- `@CircuitBreaker` 盲区诊断，Resilience4j 切面顺序可经 `.dda.yml resilience4j_order` 配置。
- diff 链签名与 finding 身份去除 AST 兄弟序号，加无关代码不再报删除+新增；`CALL_CYCLE` 不再被自身截断降级失去门禁资格。
- 求解器建议 cap 永不超预算、回代保留共享总预算、`min_feasible_slo` 回代验证后才呈现；`--slo` 不可行退出码 2。
- GBK 等非 UTF-8 Java 源码容错解码留痕；`@EnableFeignClients(defaultConfiguration=...)` 注册判定；Feign 父接口方法纳入 Endpoint。
- 异常输入（`package.json` 类型错误、suppress 字段类型错误、未知 suppress 规则/阈值键）不再 traceback 崩溃或静默失效；门禁相关配置覆盖在报告中显式警告。

### 文档
- README 新增 `.dda.yml` 全字段配置参考与 CLI 选项说明；`references/rules.md` 新增诊断类条目表。

## [1.4.1] - 2026-12-26

### 新增
- 新增仅依赖 Python 标准库的环境自检脚本 `scripts/check_env.py`（支持 `--json`），用于探测 Python 版本、依赖版本匹配与原生扩展可导入性，并在缺失时给出创建虚拟环境命令。
- 新增 `CHANGELOG.md`；CI 补充 `macos-latest`、静态 lint 检查与 `pytest-cov` 覆盖率统计。

### 变更
- CLI 省略 `--out` 时，默认报告输出目录由 `<repo>/.dda/report` 改为系统临时目录（不写入被审查业务仓库）。
- `diff` 子命令的 Git 基线展开临时目录由 `<repo>/.dda/base-*` 移至系统临时目录，支持对只读仓库执行基线对比。
- 补全 `README.md` 与 `skills/deadline-debt-auditor/SKILL.md` 中的环境探测步骤及 Claude Code 插件安装命令说明。

### 移除
- 移除仓库根目录内部交付记录 `OPTIMIZATION-REPORT.md`。

## [1.4.0] - 2026-12-26

### 新增
- JSON Schema 由 `1.3` 升至 `1.4`：前端相对路径在未配置 `frontend_targets` 时，支持按仓内唯一 Spring Cloud Gateway 具体 `Path` 谓词自动推断绑定（`binding_status=INFERRED`，不触发阻断退出码 `2`），`coverage` 新增 `inferred_bindings`。
- 补充 `diff` 与工作区符号链接回归测试，统一放行仓内符号链接、跳过指向仓外的链接并在报告中记录 `SKIPPED_SYMLINK` 且标为分析不完整。

### 修复与改进
- `diff.py` 解压 Git 基线显式传入 `filter`（Python 3.10.12+ / 3.11.4+ / 3.12+ 使用 `tarfile.data_filter`，更早补丁版使用等价安全过滤），消除 Python 3.12+ `extractall` 弃用警告。
- 收紧前端 `callback-retry` / `loop-retry` 静态判定、`CALL_CYCLE` 按真实环路后缀去重；纯 JDBC 服务不再误标 `mybatis.default-statement-timeout`。
- 将 `js_analysis.py` 拆分至 `scripts/dda/js_analyzer/`、将 `rules.py` 拆分至 `scripts/dda/rule_checks/`，保留原入口兼容门面。
- 将 `SKILL.md` 迁移至标准目录 `skills/deadline-debt-auditor/SKILL.md`（清单声明 `"skills": ["./skills/"]`）；统一仓库简介为 `Spring Cloud + axios`；清理文档中的个人路径与未公开项目记录。

## [1.3.0] - 2026-12-20

### 变更
- JSON Schema 由 `1.2` 升至 `1.3`：拆分慢服务端对齐口径（`user_worst` / `observed` / `response_cap`）与墙钟上界口径（`user_worst_wall` / `observed_wall` / `connect_cap`）。
- 链路无任何叶子配置来源时 `metrics[].completeness` 返回 `null`（Markdown 显示“无数据”）。
- 经字节码核实的 OpenFeign 默认值升为 `corroborated`，未显式配置 Feign 超时的 `UNBOUNDED_WAIT` 升为 `DEFINITE`。
- CLI 及各子命令新增 `--version` 参数；CI 新增 `posix-readme-smoke`、`axios_retry.mjs` 与 `spring-aop` 集成对照任务。

## [1.2.0] - 2026-12-19

### 新增
- 通用预算审查引擎、Tree-sitter JS/TS/Vue/Java 符号分析、多模块共享 Feign 绑定与 DSH 插件适配。

## [1.0] - 2026-12-19

### 新增
- 首个可用版本：Spring Cloud + axios 超时与重试静态分析 CLI（`scan` / `diff` / `explain`）。
