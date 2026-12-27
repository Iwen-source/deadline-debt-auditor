# Deadline Debt Auditor

**给 Spring Cloud 和 axios 项目检查超时、重试及等待预算的 Agent Skill。**

把项目交给它，可以得到：哪个请求用了什么超时、哪些地方会重试、配置来自哪里，以及需要一起检查的上下游预算。输出 Markdown 和 JSON，支持相对 Git 基线比较修改。

它由两部分组成：`skills/deadline-debt-auditor/SKILL.md` 指导 AI 如何审查，Python 引擎负责提取配置和计算。适合代码评审、超时排查、上线前配置核查。

## 看一个具体例子

同一个 axios 实例，默认等待 20 秒，但分析接口单独改成 120 秒：

```javascript
const api = axios.create({ timeout: 20000 })
api.post('/analyze', data, { timeout: 120000 })
api.post('/chat', data)
```

工具会分别记录 `/analyze` 的 120 秒与 `/chat` 的 20 秒；不会把实例默认值套到两个请求上。若请求经过网关和 Feign，还会列出可关联的配置与候选依赖。

对于“失败后重试”，报告使用**最多尝试次数与条件**。例如仅 HTTP 429 才继续的 3 次重试，表示最多 4 次尝试，不表示所有超时都会重试。

## 能检查什么

| 场景 | 当前提供的能力 |
| --- | --- |
| 配置散落在多个文件 | 提取 Gateway、OpenFeign、Resilience4j、axios 及部分资源等待配置，保留源码证据 |
| 前端请求经过多层封装 | 用 Tree-sitter 解析 JS/TS/Vue script，跟踪常见 import、别名、re-export、wrapper 参数与请求覆盖 |
| 多服务共用 Feign 接口库 | 按 Maven 依赖、注册、注入和调用证据关联实际使用方，应用使用方自己的配置 |
| 多层重试 | 计算已识别策略的潜在尝试次数、退避和共享预算；识别常见有界循环及一次重调回调 |
| 写接口重复执行风险 | 提示 POST/PATCH 等请求上的重试；请求头标记不能代替服务端幂等证明 |
| 改配置后有没有恶化 | 比较 Git 基线与工作区，区分新增风险、指标变化与分析退化 |

**前端请求可以按调用点区分；跨服务部分仍是候选依赖图。** 工具不构建完整的运行时接口调用图，也不测量线上 p95/p99。未知目标不会自动连到第一个网关，未能证明的策略不会悄悄当成不重试。

## 系统架构与分析流水线

### 1. Skill 与静态分析引擎分层架构

```mermaid
flowchart LR
    User["开发者 / Agent 宿主"] --> Entry

    subgraph Entry["入口与协同层"]
        SK["skills/deadline-debt-auditor/SKILL.md<br/>审查工作流与结果解读"]
        DSH["dsh/index.js<br/>DSH / Claude Code 插件注册"]
        CLI["scripts/dda.py &amp; dda/cli.py<br/>scan / diff / explain"]
        SK -.->|"指导调用"| CLI
        DSH -.->|"挂载技能"| SK
    end

    CLI --> Ingest

    subgraph Ingest["发现与解析层 (scripts/dda/)"]
        DISC["discover.py &amp; maven.py &amp; config.py<br/>模块发现 · 依赖可见性 · .dda.yml"]
        PARSE["props.py / defaults.py / java_index.py / js_analysis.py<br/>配置合并 · 默认值表 · Tree-sitter 符号分析"]
        DISC --> PARSE
    end

    PARSE --> Ext

    subgraph Ext["框架提取器 (dda/extractors/)"]
        E1["frontend_axios.py<br/>axios / axios-retry"]
        E2["gateway.py &amp; feign.py &amp; loadbalancer.py<br/>Gateway · OpenFeign · LoadBalancer"]
        E3["resilience4j.py &amp; resources.py &amp; blindspots.py<br/>Retry / TimeLimiter · 资源池 · 盲区"]
    end

    Ext --> Engine

    subgraph Engine["图构建、区间预算与求解"]
        GR["graph.py &amp; chains.py &amp; analysis.py<br/>候选依赖图 · 因果缺口传播"]
        CALC["interval.py &amp; calculator.py<br/>耗时上下界 · 退避与重试乘积"]
        RULE["rules.py &amp; solver.py &amp; diff.py<br/>风险判定 · 预算求解 · Git 对比"]
        GR --> CALC --> RULE
    end

    RULE --> REP["report.py<br/>report.md (逐跳推导) + report.json (源码证据)"]
```

