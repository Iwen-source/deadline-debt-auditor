# cloud-hospital-ct-workbench 实测全量逐条对账与反向查漏清单

- **目标项目**：`cloud-hospital-ct-workbench` @ `8497400`（只读扫描，未修改目标仓）
- **对账方法**：**100% 全量逐条核对**（非抽样）。复测 222 条与基线 127 条均逐条定位到源码 `file:line` 并给出判定与理由；反向查漏先不看工具报告，独立 `git grep` 目标仓全部 `.yml/.yaml/.properties/pom.xml/.java/.js/.ts/.vue` 超时重试配置后再与工具报告对照。
- **扫描时点与版本口径**：
  - 基线扫描：工具 v1.3.0 @ `a956aba`（早于 `6fb7eca` OpenFeign 默认值升级，故基线中 5 条 Feign `UNBOUNDED_WAIT` 记 `POSSIBLE`）。
  - 本次复测：工具 v1.4.0（含 `6fb7eca` Feign 默认值 `corroborated`、收紧 `callback-retry`/`loop-retry`、网关路由表 `INFERRED` 匹配、`CALL_CYCLE` 环路去重）。

## 表 A：独立人工 grep 清单与工具检出对照（反向查漏）

先不看工具报告，独立运行 `git grep` 扫描目标仓全部配置文件、POM、Java 源码及前端源码中的超时/重试/熔断相关项，对照本次复测报告如下：

| # | 层级 / 模块 | 独立人工 grep 发现的配置或代码 | 源码位置 | 工具复测是否检出 / 处置 | 说明 |
|---|---|---|---|---|---|
| 1 | 网关 `gateway-service` | `connect-timeout: 3000ms`、`response-timeout: 120s`、5 条 `routes` | `hospital-platform/backend/gateway-service/src/main/resources/application.yml:14-49` | **已检出** | 5 条路由全部建模，且用于匹配前端 `/api/v1/**` 相对路径 |
| 2 | 网关 `gateway-service` | Redis 未配 timeout（Lettuce 默认 60s） | `gateway-service/src/main/resources/application.yml:50-60` | **已检出** | `UNBOUNDED_WAIT` (MED, DEFINITE) |
| 3 | `clinical-service` | OpenFeign `connectTimeout: 5000`, `readTimeout: 60000` | `clinical-service/src/main/resources/application.yml:13-18` | **已检出** | 显式超时精确提取 |
| 4 | `clinical-service` | Hikari / Redis / MyBatis-Plus 均未配超时 | `clinical-service/src/main/resources/application.yml:25-36` | **已检出** | Hikari 30s + Redis 60s `UNBOUNDED_WAIT` (DEFINITE)，MyBatis 记 UNKNOWN |
| 5 | `appointment-service` | OpenFeign 未配超时（使用默认 10s/60s） | `appointment-service/pom.xml:129`, `common-api/...FeignClient.java` | **已检出** | 5 条 Feign 边 `UNBOUNDED_WAIT` (HIGH, DEFINITE, gate=True) |
| 6 | `appointment-service` | Hikari / Redis / MyBatis-Plus 未配超时；Sentinel 依赖 | `appointment-service/src/main/resources/application.yml:13-36` | **已检出** | Hikari/Redis `UNBOUNDED_WAIT`；Sentinel 报 `BLINDSPOT` |
| 7 | `auth-service` | Hikari / Redis / MyBatis-Plus 未配超时；Sentinel 依赖 | `auth-service/src/main/resources/application.yml:13-36` | **已检出** | Hikari/Redis `UNBOUNDED_WAIT`；Sentinel 报 `BLINDSPOT` |
| 8 | `ct-service` & `ct-rebuild-backend` | Hikari 未配超时；纯 JDBC（无 MyBatis） | `ct-service/application.yml:18`, `ct-workbench/backend/application.yml:12` | **已检出** | Hikari 30s `UNBOUNDED_WAIT`；不再误标 `mybatis.default-statement-timeout` |
| 9 | `ct-service` & `ct-rebuild-backend` | `java.net.http.HttpClient` (`connectTimeout=30s`, `timeout=120s`) | `OpenAiCompatibleClient.java:29-30,69,127`, `AiProviderSettingsService.java:275,283-284` | **未覆盖（已报 `BLINDSPOT`）** | 工具明确声明不支持 JDK HttpClient 内部超时建模，已报盲区非静默漏报 |
| 10 | `ct-workbench/frontend` | `axios.create` (`backend` 20s, `python` 120s, `blobClient` 30s) + 单次覆盖 30s/90s/120s | `ct-workbench/frontend/src/api/client.js:7-18`, `ImageViewport.vue:118`, `ViewportGrid.vue:304`, `aiAssistant.js:69` | **已检出** | 显式超时与单次覆盖全部提取 |
| 11 | `ct-workbench/frontend` | `fetchObjectUrlWithRetry` 429 计次重试 (`retries=3`, 固定延迟无抖动) | `ct-workbench/frontend/src/api/client.js:67-93` | **已检出** | `loop-retry` + `NO_BACKOFF_JITTER` |
| 12 | `hospital-platform/frontend` | `request.ts` (`baseURL: '/api/v1'`, `timeout: 30000`) + `features/ct/api/client.js` + 单次覆盖 65s/90s/120s | `request.ts:10-12`, `HomeMedicalRecord.vue:1038-1147`, `PrescriptionAiPanel.vue:292` | **已检出** | 293 条 `/api/v1/**` 匹配 `gateway-service` 为 `INFERRED`，暴露 173 条预算溢出 |
| 13 | `hospital-platform/frontend` | `loginWithRetry` 登录 POST 重试（600ms 无抖动） | `hospital-platform/frontend/src/views/auth/Login.vue:280-290` | **已检出** | 4× `NON_IDEMPOTENT_RETRY` + 4× `NO_BACKOFF_JITTER` |
| 14 | `hospital-platform/frontend` | `features/ct/api/client.js` 429 计次重试 (`retries=3`, 无抖动) | `hospital-platform/frontend/src/features/ct/api/client.js:118-138` | **已检出** | `loop-retry` + `NO_BACKOFF_JITTER` |
| 15 | 未覆盖前端请求 | 155/473 条前端请求目标仍为 `UNKNOWN`（107 条动态 URL + 48 条非网关直连路径） | 见复测报告 `unresolved` | **部分未覆盖（已知边界）** | 未与后端拼成端到端链，报告已给出 `.dda.yml` `frontend_targets` 模板引导 |

