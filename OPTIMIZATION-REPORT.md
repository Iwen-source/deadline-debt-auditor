# deadline-debt-auditor 优化交付说明（OPTIMIZATION-REPORT）

- **基准仓库与版本**：`https://github.com/Iwen-source/deadline-debt-auditor` @ `8a5917e`（v1.2.0）
- **执行工作区**：`D:\Gemini\Antigravity\workspace\deadline-debt-auditor-opt`（独立干净克隆，未改动原本地目录 `deadline-debt-auditor`）
- **范围冻结声明（P2-1）**：本次交付严格遵守功能冻结要求，未新增提取器、未新增规则、未新增子系统，未拆分或重写 `scripts/dda/js_analysis.py`，未放宽证据规则或使用特判凑数。
- **P0 闭环状态**：P0-1、P0-2、P0-3 全部验证属实、完成修复并通过全量回归与验收对账。

---

## 1. 改动清单

| 编号 | 提交号 | 修改文件 | 核心改动摘要 |
|---|---|---|---|
| P1-1 | `d6c50ca` | `scripts/dda/cli.py`, `README.md`, `tests/unit/test_cli_version.py` | 顶层及 `scan`/`diff`/`explain` 子命令接入 `--version`（来源 `dda.__version__`），输出 `dda 1.2.0`；补充 CLI 参数测试并同步 README。 |
| P0-3 | `6619c6f` | `scripts/dda/rules.py`, `references/rules.md`, `tests/rules/test_rules.py` | `CONNECT_READ_IMBALANCE` 与 `UNBOUNDED_WAIT` 增加未核实默认（`UNKNOWN` + `defaults.json` 候选证据）的 `POSSIBLE`（`gate_eligible=False`）分支；新增走 `run_scan` 真实提取路径的 e2e 测试及文件头测试约定。 |
| P0-1 | `40e90d1` | `scripts/dda/model.py`, `scripts/dda/calculator.py`, `scripts/dda/rules.py`, `scripts/dda/report.py`, `references/formulas.md`, `tests/unit/test_core.py`, `tests/e2e/test_golden_fixtures.py`, `tests/fixtures/fx-healthy/order-service/src/main/resources/application.yml` | 拆分双口径：`response_cap`（慢服务端对齐口径，用于 `zombie`、`BUDGET_OVERFLOW`、`observed`）与 `cap` / `observed_wall`（墙钟上界口径，含 `connect`），向后兼容扩展 JSON 字段；更新报告双口径列与 `formulas.md`；锁定 3 个复现用例与 UNKNOWN 区间测试；同步黄金期望（详见下文）。 |
| P0-2 | `a984499` | `tests/fixtures/fx-acceptance/*`, `tests/fixtures/fx-acceptance-raw/*`, `tests/e2e/test_acceptance.py`, `README.md`, `references/formulas.md` | 按验收期望表重构 `fx-acceptance`（5500/3000/2500/6000/6 与 `≠7500`）与原始形态证据边界夹具 `fx-acceptance-raw`（断言 UNKNOWN 与 `partial` gap）；在 README 与 `formulas.md` 增加验收对账与 `fx-basic` 四处差异声明。 |
| P1-2 | — | 无代码改动 | 经源码与运行实测验证为**不属实**（详见第 2 节），按铁律 1 不改代码凑数。 |
| P1-3 | `42bb82a` | `scripts/dda/extractors/gateway.py`, `scripts/dda/extractors/resilience4j.py`, `tests/unit/test_p1_regressions.py` | Gateway 简写 `Retry` 默认次数改走 `resolve_count` 核实路径；Gateway `backoff` 与 Resilience4j `exponential-max-wait-duration` 解析失败改为记录 `UNIT_ERROR` gap 并将退避置为 `UNKNOWN`。 |
| P1-4 | `151234d` | `scripts/dda/model.py`, `scripts/dda/extractors/loadbalancer.py`, `scripts/dda/rules.py`, `tests/unit/test_p1_regressions.py` | `RetryPolicy` 新增 `backoff_applicable=True`（LoadBalancer/Ribbon 置 `False`）；`NO_BACKOFF_JITTER` 对不支持退避的机制降为 `INFO` 并明确区分文案，真正的 0 退避仍报 `MED`。 |
| P1-5 | `175ee44` | `scripts/dda/solver.py`, `references/formulas.md`, `tests/unit/test_p1_regressions.py` | 回代保留原边共享 `total_deadline` 与 `extra_caps` 结构；在 `resource_notes` 与 `formulas.md` 明示 `connect/read` 拆分（`min(500ms, cap/5)`）、30%/70% 分配及回代近似，保持 `runtime_verified=false`。 |
| P1-6 | `2c09b64` | `scripts/dda/rules.py`, `scripts/dda/report.py`, `references/formulas.md`, `tests/unit/test_p1_regressions.py` | 报告多资源链标注“资源串行求和为上界假设(A4)”；Redis 默认触发 `UNBOUNDED_WAIT` 时注明“按 Lettuce 默认 60s 假设，Redis 客户端未确认”。 |
| P1-7 | `2f33622` | `scripts/dda/calculator.py`, `scripts/dda/model.py`, `scripts/dda/report.py`, `references/formulas.md`, `tests/unit/test_p1_regressions.py` | `_completeness` 无叶子来源时返回 `None`（JSON 为 `null`，Markdown 显示“无数据”），不再显示 `100%`。 |
| P1-8 | `b597a52` | `scripts/dda/diff.py`, `README.md`, `tests/unit/test_p1_regressions.py` | `diff.py` 真实计算 `relevant_changes`（结合 findings/deltas/退化与变更文件对证据文件的交集）；README 补充 diff 临时目录对只读仓不可用说明。 |
| P2-3 | `0a0c2fc` | `tests/unit/test_cli_version.py` | 新增版本号一致性测试锁定 `scripts/dda/__init__.py`、`package.json`、`plugin.json`、`.claude-plugin/plugin.json`、`.claude-plugin/marketplace.json` 5 处同步（已故意篡改自检通过，退出码 1）。 |
| P2-4 | `7ac4aa8`, `3758f17` | `tests/conftest.py`, `scripts/dda/{calculator,cli,config,model,report,rules,solver,graph,pipeline,discover}.py`, `scripts/dda/extractors/blindspots.py`, `tests/e2e/test_golden_fixtures.py`, `tests/unit/test_core.py`, `tests/unit/test_p1_regressions.py` | 修正 `conftest.py` 注释；清理 9 处不可查本地设计方案章节引用；`graph.py` Java 读取失败改记 `PARSE_ERROR` gap；`discover.has_dep` 剥离 XML 注释后再匹配；`blindspots.py` Sentinel 证据改为真实行号（无行号时取 0）。 |
| P2-5 | `0b0c056` | `SKILL.md` | frontmatter 单行 `description` 增加负向触发限定（兼容 `dsh/index.js` 解析）；工作流第 1/5 步增加写入被审查仓前确认与优先仓外 `--out` 提示。 |
| P2-2 | `50920cc` | `.github/workflows/tests.yml` | 在 Python 3.13 矩阵增加 `axios-retry@4.5.0` 安装与 `node tests/integration/axios_retry.mjs .dda/runtime`；新增 `spring-aop` Java 17 job 运行 `./tests/integration/spring/run.ps1`。 |
| P2-6 | `08fa572` | `README.md`, `references/validation.md`, `scripts/dda/data/defaults.json` | 补充 POSIX bash 运行示例与 CI 对照说明；`validation.md` 标注外部抽样为作者自述、未经独立复核；`defaults.json` 补充 Netty `CONNECT_TIMEOUT_MILLIS` 与 Lettuce `RedisURI.DEFAULT_TIMEOUT` 具体类与版本说明。 |