### 2. 跨层超时预算与重试放大模型示意

```mermaid
sequenceDiagram
    autonumber
    participant Web as 前端 (axios / axios-retry)
    participant GW as 网关 (Spring Cloud Gateway)
    participant Ord as order-service (OpenFeign + Resilience4j)
    participant Prod as product-service (下游服务)

    Web->>GW: HTTP Request (前端预算 T_web)
    GW->>Ord: 路由转发 (网关单次超时 T_gw)
    loop 满足重试条件时的潜在组合
        Ord->>Prod: Feign RPC (单次预算 T_feign；失败后按条件退避)
        Note over GW,Prod: 下游模型工作时间超过 T_gw 且取消未传播时，可能留下继续执行的工作
    end
    Note over Web,Prod: 写操作 (POST/PATCH) 叠加重试 → 触发重复执行风险告警
```

### 核心目录结构

```text
deadline-debt-auditor/
├── skills/deadline-debt-auditor/SKILL.md # Agent Skill 规范与审查工作流指令
├── requirements.txt                 # 经验证的 Python 解析依赖
├── package.json / plugin.json / cordis.patch.yml # 插件打包、元数据与 DSH 挂载配置
├── dsh/                             # DeepSeek Harness 适配器 (index.js)
├── .claude-plugin/                  # Claude Code 插件清单 (plugin.json / marketplace.json)
├── .github/workflows/               # GitHub Actions CI（pytest / Node / Java / POSIX 冒烟）
├── references/                      # 规则说明 (rules.md)、公式口径 (formulas.md)、框架默认值 (defaults.md)、实测验证 (validation.md)
├── scripts/
│   ├── check_env.py                 # 零依赖 Python 环境与依赖自检脚本
│   ├── dda.py                       # CLI 入口脚本
│   └── dda/
│       ├── cli.py / config.py       # 子命令 (scan / diff / explain) 与 .dda.yml 配置加载
│       ├── model.py / units.py      # 核心数据模型与时长/单位解析
│       ├── defaults.py / data/defaults.json # 框架默认值加载与带出处默认值表
│       ├── maven.py / java_index.py # 模块可见性、共享类型与使用方绑定
│       ├── js_analysis.py / js_analyzer/ # 前端跨文件请求、覆盖、路由推断与有界控制流
│       ├── analysis.py              # 按因果范围传播分析缺口
│       ├── pipeline.py              # 端到端扫描管线编排
│       ├── discover.py / loaders.py # 多模块服务发现与外部配置快照加载
│       ├── props.py / javasrc.py    # 配置解析与 Java 注解/调用提取
│       ├── extractors/              # 7 类提取器 (frontend_axios / gateway / feign / loadbalancer / resilience4j / resources / blindspots)
│       ├── graph.py / chains.py     # 服务依赖图与候选链路推导
│       ├── interval.py / calculator.py # 区间耗时与重试放大计算模型
│       ├── rules.py / rule_checks/ / solver.py / diff.py # 风险规则、SLO 预算求解与基线差异
│       └── report.py                # Markdown / JSON 源码证据报告生成
└── tests/                           # unit / rules / e2e (fx-basic, fx-healthy, fx-acceptance, fx-acceptance-raw) / plugin (DSH 打包注册) / integration (axios + shared-feign + Spring AOP)
```

