# Deadline Debt Auditor

**把分散在前端、网关和微服务中的超时与重试配置，整理成一份有源码证据的预算审查报告。**

面向 Spring Cloud 与 axios 项目，帮助开发者检查：上游是否过早超时、多层重试是否放大请求、写操作重试是否存在重复执行风险。输入本地项目，输出 Markdown、JSON、配置位置、计算过程与修改前后差异。

项目包含 **Agent Skill + Python 静态分析引擎**：Skill 指导 AI 完成审查流程，Python 脚本负责配置提取、规则检查和模型计算。

> 当前适合辅助配置审查。链路由服务级依赖推断，耗时来自静态模型；结果需要结合实际请求路径、运行环境与监控数据核对。已知限制见下文。

## 它解决什么问题

“接口超时了，把 Feign 超时调大一点”可能影响整条链路：浏览器或网关已经放弃，下游仍在执行；如果不同层继续重试，同一业务操作还可能被多次触发。

Deadline Debt Auditor 把这些分散配置放在一起检查：

| 你想知道 | 工具提供的线索 |
| --- | --- |
| 网关的等待预算是否容得下下游调用？ | 逐跳超时、尝试次数、退避与模型预算冲突 |
| 哪些层同时在重试？ | 重试机制、潜在尝试次数乘积与配置证据 |
| 写请求是否可能重复执行？ | POST / PATCH 等方法上的重试风险提示 |
| 为什么客户端超时后后端还在跑？ | 在同步调用等模型假设下估算剩余工作时间 |
| 修改超时以后有没有引入风险？ | 相对 Git 基线的新增问题与链路指标变化 |

## 系统架构与分析流水线

### 1. Skill 与静态分析引擎分层架构

```mermaid
flowchart TB
    classDef entry fill:#1E3A8A,stroke:#60A5FA,color:#FFFFFF,stroke-width:1.5px
    classDef ingest fill:#0F766E,stroke:#5EEAD4,color:#FFFFFF,stroke-width:1.5px
    classDef ext fill:#3730A3,stroke:#818CF8,color:#FFFFFF,stroke-width:1.5px
    classDef core fill:#7C2D12,stroke:#FDBA74,color:#FFFFFF,stroke-width:1.5px
    classDef out fill:#14532D,stroke:#4ADE80,color:#FFFFFF,stroke-width:1.5px

    subgraph Entry["入口与协同层"]
        SK["SKILL.md<br/>Agent 审查流程编排"]:::entry
        CLI["scripts/dda.py &amp; dda/cli.py<br/>scan / diff / --slo / --extra-config"]:::entry
    end

    subgraph Ingest["发现与配置解析层"]
        DISC["discover.py &amp; loaders.py<br/>服务发现 / Profile 合并 / 外部快照"]:::ingest
        PARSE["props.py / javasrc.py / defaults.py<br/>YAML/Properties 解析 · Java 源码扫描 · 框架默认值"]:::ingest
    end

    subgraph Extractors["7 类框架配置提取器 (scripts/dda/extractors/)"]
        E1["frontend_axios.py<br/>axios / axios-retry"]:::ext
        E2["gateway.py<br/>Spring Cloud Gateway"]:::ext
        E3["feign.py &amp; loadbalancer.py<br/>OpenFeign / LoadBalancer"]:::ext
        E4["resilience4j.py<br/>Retry / TimeLimiter"]:::ext
        E5["resources.py &amp; blindspots.py<br/>线程/连接池 · 盲区标记"]:::ext
    end

    subgraph Engine["图构建、区间预算模型与规则求解"]
        GR["graph.py &amp; chains.py<br/>服务依赖图与候选调用链枚举"]:::core
        CALC["interval.py &amp; calculator.py<br/>区间耗时上下界 · 退避与重试乘积"]:::core
        RULE["rules.py &amp; solver.py &amp; diff.py<br/>风险判定 · SLO 预算求解 · Git 基线对比"]:::core
    end

    subgraph Output["证据锚定交付层"]
        REP["report.py<br/>report.md (逐跳推导) + report.json (结构化证据)"]:::out
    end

    SK -.指导调用.-> CLI
    CLI --> DISC --> PARSE
    PARSE --> E1 & E2 & E3 & E4 & E5
    E1 & E2 & E3 & E4 & E5 --> GR --> CALC --> RULE --> REP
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
    loop 多层重试放大 (Retry_gw × Retry_feign × Retry_r4j)
        Ord->>Prod: Feign RPC (单次超时 T_feign + 退避 backoff)
        Note over GW,Prod: 若下游模型工作时间 > T_gw：上游已放弃，下游仍占线程继续执行
    end
    Note over Web,Prod: 写操作 (POST/PATCH) 叠加重试 → 触发重复执行风险告警
```