### P0-1 黄金期望变更明细（旧值 → 新值 → 理由）

1. `tests/e2e/test_golden_fixtures.py` (`fx-basic`):
   - `user_worst`（IDEMPOTENT & NON_IDEMPOTENT）：`[8000, 10000]` → `[6000, 10000]`（对齐口径网关 3000ms 返回，2 次尝试在 10s 共享预算下为 `[6000, 10000]`；墙钟上界 `user_worst_wall` 保留 `[8000, 10000]`）。
   - `gw_edge.zombie`：`1500` → `2500`（旧模型把网关 `connect=1000ms` 计入比较上限 `4000ms` 低估 1000ms；新对齐口径 `5500 - 3000 = 2500ms`）。
2. `tests/unit/test_core.py` (`test_calculator_section_3_5_and_edge_cases`):
   - `m_get.user_worst`：`8000` → `6000`（`user_worst_wall=8000`）；`e_gw_order.observed`：`4000` → `3000`（`observed_wall=4000`）；`e_gw_order.zombie`：`1500` → `2500`；`e_order_prod.observed`：`5500` → `4000`（`observed_wall=5500`）；`m_post.user_worst`：`4000` → `3000`（`user_worst_wall=4000`）。
3. `tests/unit/test_core.py` (`test_calculator_nested_same_edge_retries_and_solver`):
   - `e2.observed`：`4500` → `3700`（`observed_wall=4500`；对齐口径不含 `connect=200ms`）。