## 三分钟运行

需要 Python 3.10+。完整依赖见 [requirements.txt](requirements.txt)，包含 PyYAML、Tree-sitter 及 JS/TS/Java 语法包；正常扫描无需 Node 或启动业务服务。解析核心固定为经验证的 0.26.1，不兼容的版本会在扫描前明确报错。

以下是 PowerShell 示例（按实际目录替换 `<tool-dir>` 等路径占位符）：

```powershell
git clone https://github.com/Iwen-source/deadline-debt-auditor.git <tool-dir>
Set-Location <tool-dir>
New-Item -ItemType Directory -Force .cache/tmp | Out-Null
$env:TEMP = (Resolve-Path .cache/tmp).Path
$env:TMP = $env:TEMP
python -m venv .venv
.venv/Scripts/python.exe -m pip install --cache-dir .cache/pip -r requirements.txt
.venv/Scripts/python.exe scripts/check_env.py
.venv/Scripts/python.exe scripts/dda.py scan tests/fixtures/fx-basic --deterministic --out .dda/demo
```

Linux / macOS（POSIX bash）等价命令：

```bash
git clone https://github.com/Iwen-source/deadline-debt-auditor.git ./deadline-debt-auditor
cd ./deadline-debt-auditor
python3 -m venv .venv
.venv/bin/python -m pip install --cache-dir .cache/pip -r requirements.txt
.venv/bin/python scripts/dda.py --version
.venv/bin/python scripts/dda.py scan tests/fixtures/fx-basic --deterministic --out .dda/demo
```

打开 `.dda/demo/report.md`；自动化读取 `.dda/demo/report.json`。

`fx-basic` 故意包含风险，退出码 **2** 是预期结果。示例的 GET 候选链为 `web-portal → gateway → order-service → product-service`，模型预算（慢服务端对齐口径）为 **6000–10000ms**（墙钟上界 **8000–10000ms**），网关僵尸时长 **2500ms**，潜在尝试放大 **3–6x**。这些是静态模型结果；动态 Retry-After、未核实的 SQL 默认值等会显示为分析缺口。

健康示例可用 `scan tests/fixtures/fx-healthy --out .dda/healthy`，预期退出码为 0。

### 验收对账（`fx-acceptance`）

仓库另附按验收期望表参数重构的 `tests/fixtures/fx-acceptance`（非原始开工包文件）与 `tests/e2e/test_acceptance.py`，在 CI 中直接锁定五项核心指标（双口径定义见 [references/formulas.md](references/formulas.md)）：

| 指标 | 验收期望 | 当前实测 | 口径说明 |
|---|---|---|---|
| Feign 层调用方等待 | 5500 ms | 5500 ms | 墙钟上界口径 `observed_wall`（`3 × (500 + 1000) + 2 × 500`） |
| 网关返回 504 时刻 | 3000 ms | 3000 ms | 慢服务端对齐口径 `observed`（`response-timeout = 3000ms`） |
| 网关僵尸时长 | 2500 ms | 2500 ms | 对齐口径 `5500 − 3000` |
| 用户总等待 | 6000 ms | 6000 ms | 对齐口径 `user_worst`（`2 × 3000`；墙钟上界 `7000ms`） |
| 重试放大倍数 | 6x | 6x | 前端 `2` × Resilience4j `3`（均按总尝试次数归一化） |

`fx-basic` 为功能回归夹具，与验收场景存在四处差异（网关 `connect-timeout=1000ms`、前端使用 `axios-retry` 默认 `retryDelay` 与共享 10s 预算、Redis 含占位符默认值 `${REDIS_TIMEOUT:2s}`、补齐 `@FeignClient`/`@Retry` 注解），二者分别断言、不混引。原始形态场景见 `tests/fixtures/fx-acceptance-raw`（保留 UNKNOWN 与 `partial` 缺口）。

## 扫描自己的项目