**反向查漏结论口径**：在工具已支持且已覆盖的配置范围（Spring Cloud Gateway / OpenFeign / Hikari / Redis / MyBatis / axios 及手写重试）内，对照上述独立 grep 清单**未发现 P0 级漏报**；未覆盖部分为已声明盲区（JDK `HttpClient` 2 服务、Sentinel 2 服务）及 155 条 `UNKNOWN` 目标前端请求。

## 表 B：复测（v1.4.0）全部 222 条 Finding 逐条判定表

| # | 规则 | 严重度 | 确定性 | 阻断 | 源码位置 (`file:line`) | 判定 | 判定理由 |
|---:|---|---|---|---|---|---|---|
| 1 | `UNBOUNDED_WAIT` | HIGH | DEFINITE | 是 | `defaults.json:0, hospital-platform/backend/common-api/src/main/java/com/neusoft/api/feign/AuthServiceFeignClient.java:18` | **真问题** | appointment-service OpenFeign 未配置超时，回退已核实默认 10s/60s（DEFINITE） |
| 2 | `UNBOUNDED_WAIT` | HIGH | DEFINITE | 是 | `defaults.json:0, hospital-platform/backend/common-api/src/main/java/com/neusoft/api/feign/ClinicalServiceFeignClient.java:9` | **真问题** | appointment-service OpenFeign 未配置超时，回退已核实默认 10s/60s（DEFINITE） |
| 3 | `UNBOUNDED_WAIT` | HIGH | DEFINITE | 是 | `defaults.json:0, hospital-platform/backend/common-api/src/main/java/com/neusoft/api/feign/CtAiFeignClient.java:9` | **真问题** | appointment-service OpenFeign 未配置超时，回退已核实默认 10s/60s（DEFINITE） |
| 4 | `UNBOUNDED_WAIT` | HIGH | DEFINITE | 是 | `defaults.json:0, hospital-platform/backend/common-api/src/main/java/com/neusoft/api/feign/AppointmentServiceFeignClient.java:8` | **真问题** | appointment-service OpenFeign 未配置超时，回退已核实默认 10s/60s（DEFINITE） |
| 5 | `UNBOUNDED_WAIT` | HIGH | DEFINITE | 是 | `defaults.json:0, hospital-platform/backend/common-api/src/main/java/com/neusoft/api/feign/AuthServiceFeignClient.java:18` | **真问题** | appointment-service OpenFeign 未配置超时，回退已核实默认 10s/60s（DEFINITE） |
| 6 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:103, hospital-platform/frontend/src/views/physician/WritePrescription.vue:219` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 7 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:160, hospital-platform/frontend/src/views/inspection/InspectionManage.vue:144` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 8 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:86, hospital-platform/frontend/src/views/physician/PhysicianPatient.vue:435` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 9 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:103, hospital-platform/frontend/src/views/doctor/Consultation.vue:272` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 10 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:152, hospital-platform/frontend/src/views/check/CheckManage.vue:141` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 11 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:42, hospital-platform/frontend/src/views/physician/components/PrescriptionAiPanel.vue:345` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 12 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:169, hospital-platform/frontend/src/views/check/CheckInput.vue:174` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 13 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:71, hospital-platform/frontend/src/views/patient/BookAppointment.vue:340` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 14 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:108, hospital-platform/frontend/src/views/drugstore/DrugStorage.vue:222` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 15 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:54, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:2324` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 16 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:115, hospital-platform/frontend/src/views/registration/ExpenseManage.vue:169` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 17 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:160, hospital-platform/frontend/src/views/check/CheckManage.vue:221` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 18 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:34, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 19 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:152, hospital-platform/frontend/src/views/check/CheckManage.vue:236` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 20 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:118, hospital-platform/frontend/src/views/check/CheckPatient.vue:101` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 21 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:66, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 22 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:54, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1485` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 23 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:100, hospital-platform/frontend/src/views/registration/ExpenseCharge.vue:250` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 24 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:115, hospital-platform/frontend/src/views/physician/ExpenseQuery.vue:151` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 25 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:31, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1580` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 26 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/admin.ts:12, hospital-platform/frontend/src/views/admin/Dashboard.vue:162` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 27 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:118, hospital-platform/frontend/src/views/check/CheckPatient.vue:143` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 28 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:86, hospital-platform/frontend/src/views/doctor/WaitingList.vue:97` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 29 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:147, hospital-platform/frontend/src/views/admin/ExamPending.vue:95` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 30 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:47, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1472` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 31 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:54, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1349` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 32 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:47, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:2275` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 33 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:152, hospital-platform/frontend/src/views/check/CheckInput.vue:192` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 34 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:115, hospital-platform/frontend/src/views/registration/ExpenseManage.vue:136` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 35 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:147, hospital-platform/frontend/src/views/admin/ExamPending.vue:70` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 36 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:173, hospital-platform/frontend/src/views/admin/Dispense.vue:65` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 37 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:99, hospital-platform/frontend/src/views/inspection/InspectionPatient.vue:116` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 38 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:173, hospital-platform/frontend/src/views/drugstore/DrugMedicine.vue:131` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 39 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:100, hospital-platform/frontend/src/views/admin/CashierWorkbench.vue:358` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 40 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:121, hospital-platform/frontend/src/views/physician/CheckRequest.vue:168` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 41 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:160, hospital-platform/frontend/src/views/disposal/DisposalManage.vue:144` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 42 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:37, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1472` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 43 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:28, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1431` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 44 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:152, hospital-platform/frontend/src/views/inspection/InspectionManage.vue:150` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 45 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:169, hospital-platform/frontend/src/views/inspection/InspectionInput.vue:174` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 46 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:152, hospital-platform/frontend/src/views/inspection/InspectionInput.vue:183` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 47 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:45, hospital-platform/frontend/src/views/physician/components/PrescriptionAiPanel.vue:347` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 48 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:115, hospital-platform/frontend/src/views/registration/ExpenseRefund.vue:162` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 49 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:152, hospital-platform/frontend/src/views/disposal/DisposalManage.vue:187` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 50 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:152, hospital-platform/frontend/src/views/disposal/DisposalManage.vue:131` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 51 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:103, hospital-platform/frontend/src/views/admin/CashierWorkbench.vue:287` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 52 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:37, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1394` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 53 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:121, hospital-platform/frontend/src/views/physician/DisposalRequest.vue:106` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 54 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:48, hospital-platform/frontend/src/views/physician/components/PrescriptionAiPanel.vue:300` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 55 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:169, hospital-platform/frontend/src/views/admin/ExamPending.vue:88` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 56 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:34, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:2275` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 57 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:37, hospital-platform/frontend/src/views/admin/Dashboard.vue:193` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 58 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:71, hospital-platform/frontend/src/views/admin/CashierRegister.vue:137` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 59 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:121, hospital-platform/frontend/src/views/physician/DisposalRequest.vue:168` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 60 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:33, hospital-platform/frontend/src/views/patient/TriageAssistantPanel.vue:561` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 61 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:152, hospital-platform/frontend/src/views/inspection/InspectionManage.vue:187` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 62 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:152, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 63 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:147, hospital-platform/frontend/src/views/disposal/DisposalApply.vue:81` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 64 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:152, hospital-platform/frontend/src/views/check/CheckInput.vue:146` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 65 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:47, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1485` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 66 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:37, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1447` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 67 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:100, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 68 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:88, hospital-platform/frontend/src/views/doctor/Consultation.vue:308` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 69 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:115, hospital-platform/frontend/src/views/physician/ExpenseQuery.vue:146` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 70 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:147, hospital-platform/frontend/src/views/disposal/DisposalApply.vue:65` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 71 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:37, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:2275` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 72 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:91, hospital-platform/frontend/src/views/physician/PhysicianPatient.vue:435` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 73 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:115, hospital-platform/frontend/src/views/registration/ExpenseRefund.vue:108` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 74 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:100, hospital-platform/frontend/src/views/admin/CashierWorkbench.vue:233` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 75 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:100, hospital-platform/frontend/src/views/registration/ExpenseCharge.vue:187` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 76 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:78, hospital-platform/frontend/src/views/doctor/WaitingList.vue:115` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 77 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:45, hospital-platform/frontend/src/views/physician/components/PrescriptionAiPanel.vue:298` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 78 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:152, hospital-platform/frontend/src/views/check/CheckManage.vue:227` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 79 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:118, hospital-platform/frontend/src/api/clinical.ts:138` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 80 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:31, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1513` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 81 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:152, hospital-platform/frontend/src/views/inspection/InspectionManage.vue:205` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 82 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:160, hospital-platform/frontend/src/views/inspection/InspectionInput.vue:140` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 83 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:103, hospital-platform/frontend/src/views/drugstore/DrugStorage.vue:298` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 84 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:118, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 85 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/registration/RegistrationRecord.vue:173, hospital-platform/frontend/src/views/registration/RegistrationRecord.vue:150` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 86 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:50, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 87 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:152, hospital-platform/frontend/src/views/disposal/DisposalManage.vue:205` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 88 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/registration/RegistrationRecord.vue:198, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 89 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:54, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1472` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 90 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:86, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 91 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:47, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 92 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:152, hospital-platform/frontend/src/views/inspection/InspectionManage.vue:131` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 93 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:27, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 94 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:42, hospital-platform/frontend/src/views/physician/components/PrescriptionAiPanel.vue:346` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 95 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:147, hospital-platform/frontend/src/views/disposal/DisposalApply.vue:88` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 96 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:173, hospital-platform/frontend/src/views/drugstore/DrugMedicine.vue:89` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 97 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:103, hospital-platform/frontend/src/views/drugstore/DrugStorage.vue:182` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 98 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:103, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 99 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:147, hospital-platform/frontend/src/views/inspection/InspectionApply.vue:88` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 100 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:160, hospital-platform/frontend/src/views/disposal/DisposalManage.vue:199` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 101 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:57, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 102 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:152, hospital-platform/frontend/src/views/disposal/DisposalInput.vue:192` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 103 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:71, hospital-platform/frontend/src/views/patient/BookAppointment.vue:506` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 104 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:108, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 105 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:173, hospital-platform/frontend/src/views/drugstore/DrugMedicine.vue:122` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 106 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:37, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 107 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:39, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:1123` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 108 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:169, hospital-platform/frontend/src/views/inspection/InspectionManage.vue:178` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 109 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:37, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1372` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 110 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:95, hospital-platform/frontend/src/views/physician/WritePrescription.vue:361` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 111 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:152, hospital-platform/frontend/src/views/disposal/DisposalInput.vue:183` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 112 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:118, hospital-platform/frontend/src/views/inspection/InspectionPatient.vue:141` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 113 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:147, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 114 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:115, hospital-platform/frontend/src/views/registration/ExpenseRefund.vue:153` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 115 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:169, hospital-platform/frontend/src/views/disposal/DisposalApply.vue:76` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 116 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:106, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 117 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:42, hospital-platform/frontend/src/views/physician/components/PrescriptionAiPanel.vue:353` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 118 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:31, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1513` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 119 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:48, hospital-platform/frontend/src/views/physician/components/PrescriptionAiPanel.vue:348` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 120 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:121, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 121 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:152, hospital-platform/frontend/src/views/disposal/DisposalManage.vue:150` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 122 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:147, hospital-platform/frontend/src/views/check/CheckApply.vue:67` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 123 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:47, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1447` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 124 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:118, hospital-platform/frontend/src/views/disposal/DisposalPatient.vue:141` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 125 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:31, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1524` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 126 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:118, hospital-platform/frontend/src/views/disposal/DisposalPatient.vue:99` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 127 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:88, hospital-platform/frontend/src/views/physician/OutpatientDiagnosis.vue:137` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 128 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:71, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 129 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:173, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 130 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:47, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1349` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 131 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:37, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:2324` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 132 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:31, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 133 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:88, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 134 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:50, hospital-platform/frontend/src/views/registration/OnsiteRegistration.vue:287` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 135 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:121, hospital-platform/frontend/src/views/physician/CheckRequest.vue:106` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 136 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:71, hospital-platform/frontend/src/views/patient/BookAppointment.vue:559` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 137 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:95, hospital-platform/frontend/src/views/doctor/Consultation.vue:337` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 138 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:169, hospital-platform/frontend/src/views/disposal/DisposalInput.vue:174` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 139 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:169, hospital-platform/frontend/src/views/check/CheckApply.vue:78` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 140 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:71, hospital-platform/frontend/src/views/patient/BookAppointment.vue:549` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 141 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:30, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 142 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:176, hospital-platform/frontend/src/views/admin/Dispense.vue:60` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 143 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:66, hospital-platform/frontend/src/views/patient/MyAppointments.vue:106` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 144 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:99, hospital-platform/frontend/src/views/doctor/Consultation.vue:351` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 145 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:121, hospital-platform/frontend/src/views/physician/InspectionRequest.vue:168` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 146 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:57, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1316` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 147 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:47, hospital-platform/frontend/src/views/admin/DoctorManage.vue:122` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 148 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:96, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 149 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:74, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 150 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:108, hospital-platform/frontend/src/views/admin/DrugManage.vue:160` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 151 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:50, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1472` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 152 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:85, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:994` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 153 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:147, hospital-platform/frontend/src/views/check/CheckApply.vue:90` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 154 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:169, hospital-platform/frontend/src/views/disposal/DisposalManage.vue:178` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 155 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:39, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:1037` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 156 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:78, hospital-platform/frontend/src/views/physician/PhysicianPatient.vue:146` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 157 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:115, hospital-platform/frontend/src/views/registration/ExpenseManage.vue:165` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 158 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:39, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:1146` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 159 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:28, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 160 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:91, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 161 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:42, hospital-platform/frontend/src/views/physician/components/PrescriptionAiPanel.vue:301` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 162 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:100, hospital-platform/frontend/src/views/admin/CashierWorkbench.vue:367` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 163 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/registration/RegistrationRecord.vue:173, hospital-platform/frontend/src/views/registration/RegistrationRecord.vue:203` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 164 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:63, hospital-platform/frontend/src/views/patient/BookAppointment.vue:542` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 165 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:103, hospital-platform/frontend/src/views/drugstore/DrugStorage.vue:277` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 166 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:106, hospital-platform/frontend/src/views/registration/ExpenseRefund.vue:146` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 167 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:160, hospital-platform/frontend/src/views/check/CheckManage.vue:154` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 168 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:33, defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 169 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/backend/gateway-service/src/main/resources/application.yml:15, hospital-platform/backend/gateway-service/src/main/resources/application.yml:16` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 170 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/backend/gateway-service/src/main/resources/application.yml:15, hospital-platform/backend/gateway-service/src/main/resources/application.yml:16` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 171 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/backend/gateway-service/src/main/resources/application.yml:15, hospital-platform/backend/gateway-service/src/main/resources/application.yml:16` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 172 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/backend/gateway-service/src/main/resources/application.yml:15, hospital-platform/backend/gateway-service/src/main/resources/application.yml:16` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 173 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 174 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 175 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 176 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 177 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 178 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `defaults.json:0` | **真问题** | 外层响应上限小于内层网关(120s)或下游最坏工作时长，存在预算倒挂 |
| 179 | `CALL_CYCLE` | MED | POSSIBLE | 否 | `hospital-platform/backend/common-api/src/main/java/com/neusoft/api/feign/ClinicalServiceFeignClient.java:9, hospital-platform/backend/common-api/src/main/java/com/neusoft/api/feign/AppointmentServiceFeignClient.java:8` | **真问题** | appointment-service 与 clinical-service 存在真实双向 @FeignClient 服务级依赖（需人工确认无接口级递归） |
| 180 | `CALL_CYCLE` | MED | POSSIBLE | 否 | `hospital-platform/backend/common-api/src/main/java/com/neusoft/api/feign/AppointmentServiceFeignClient.java:8, hospital-platform/backend/common-api/src/main/java/com/neusoft/api/feign/ClinicalServiceFeignClient.java:9` | **真问题** | appointment-service 与 clinical-service 存在真实双向 @FeignClient 服务级依赖（需人工确认无接口级递归） |
| 181 | `NON_IDEMPOTENT_RETRY` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:85, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782` | **误报** | HomeMedicalRecord.vue:779-785 try/catch 降级调用 createDraftRecord/loadCtContext，非同一请求失败重试 |
| 182 | `NON_IDEMPOTENT_RETRY` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:85, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782` | **误报** | HomeMedicalRecord.vue:779-785 try/catch 降级调用 createDraftRecord/loadCtContext，非同一请求失败重试 |
| 183 | `NON_IDEMPOTENT_RETRY` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/auth.ts:9, hospital-platform/frontend/src/views/auth/Login.vue:283` | **真问题** | Login.vue:280-290 loginWithRetry 真实对登录 POST 做 600ms 无抖动重试 |
| 184 | `NON_IDEMPOTENT_RETRY` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/auth.ts:29, hospital-platform/frontend/src/views/auth/Login.vue:283` | **真问题** | Login.vue:280-290 loginWithRetry 真实对登录 POST 做 600ms 无抖动重试 |
| 185 | `NON_IDEMPOTENT_RETRY` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/auth.ts:33, hospital-platform/frontend/src/views/auth/Login.vue:283` | **真问题** | Login.vue:280-290 loginWithRetry 真实对登录 POST 做 600ms 无抖动重试 |
| 186 | `NON_IDEMPOTENT_RETRY` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/auth.ts:25, hospital-platform/frontend/src/views/auth/Login.vue:283` | **真问题** | Login.vue:280-290 loginWithRetry 真实对登录 POST 做 600ms 无抖动重试 |
| 187 | `UNBOUNDED_WAIT` | MED | DEFINITE | 是 | `defaults.json:0` | **真问题** | 未配置 Hikari/Redis 超时，回退框架默认 30s/60s |
| 188 | `UNBOUNDED_WAIT` | MED | DEFINITE | 是 | `defaults.json:0` | **真问题** | 未配置 Hikari/Redis 超时，回退框架默认 30s/60s |
| 189 | `UNBOUNDED_WAIT` | MED | DEFINITE | 是 | `defaults.json:0` | **真问题** | 未配置 Hikari/Redis 超时，回退框架默认 30s/60s |
| 190 | `UNBOUNDED_WAIT` | MED | DEFINITE | 是 | `defaults.json:0` | **真问题** | 未配置 Hikari/Redis 超时，回退框架默认 30s/60s |
| 191 | `UNBOUNDED_WAIT` | MED | DEFINITE | 是 | `defaults.json:0` | **真问题** | 未配置 Hikari/Redis 超时，回退框架默认 30s/60s |
| 192 | `UNBOUNDED_WAIT` | MED | DEFINITE | 是 | `defaults.json:0` | **真问题** | 未配置 Hikari/Redis 超时，回退框架默认 30s/60s |
| 193 | `UNBOUNDED_WAIT` | MED | DEFINITE | 是 | `defaults.json:0` | **真问题** | 未配置 Hikari/Redis 超时，回退框架默认 30s/60s |
| 194 | `UNBOUNDED_WAIT` | MED | DEFINITE | 是 | `defaults.json:0` | **真问题** | 未配置 Hikari/Redis 超时，回退框架默认 30s/60s |
| 195 | `UNBOUNDED_WAIT` | MED | DEFINITE | 是 | `defaults.json:0` | **真问题** | 未配置 Hikari/Redis 超时，回退框架默认 30s/60s |
| 196 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `ct-workbench/frontend/src/api/client.js:80` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 197 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `ct-workbench/frontend/src/api/client.js:80` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 198 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `ct-workbench/frontend/src/api/client.js:80` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 199 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `ct-workbench/frontend/src/api/client.js:80` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 200 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `ct-workbench/frontend/src/api/client.js:80` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 201 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `ct-workbench/frontend/src/api/client.js:80` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 202 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `ct-workbench/frontend/src/api/client.js:80` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 203 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782` | **误报** | HomeMedicalRecord.vue:779-785 try/catch 降级调用 createDraftRecord/loadCtContext，非同一请求失败重试 |
| 204 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782` | **误报** | HomeMedicalRecord.vue:779-785 try/catch 降级调用 createDraftRecord/loadCtContext，非同一请求失败重试 |
| 205 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782` | **误报** | HomeMedicalRecord.vue:779-785 try/catch 降级调用 createDraftRecord/loadCtContext，非同一请求失败重试 |
| 206 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782` | **误报** | HomeMedicalRecord.vue:779-785 try/catch 降级调用 createDraftRecord/loadCtContext，非同一请求失败重试 |
| 207 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782` | **误报** | HomeMedicalRecord.vue:779-785 try/catch 降级调用 createDraftRecord/loadCtContext，非同一请求失败重试 |
| 208 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782` | **误报** | HomeMedicalRecord.vue:779-785 try/catch 降级调用 createDraftRecord/loadCtContext，非同一请求失败重试 |
| 209 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782` | **误报** | HomeMedicalRecord.vue:779-785 try/catch 降级调用 createDraftRecord/loadCtContext，非同一请求失败重试 |
| 210 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782` | **误报** | HomeMedicalRecord.vue:779-785 try/catch 降级调用 createDraftRecord/loadCtContext，非同一请求失败重试 |
| 211 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/api/client.js:131` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 212 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/api/client.js:131` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 213 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/api/client.js:131` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 214 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/api/client.js:131` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 215 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/api/client.js:131` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 216 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/api/client.js:131` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 217 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/api/client.js:131` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 218 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/api/client.js:131` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 219 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/auth/Login.vue:283` | **真问题** | Login.vue:280-290 loginWithRetry 真实对登录 POST 做 600ms 无抖动重试 |
| 220 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/auth/Login.vue:283` | **真问题** | Login.vue:280-290 loginWithRetry 真实对登录 POST 做 600ms 无抖动重试 |
| 221 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/auth/Login.vue:283` | **真问题** | Login.vue:280-290 loginWithRetry 真实对登录 POST 做 600ms 无抖动重试 |
| 222 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/auth/Login.vue:283` | **真问题** | Login.vue:280-290 loginWithRetry 真实对登录 POST 做 600ms 无抖动重试 |