### 核心目录结构

```text
deadline-debt-auditor/
├── SKILL.md                         # Agent Skill 规范与审查工作流指令
├── references/                      # 规则说明 (rules.md)、公式口径 (formulas.md)、框架默认值 (defaults.md)
├── scripts/
│   ├── dda.py                       # CLI 入口脚本
│   └── dda/
│       ├── pipeline.py              # 端到端扫描管线编排
│       ├── discover.py / loaders.py # 多模块服务发现与外部配置快照加载
│       ├── props.py / javasrc.py    # 配置解析与 Java 注解/调用提取
│       ├── extractors/              # 7 类提取器 (frontend_axios / gateway / feign / loadbalancer / resilience4j / resources / blindspots)
│       ├── graph.py / chains.py     # 服务依赖图与候选链路推导
│       ├── interval.py / calculator.py # 区间耗时与重试放大计算模型
│       ├── rules.py / solver.py / diff.py # 风险规则、SLO 预算求解与基线差异
│       └── report.py                # Markdown / JSON 源码证据报告生成
└── tests/                           # unit / rules / e2e (fx-basic, fx-healthy) / integration (axios + Spring Boot)
```

## 三分钟运行示例

需要 Python 3.10+。建议安装 PyYAML；缺少它时会降级为功能有限的 YAML 解析器。

以下 PowerShell 命令把仓库、虚拟环境和安装缓存放在 D 盘。其他系统可替换工作目录，并使用相应的虚拟环境 Python 路径。

```powershell
git clone https://github.com/Iwen-source/deadline-debt-auditor.git D:/Codex/deadline-debt-auditor
Set-Location D:/Codex/deadline-debt-auditor
New-Item -ItemType Directory -Force .cache/tmp | Out-Null
$env:TEMP = (Resolve-Path .cache/tmp).Path
$env:TMP = $env:TEMP
python -m venv .venv
.venv/Scripts/python.exe -m pip install --cache-dir .cache/pip PyYAML
.venv/Scripts/python.exe scripts/dda.py scan tests/fixtures/fx-basic --deterministic --out .dda/demo
```

打开 `.dda/demo/report.md` 阅读结果；`.dda/demo/report.json` 供脚本处理。

`fx-basic` 故意包含风险，**退出码 2 是预期结果**。当前版本的示例报告包含：

```text
候选链：web-portal → gateway → order-service → product-service
扫描状态：partial（存在未核实默认值、动态 Retry-After）
模型输出：8000–10000 ms，潜在尝试放大 3–6x
预算冲突：Gateway 单次 4000 ms，下游模型工作时间 5500 ms
证据：gateway/src/main/resources/application.yml:9 等
```

这些数值展示模型口径，不代表真实请求一定耗时 8 秒或执行 6 次。未核实默认值保留为未知区间，潜在尝试次数还受共享 deadline 和重试条件约束。

## 扫描你的项目

在本工具目录执行，把目标替换为业务仓库路径：

```powershell
# 选择生产环境
.venv/Scripts/python.exe scripts/dda.py scan D:/Codex/my-service --profile prod --out .dda/my-service

# 展示发现的各环境概览
.venv/Scripts/python.exe scripts/dda.py scan D:/Codex/my-service --all-profiles --out .dda/all-profiles

# 按 3000ms 目标生成候选预算建议
.venv/Scripts/python.exe scripts/dda.py scan D:/Codex/my-service --profile prod --slo 3000 --out .dda/budget
```

`--slo` 接受正整数毫秒，生成 `CANDIDATE` / `INFEASIBLE` 预算方案。求解器不增加原本关闭的重试，会用同一模型回代建议，并保留当前资源与本地耗时约束；`runtime_verified=false` 表示运行时仍待验证。缺少 p99 数据时不会承诺业务可用性，`scan` 的退出码也不能证明 SLO 已达标。

有本地导出的外部配置时可用 `--extra-config`，支持仓库内外的文件或目录，也可重复指定。匹配服务名、共享配置引用或显式映射的快照才会应用；仓库外证据使用 `extra-config:0/<相对路径>` 等稳定标识。远程 Nacos 的实际生效配置需要单独核实。