在工具目录运行，替换目标项目路径：

```powershell
.venv/Scripts/python.exe scripts/dda.py scan <project-dir> --profile prod --out .dda/my-project

# 比较发现的各 Spring 环境
.venv/Scripts/python.exe scripts/dda.py scan <project-dir> --all-profiles --out .dda/environments

# 对某个入口讨论 3000ms 的目标预算
.venv/Scripts/python.exe scripts/dda.py scan <project-dir> --profile prod --entry gateway --slo 3000 --out .dda/budget
```

`--slo` 单位为毫秒，必须是正整数。证据不足的链路输出 `INSUFFICIENT_EVIDENCE`，不会生成精确预算或可直接复制的配置。证据完整时可以得到 `CANDIDATE` 或 `INFEASIBLE`，候选预算经过同模型回代，但仍需真实延迟、容量与取消行为验收。

远程配置中心导出的本地快照可以重复传入：

```powershell
.venv/Scripts/python.exe scripts/dda.py scan <project-dir> --profile prod --extra-config <config-snapshots-dir> --out .dda/with-config
```

匹配服务名或显式映射的快照才会参与分析。工具不连接 Nacos / Config Server 验证线上生效配置。快照可能含凭据，请妥善保存。

## 相对地址如何关联后端

`baseURL: '/api'` 本身不能证明生产反向代理如何转发。工具按以下优先级关联前端相对路径：

1. **显式部署映射（`RESOLVED`）**：在业务项目的 `.dda.yml` 中声明 `frontend_targets`，或通过 `--config` 指定独立文件：

```yaml
frontend_targets:
  web-portal:                 # package.json 的 name，也可用前端目录相对路径
    /api: gateway            # 请求 URL 前缀 -> spring.application.name
    https://billing.example/api: billing-service
```

2. **仓内网关路由表自动推断（`INFERRED`）**：未配置 `frontend_targets` 时，若相对路径与仓内唯一 Spring Cloud Gateway 的具体 `Path` 谓词（排除 `/**` 等根通配）匹配，会自动拼链并标记 `binding_status=INFERRED`（附带网关路由证据，不用于阻断退出码 `2`；若生产反代改写路径，请用 `frontend_targets` 覆盖）。
3. **开发代理（显式 `--frontend-mode development`）**：仅开发联调模式读取相应环境文件及可静态理解的 Vite 开发代理；默认 production 不使用开发代理作为生产部署证据。
4. **未匹配项（`UNKNOWN`）**：拼不上的路径不造边，保留 `UNKNOWN`，并在报告第 7 节自动输出可直接复制的 `.dda.yml` `frontend_targets` 模板引导。

映射按最长前缀和路径边界匹配，`/api` 不匹配 `/api2`。它仅为本次分析提供目标证据，不修改应用配置、超时或重试；不存在、重复或仍然动态的目标会保留诊断。

## 报告怎么读

先看扫描范围、环境和分析缺口，再看具体结论。告警数量减少不等于系统更安全。

| 字段 | 含义 |
| --- | --- |
| `scan_status=complete` | 已完成受支持输入的静态扫描，仍受模型假设限制 |
| `partial` / `unsupported` | 存在缺口或没有有效范围，不能当成安全通过 |
| `binding_status`、`binding_evidence` | 目标关联是否已解析，以及关联依据 |
| `request_scope`、`endpoints` | 请求调用上下文、方法和路径 |
| `retries[].conditions` | 重试的错误条件、停止条件等已识别线索 |
| `analysis_gaps` | 影响当前请求或链路的具体缺口 |
| `gate_eligible` | 该结论是否具备触发风险阻断的证据 |
| `module_versions` | 每个 Maven 模块继承得到的版本，不用一个子系统的版本代表全部模块 |

`DEFINITE` 表示在当前证据和模型条件下成立；`POSSIBLE` 是待核查线索。未知耗时用 `[0,∞]`，未知次数用 `[1,∞]`。字段已知比例、静态请求数量均不能当成业务覆盖率或准确率。