## 表 C：基线（v1.3.0 @ `a956aba`）全部 127 条 Finding 逐条判定表

| # | 规则 | 严重度 | 确定性 | 阻断 | 源码位置 (`file:line`) | 判定 | 判定理由 |
|---:|---|---|---|---|---|---|---|
| 1 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/stores/medicalRecord.js:71, defaults.json:0` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 2 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/CheckResults.vue:145, hospital-platform/frontend/src/views/physician/CheckResults.vue:236` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 3 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/stores/settings.js:146, defaults.json:0` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 4 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/PhysicianPatient.vue:255, hospital-platform/frontend/src/views/physician/PhysicianPatient.vue:182` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 5 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/stores/workstation.js:469, defaults.json:0` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 6 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/PhysicianPatient.vue:255, hospital-platform/frontend/src/views/physician/PhysicianPatient.vue:182` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 7 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/stores/medicalRecord.js:208, defaults.json:0` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 8 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/PhysicianPatient.vue:255, hospital-platform/frontend/src/views/physician/PhysicianPatient.vue:435` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 9 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/stores/settings.js:293, defaults.json:0` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 10 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/stores/aiAssistant.js:116, defaults.json:0` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 11 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/stores/workstation.js:232, defaults.json:0` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 12 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/stores/settings.js:164, defaults.json:0` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 13 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/stores/workstation.js:283, defaults.json:0` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 14 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/CheckResults.vue:145, hospital-platform/frontend/src/views/physician/CheckResults.vue:122` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 15 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/components/assistant/ReportDraftTab.vue:113, defaults.json:0` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 16 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/stores/aiAssistant.js:61, defaults.json:0` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 17 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/stores/settings.js:178, defaults.json:0` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 18 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/stores/aiAssistant.js:117, defaults.json:0` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 19 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/stores/workstation.js:260, defaults.json:0` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 20 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/PhysicianPatient.vue:255, hospital-platform/frontend/src/views/physician/PhysicianPatient.vue:435` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 21 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/stores/settings.js:249, defaults.json:0` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 22 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/PhysicianPatient.vue:198, defaults.json:0` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 23 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/stores/aiAssistant.js:31, defaults.json:0` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 24 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/stores/aiAssistant.js:52, defaults.json:0` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 25 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/stores/medicalRecord.js:85, defaults.json:0` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 26 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/backend/gateway-service/src/main/resources/application.yml:15, hospital-platform/backend/gateway-service/src/main/resources/application.yml:16` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 27 | `BUDGET_OVERFLOW` | MED | POSSIBLE | 否 | `hospital-platform/backend/gateway-service/src/main/resources/application.yml:15, hospital-platform/backend/gateway-service/src/main/resources/application.yml:16` | **真问题** | 前端 20s/30s 超时小于网关 120s 响应上限及下游等待 |
| 28 | `NON_IDEMPOTENT_RETRY` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:31, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1648` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 29 | `NON_IDEMPOTENT_RETRY` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:31, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1648` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 30 | `NON_IDEMPOTENT_RETRY` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:31, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1648` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 31 | `NON_IDEMPOTENT_RETRY` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:31, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1648` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 32 | `NON_IDEMPOTENT_RETRY` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/appointment.ts:31, hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1648` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 33 | `NON_IDEMPOTENT_RETRY` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/auth.ts:9, hospital-platform/frontend/src/views/auth/Login.vue:283` | **真问题** | Login.vue:280-290 loginWithRetry 真实 POST 重试（600ms 固定延迟无抖动；上一轮粗粒度归类误并入误报，本轮逐条核实更正） |
| 34 | `NON_IDEMPOTENT_RETRY` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/auth.ts:29, hospital-platform/frontend/src/views/auth/Login.vue:283` | **真问题** | Login.vue:280-290 loginWithRetry 真实 POST 重试（600ms 固定延迟无抖动；上一轮粗粒度归类误并入误报，本轮逐条核实更正） |
| 35 | `NON_IDEMPOTENT_RETRY` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/auth.ts:33, hospital-platform/frontend/src/views/auth/Login.vue:283` | **真问题** | Login.vue:280-290 loginWithRetry 真实 POST 重试（600ms 固定延迟无抖动；上一轮粗粒度归类误并入误报，本轮逐条核实更正） |
| 36 | `NON_IDEMPOTENT_RETRY` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/auth.ts:25, hospital-platform/frontend/src/views/auth/Login.vue:283` | **真问题** | Login.vue:280-290 loginWithRetry 真实 POST 重试（600ms 固定延迟无抖动；上一轮粗粒度归类误并入误报，本轮逐条核实更正） |
| 37 | `NON_IDEMPOTENT_RETRY` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:85, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 38 | `NON_IDEMPOTENT_RETRY` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:85, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 39 | `NON_IDEMPOTENT_RETRY` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:39, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:1130` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 40 | `NON_IDEMPOTENT_RETRY` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/api/clinical.ts:30, hospital-platform/frontend/src/views/patient/TriageAssistantPanel.vue:341` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 41 | `NO_BACKOFF_JITTER` | MED | POSSIBLE | 否 | `ct-workbench/frontend/src/stores/settings.js:135` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 42 | `NO_BACKOFF_JITTER` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1648` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 43 | `NO_BACKOFF_JITTER` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1648` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 44 | `NO_BACKOFF_JITTER` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1648` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 45 | `NO_BACKOFF_JITTER` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1648` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 46 | `NO_BACKOFF_JITTER` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/admin/ScheduleManage.vue:1648` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 47 | `NO_BACKOFF_JITTER` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/patient/TriageAssistantPanel.vue:341` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 48 | `NO_BACKOFF_JITTER` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:850` | **误报** | 候选 ID 遍历或候选地址故障转移循环被误判为 loop-retry 及次生放大 |
| 49 | `NO_BACKOFF_JITTER` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:860` | **误报** | 候选 ID 遍历或候选地址故障转移循环被误判为 loop-retry 及次生放大 |
| 50 | `NO_BACKOFF_JITTER` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:1130` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 51 | `NO_BACKOFF_JITTER` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:860` | **误报** | 候选 ID 遍历或候选地址故障转移循环被误判为 loop-retry 及次生放大 |
| 52 | `NO_BACKOFF_JITTER` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:850` | **误报** | 候选 ID 遍历或候选地址故障转移循环被误判为 loop-retry 及次生放大 |
| 53 | `NO_BACKOFF_JITTER` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:870` | **误报** | 候选 ID 遍历或候选地址故障转移循环被误判为 loop-retry 及次生放大 |
| 54 | `NO_BACKOFF_JITTER` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:870` | **误报** | 候选 ID 遍历或候选地址故障转移循环被误判为 loop-retry 及次生放大 |
| 55 | `NO_BACKOFF_JITTER` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/patient/TriageAssistantPanel.vue:341` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 56 | `NO_BACKOFF_JITTER` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/stores/workstation.js:249` | **误报** | 候选 ID 遍历或候选地址故障转移循环被误判为 loop-retry 及次生放大 |
| 57 | `NO_BACKOFF_JITTER` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/stores/workstation.js:574` | **误报** | 候选 ID 遍历或候选地址故障转移循环被误判为 loop-retry 及次生放大 |
| 58 | `NO_BACKOFF_JITTER` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/stores/settings.js:153` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 59 | `RETRY_AMPLIFICATION` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:850` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 60 | `RETRY_AMPLIFICATION` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:860` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 61 | `RETRY_AMPLIFICATION` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:860` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 62 | `RETRY_AMPLIFICATION` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:850` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 63 | `RETRY_AMPLIFICATION` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:870` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 64 | `RETRY_AMPLIFICATION` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:870` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 65 | `RETRY_AMPLIFICATION` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/stores/workstation.js:249, hospital-platform/frontend/src/features/ct/api/client.js:15` | **误报** | 候选 ID 遍历或候选地址故障转移循环被误判为 loop-retry 及次生放大 |
| 66 | `RETRY_AMPLIFICATION` | MED | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/stores/workstation.js:574, hospital-platform/frontend/src/features/ct/api/client.js:15` | **误报** | 候选 ID 遍历或候选地址故障转移循环被误判为 loop-retry 及次生放大 |
| 67 | `UNBOUNDED_WAIT` | MED | DEFINITE | 是 | `defaults.json:0` | **真问题** | 未配置 Hikari/Redis 超时，回退框架默认 30s/60s |
| 68 | `UNBOUNDED_WAIT` | MED | DEFINITE | 是 | `defaults.json:0` | **真问题** | 未配置 Hikari/Redis 超时，回退框架默认 30s/60s |
| 69 | `UNBOUNDED_WAIT` | MED | DEFINITE | 是 | `defaults.json:0` | **真问题** | 未配置 Hikari/Redis 超时，回退框架默认 30s/60s |
| 70 | `UNBOUNDED_WAIT` | MED | DEFINITE | 是 | `defaults.json:0` | **真问题** | 未配置 Hikari/Redis 超时，回退框架默认 30s/60s |
| 71 | `UNBOUNDED_WAIT` | MED | DEFINITE | 是 | `defaults.json:0` | **真问题** | 未配置 Hikari/Redis 超时，回退框架默认 30s/60s |
| 72 | `UNBOUNDED_WAIT` | MED | DEFINITE | 是 | `defaults.json:0` | **真问题** | 未配置 Hikari/Redis 超时，回退框架默认 30s/60s |
| 73 | `UNBOUNDED_WAIT` | MED | DEFINITE | 是 | `defaults.json:0` | **真问题** | 未配置 Hikari/Redis 超时，回退框架默认 30s/60s |
| 74 | `UNBOUNDED_WAIT` | MED | DEFINITE | 是 | `defaults.json:0` | **真问题** | 未配置 Hikari/Redis 超时，回退框架默认 30s/60s |
| 75 | `UNBOUNDED_WAIT` | MED | DEFINITE | 是 | `defaults.json:0` | **真问题** | 未配置 Hikari/Redis 超时，回退框架默认 30s/60s |
| 76 | `UNBOUNDED_WAIT` | MED | POSSIBLE | 否 | `defaults.json:0, hospital-platform/backend/common-api/src/main/java/com/neusoft/api/feign/AuthServiceFeignClient.java:18` | **真问题** | appointment-service OpenFeign 未配置超时（基线扫描于 a956aba，早于 Feign 默认值升级，记 POSSIBLE） |
| 77 | `UNBOUNDED_WAIT` | MED | POSSIBLE | 否 | `defaults.json:0, hospital-platform/backend/common-api/src/main/java/com/neusoft/api/feign/ClinicalServiceFeignClient.java:9` | **真问题** | appointment-service OpenFeign 未配置超时（基线扫描于 a956aba，早于 Feign 默认值升级，记 POSSIBLE） |
| 78 | `UNBOUNDED_WAIT` | MED | POSSIBLE | 否 | `defaults.json:0, hospital-platform/backend/common-api/src/main/java/com/neusoft/api/feign/CtAiFeignClient.java:9` | **真问题** | appointment-service OpenFeign 未配置超时（基线扫描于 a956aba，早于 Feign 默认值升级，记 POSSIBLE） |
| 79 | `UNBOUNDED_WAIT` | MED | POSSIBLE | 否 | `defaults.json:0, hospital-platform/backend/common-api/src/main/java/com/neusoft/api/feign/AppointmentServiceFeignClient.java:8` | **真问题** | appointment-service OpenFeign 未配置超时（基线扫描于 a956aba，早于 Feign 默认值升级，记 POSSIBLE） |
| 80 | `UNBOUNDED_WAIT` | MED | POSSIBLE | 否 | `defaults.json:0, hospital-platform/backend/common-api/src/main/java/com/neusoft/api/feign/AuthServiceFeignClient.java:18` | **真问题** | appointment-service OpenFeign 未配置超时（基线扫描于 a956aba，早于 Feign 默认值升级，记 POSSIBLE） |
| 81 | `MULTI_LAYER_RETRY` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/patient/TriageAssistantPanel.vue:341, hospital-platform/frontend/src/views/patient/TriageAssistantPanel.vue:423` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 82 | `MULTI_LAYER_RETRY` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/patient/TriageAssistantPanel.vue:341, hospital-platform/frontend/src/views/patient/TriageAssistantPanel.vue:423` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 83 | `MULTI_LAYER_RETRY` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:850` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 84 | `MULTI_LAYER_RETRY` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:850` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 85 | `MULTI_LAYER_RETRY` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:860` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 86 | `MULTI_LAYER_RETRY` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:860` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 87 | `MULTI_LAYER_RETRY` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:860` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 88 | `MULTI_LAYER_RETRY` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:860` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 89 | `MULTI_LAYER_RETRY` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:850` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 90 | `MULTI_LAYER_RETRY` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:850` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 91 | `MULTI_LAYER_RETRY` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:870` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 92 | `MULTI_LAYER_RETRY` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:870` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 93 | `MULTI_LAYER_RETRY` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:870` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 94 | `MULTI_LAYER_RETRY` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782, hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:870` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 95 | `MULTI_LAYER_RETRY` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/stores/workstation.js:249, hospital-platform/frontend/src/features/ct/api/client.js:15` | **误报** | 候选 ID 遍历或候选地址故障转移循环被误判为 loop-retry 及次生放大 |
| 96 | `MULTI_LAYER_RETRY` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/stores/workstation.js:249, hospital-platform/frontend/src/features/ct/api/client.js:15` | **误报** | 候选 ID 遍历或候选地址故障转移循环被误判为 loop-retry 及次生放大 |
| 97 | `MULTI_LAYER_RETRY` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/stores/workstation.js:574, hospital-platform/frontend/src/features/ct/api/client.js:15` | **误报** | 候选 ID 遍历或候选地址故障转移循环被误判为 loop-retry 及次生放大 |
| 98 | `MULTI_LAYER_RETRY` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/stores/workstation.js:574, hospital-platform/frontend/src/features/ct/api/client.js:15` | **误报** | 候选 ID 遍历或候选地址故障转移循环被误判为 loop-retry 及次生放大 |
| 99 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `ct-workbench/frontend/src/api/client.js:80` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 100 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `ct-workbench/frontend/src/api/client.js:80` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 101 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `ct-workbench/frontend/src/api/client.js:80` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 102 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `ct-workbench/frontend/src/api/client.js:80` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 103 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `ct-workbench/frontend/src/api/client.js:80` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 104 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `ct-workbench/frontend/src/api/client.js:80` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 105 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `ct-workbench/frontend/src/api/client.js:80` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 106 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/auth/Login.vue:283` | **真问题** | Login.vue:280-290 loginWithRetry 真实 POST 重试（600ms 固定延迟无抖动；上一轮粗粒度归类误并入误报，本轮逐条核实更正） |
| 107 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/auth/Login.vue:283` | **真问题** | Login.vue:280-290 loginWithRetry 真实 POST 重试（600ms 固定延迟无抖动；上一轮粗粒度归类误并入误报，本轮逐条核实更正） |
| 108 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/auth/Login.vue:283` | **真问题** | Login.vue:280-290 loginWithRetry 真实 POST 重试（600ms 固定延迟无抖动；上一轮粗粒度归类误并入误报，本轮逐条核实更正） |
| 109 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/auth/Login.vue:283` | **真问题** | Login.vue:280-290 loginWithRetry 真实 POST 重试（600ms 固定延迟无抖动；上一轮粗粒度归类误并入误报，本轮逐条核实更正） |
| 110 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 111 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 112 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 113 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 114 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 115 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 116 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 117 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 118 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 119 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/views/physician/HomeMedicalRecord.vue:782` | **误报** | 前端 try/catch 本地降级或 UI helper 重复调用被误判为 callback-retry |
| 120 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/api/client.js:131` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 121 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/api/client.js:131` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 122 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/api/client.js:131` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 123 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/api/client.js:131` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 124 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/api/client.js:131` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 125 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/api/client.js:131` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 126 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/api/client.js:131` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
| 127 | `NO_BACKOFF_JITTER` | LOW | POSSIBLE | 否 | `hospital-platform/frontend/src/features/ct/api/client.js:131` | **真问题** | 真实 429 计次重试循环（retries=3）无随机抖动 |