4. `tests/fixtures/fx-healthy/order-service/src/main/resources/application.yml`:
   - `read-timeout`：`1500` → `1800`（`product-service` 资源串行耗时 `500 + 1000 + 200 = 1700ms`，旧模型因把 `connect=300ms` 计入上限 `1800ms` 而漏报 200ms 僵尸；修复 P0-1 后真实报出 `BUDGET_OVERFLOW`，故将健康夹具 `read-timeout` 调至 `1800ms`，此时 `obs_wall = 4260ms <= gateway 4500ms` 保持全链健康）。

---

## 2. 17 条问题验证结果表

| 编号 | 级别 | 结论 | 验证证据（文件:行号 / 复现输出） |
|---|---|---|---|
| P0-1 | P0 | **属实** | 修复前实测：`connect=500, read=1000, W=1200` → `cap=1500ms, zombie=0ms, BUDGET_OVERFLOW=0`；`GW connect=500, response=3000, W=5500` → `obs=3500ms, zombie=2000ms`；`GW connect=30000(default), response=3000, W=10000` → `cap=33000ms, BUDGET_OVERFLOW=0`。原代码位于 `calculator.py:39-48,163,194`、`rules.py:62`。 |
| P0-2 | P0 | **属实** | `Get-ChildItem tests/fixtures` 仅见 `fx-basic` 与 `fx-healthy`；核对 `fx-basic` 确认 4 处差异（网关 connect=1000、axios-retry 默认退避与共享预算、Redis 占位 `${REDIS_TIMEOUT:2s}`、补齐 `@FeignClient`/`@Retry`）。 |
| P0-3 | P0 | **属实** | `defaults.json:8-9` 将 Feign connect/read 标 `unverified`，`defaults.py:36-38` 转 `UNKNOWN`。修复前走 `run_scan` 实测：`readTimeout: 800` 仅配 read → `findings=[]`；完全不配超时 → `findings=[]`。`test_rules.py:63-67` 确为手工构造 `FRAMEWORK_DEFAULT`。 |
| P1-1 | P1 | **属实** | 修复前运行 `python scripts/dda.py --version` 输出 `dda.py: error: unrecognized arguments: --version`，退出码 `3`。 |
| P1-2 | P1 | **不属实** | 查证 `resilience4j.py:195`（`int(attempts.hi if not attempts.has_inf else 5) - 1`）、`gateway.py:220`、`frontend_axios.py:187`、`feign.py:234`：仅当 `attempts.has_inf` 为 True 时才回退 5/4（此时 `calculator.py:14-15` 直接返回 `Interval.unbounded()`）；有限次数时不截断。实测 `maxAttempts=10, initial=100ms, multiplier=2` 输出 `backoff_ms len: 9, total_backoff: 51100 ms`（与精确值 `100*(2^9-1)=51100ms` 完全一致）。 |
| P1-3 | P1 | **属实** | `gateway.py:174` 简写 Retry 直接取 `defaults.raw("gateway.retry.retries")` 绕过核实状态；`gateway.py:224-225` 与 `resilience4j.py:192-193` 解析失败静默 `pass`。 |
| P1-4 | P1 | **属实** | `loadbalancer.py:52,98` 构造 `lb-retry`/`ribbon` 时 `backoff_ms=[]`、`jitter=False`，`rules.py:296-308` 必报 `MED` 级 `NO_BACKOFF_JITTER`。 |
| P1-5 | P1 | **属实** | `solver.py:103,107` 拆分常数 `min(500, cap//5)`、`solver.py:219` 30%/70% 分配、`solver.py:231-232` 回代覆盖 `TimeoutPolicy` 丢弃共享 `total_deadline`。 |
| P1-6 | P1 | **属实** | `resources.py:39,75` 与 `calculator.py:102-111` 对 DB+Redis 串行求和，Redis 默认按 `redis.lettuce.timeout`（60s）未在告警中标注客户端假设。 |
| P1-7 | P1 | **属实** | `calculator.py:237-238`（修复前）在 `if not sources:` 返回 `1.0`，报告表格渲染 `100%`。 |
| P1-8 | P1 | **属实** | `diff.py:212` 硬编码 `"relevant_changes": True`；README 已提及 `.dda` 临时目录但未显式注明对只读仓不可用。 |
| P2-1 | P2 | **属实** | `git log` 确认 v1.0→v1.2.0 共 7 次提交集中在 2026-12-19，`validation.md:49-59` 未标注作者自述。已遵守功能冻结并补充真实项目对账模板（见第 5 节）。 |
| P2-2 | P2 | **属实** | `.github/workflows/tests.yml`（修复前 55 行）未包含 `axios_retry.mjs` 与 `tests/integration/spring/run.ps1`；`gh run list` 确认主干最新 CI（`50490383240` @ `8a5917e`）为 `success`。 |
| P2-3 | P2 | **属实** | `git grep "1\.2\.0"` 命中 5 处清单与 `__init__.py`，无一致性校验测试。 |
| P2-4 | P2 | **属实** | 5 项全部确认：`conftest.py:1` 注释过期、9 处“设计方案”不可查引用、`graph.py:37-38` 静默跳过、`discover.py:110` 注释误判、`blindspots.py:63` 恒定行号 1。 |
| P2-5 | P2 | **属实** | `SKILL.md:3` 无负向触发，`SKILL.md:19,44` 默认写 `<repo>/.dda/report` 未提示先确认。 |
| P2-6 | P2 | **属实（逐项核实）** | ① CI 最新主干绿（`50490383240`）；② `validation.md` 外部抽样已标注作者自述；③ `npm test` 实测 3/3 通过，真实宿主 `dsh plugin add` / Claude 安装未实测；④ `gateway.httpclient.connect-timeout`（Netty `CONNECT_TIMEOUT_MILLIS=30000ms`）与 `redis.lettuce.timeout`（Lettuce `RedisURI.DEFAULT_TIMEOUT=60s`）已核实并补充出处；⑤ README 已补 POSIX 示例；⑥ `fx-basic`/`fx-healthy` 数字已实测并同步 README。 |