证据不足只影响相关结论。例如 SQL 等待未知会阻止精确耗时建议，但不会抹掉“某个已确认写请求明确配置了重试”这一独立事实。

查看单条链或客户端：

```powershell
.venv/Scripts/python.exe scripts/dda.py explain <project-dir> --profile prod --chain <chain_id>
.venv/Scripts/python.exe scripts/dda.py explain <project-dir> --profile prod --edge ProductClient
```

扫描使用了 `--config`、`--extra-config`、`--frontend-mode` 或 `--entry` 时，explain 同样传入。

## 修改前后比较

```powershell
.venv/Scripts/python.exe scripts/dda.py diff <project-dir> --base HEAD --profile prod --out .dda/change-review
```

`--base HEAD` 比较当前提交与未提交修改；修改已经提交时，选择修改前的 Git 引用。支持 `--all-profiles`，输出 `diff.md` / `diff.json`。

只改超时或重试预算时，同一请求保留稳定身份，显示 `CHANGED`。新增未知输入记录在 `analysis_regressions` / `possible_slo_breaches`，不把分析退化直接当成确定 SLO 超限。扫描不完整时，不确认消失的问题已修复。

仓内配置读取对应 Git 历史版本；仓外配置是两侧共享覆盖，不能代替历史配置快照。`scan` / `diff` 省略 `--out` 时默认写入系统临时目录（不写入业务仓库），`diff` 基线展开也在系统临时目录完成（支持只读仓库）。基线与工作区采用同一符号链接策略：放行指向仓库内的链接，跳过指向仓库外的链接并在报告中输出跳过项且标为分析不完整（Python 3.10.12+ / 3.11.4+ / 3.12+ 使用标准库 `tarfile.data_filter`，更早 3.10/3.11 补丁版使用等价安全过滤）。

## 作为 Agent Skill 使用

### DSH 插件安装

使用 DeepSeek Harness 的 GitHub 插件安装入口：

```bash
dsh plugin add github:Iwen-source/deadline-debt-auditor
```

插件包包含完整 Skill、Python 引擎、参考文档和依赖清单；DSH 适配器通过 `skills.register` 注册技能，并传入实际安装路径。安装时只加载适配器，不会自动扫描业务项目或在全局 Python 中安装依赖。

**运行分析需要 Python 3.10+ 和 `requirements.txt` 中的依赖。** 安装后可在 DSH 中发送：

```text
使用 deadline-debt-auditor 审查我的项目 <项目绝对路径>。
先按 Skill 提供的安装路径核验 Python 3.10+ 与 requirements.txt，
使用已授权的虚拟环境准备依赖，再扫描 prod 环境并解释结果和未知项。
```

手动准备依赖时，先运行零依赖自检脚本，再在自己选择的目录创建虚拟环境并安装依赖：

```bash
python "<Skill安装目录>/scripts/check_env.py"
python -m venv "<虚拟环境目录>"
"<虚拟环境Python>" -m pip install -r "<Skill安装目录>/requirements.txt"
"<虚拟环境Python>" "<Skill安装目录>/scripts/check_env.py"
"<虚拟环境Python>" "<Skill安装目录>/scripts/dda.py" --version  # 输出 dda 1.5.0
"<虚拟环境Python>" "<Skill安装目录>/scripts/dda.py" scan "<项目目录>" --profile prod --out "<报告目录>"
```

这里的 `<虚拟环境Python>` 应指向已准备好的虚拟环境（Linux/macOS 为 `<虚拟环境目录>/bin/python`，Windows 为 `<虚拟环境目录>/Scripts/python.exe`）。Skill 文件位于标准路径 `skills/deadline-debt-auditor/SKILL.md`（清单声明 `"skills": ["./skills/"]`）。

### Claude Code 插件安装