```powershell
.venv/Scripts/python.exe scripts/dda.py scan D:/Codex/my-service --profile prod --extra-config D:/Codex/config-snapshots/my-service --out .dda/with-snapshot
```

配置快照可能包含敏感信息，请按项目要求保存和忽略提交。

## 作为 Agent Skill 使用

把**整个仓库目录**作为一个 Skill 文件夹放入宿主支持的 Skill 发现目录，目录名使用 `deadline-debt-auditor`，保留 `SKILL.md`、`scripts/`、`references/` 的相对位置，并确保宿主能调用 Python。

例如，若 Codex 的实际 `CODEX_HOME` 为 `D:/Codex/.codex`，对应目录为：

```text
D:/Codex/.codex/skills/deadline-debt-auditor/
├── SKILL.md
├── scripts/
└── references/
```

不同宿主的发现目录与刷新方式可能不同，请以宿主配置为准。仅复制 `SKILL.md` 会丢失计算脚本。

支持显式调用的宿主中，可使用：

```text
使用 $deadline-debt-auditor 审查 D:/Codex/my-service 的 prod 环境。
重点检查 Gateway → order-service → product-service 的超时与重试预算。
列出源码证据、建模假设和未解析项，先给修改建议。
```

独立 CLI 可直接运行；Agent 集成需要在各宿主中另行验收。

## 如何阅读报告

先看“扫描概览与覆盖率”，确认目标服务、环境和入口确实进入扫描，再看具体问题及其证据。

| 输出 | 含义 |
| --- | --- |
| `report.md` | 面向开发者的概览、逐跳推导、问题与未解析项 |
| `report.json` | 节点、边、候选链、指标、问题、证据与预算建议 |
| `DEFINITE` | 在当前输入、提取结果和模型假设下满足规则条件 |
| `POSSIBLE` | 未解析配置或动态行为可能影响判定 |
| `UNKNOWN` / 未解析项 | 工具无法从当前输入确定，需要补充证据 |
| 无上限 | 当前建模配置未提供有限上限，需要核对来源与框架语义 |

报告顶层 `scan_status` 区分扫描有效性：

| 状态 | 含义 |
| --- | --- |
| `complete` | 已完成受支持输入的静态扫描，仍受模型假设限制 |
| `partial` | 存在未解析项、未核实默认值、盲区、降级解析或路径截断 |
| `unsupported` | 未识别有效审查范围，不能据此判定安全 |

`partial` / `unsupported` 至少返回 1，配置解析失败会在报告中保留诊断；显式入口不匹配返回参数错误 3。字段已知比例只描述已建模字段，不能当作业务覆盖率或结果准确率。`--all-profiles` 在主报告中保留概览，并把每个环境的完整 JSON 放入 `profiles`，Markdown 同时包含逐环境报告。

查看某条链或某个客户端的推导：

```powershell
.venv/Scripts/python.exe scripts/dda.py explain D:/Codex/my-service --profile prod --chain <report中的chain_id>
.venv/Scripts/python.exe scripts/dda.py explain D:/Codex/my-service --profile prod --edge ProductClient
```

## 修改后复核

在业务配置修改前保留 Git 基线，修改后执行：

```powershell
.venv/Scripts/python.exe scripts/dda.py diff D:/Codex/my-service --base HEAD --profile prod --out .dda/change-review
```

输出 `diff.md` 与 `diff.json`。`--base HEAD` 比较已提交的 HEAD 与当前工作区；配置已经提交时，应选择修改前的提交或目标分支作为基线。

也可用 `diff ... --all-profiles` 比较基线与当前发现的所有环境，`diff.json` 的 `profiles` 保存每个环境完整结果，总退出码取最严重者。

仓库内的 `--config` 和 `--extra-config` 从对应 Git 基线读取历史版本；基线不存在该指定文件时明确报错。仓库外配置作为同一份共享覆盖应用于两侧，报告标记 `shared_external_override=true`，不能替代历史外部配置快照对比。

Diff 只对新增或恶化的 SLO 超限阻断；既有未恶化超限仍需核对。基线或当前扫描不完整时至少返回 1，当前扫描不完整不会将消失的问题确认成已修复。

## 支持范围与已知限制