---

## 3. 验收对账表（第 5.2 节 & 第 5.4 节）

### 3.1 核心五项数值 + ≠7500 对账

| 指标 | 期望值 | 实测值 | 口径标注 | 锁定测试位置 |
|---|---|---|---|---|
| Feign 层调用方等待 | `5500 ms` | `5500 ms` | 墙钟上界口径 `observed_wall`（`3 × (500+1000) + 2×500`） | `tests/e2e/test_acceptance.py:29` |
| 网关返回 504 时刻 | `3000 ms` | `3000 ms` | 慢服务端对齐口径 `observed`（`response-timeout=3000ms`） | `tests/e2e/test_acceptance.py:31` |
| 网关僵尸时长 | `2500 ms` | `2500 ms` | 对齐口径 `5500 − 3000` | `tests/e2e/test_acceptance.py:33` |
| 用户总等待 | `6000 ms` | `6000 ms` | 对齐口径 `user_worst`（`2 × 3000`；墙钟上界 `7000ms`） | `tests/e2e/test_acceptance.py:35` |
| 重试放大倍数 | `6x` | `6x` | 前端 `2` × Resilience4j `3` | `tests/e2e/test_acceptance.py:37` |
| 禁止串行求和 7500ms | `≠ 7500 ms` | `6000 ms` / `7000 ms` | 嵌套模型不产生串行求和 `7500ms` | `tests/e2e/test_acceptance.py:39-40` |