本仓库按 Claude Code 插件市场结构提供 `.claude-plugin/marketplace.json`、`.claude-plugin/plugin.json` 与 `skills/deadline-debt-auditor/SKILL.md`，可在 Claude Code 中通过以下命令添加市场并安装：

```text
/plugin marketplace add Iwen-source/deadline-debt-auditor
/plugin install deadline-debt-auditor@iwen-deadline-skills
```

**宿主验证边界**：DSH 插件安装与 profile 配置树挂载已在本机 `dsh 0.3.0-rc.4`（隔离 `DSH_HOME`）完成实测（`dsh plugin add` + `--dump-config`），尚未在真实 LLM 对话中做端到端自动触发验证；Claude Code 宿主已完成标准目录结构、清单校验与 npm 打包搬移验证，尚未在真实 Claude Code 客户端运行 `claude plugin validate` 或实机安装测试。注册技能成功只能证明宿主找到了说明文件，不能代替依赖检查或一次实际扫描。DSH 市场采用独立仓库审核收录，提交申请和正式上架是两个状态；GitHub 安装入口不依赖市场审核完成。

### 其他宿主

将整个目录放入宿主支持的 Skill 发现目录，保留 `skills/deadline-debt-auditor/SKILL.md`、`scripts/`、`references/` 和 `requirements.txt` 的相对位置，并让宿主使用已安装依赖的 Python。

例如按宿主的实际目录配置放到 `<CODEX_HOME>/skills/deadline-debt-auditor/`，各宿主的发现目录和刷新机制以其配置为准。

```text
使用 $deadline-debt-auditor 审查 <project-dir> 的 prod 环境。
核查真实入口、请求覆盖、共享 Feign 和重试条件。
区分自动检出与人工补查，给出源码证据和仍需补充的运行配置。
```

## 验证与维护

```powershell
.venv/Scripts/python.exe -m pip install --cache-dir .cache/pip 'pytest>=8,<10'
.venv/Scripts/python.exe -m pytest -q
```

验证包含匿名多模块项目、改名和目录变化、正反例与独立代码审查回归。还提供两类真实执行对照：

```powershell
# 真实 axios 执行匿名业务源码，与 CLI 逐请求比较
npm install --prefix .dda/runtime --cache .cache/npm --ignore-scripts --no-audit --no-fund --save-exact axios@1.22.0 axios-retry@4.5.0
.venv/Scripts/python.exe tests/integration/request_oracle.py .dda/runtime/node_modules/axios
node tests/integration/axios_retry.mjs .dda/runtime

# Java 17+ / Maven：共享接口独立 jar、真实 Feign 装配及调用方超时归属
./tests/integration/shared-feign/run.ps1

# 原有 Resilience4j AOP 作用域对照
./tests/integration/spring/run.ps1
```

GitHub Actions 在 Linux / Windows / macOS、Python 3.10 / 3.13 上运行测试、覆盖率统计与静态语法 lint（`ruff` + `compileall`），3.13 同时执行 Node 对照（`request_oracle.py` 与 `axios_retry.mjs`），另有 `posix-readme-smoke`（Ubuntu 原生 `bash` 逐字执行本 README 的 POSIX 命令并校验退出码）、Java 17 共享 Feign 集成（`shared-feign`）与 Resilience4j AOP 对照（`spring-aop`）任务。版本变更记录见 [CHANGELOG.md](CHANGELOG.md)，详细验证边界与脱敏实测说明见 [验证说明](references/validation.md)。测试通过仅证明这些已验证行为，不代表任意项目、框架版本或生产负载均已覆盖。

## .dda.yml 项目配置

