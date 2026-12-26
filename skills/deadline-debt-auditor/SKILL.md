---
name: deadline-debt-auditor
description: 审查 Spring Cloud 与 axios 项目的超时和重试配置，运行随附 Python 引擎生成带源码证据的静态预算报告，辅助排查预算冲突、潜在重试放大和写请求重试风险。适用于相关配置审查、超时故障分析和修改前后比较；结果基于服务级候选链，需要核对运行时证据。不适用于非 Spring Cloud 技术栈、无 axios 前端且无网关/OpenFeign 配置的项目。
---

# 超时与重试配置审查

用于支持范围内的配置修改审查、504 / 超时排查及项目配置盘点。先确认目标采用 Spring Cloud、axios 等受支持组件；工具输出服务级候选依赖，不能单独证明真实请求路径、线上耗时或稳定性。

## 工作流

先定位本工具包的安装根目录（包含 `scripts/`、`references/` 和 `requirements.txt`；本文件位于 `<skill_dir>/skills/deadline-debt-auditor/SKILL.md`，即向上两级为 `<skill_dir>`），下文 `<skill_dir>` 均指该包根目录，不是被审查项目。DSH 插件会提供绝对安装路径；其他宿主按 `SKILL.md` 位置定位。

扫描前先运行无依赖环境检查脚本核验 Python 3.10+ 与 `requirements.txt`：

```bash
python <skill_dir>/scripts/check_env.py
```

若退出码为 `1`（缺少依赖或版本不匹配），在宿主授权的目录创建虚拟环境并安装依赖，后续步骤统一使用该虚拟环境的 Python（插件被发现不等于依赖已准备好）：

```bash
python -m venv <venv_dir>
<venv_python> -m pip install -r "<skill_dir>/requirements.txt"
<venv_python> "<skill_dir>/scripts/check_env.py"
```

先查看构建模块、实际 HTTP 入口和客户端类型，确定环境与部署依据。不要执行被审查项目的 JS、构建脚本或任意表达式来推断配置。

1. 运行扫描，明确业务仓库、环境与入口（省略 `--out` 时默认写入系统临时目录，不修改被审查仓库；如需写入指定路径请显式传入 `--out`）：

   ```bash
   <venv_python> <skill_dir>/scripts/dda.py scan <repo> --profile prod --out <report_dir>
   ```

   注：环境不确定时用 `--all-profiles`；本地 Nacos 等快照用 `--extra-config <文件或目录>`，支持仓库内外路径及重复指定。按目标预算讨论时加 `--slo 3000`，单位毫秒且必须大于零。

2. 先读扫描状态和输入质量，再读问题与逐跳推导。核对服务、请求入口、环境、配置来源、未解析项及路径截断。检查请求级 `endpoints` / `request_scope`、目标 `binding_status` / `binding_evidence` 和 `analysis_gaps`；不能用实例默认值代替逐请求覆盖。`partial` / `unsupported` 不表示安全；显式入口未匹配是参数错误。

   相对 URL 不直接证明生产部署目标。工具会先尝试匹配仓内唯一 Spring Cloud Gateway 路由表的具体 `Path` 谓词（排除 `/**` 等根通配）自动推断绑定，标记为 `binding_status=INFERRED`（附带网关路由证据，不触发阻断退出码 `2`）；无法自动推断时保持 `UNKNOWN`，并在报告第 7 节给出 `.dda.yml` `frontend_targets` 模板，必要时再根据真实部署配置补充（写明前端名称或目录、URL 前缀和服务名，不能自造映射使报告通过）。汇报时须把显式映射（`RESOLVED`）、网关路由表推断（`INFERRED`）与未匹配（`UNKNOWN`）分开说清。Vite 开发代理只在显式 `--frontend-mode development` 等对应上下文使用，不代替生产证据。

3. 查看目标候选链或客户端证据，保持扫描上下文一致：

   ```bash
   <venv_python> <skill_dir>/scripts/dda.py explain <repo> --profile prod --chain <chain_id>
   <venv_python> <skill_dir>/scripts/dda.py explain <repo> --profile prod --edge <ClientName>
   ```

   扫描使用了 `--frontend-mode`、`--entry`、`--extra-config` 或 `--config` 时，explain 同样传入。

4. 对照源码核查关键入口、写请求和重试条件，沿预算建议所依赖的关系检查上下文。共享 Feign 应绑定到实际使用方，配置类、实例默认值和注册声明不能单独证明真实业务路径。区分引擎自动检出与人工补查；发现漏边或策略未识别时明确指出，不能把人工发现算作引擎已覆盖。

   汇报受影响候选链、配置事实、模型耗时、最多尝试次数及条件、剩余工作估算与 `file:line`。给出需要核对的业务证据和联动修改建议。用户只要求审查时交付建议；已授权修改时按授权范围推进，避免重复要求笼统确认。