### 3.2 attempts 语义归一化回归覆盖确认（第 5.4 节）

- Resilience4j `maxAttempts` 含首次（`maxAttempts=3 → N=3`）：`tests/e2e/test_acceptance.py:37`、`tests/e2e/test_golden_fixtures.py:135`
- axios-retry `retries` 不含首次（`retries=1 → N=2`，放大 `2×3=6`）：`tests/e2e/test_acceptance.py:37`、`tests/e2e/test_extractor_regressions.py:54`
- Gateway Retry `retries` 不含首次（`Retry=2 → N=3`）：`tests/e2e/test_golden_fixtures.py:88,135`
- LoadBalancer / Ribbon 同实例与换实例各 +1 后连乘（`(1+1)*(1+1)=4`）：`tests/e2e/test_golden_fixtures.py:226-249`、`tests/unit/test_p1_regressions.py:67`
- Feign `Retryer.Default` `maxAttempts` 含首次（`maxAttempts=3 → N=3`）：`tests/e2e/test_golden_fixtures.py:118,135`

---

## 4. 测试记录

| 阶段 | 命令 | 结果 | 说明 |
|---|---|---|---|
| 基线 Python | `python -m pytest -q`（`.venv`, Python 3.10.6, tree-sitter 0.26.1） | **173 passed** (6.81s) | 零失败 |
| 基线插件打包 | `npm test --cache .cache/npm`（Node v26.14.0） | **3 passed** (855ms) | 零失败 |
| 最终 Python 全量 | `python -m pytest -q` | **189 passed** (10.45s) | +16 新增测试，零失败 |
| 最终插件打包 | `npm test --cache .cache/npm` | **3 passed** (923ms) | 零失败 |
| 真实 axios oracle | `python tests/integration/request_oracle.py .dda/runtime/node_modules/axios` | **PASS** | 3 个改名匿名项目、9 项请求事实一致 |
| 真实 axios-retry 对照 | `node tests/integration/axios_retry.mjs .dda/runtime` | **PASS** | axios 1.22.0 + axios-retry 4.5.0 |
| Java 共享 Feign 集成 | `./tests/integration/shared-feign/run.ps1`（Java 17 / Maven 3.9.16） | **BUILD SUCCESS** (1/1 pass, 31.2s) | `SHARED_FEIGN_OPTIONS=[500:1400, 900:2800]` |
| Java Spring AOP 对照 | `./tests/integration/spring/run.ps1`（Java 17 / Maven 3.9.16） | **BUILD SUCCESS** (3/3 pass, 1m10s) | `RetryScopeTest` 全部通过 |
| CLI 实测 | `python scripts/dda.py --version` / `scan fx-basic` / `scan fx-healthy` / `scan fx-acceptance` | **PASS** | `--version` → `dda 1.2.0` (0)；`fx-basic` 退出码 2；`fx-healthy` 退出码 0；`fx-acceptance` 退出码 2 |

**未运行项及原因**：
- GitHub Actions 远端 CI（run `50582269756` @ `48e3f42`）已验证 **6/6 全绿**（含新接入的 `axios_retry.mjs` 与 `spring-aop`）；后续提交待推送后复查。
- Linux 原生 bash 运行与 macOS 环境：当前执行机为 Windows 11，未在原生 Linux/macOS 实测。
- 真实宿主插件安装（`dsh plugin add` / Claude 插件）：本机无 DSH/Claude 宿主安装环境，仅完成 `npm test` 真实打包搬移注册测试。

---

## 5. 未修项及原因