业务仓库根目录可放 `.dda.yml`（或用 `--config <文件>` 指定），全部字段如下；未知字段与未知 `thresholds` 键会在报告中以 `CONFIG_WARN` 显式警告，不会静默生效。`thresholds` / `suppress` / `exclude` 属于门禁相关覆盖，报告会明确提示其已影响结论与退出码。

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `exclude` | 字符串列表 | 排除的相对路径/glob，不纳入发现 |
| `profile` | 字符串 | 默认 Spring profile（逗号分隔），`--profile` 优先 |
| `frontend_mode` | 字符串 | 前端构建模式，默认 `production`；影响 `.env.<mode>`、`import.meta.env.PROD/DEV/MODE`、`process.env.NODE_ENV` 求值与 Vite 开发代理 |
| `frontend_src_dirs` | 字符串列表 | 前端源码目录名，默认 `src/app/pages/api/utils` |
| `frontend_targets` | 映射 | 前端相对 URL 前缀 → 服务名，见上文「相对地址如何关联后端」 |
| `extra_config_map` | 映射 | 外部快照文件名 → 服务名列表，显式映射 `--extra-config` |
| `env` | 映射 | 部署环境变量（标量值），占位符解析时优先于配置文件值（Spring 优先级） |
| `local_ms` | 映射 | 服务名 → 本地处理耗时下限（ms） |
| `local_ops` | 映射 | 服务名 → 资源名 → 访问次数 |
| `p99_ms` | 映射 | 客户端/边标识 → p99 下限（ms），求解器下限约束 |
| `thresholds.amplification` | 数值 | 重试放大告警阈值，默认 4 |
| `thresholds.max_default_ms` | 数值 | 框架默认超时过大判定线，默认 30000 |
| `thresholds.margin_ratio` | 数值 | 预算余量比例（<1），默认 0.1 |
| `thresholds.max_depth` / `max_chains` | 整数 | 建链深度/链数上限，默认 10 / 500 |
| `idempotency_markers` | 字符串列表 | 幂等候选标记（仅证据，不证明服务端去重） |
| `suppress` | 映射列表 | 抑制规则：`{rule, reason, edge?}`，`reason` 必填非空，`edge` 可选按边/客户端过滤；未知规则名报 `INVALID_SUPPRESS` 且不生效 |
| `resilience4j_order` | 字符串 | 切面顺序：`retry-outer`（默认）或 `timelimiter-outer` |

配置优先级：命令行参数 > `.dda.yml` 的 `env`（占位符）与显式字段 > `--extra-config` 快照 > 仓内 profile 文件 > 仓内基础文件；高优先级来源的列表整表替换低优先级列表（不逐下标合并）。`spring.profiles.active/include/default/group.*` 与环境变量 `SPRING_PROFILES_ACTIVE/DEFAULT`（经 `env` 提供）均参与活动 profile 确定。

常用 CLI 选项：`--format md,json` 选择输出格式；`--dump-stage resolved|graph|chains` 向 stdout 打印中间阶段（密钥值已脱敏）供调试；`--fail-on high|med|low|none` 设置阻断阈值；`--slo <ms>` 预算求解，求解证明不可行时退出码为 2、证据不足至少为 1。

## 退出码与边界

| 退出码 | 含义 |
| --- | --- |
| 0 | 受支持范围扫描完整，且未达到警告或风险门禁条件 |
| 1 | 存在警告、未知项、分析退化或无有效审查范围 |
| 2 | 具备阻断依据的风险达到 `--fail-on` 阈值、Diff 新增/恶化的确定 SLO 超限，或 `--slo` 求解证明不可行 |
| 3 | 参数、路径或执行错误 |

默认 `--fail-on high`；`--fail-on none` 不消除分析不完整的警告。接入 CI 时先保存报告、完成项目级验收，再决定哪些退出码阻断。

### JSON Schema 1.2 → 1.3 迁移说明（v1.3.0）