当前提取器覆盖 axios / axios-retry、Spring Cloud Gateway、OpenFeign、部分 Resilience4j / LoadBalancer / Ribbon / Hystrix 配置，以及 HikariCP、MyBatis、Redis 配置。

| 范围 | 当前边界 |
| --- | --- |
| 调用链 | 服务级候选依赖；不等同于真实接口调用图，不完整区分串行、并行、分支与取消传播 |
| Java / JS / TS | 轻量静态提取；动态代码、跨模块符号与方法调用关系识别有限 |
| 前端实例 | 文件作用域隔离同名实例；跨模块引用无法关联时标记未解析 |
| 重试预算 | 识别 axios-retry 共享 / 重置预算；内置退避读取的 Retry-After 按未知上界处理；Resilience4j 独立注解方法分别计算，跨类嵌套与代理生效仍需核对 |
| 幂等判断 | 请求头、注解与参数名只作为方法级候选证据，不自动消除写重试告警；确认业务保证后可带理由抑制 |
| 环境配置 | 支持部分 profile 合并与本地快照；不连接远程配置中心验证最终生效值 |
| 资源耗时 | 默认按资源访问次数与配置超时估算；未配置本地耗时按模型默认值处理 |
| 未覆盖客户端 | RestTemplate、WebClient、Java DSL 路由等需要人工补查 |
| Git 基线 | 临时文件在目标 `.dda` 中；当前拒绝展开含符号链接的基线 |
| 运行时表现 | 不测量 p95/p99，不验证负载下的容量，也不能证明不会重复扣款或发生雪崩 |

“确定性”指相同输入和运行条件下，模型计算可重复。它不表示提取覆盖完整或预测准确。

## 退出码与自动化

| 退出码 | 当前含义 |
| --- | --- |
| `0` | scan 完成受支持范围扫描且无 MED 及以上问题、未达阻断阈值；Diff 无新增门禁风险且两侧扫描完整 |
| `1` | 存在未达到阻断阈值的 MED 及以上问题，或扫描为 `partial` / `unsupported` |
| `2` | 达到 `--fail-on` 阈值；Diff 也会阻断新增或恶化的 SLO 超限 |
| `3` | 参数、路径或执行错误 |

默认 `--fail-on high`。`--fail-on none` 仍可能返回 1。CI 通常将任意非零退出码视为失败，若希望只在 2 / 3 时阻断，需要明确处理 1。

建议先在 CI 中保存报告供人工审阅，完成项目级误报、漏报和有效扫描范围验收后再启用阻断。

## 开发与验证

```powershell
.venv/Scripts/python.exe -m pip install --cache-dir .cache/pip pytest
.venv/Scripts/python.exe -m pytest -q
```

测试覆盖计算、规则及 CLI 合成仓库流程，包括幂等候选、独立重试作用域、共享预算、外部快照和多环境 Diff。GitHub Actions 在 Python 3.10 / 3.13 上运行该测试集。

另外保留两组可单独运行的真实库对照：

```powershell
# 本地 HTTP 服务：固定版本 axios / axios-retry 的共享预算、网络错误与响应错误条件
npm install --prefix .dda/runtime --cache .cache/npm --ignore-scripts --no-audit --no-fund --save-exact axios@1.22.0 axios-retry@4.5.0
node tests/integration/axios_retry.mjs .dda/runtime

# Java 17+、Maven：真实 Spring Boot 3.2.5 + Resilience4j 2.2.0 的 AOP 重试作用域
./tests/integration/spring/run.ps1
```

Node 对照已验证默认 / false 共享预算递减、true 重置预算、POST 503 不重试、POST 网络错误可能重试，以及内置退避遵守 Retry-After。Spring 对照的 3 项测试验证独立方法各 3 次、仅配置未注解的方法 1 次、GET 重试不影响独立 POST。集成夹具只验证这些语义，没有验证 Feign 网络调用、全版本兼容性、生产负载或各 Agent 宿主安装。

```text
SKILL.md          Agent 的审查流程与结果解读约束
scripts/dda.py    CLI 入口：scan / explain / diff
scripts/dda/      发现、提取、建链、计算、规则与报告
references/       模型假设、规则说明与框架默认值来源
tests/            单元、规则及合成项目测试
```

模型详情见 [计算公式与假设](references/formulas.md)，规则见 [规则手册](references/rules.md)，默认值及核实状态见 [默认值说明](references/defaults.md)。