- **P2-1 真实外部 Spring Cloud + 前端项目对账**：当前执行环境未提供可用的真实生产 Spring Cloud + axios 业务项目，按要求**不编造对账记录**，标注为**未完成**，并提供如下对账模板供后续执行：

| 项目 | 候选链 | 报告数值（对齐 / 墙钟上界 / 僵尸 / 放大） | 配置证据 `file:line` | 人工核对是否一致 | 误报 / 漏报分类与原因 |
|---|---|---|---|---|---|
| `<项目名@commit>` | `<FE -> GW -> SVC -> RES>` | `<Obs / Obs_wall / Z / N>` | `<application.yml:L12, Client.java:L24>` | `是 / 否` | `<无 / 误报(...) / 漏报(...)>` |

- **P0-2 可选增强（手写拦截器有界一次性标志识别）**：任务书明确标为“可选增强（不做也不扣分）”，遵循功能冻结未实施；原始形态场景 `fx-acceptance-raw` 保持诚实 `UNKNOWN`。

---

## 6. 文档同步清单

- `README.md`：`--version` 预期输出、POSIX bash 示例、`fx-basic` 新口径数值（`6000–10000ms` 对齐 / `8000–10000ms` 墙钟 / `2500ms` 僵尸）、验收对账小节与四处差异、只读仓 diff 说明、CI 对照任务列表。
- `SKILL.md`：frontmatter 负向触发限定、写入被审查仓 `<repo>/.dda/report` 前确认提示及只读仓 diff 提示。
- `references/formulas.md`：双口径拆分公式与旧口径差异说明、solver 三处经验近似、A4 多资源串行求和与 Redis Lettuce 假设、`_completeness` 无数据说明、验收对账小节。
- `references/rules.md`：`UNBOUNDED_WAIT` 与 `CONNECT_READ_IMBALANCE` 的未核实默认 `POSSIBLE` 分支说明。
- `references/validation.md`：外部项目抽样标注为“作者自述，未经独立复核”。
- `scripts/dda/data/defaults.json`：补充 `gateway.httpclient.connect-timeout` 与 `redis.lettuce.timeout` 的源码类/版本出处说明。

---

## 7. 已知缺口

1. **CI 平台与质量门禁**：CI 仍未包含 macOS runner、代码覆盖率统计、lint/typecheck（本次按任务书要求不强行新增）。
2. **真实项目对账**：待选定真实 Spring Cloud + axios 业务项目按第 5 节模板执行。
3. **插件真实宿主安装**：`dsh plugin add github:...` 与 Claude 插件真实宿主安装未实测（仅验证了 `npm pack` 搬移与适配器注册）。
4. **POSIX 命令原生验证**：README 新增的 bash 命令在 Windows 11 环境编写，待 Linux/macOS 环境实跑确认。
5. **安全扫描**：本次改动全程未发现疑似密钥或硬编码凭据。

---

## 8. 终轮收口状态（v1.4.0 / schema 1.4）

以上第一轮记录保持历史原貌，后续两轮已完成全部剩余清账（与 `README.md`、`references/validation.md` 一致）：
- **真实项目全量对账与误报压降**：已完成 `cloud-hospital-ct-workbench` @ `8497400` 100% 逐条核对并入仓（`references/audits/cloud-hospital-checklist.md`）；v1.4.0 误报率由基线 49.6%（粗粒度 55.9%）压降至 **4.5%（10/222）**，前端 `UNKNOWN` 占比由 **94.7%** 降至 **32.8%（155/473）**。
- **POSIX 命令原生验证**：已在 `.github/workflows/tests.yml` 新增 `posix-readme-smoke`（Ubuntu 原生 `bash` 逐字执行 README 命令并校验退出码）。
- **宿主插件安装**：DSH 插件安装与配置树挂载已在本机 `dsh 0.3.0-rc.4`（隔离 `DSH_HOME`）完成实测；真实 LLM 会话自动触发与 Claude Code 宿主安装仍挂账并已在 `README.md` 显式标注。
- **CI 边界**：当前 CI（7 jobs，含 `posix-readme-smoke`）仍未包含 macOS runner、覆盖率门禁与独立 linter，已在 `README.md` 如实声明。