- `schema_version` 由 `"1.2"` 递增至 `"1.3"`，下游消费方应显式校验该字段。
- `metrics[].user_worst` 与 `metrics[].edges[].observed` 语义切换为**慢服务端对齐口径**（不含 `connect`）；原含 `connect` 的墙钟上界移至新增字段 `metrics[].user_worst_wall` 与 `metrics[].edges[].observed_wall`。
- `metrics[].edges[]` 新增 `response_cap`（对齐口径响应上限，用于僵尸时长与 `BUDGET_OVERFLOW` 判定）与 `connect_cap`（连不上场景建连等待上限）。
- `metrics[].completeness` 在链路无任何叶子配置来源时由 `1.0` 改为 `null`（Markdown 显示“无数据”）。
- OpenFeign 5 项默认值（`feign.options.*` / `feign.retryer-default.*`，经 `feign-core:13.2.1` 字节码核实）升为 `corroborated` 后，未显式配置 Feign 超时的 `UNBOUNDED_WAIT` 由 `POSSIBLE`（不阻断）升为 `DEFINITE`（`gate_eligible=true`，可触发退出码 `2`）。

### JSON Schema 1.3 → 1.4 迁移说明（v1.4.0）

- `schema_version` 由 `"1.3"` 递增至 `"1.4"`。
- `edges[].binding_status` 新增 `"INFERRED"`（前端相对路径由仓内唯一 Gateway 具体 `Path` 谓词自动匹配，不触发阻断）；`coverage` 新增 `inferred_bindings`，`unknown_bindings` 仅统计 `"UNKNOWN"` / `"AMBIGUOUS"`。
- 前端 `callback-retry` / `loop-retry` 判定收紧（排除普通 `try/catch` UI helper 与 `for...of` 候选遍历误报）；`CALL_CYCLE` 改为按真实环路后缀去重；纯 JDBC 服务不再误标 `mybatis.default-statement-timeout`。

目前不完整支持任意动态 JavaScript、复杂 Maven profiles / 外部父模型、反射及动态注入、跨类代理嵌套、WebClient / RestTemplate / JDK HttpClient 调用预算、完整串并行与取消传播。可识别的缺口会记录；这些边界内的运行行为仍需人工、追踪或实测补充。

**已知限制与单一匿名项目回归观察**（详见 [references/validation.md](references/validation.md)）：
- v1.4.0 在一套脱敏的多模块 Spring Cloud + axios 内部测试项目上复测，验证了 `try/catch` 辅助函数误报消除、`for...of` 候选遍历过滤与网关 `Path` 谓词 `INFERRED` 自动推断的效果；单项目回归结果仅反映该样本上的改进方向，不作为任意项目的通用准确率或误报率承诺。
- 常见未覆盖与潜在误报来源包括：动态拼接 URL 表达式、非网关直连相对路径（报告第 7 节会输出 `.dda.yml` `frontend_targets` 模板）、`try/catch` 中同参降级调用、以及已标记 `BLINDSPOT` 的 JDK `HttpClient` / Sentinel 等客户端。

- [模型与假设](references/formulas.md)
- [规则及配置示例](references/rules.md)
- [框架默认值来源](references/defaults.md)
- [验证矩阵与复跑方法](references/validation.md)

## 插件维护

```bash
# 依赖准备完成后验证：真实 npm 打包、搬移路径、DSH 注册与包内 CLI 报告
npm test --cache .cache/npm
# 生成可分发的完整插件包
npm pack --ignore-scripts --cache .cache/npm
```

包中不包含测试靶场、业务仓库、扫描报告和本地依赖缓存。`.claude-plugin/marketplace.json` 供 Claude Code 使用，DSH 使用的是 `package.json` 的 `dsh.bundle` 与 `cordis.patch.yml`。

发布前从干净 checkout 打包，并解包核对文件内容后再安装测试。本机 Windows 上曾复现：工作目录经 pnpm `file:` 安装形成硬链接后，旧版 npm/tar 因文件标识精度丢失，把不同文件误打成硬链接。将源码按字节复制到干净目录再打包，并核对包内及安装后的引擎文件哈希，已避开此次问题；不能只凭安装命令退出码判断包完整。

## 许可证

[MIT](LICENSE)。
