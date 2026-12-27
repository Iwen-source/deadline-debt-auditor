# Changelog

本文件记录 `deadline-debt-auditor` 的重要版本变更，遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 风格。

## [Unreleased]

### 修复
- 规范化插件打包测试的临时目录，修复 macOS `/var` 符号链接导致的路径误判。
- 修复显式环境值优先级和 profile 列表整体覆盖；为 YAML 别名展开增加预算，提前校验抑制配置类型，并明确提示尚未支持的 profile include/group/default。
- 对报告、证据、调试与 explain 输出中的常见密码、令牌及 URL 凭据脱敏；外部目标标识不再包含凭据，保留报告引用一致性。
- 转义 Markdown 中的用户文本；拒绝通过输出符号链接覆盖其他文件，默认报告使用独立随机临时目录。
- 修正 Hikari、MyBatis 与 Lettuce 零超时的预算含义。
- 保留跨 HTTP 方法的下游调用，按各接口分别计算重试与退避，避免叠乘互斥策略；同步规则与求解建议的方法选择。
- 修复 Feign TimeUnit 单位识别、父接口 Endpoint、默认本包扫描及 Maven 通配排除。
- 支持 `axios(config)` 与可调用实例的 `(url, config)`，创建 axios 实例时继承全局 defaults 快照，避免产生配置对象的伪请求。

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