5. 修改前保留 Git 基线，修改后复核（`diff` 仅在系统临时目录展开基线，不写入目标仓库，支持只读仓库）：

   ```bash
   <venv_python> <skill_dir>/scripts/dda.py diff <repo> --base <修改前的Git引用> --all-profiles --out <report_dir>
   ```

   读取 `diff.md` / `diff.json` 的逐环境结果；`--base HEAD` 适用于尚未提交的修改。Diff 的 SLO 门禁阻断新增或恶化的确定超限；`analysis_regressions` 和 `possible_slo_breaches` 表示需要补证据，不能把解析退化当成已证实故障。既有未恶化超限仍需说明。仓库外快照是共享覆盖，不能声称完成历史快照比较。基线与工作区统一放行仓内符号链接、跳过指向仓外的链接，并在报告中记录跳过项（`SKIPPED_SYMLINK`）且标为分析不完整。

scan / explain / diff 均只读业务源码和配置；省略 `--out` 时报告默认写入系统临时目录，显式传入 `--out` 时写入指定目录。

## 结果表达

- `complete` 只表示已完成受支持输入的静态扫描；`partial` 表示未解析、盲区、降级或截断；`unsupported` 表示没有有效审查范围。后两种状态至少返回 1。
- 将显式配置、已记录默认值、未核实默认值和推断关联分开表述。`DEFINITE` 仍以模型和输入为前提；`POSSIBLE` 应写为可能触发。
- `gate_eligible=false` 的结论缺少风险阻断依据；未知关联或动态策略不能生成确定数值告警。独立成立的配置事实仍需报告，不能因为全仓 `partial` 就全部忽略。
- UNKNOWN 时长使用 `[0, ∞]`，动态未知次数使用 `[1, ∞]`；显式无上限与无法确定上限是不同事实。列出影响当前结论的未解析项，不能把未知当作零。
- 字段已知比例不是业务覆盖率或预测准确率。服务级候选链、兄弟调用、默认本地耗时与资源访问次数均需核对。
- 请求头或参数中的 `Idempotency-Key` 等只是方法级候选线索，不能证明服务端去重；普通追踪 ID 更不能作为保证。写请求重试需核查唯一约束、去重持久性及并发行为。
- axios-retry 默认共享生命周期 timeout，`shouldResetTimeout=true` 才按重置预算处理；次数乘积是潜在配置放大，不保证实际全部执行。默认 5xx 分支仅重试幂等方法，但符合条件的网络错误也可能重试 POST，不能仅凭默认幂等方法列表排除写操作风险。
- Resilience4j 只有实例配置不代表调用启用；独立注解方法是不同候选作用域，不能将它们乘成嵌套重试。AOP 自调用、跨类嵌套与动态装饰器保留运行时核查。
- 有界循环或一次重调包装只在已证明的调用上下文生效，保留错误条件。`[1,N]` 表示最多 N 次；普通批次、地址故障转移和任意 `await fn(300)` 不能自动当成失败重试或 300ms 退避。无法证明次数/等待时保留未知。
- “剩余工作”估算以取消未传播为前提。RestTemplate、WebClient、Java DSL 路由、远程配置等盲区应明确交代。
- 求解结果 `CANDIDATE` 是经过同模型回代的候选预算；`INFEASIBLE` 表示当前约束不满足；`INSUFFICIENT_EVIDENCE` 表示关联或作用域等证据不足，不提供精确参数。`runtime_verified=false`，不能宣称可用性或 SLO 已在线上验证。

## 修改建议

优先减少重复重试，再配平外层等待与内层整体预算，预留开销。默认不为原本关闭重试的调用增加重试；保留一层、有限次数、退避与抖动通常有助于控制负载，但策略仍取决于业务幂等、错误类型和容量。长任务、流式请求与离线处理要单独核对。

明确配置超时和单位；MyBatis `default-statement-timeout` 使用秒。调整任一内层等待或重试前，核对所有相关上游预算，并用实际延迟分布、负载和取消行为验证建议。

## 退出码与参考

`0` 为受支持范围扫描完整且未触发相应风险门禁；`1` 为警告或扫描不完整；`2` 为有阻断依据的风险达阈值，或 Diff 新增 / 恶化的确定 SLO 超限；`3` 为参数、路径或执行错误。`--fail-on none` 不消除扫描不完整的警告。

- [模型、区间与假设](../../references/formulas.md)
- [规则与配置示例](../../references/rules.md)
- [默认值及核实状态](../../references/defaults.md)
- [通用验收矩阵与真实执行对照](../../references/validation.md)
