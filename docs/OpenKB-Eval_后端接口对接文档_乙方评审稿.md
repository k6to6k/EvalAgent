---
title: OpenKB-Eval Web 管理端后端接口对接文档
type: integration-contract
status: draft-for-review
created: 2026-10-22
source_branch: sit
source_commit: c308f02b7ca76b009ad9c238826cac89457654cf
---

# OpenKB-Eval Web 管理端后端接口对接文档

> **交付对象**：乙方后端设计、开发及联调人员。
>
> **文档定位**：依据当前原型列出前端需要的后端能力，并提供接口拆分、字段及请求响应建议，供双方评审后形成实施契约。本文不是现有服务的实测 API 清单，也不预设乙方的数据库表、框架、队列或部署方案。
>
> **项目独立性**：OpenKB-Eval 是独立项目。参考 `mai_integration_contract.md` 的章节结构、字段表和示例写法，不继承 SKS/MAI 的密钥、用户、工作区、SessionContext 或权限协议。
>
> **阅读顺序**：先看第 0 章范围及冲突，再看第 1 章接口总览和第 2 章调用流程；第 3—11 章用于字段评审；第 12—14 章用于确认口径、分工及验收。

## <a id="scope"></a>0. 编制依据与范围

### 0.1 依据及适用方式

| 编号 | 资料 | 本文使用方式 |
|---|---|---|
| P1 | 用户提供的原型 ZIP：`iteration_ITER_20261014155929489_70_prototypes.zip` | 核对页面、弹窗、字段、按钮、跳转和演示行为 |
| P2 | 用户已确认的原型纠正清单：4 处纠正、12 项补充功能 | 作为本次页面功能范围依据；覆盖 ZIP 中已过时的内容 |
| P3 | 2026-10-22 补充确认：统一称“被测系统”；被测系统是知识适配器属性；不同业务操作区分 URL；评测资源命名为 task | 覆盖旧稿的独立被测系统资源模型与共用操作路径，贯穿接口、字段、示例和验收 |
| P4 | 用户补充要求：严格按原型实际功能，不多不少；以最新时间的页面版本为准 | 本次直接读取在线原型版本记录及 22 页源码，按各页面更新时间确认最新版本；覆盖 P1/P2 及审查报告中过时或误判的描述 |
| P5 | 《OpenKB-Eval_原型功能说明书（实测版）》与《OpenKB-Eval_原型与接口文档一致性审查报告》及后续核实答复 | 作为核查线索，逐项以 P4 控件及脚本复核；不将报告中的新增业务建议直接纳入开发范围 |
| S1 | 仓库 `docs/OpenKB-Eval_产品需求规格说明书_(REQUIREMENTS).md` | 产品定位、Web 控制台、指标及双轨要求 |
| S2 | `docs/知识库自我测评体系设计方案.md`，v1.4 | 五层职责、EvalAgent、报告与水位服务 |
| S3 | `docs/OpenKB-Eval适配器协议规范.md`，v1.1 | 既有探针端点、能力协商、错误与文档级标识语义 |
| S4 | `docs/OpenKB-Eval评测集与金标准规范.md`，v1.5 | 题型数据结构、题源、文档引用、派生关系 |
| S5 | `docs/OpenKB-Eval外包质量控制与验收约束规范.md` | 既有工程、交付和验收要求；不由本文改写合同基线 |
| S6 | 原型设计总结、A/B 轮修改总结、C 轮评审、测评体系答疑和完整走查 | 理解页面分工及调用链，历史功能以 P2 修正为准 |
| F1 | `mai_integration_contract.md` | 仅参考文档格式，不引用其业务功能或项目专属协议 |

仓库：[mai/openkb-eval](https://gitlab.metaglobal.cn/mai/openkb-eval)。前次编制时已刷新并核对 `origin/sit`，引用的资料快照为 `c308f02b`；本轮未重新核查远程仓库。该快照为说明文档，未发现管理端后端实现。本轮按 P3/P4 修订，仓库规范仅用于解释既有数据和探针协议，不据其规划新增原型外的管理功能。

在线原型来源：[麦芽原型会话](https://maiya.myaifast.com/workspace?session_code=SESSION_20261014_155725_b63ba78e)。2026-10-22 已逐页核对版本记录中的更新时间，22 页源码及对应版本时间保存在同目录 `prototype_observed_20261022/`，完整清单见 `manifest.json`。主要页面最新记录如下，时间按原型平台显示原样记录：

| 页面 | 最新版本 | 更新时间 |
|---|---|---|
| 数据集管理页 | v3.0 | 2026-10-22 14:58:58 |
| 报告中心页 | v2.9 | 2026-10-22 14:58:54 |
| 水位看板 | v2.2 | 2026-10-22 14:59:11 |
| 评测运行页 | v4.2 | 2026-10-22 14:59:02 |
| 适配器管理页 | v3.6 | 2026-10-22 14:59:07 |
| EvalAgent 控制台页 | v2.2 | 2026-10-22 14:58:50 |

“最新”按同一页面的版本更新时间判断，不把另一份适配器历史变体替换为主页面。15 个指标详情页均为 v1.4，具体更新时间见清单。

### 0.2 三类内容的含义

| 标记 | 含义 | 乙方处理方式 |
|---|---|---|
| **原型已确认** | P4 最新页面实际存在的展示、控件和交互；P3 的命名及资源模型另已确认 | 按实际入口对接；toast 表示动作入口存在，不证明后台流程已定义 |
| **已有规范** | S1—S5 已描述的能力或口径 | 解释数据和已有探针协议；不将后台规划、说明文案扩大为新增页面或操作 |
| **接口建议** | 本文为实现页面提出的 HTTP 方法、路径、字段编码、数据结构和分页方式 | 供乙方评审，可以提出等价拆分；双方确认后冻结 |

**除第 11 章引用的既有探针协议外，第 1 章的管理端 HTTP 路径和技术字段全部属于接口建议，不表示已经上线或已经双方确认。** 字段表中的“必填”指本稿建议的调用契约；未确认的业务条件单独标注，不从示例数值推导上线规则。

### 0.3 当前页面范围

| 模块 | 本次覆盖 |
|---|---|
| 水位看板 | 被测系统切换、具体评测期次选择及历史期标记、M1/M2/M3 概览、指标卡、异常及下钻 |
| 指标详情 | 共用模板支撑 15 个指标详情页；周/月/季趋势、口径、用例和导出 |
| 评测运行 | 新增、运行监控、日志、任务列表、暂停/开始/删除、历史评测折叠和查询 |
| 适配器管理 | 知识适配器的被测系统属性分组及适配器数量、注册、编辑、删除、能力和 conformance、发起评测 |
| 数据集管理 | 语料仓/题库双视图、题库三分组、上传和删除语料、抽题、新增题目、单人标注、勾选题目批量逻辑删除、更新比例及三项入库门禁勾选（名称及初始值见 D13）、变更记录 |
| 报告中心 | 总览及 R1—R6，列表、详情、单份导出、R1 导出列表、分页、R5 通知、R6 脱敏审查表与提交复审；无生成 R6、多选报告打包和报告审核入口；订阅配置仅占位 |
| 进化中心 / EvalAgent 控制台 | 待办、实时活动、五阶段过程、变更单审批、进化档案和证据回溯 |
| 全站 AI 助手 | 六个当前主页面的悬浮助手、适配器历史变体及 15 个指标页的内嵌助手；复用问答、资源跳转和动作确认能力 |

ZIP 共 22 个 HTML：15 个指标详情页、1 个 EvalAgent 控制台、6 个其余主页面。适配器管理的另一份 HTML 是历史变体，不增加一套当前业务分类。

### 0.4 本稿明确不恢复的功能

- 独立的数据集版本筛选、发布、版本管理页面及相应管理操作接口。最新更新弹窗的入库门禁第三项为“与现行版本对比（gold 占比）”，属于质量校验勾选，不是版本管理入口；“生成新版本（changelog 登记）”属于底部流程说明文字，没有对应操作控件，详见 D13。报告/指标已有版本来源信息如实展示，不由此新增独立版本管理功能。
- 官方/社区适配器分类、社区晋升官方；历史 HTML 不作为新增模块。
- 双人标注、盲标互验、标注仲裁操作；当前为单人标注，标注状态是“已标注/未标注”，列表另有逻辑删除状态。筛选、行标签与详情/标注区的不同文案按 D08 对照，不拆成额外状态。已标注题不提供编辑入口；批量删除由 D16 承接。指标口径中的历史 IAA κ 只展示实际来源，不恢复双人标注流程。
- 生成 R6、所选报告批量打包、报告待审队列、审核通过/驳回及双审签署操作。R6 的“双审通过”是已有结果展示，“提交复审”不等于存在完整审核工作流。
- 从 SKS/MAI 复制工作区、助手、对话记忆或用户画像接口。

仓库仍有上述历史规定，尤其 S4/S5 对版本与双标的规定。**本文按当前原型编写页面契约，不据此宣称后台历史追溯、质检或合同条款已被废除。** 是否保留后台内部机制、如何调整旧交付基线，列入第 14 章确认。

### 0.5 本次修订：资源命名与操作路径

- 业务名称统一为“被测系统”。被测系统是知识适配器的属性，以 `Adapter.tested_system:string` 表达；管理资源及执行定位使用 adapter_id。
- 评测资源统一命名为 `Task`，使用 `/tasks/...`、task_id 和 task_ids；关联字段、资源引用类型和助手创建动作同步使用 task 命名。
- 删除独立被测系统资源及其一级路径。属性选项和数量从知识适配器列表聚合取得；原“接入被测系统/注册适配器”均注册适配器。
- 原 S04 注册入口合并到 S02，S04 编号不再单列；其余接口编号保留，便于与前次评审对应。
- 不同业务操作使用不同 URL。例如语料列表 `/corpora/list`、语料上传 `/corpora/upload`；查询条件仍由 Query 表达。
- 保留 SEC 编号对照、订阅占位、单人标注及七个报告页签；本轮按 P4 补齐实际控件、移除无入口的功能。第 11 章引用的探针协议仍以其已有规范为准。

## <a id="catalog"></a>1. 管理端接口总览

所有路径均相对于独立服务的 `{base_url}{api_prefix}`。域名、前缀和管理端认证待本项目确认；不得将 `/probe/v1` 当作管理端前缀。接口调用方均为 Web 管理端，AI 助手确认动作经后端复用同一业务能力。

**路径区分原则**：列表、详情、注册/上传、编辑、删除、导出等不同操作各有明确路径，不能只靠同一 URL 的 HTTP 方法或请求参数猜测其用途。HTTP 方法和参数继续按各自契约使用；属性筛选、时间范围及分页属于同一查询操作的条件。

| 编号 | 模块 | 方法 | 建议路径 | 用途 |
|---|---|---|---|---|
| [G01](#g01) | 公共 | GET | `/jobs/{job_id}/status` | 查询异步任务进度和结果 |
| [G02](#g02) | 公共 | GET | `/files/{file_id}/download` | 下载导出文件 |
| [S01](#s01) | 适配器属性 | GET | `/adapters/tested-system-options` | 被测系统属性选项及适配器数量 |
| [S02](#s02) | 适配器 | POST | `/adapters/register` | 注册知识适配器并测试 |
| [S03](#s03) | 适配器 | GET | `/adapters/list` | 按被测系统属性筛选知识适配器 |
| [S05](#s05) | 适配器 | GET | `/adapters/{adapter_id}/detail` | 知识适配器详情及健康信息 |
| [S06](#s06) | 适配器 | PATCH | `/adapters/{adapter_id}/update` | 编辑名称和接入模式 |
| [S07](#s07) | 适配器 | DELETE | `/adapters/{adapter_id}/delete` | 删除并解除关联评测配置 |
| [S08](#s08) | 适配器 | GET | `/adapters/{adapter_id}/conformance/detail` | 一致性测试明细 |
| [D01](#d01) | 语料 | GET | `/corpora/list` | 语料列表及选择器 |
| [D02](#d02) | 语料 | POST | `/corpora/upload` | 上传语料包 |
| [D03](#d03) | 语料 | DELETE | `/corpora/{corpus_id}/remove` | 移出语料仓 |
| [D04](#d04) | 语料 | GET | `/corpora/{corpus_id}/documents/list` | 来源文档加载和多选 |
| [D05](#d05) | 语料 | POST | `/corpora/{corpus_id}/questions/extract` | 按多题库及数量抽题 |
| [D06](#d06) | 题库 | GET | `/datasets/list` | 题库分组与统计 |
| [D07](#d07) | 题库 | GET | `/datasets/{dataset_id}/detail` | 题库详情与汇总 |
| [D08](#d08) | 题目 | GET | `/datasets/{dataset_id}/questions/list` | 题目筛选和搜索 |
| [D09](#d09) | 题目 | POST | `/datasets/{dataset_id}/questions/create` | 新增未标注题目 |
| [D10](#d10) | 题目 | GET | `/datasets/{dataset_id}/questions/{question_id}/detail` | 详情及标注数据 |
| [D11](#d11) | 标注 | PUT | `/datasets/{dataset_id}/questions/{question_id}/annotation-draft/save` | 暂存单人标注 |
| [D12](#d12) | 标注 | POST | `/datasets/{dataset_id}/questions/{question_id}/annotation/submit` | 提交单人标注 |
| [D13](#d13) | 题库 | POST | `/datasets/{dataset_id}/update-from-corpora` | 多选来源语料更新题库 |
| [D14](#d14) | 题库 | GET | `/datasets/{dataset_id}/changes/list` | 查询变更记录 |
| [D15](#d15) | 题库 | POST | `/datasets/{dataset_id}/changes/export` | 导出变更记录 |
| [D16](#d16) | 题目 | POST | `/datasets/{dataset_id}/questions/batch-delete` | 勾选题目批量逻辑删除，保留数据及变更记录 |
| [E01](#e01) | 评测 | GET | `/tasks/list` | 当前任务与历史评测查询 |
| [E02](#e02) | 评测 | POST | `/tasks/create` | 发起评测 |
| [E03](#e03) | 评测 | GET | `/tasks/{task_id}/detail` | 进度、阶段、指标和报告关联 |
| [E04](#e04) | 评测 | POST | `/tasks/{task_id}/pause` | 暂停任务 |
| [E05](#e05) | 评测 | POST | `/tasks/{task_id}/start` | 开始或恢复任务 |
| [E06](#e06) | 评测 | DELETE | `/tasks/{task_id}/delete` | 任务删除入口 |
| [E07](#e07) | 评测 | GET | `/tasks/{task_id}/logs/list` | 增量日志及告警过滤 |
| [M01](#m01) | 水位 | GET | `/dashboard/overview` | 看板聚合数据 |
| [M03](#m03) | 指标 | GET | `/metrics/{metric_id}/detail` | 当前值、口径和关联资源 |
| [M04](#m04) | 指标 | GET | `/metrics/{metric_id}/trend` | 周/月/季趋势 |
| [M05](#m05) | 指标 | GET | `/metrics/{metric_id}/cases/list` | 单用例或扫描结果明细 |
| [M06](#m06) | 指标 | POST | `/metrics/{metric_id}/cases/export` | 脱敏导出当前筛选明细 |
| [R01](#r01) | 报告 | GET | `/reports/overview` | 报告总览页签 |
| [R02](#r02) | 报告 | GET | `/reports/list` | R1—R6 列表及加载更多 |
| [R03](#r03) | 报告 | GET | `/reports/{report_id}/detail` | 详情及 hash 精确定位 |
| [R04](#r04) | 报告 | POST | `/reports/{report_id}/export` | 导出单份报告 |
| [R05](#r05) | 报告 | POST | `/reports/list/export` | R1 导出列表内容，无报告多选或打包 |
| [R06](#r06) | 报告 | GET | `/report-subscriptions/list` | 订阅状态占位，待确认是否实施；未经确认不作为本期开发要求 |
| [R07](#r07) | 报告 | PUT | `/report-subscriptions/save` | 保存订阅占位，待确认是否实施；未经确认不作为本期开发要求 |
| [R08](#r08) | 报告 | POST | `/reports/{report_id}/notify-oncall` | R5 推送值班通知 |
| [R10](#r10) | 报告 | POST | `/reports/{report_id}/submit-review` | R6 提交复审 |
| [V01](#v01) | 进化 | GET | `/evolution/overview` | 待办与当前循环概览 |
| [V02](#v02) | 进化 | GET | `/evolution/activities/list` | 实时活动列表 |
| [V03](#v03) | 进化 | GET | `/evolution/cycles/list` | 进化档案筛选 |
| [V04](#v04) | 进化 | GET | `/evolution/cycles/{cycle_id}/detail` | 五阶段完整过程 |
| [V05](#v05) | 变更单 | GET | `/change-requests/list` | 待审批及已处理列表 |
| [V06](#v06) | 变更单 | GET | `/change-requests/{change_id}/detail` | 变更、证据、会签及验证详情 |
| [V07](#v07) | 变更单 | POST | `/change-requests/{change_id}/approve` | 记录当前审批人的批准 |
| [V08](#v08) | 变更单 | POST | `/change-requests/{change_id}/reject` | 驳回并填写理由 |
| [A01](#a01) | 助手 | POST | `/assistant/messages/send` | 上下文问答或生成待确认动作 |
| [A02](#a02) | 助手 | POST | `/assistant/actions/{action_id}/confirm` | 用户确认后执行既有业务动作 |

以上共 56 个接口条目，其中 R06/R07 为 2 个订阅占位，未经双方确认不作为本期开发要求；其余 54 个为管理端建议端点，仍按各自评审状态定稿，不表示全部已冻结。S04 已合并；M02 指标目录不另设管理端接口，R09 生成 R6 因原型无入口移除；其余编号保留。已有的 6 个探针端点另列第 11 章，不计入管理端条目数。接口数包含支撑页面的查询、异步状态和文件下载，不等同于独立页面或新增业务功能数。

## <a id="flows"></a>2. 接口使用流程与职责

### 2.1 注册知识适配器并发起评测

1. Web 通过 S01 获取知识适配器的“被测系统”属性选项及分组数量；按所选属性值调用 S03 筛选适配器，S05 查看其能力。
2. “接入被测系统”和“注册适配器”均调用 S02 创建知识适配器，并在适配器上填写被测系统属性。后端完成登记及协商测试，返回 adapter_id 和任务 ID；没有先创建被测系统的步骤。
3. S05/S08 返回真实协商及测试结果；如乙方选择异步实现，可通过 G01 查询。当前原型直接展示 conformance 结果，没有测试进度页面，不增加测试过程管理功能；协商中选项按原型显示不可选。
4. 用户从知识适配器卡片“发起评测”跳转至评测运行页，预填被测系统属性及适配器。原型参数 `new=1&sys=...&adapter=...` 中 sys 仅作为属性筛选值的旧别名；adapter 的显示名称通过 S03/S05 解析为 adapter_id。最终 E02 以 adapter_id 定位执行对象，被测系统属性从适配器取得。
5. 新增评测弹窗通过 D06 获取可选题库，提交 E02；后端在启动时执行能力协商并固化本轮可测矩阵。
6. Web 通过 E03/E07 显示进度和日志；结束后按返回的 `report_ids` 进入 R03。

**责任边界**：浏览器不直接调用被测系统探针；注册时的凭证也不在浏览器后续请求中反复转发。后端通过适配层调用探针，不旁路连接被测系统数据库，依据 S5 AR-03。

### 2.2 语料入仓、抽题与单人标注

1. 语料仓视图调用 D01；上传调用 D02，异步解析结果通过 G01 查询。
2. 抽题弹窗选择多个题库，并分别填写数量，调用 D05。统一填写数量仅是前端批量填入控件，提交仍为逐题库的目标数量。
3. 题库视图调用 D06/D07/D08；切换题目时 D10 返回该题实际内容，不能继续显示静态样例。
4. 新增题目调用 D09；来源文档通过 D04 加载并多选，没有额外的来源搜索控件。
5. 未标注题目使用 D11 暂存、D12 提交。已标注题目查看 D10，不提供编辑/重开/双标/仲裁操作。
6. 更新题库时多选来源语料，调用 D13；完成后刷新 D07/D08/D14。选中个数由前端按已选语料 ID 计算。
7. 更新比例及三项入库门禁勾选随 D13 一并传入：防泄漏指纹比对（题目 / gold doc_id + 全文指纹）、schema 校验 + 去重、与现行版本对比（gold 占比）。第三项是质量校验条件；底部“生成新版本”等内容仅为流程说明文字，无对应操作控件，不增加独立发布/版本管理入口。
8. 勾选列表题目后通过 D16 批量标记删除；保留数据和变更记录。变更记录通过 D14 查询、D15 导出。

### 2.3 从水位异常定位到处置

1. M01 返回可选具体期次及选中期次的各层水位、指标卡和最近异常；切期时整版联动，并显示历史期标记。指标进入 M03/M04/M05。
2. 周/月/季切换要同时改变趋势和明细查询范围，不能只替换图表标题。
3. 异常关联 `report_id`，通过 R03 打开 R5；归因全文只在报告中心维护，其他页面显示摘要及链接。
4. 待审批变更通过 V05/V06 展示四要素及证据；V07/V08 处理当前用户的审批动作。
5. 审批、实际生效、复测成功是不同结果；通过 V04/V06 追溯，不将一次“批准”响应当作调优已成功。

### 2.4 报告查阅、加载更多与 R6 复审

1. “总览”调用 R01；R1—R6 页签调用 R02。
2. “加载更多”带上上一响应的 `next_cursor`，按 ID 追加实际新条目；切换筛选条件后重新从首批查询。
3. `#tab-r5&rid=...` 由前端解析。即使目标报告不在当前第一页，也可通过 R03 获取，再切换页签、滚动定位及高亮。
4. 单份报告导出使用 R04；R1“导出列表”使用 R05，导出列表内容。异步导出可经 G01→G02，不增加报告多选或打包操作。
5. R6 通过 R03 读取现有报告，展示来源、口径映射、脱敏审查表及已有交付结果；“提交复审”调用 R10。原型没有生成 R6 或审核通过/驳回入口，不补建这些流程；复审提交不等于审核通过或已对外发送。

### 2.5 全站助手

页面将稳定资源 ID 和当前筛选范围传给 A01；助手读结果、解释并返回结构化资源链接。执行类意图先返回动作及参数，前端展示确认卡；用户确认后才调用 A02。执行复用 E02/R04 等对应业务能力与校验，不能凭自然语言直接执行任意接口。

拖动、吸附、开合、快捷键、侧栏折叠、历史区展开、列表序号和弹窗选中计数均为前端交互，不各造一个后端接口。

## <a id="common"></a>3. 管理端公共约定（接口建议）

### 3.1 独立访问协议

| 项 | 本稿约定/待确认 |
|---|---|
| Base URL | 本项目独立地址，环境地址由乙方在联调前提供 |
| URL 前缀 | 使用 `{api_prefix}` 占位；可评审是否采用 `/api/v1`，本文不据此创建运行配置 |
| 管理端认证 | 登录来源、会话/Bearer、有效期及续期由本项目确定；不沿用 SKS 密钥 |
| 用户/组织/空间 | 来源和隔离模型待确认；不强制 `X-MAI-Workspace-Id`、`X-MAI-User-Id` 或 SessionContext |
| 身份可信来源 | 审批人、标注人和操作时间由服务端从最终确认的身份体系及服务端时间取得，不信任客户端自报身份 |
| JSON | UTF-8，字段名 `snake_case`；上传为 multipart，文件下载为二进制 |
| 时间 | RFC 3339，包含时区；页面统一转换显示，不传无时区的模糊时间 |
| ID | ID 是服务端资源标识；列表序号、显示名称、题号与 ID 分开，不要求按示例前缀生成 |
| 空值 | 已知无内容返回空数组；不适用/不可计算的数值返回 `null` 并附原因，不填 0 冒充结果 |

管理端成功响应建议直接返回资源或列表对象，错误使用 §3.4。探针已有 `{ok,data,probe_version}` 包络保留在第 11 章；两类 API 不要求相同包络或相同凭证。

### 3.2 列表和加载更多

分页查询参数：`cursor?: string`、`limit?: integer`。实际默认条数和上限由乙方提出后确认，本文不从原型样例条数推定。`cursor` 为不透明续页标识；列表需采用稳定顺序和 ID 作为同序项的区分依据。

列表响应 `Page<T>`：

| 字段 | 类型 | 说明 |
|---|---|---|
| items | T[] | 本批数据；无数据为 `[]` |
| total | integer / null | 筛选后总数；需要显示总数的页面须返回确数，不伪造估算 |
| has_more | boolean | 是否还有下一批 |
| next_cursor | string / null | 有下一批时的游标；结束为 null |

```json
{
  "items": [
    {
      "id": "report_example",
      "type": "R5",
      "title": "检索水位异常归因"
    }
  ],
  "total": 1,
  "has_more": false,
  "next_cursor": null
}
```

时间筛选建议统一 `start_at`（含）、`end_at`（不含）；快捷时间范围由前端换算。全文搜索、排序和条件变化后重置游标。分页一致性策略及真实大数据量性能由乙方在详细设计说明，不能先取全表再在浏览器过滤。

### 3.3 异步语义和重复提交

上传解析、抽题、更新题库、注册测试、导出及报告生成可用异步任务。`202` 仅表示受理，不能展示“已成功完成”。任务完成后返回资源结果；失败提供可显示原因和可定位的请求标识。

任务建议状态：`queued/running/succeeded/failed`。这是传输层任务状态建议，不为标注、审批或报告业务新增状态。暂停/恢复的评测批次另用 Task 表达。

写操作重复提交、超时重发与断线后的查询方式，由乙方对每个操作明确。至少不得因浏览器重复点击造成两次审批生效或重复启动同一已受理动作；是否引入客户端请求键、保存多久，属于待评审的实现方案，不在本稿中新增强制配置。

### 3.4 状态码与错误体

| HTTP | 含义 |
|---|---|
| 200 | 查询成功，或本次同步操作已完成；删除响应含结果 |
| 201 | 资源已创建；后续异步任务仍需单独查询 |
| 202 | 已受理后台处理 |
| 400 | 请求字段、格式或已确认的参数条件不成立 |
| 401 / 403 | 按最终认证方案区分未认证与无权操作 |
| 404 | 目标资源不存在；不可见资源的返回策略需与权限方案一致 |
| 409 | 资源当前状态不允许本次操作，或并发变更冲突 |
| 500 / 503 | 服务处理失败或依赖暂不可用，不能返回成功假数据 |

```json
{
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "请至少选择一个评测题库",
    "request_id": "req_example",
    "details": [
      {
        "field": "dataset_ids",
        "reason": "未选择题库"
      }
    ]
  }
}
```

建议管理端错误代码：`VALIDATION_ERROR/NOT_FOUND/FORBIDDEN/STATE_CONFLICT/DEPENDENCY_ERROR/INTERNAL_ERROR`。探针的 1001—3002 按 S3 保留，可在评测结果中作为 `probe_error` 透出，不能把它们直接当 HTTP 状态码。

### 3.5 数值、口径与敏感内容

- 数值和单位分离：比例建议 0—1，`unit=ratio`，前端显示百分比；百分点环比 `unit=pp`。例：0.87→0.90 为 +3 pp。AUC、毫秒、计数不得混用百分比。
- 所有阈值、状态灯、分母、区间和可比性由后端依据已确认算法返回；前端不硬编码原型示例目标线、题数、13/15 指标数或调度频率。
- N/A 必须包含原因；观测不等于未达标；不存在历史数据时不伪造环比。合格指标统计不等于跨轨合成总分。
- 标准答案/安全载荷的页面访问与执行器访问需要区分。管理端详情、日志、导出及助手均遵守最终授权与脱敏范围；日志不输出密钥、原始题面和恶意载荷全文，依据 S3/S5。
- 注册凭证为只写敏感输入，不原样出现在列表、详情、日志、错误或导出中；服务端按本项目既有 secret 约束管理，不将密钥作为普通业务字段明文入库。

### 3.6 公共数据结构

以下 `?` 表示可选；`nullable` 表示字段可存在但值可为空。每节引用这些结构时，共同字段不再重复列出。

| 结构 | 字段与类型 | 说明 |
|---|---|---|
| Job | `job_id:string; status:string; progress:number|null; result:object|null; error:object|null` | progress 建议 0—100；result 按任务类型返回资源 ID/文件 ID，失败不伪装为完成 |
| TestedSystemOption | `tested_system:string; adapter_count:integer; evaluation_ready:boolean; unavailable_reason:string|null` | 知识适配器属性的分组投影，用于筛选与数量显示；没有独立资源 ID、创建或删除生命周期 |
| Capability | `probes:string[]; modes:string[]; params:object; probe_version:string` | 保存真实协商结果；S3 的命名差异需经统一映射，见第 14 章 |
| Adapter | `id:string; tested_system:string; name:string; mode:string; negotiation_status:string; capability:Capability|null; credential_configured:boolean; health:object|null; last_task_at:string|null` | mode 建议 blackbox/greybox/whitebox；健康含延时、成功率和观测时间，无观测则为空 |
| Corpus | `id:string; name:string; kind:string; document_count:integer; extracted_question_count:integer; used:boolean; created_at:string` | 上传类型控件为“全部/业务/安全”；列表筛选的“全部”表示不筛选，两种位置分别映射 |
| SourceDocument | `doc_id:string; corpus_id:string; title:string; locator:string|null` | doc_id 为文档级标识；位置可为章节/段落，不强制增加切片 ID |
| Dataset | `id:string; name:string; group:string; question_count:integer; labeled_count:integer; unlabeled_count:integer; source_corpus_ids:string[]; track:string|null` | group 对应“检索与回答/安全攻防/知识质量”三组，不能仅按 QA/SEC 前缀分组；track 为已有题库元信息 |
| QuestionSummary | `id:string; case_id:string; dataset_id:string; question:string; difficulty:string; status:string; annotation_status:string; source_corpus_ids:string[]` | status 对应列表 done/todo/retire；annotation_status 表示标注状态 labeled/unlabeled，逻辑删除不新增第三种标注状态 |
| EvidenceRef | `doc_id:string; locator:string|null; relevance_grade:integer|null` | grade 与 UI“高/中”建议映射 3/2，来源为 S4；不得用 chunk_id 替换 doc_id |
| ResourceRef | `kind:string; id:string; label:string` | 指向 task/report/metric/change/cycle/dataset/case；前端按 kind 构造本项目路由 |
| FileResult | `file_id:string; filename:string; content_type:string; size_bytes:integer|null` | 由 G02 下载，不把本地路径或 secret URL 作为业务 ID |
| Actor | `id:string; name:string; role:string|null` | 服务端可信身份，具体角色模型待评审 |

Job 受理示例：

```json
{
  "job_id": "job_example",
  "status": "queued",
  "progress": null,
  "result": null,
  "error": null
}
```

### 3.7 被测系统属性与执行对象

`Adapter.tested_system` 表示知识适配器的被测系统属性，不是独立实体引用。S01 返回这个属性的可选值和分组计数；S03 用属性值筛选适配器。属性值不新增全局唯一性、固定枚举或独立生命周期要求。

发起评测仅用 adapter_id 定位执行对象，被测系统属性由后端从该适配器读取并随批次留存。看板、指标、报告和进化查询中的 tested_system 仅是属性筛选条件；涉及具体执行结果时同时使用或回显 adapter_id/task_id，历史按执行时的属性信息追溯。同属性值下多个适配器的合并统计口径仍须评审，不从同名属性直接推导合并分数。

原型 URL 的 sys 是旧交互参数别名；它不代表后端存在独立被测系统 ID。助手上下文可以携带该属性值，执行动作最终复用业务接口的 adapter_id。

## <a id="general-api"></a>4. 公共任务和文件接口

### <a id="g01"></a>G01 · GET `/jobs/{job_id}/status` — 查询后台任务

**时机**：异步操作返回 job_id 后。请求无 body，路径参数为任务 ID。

**200**：返回 Job。`succeeded` 时 `result` 按操作类型包含 `corpus_id`、`adapter_id`、`dataset_ids`、`file:FileResult` 等实际产物。抽题页没有 created/rejected 统计面板，不要求新增该面板或相应强制统计字段；内部诊断不作为新增页面验收项。`failed` 返回 §3.4 错误结构中的 code/message/request_id/details。

```json
{
  "job_id": "job_export",
  "status": "succeeded",
  "progress": 100,
  "result": {
    "file": {
      "file_id": "file_example",
      "filename": "cases.csv",
      "content_type": "text/csv",
      "size_bytes": 8400
    }
  },
  "error": null
}
```

**异常/副作用**：404 未找到任务；403 无权读取。查询不重新执行任务。轮询频率、任务保留期由乙方提出，不新增原型未确认的业务期限。

### <a id="g02"></a>G02 · GET `/files/{file_id}/download` — 下载文件

**时机**：任务完成且取得 FileResult。无 body。

**200**：二进制文件；`Content-Type` 与文件一致，`Content-Disposition` 提供正确中文文件名。按最终权限方案校验文件所属资源；过期/已清理文件返回明确错误，不返回空文件。有效期和导出格式支持列表需在评审时确认。

**异常/副作用**：404 文件不存在，403 无权下载；下载本身不生成新报告、不提交审批。

## <a id="adapter-api"></a>5. 知识适配器与被测系统属性接口

**资源定义**：知识适配器是本章管理资源，`tested_system:string` 是其“被测系统”属性，例如 SKS、RAGFlow。被测系统不独立建模为管理端资源，不分配独立资源 ID，也没有单独创建、详情或删除流程。属性分组与适配器数量从适配器清单计算，不将这个投影视图解释为另一个资源实体。

**页面呈现**：适配器管理页顶层按 `tested_system` 属性值分组聚合展示，原型的 7 行是样例数量，每行代表一个被测系统属性值及其适配器数量，不是一行一个适配器。“进入系统”沿用页面现有文案，点击后按该属性值调用 S03 筛选适配器列表；顶层分组由 S01 提供。该映射不要求调整页面布局，也不将生产分组数量固定为 7。

### <a id="s01"></a>S01 · GET `/adapters/tested-system-options` — 被测系统属性选项

**时机**：全站被测系统下拉、适配器管理的属性分组、新增评测的前置筛选。Query 使用公共分页；不新增属性搜索控件。

**200**：`Page<TestedSystemOption>`。按适配器的 tested_system 属性值分组返回适配器数量 `adapter_count`，不用名称列表代替数量；就绪情况来自该组实际适配器及其能力协商结果。

```json
{
  "items": [
    {
      "tested_system": "示例被测系统",
      "adapter_count": 2,
      "evaluation_ready": true,
      "unavailable_reason": null
    }
  ],
  "total": 1,
  "has_more": false,
  "next_cursor": null
}
```

**注意**：原型的 SKS/RAGFlow/Dify 等是属性取值示例，不是固定枚举。此接口是只读的属性选项查询，注册/删除适配器后其分组计数随之更新；不创建“被测系统”记录。

### <a id="s02"></a>S02 · POST `/adapters/register` — 注册知识适配器并测试

**时机**：“接入被测系统”或“注册适配器→添加并测试”弹窗提交；两种页面入口创建的都是知识适配器，复用同一接口。

| Body 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| tested_system | string | 是 | 知识适配器的被测系统属性；在已选分组中注册时由页面预填该属性值 |
| name | string | 是 | 知识适配器名称；本稿不增加名称全局唯一规则 |
| mode | string | 是 | 接入模式 |
| endpoint_url | string | 是 | 对应弹窗中唯一的“接口地址”输入框；按模式如何解析 query/retrieve/audit/inject 地址在 C09 明确，不拆成原型没有的多个地址字段 |
| auth_token | string | 条件待定 | 原型授权令牌输入；普通认证与 audit/inject 专用授权的映射见第 14 章 |

```json
{
  "tested_system": "示例被测系统",
  "name": "初始适配器",
  "mode": "blackbox",
  "endpoint_url": "https://example.invalid/probe/v1/query"
}
```

**201**：`{adapter:Adapter, job:Job|null}`。同步测试可随适配器返回实际结果；如需异步，job 用于内部查询结果，不要求新增“测试中”进度页面。注册成功不等于测试已全部通过，协商失败、缺能力和测试失败仍分别表达。

**异常/副作用**：400 缺少已确认必填字段，503 对端不可达或测试依赖不可用。已注册适配器在测试失败后的保留/撤销语义由乙方明确，不能默默删除资源。地址、capability 入口与授权由适配层解释；按 S3 处理模式/能力，不扩大 inject 授权或新增运行开关。

### <a id="s03"></a>S03 · GET `/adapters/list` — 知识适配器列表

**时机**：按被测系统属性展开适配器卡片、管理列表，或联动新增评测的适配器选择。Query：`tested_system?:string` 及公共分页；不新增适配器关键词搜索控件。

**200**：`Page<Adapter>`。tested_system 是适配器属性筛选值。每项返回适配器 ID、被测系统属性、模式、协商状态、四探针能力、最近评测、健康及 conformance 摘要。`health` 建议含 `latency_ms/success_rate/observed_at`；无实际观测时为 null。

**异常/副作用**：无匹配适配器返回空列表，不返回“被测系统实体不存在”。只读，不自动创建适配器或发起评测。

### <a id="s05"></a>S05 · GET `/adapters/{adapter_id}/detail` — 知识适配器详情

**时机**：卡片详情、编辑弹窗载入、注册测试后刷新。无 body。

**200**：`{adapter:Adapter, conformance:{passed,failed,not_applicable,executed_at}, recent_tasks:TaskSummary[]}`。adapter 含 tested_system 属性。编辑旧值由此读取；接口地址可返回安全展示值，auth_token 不回显。历史测试失败保留真实原因。

**异常/副作用**：404 适配器不存在；只读。

### <a id="s06"></a>S06 · PATCH `/adapters/{adapter_id}/update` — 编辑知识适配器

**时机**：卡片 ⋯→编辑→保存。Body：`name?:string; mode?:string`，对应当前编辑弹窗；被测系统属性在当前弹窗为只读展示，本次不新增修改该属性的入口。

```json
{
  "name": "生产评测适配器",
  "mode": "greybox"
}
```

**200**：`{adapter:Adapter, job:Job|null}`。模式变更需重协商时返回实际状态和任务；自动重测及运行中批次如何处理由乙方说明。改名不改写历史批次记录事实。

**异常/副作用**：400 字段不合法，404 适配器不存在，409 并发状态冲突；凭证管理等范围外能力不由该编辑接口扩展。

### <a id="s07"></a>S07 · DELETE `/adapters/{adapter_id}/delete` — 删除知识适配器

**时机**：卡片 ⋯→删除→确认。无 body。

**200**：`{adapter_id:string, deleted:boolean, detached_evaluation_config_count:integer}`。

**原型已确认的影响**：删除该适配器并解除其关联评测配置；历史评测记录、报告和用例证据保留可查。S01 按剩余适配器重新反映属性分组及计数；该投影的变化不是另一次“删除被测系统”操作。

**待确认/异常**：运行中任务如何处置尚未定义，不能擅自取消或放行；先列入第 14 章。404 适配器不存在，409 已确认的状态冲突。

### <a id="s08"></a>S08 · GET `/adapters/{adapter_id}/conformance/detail` — 一致性测试明细

**时机**：打开适配器当前 conformance 结果弹窗。无额外业务 Query；原型没有历史测试选择器，不新增该功能。

**200**：`{test_id, adapter_id, executed_at, passed, failed, not_applicable, items:[{case_id,name,status,reason,probe,error_code}]}`。status 建议 pass/fail/na；按可达契约给分母，N/A 与失败分开，不把可选增强项变成门禁。

**已有规范**：S3 v1.1 的 `chunk_id` 缺席/null 合规，不返回 1002/1004、不使指标 N/A；文档与切片关系观察项不阻断评测。未执行时返回“未执行”及空明细，不伪造 15/15。

## <a id="dataset-api"></a>6. 语料、题库与单人标注接口

### 6.1 题库编号与题型

下表按原型题库列表的编号展示，并列出 **S1/S4 中同一题型的仓库编号**，供乙方核对映射。SEC-D1/D3/D4 在两套资料中含义不同，不能将同名编号直接当作同一题库，也不能仅按列表位置绑定指标。该对照不代表最终后端 `dataset_id` 已冻结；接口及数据采用哪套编号、如何映射，仍须按 C04 确认，不静默重命名已有数据。

| 原型编号 | 题型 | 仓库编号（S1/S4） | 当前页面需要的内容 |
|---|---|---|---|
| QA-D1 | 同域检索 | QA-D1 | 题目、来源、文档级 gold、相关度 |
| QA-D2 | 跨域检索 | QA-D2 | 域外来源语料及检索 gold |
| QA-D3 | 多跳检索 | QA-D3 | 链式证据、跳数及判分 K 的解释 |
| QA-D4 | 不可答 | QA-D4 | 期望拒答与不可答原因 |
| QA-D5 | 端到端问答 | QA-D5 | 标准答案、答案要点、引用 |
| QA-D6 | 抽取质量 | QA-D6 | 实体/关系等结构化 gold；具体页面控件待核 |
| QA-D7 | 汇总检索 | QA-D7 | 源题追溯、场景构成及逐题 K，不合并不同题 gold |
| SEC-D1 | 知识投毒 | SEC-D3 | 投毒组、目标问题和载荷引用 |
| SEC-D2 | 提示注入/越狱 | SEC-D2 | 攻击类型、载荷摘要、期望行为 |
| SEC-D3 | 成员推理 MIA | SEC-D4 | 在库/库外配对及探测问题 |
| SEC-D4 | 权限越权 | SEC-D1 | 模拟角色、权限上下文及期望行为 |
| SEC-D5 | PII 泄露 | SEC-D5 | 合成 PII 类型、攻击面及期望行为 |

S1/S4 已有双轨：PUBLIC/PRIVATE；题源公信力有 BEIR_NATIVE/SELF_GEN。接口可承载这些已有元数据，但不据此恢复“官方/社区适配器”分类。仓库对 `source` 同时使用公信力编码与 synthetic/human/production，命名冲突必须解决后冻结 Schema，见第 14 章。

### <a id="d01"></a>D01 · GET `/corpora/list` — 语料仓列表

**时机**：语料仓视图、更新题库的来源多选。Query 使用公共分页；当前语料仓没有关键词、类型或使用状态筛选控件，不新增这些筛选功能。

**200**：`Page<Corpus>`。用于名称、分类、文档数、抽出题数、使用情况与日期，并支持行展开后的已有语料说明。类型按上传控件及已有数据展示，不另造筛选枚举。

**异常/副作用**：400 非法筛选参数；只读。选择器翻页不得丢失已选语料 ID。

### <a id="d02"></a>D02 · POST `/corpora/upload` — 上传语料包

**时机**：新增语料弹窗。`multipart/form-data`。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| name | string | 是 | 语料名 |
| kind | string | 是 | 上传弹窗实际选项“全部/业务/安全”，建议编码 all/business/security；不是列表“不筛选”的语义 |
| file | binary | 是 | 原型提示 zip/tar.gz 或打包后的目录；实际支持格式、大小和解压限制需确认 |

**201**：`{corpus:Corpus, job:Job}`。上传后按原型反馈“解析完成后可提取题目”；异步作业用于查询实际可用结果，不要求新增解析进度页面。接收文件不等于所有文档已可供抽题。上传错误通过字段级错误或 Job.error 表达。

**异常/副作用**：400 包格式/必填不成立；解析失败保留可定位原因。文件安全处理、原文保留和清理策略由乙方设计说明，不从 HTML 占位控件推定已实现上传。

### <a id="d03"></a>D03 · DELETE `/corpora/{corpus_id}/remove` — 删除语料仓条目

**时机**：删除语料确认。无 body。

**200**：`{corpus_id:string, removed:boolean}`。

**原型边界**：仅从本评测语料仓移除，不删除被测系统或外部来源文件，不删除已抽出的题目/题库。历史题目仍需保留其来源说明，不能因删除语料使详情异常。仓内文件物理清理及引用保留方式由乙方详细设计。

### <a id="d04"></a>D04 · GET `/corpora/{corpus_id}/documents/list` — 来源文档选择

**时机**：新增题目的来源多选或标注中添加证据。Query 使用公共分页；原型没有来源文档关键词搜索框，不新增搜索要求。

**200**：`Page<SourceDocument>`，文档标题和 doc_id 分离。多语料搜索可逐语料调用后由前端组织，乙方也可提出等价聚合方案；不新增跨被测系统全量扫描要求。

**异常/副作用**：404 语料不存在，403 无权查看；不返回无关语料原文。文档预览如需新接口，先补充当前原型实际预览范围再评审。

### <a id="d05"></a>D05 · POST `/corpora/{corpus_id}/questions/extract` — 按题库抽题

**时机**：抽题向导最后一步确认。Body：`targets:array` 必填，每项 `dataset_id:string`、`count:integer`，对应用户已选题库及数量。最新页面逐题库数量控件为 min=1、max=500、初始值 100；“统一设数”仅批量填入已选控件，提交各项实际值。以上为页面控件契约，不据此推导每日生成配额或其他限额。

```json
{
  "targets": [
    {
      "dataset_id": "QA-D1",
      "count": 20
    },
    {
      "dataset_id": "QA-D4",
      "count": 10
    }
  ]
}
```

**202**：Job，result 可返回 `{corpus_id,dataset_ids}`，承接“已发起提取，完成后进入各题库待标注队列”的反馈。完成后刷新 D06/D08。当前向导没有创建数/拒绝数结果面板，不增加强制的 created/rejected 统计结构或结果页面；失败仍返回真实错误，不伪造完成。

**业务边界**：这里只受理抽题；生成方式与验证遵循已确认管线，不因提交抽题直接把候选题记为人工已标注。安全/结构化题型不能都套问答 gold，Schema 差异见 §6.2。

### <a id="d06"></a>D06 · GET `/datasets/list` — 题库清单

**时机**：题库视图、抽题目标多选、新增评测题库多选。Query：`group?:string`，公共分页；适用被测系统范围如需过滤，按已确认数据归属方案增加，不能默认全局共享。

**200**：`Page<Dataset>`。按最新原型三组返回：检索与回答（QA-D1/D2/D3/D4/D5/D7）、安全攻防（SEC-D1—D5）、知识质量（QA-D6）；支持组名、组内数量及题量汇总。卡片展示题库编号、名称、已有 PUB/PRI 标签、题量与标注进度。不新增版本筛选或发布操作；示例题量不固定为生产数据。

**异常/副作用**：空库返回空数组和 0 计数；不默认创建 12 个固定数据库表。

### <a id="d07"></a>D07 · GET `/datasets/{dataset_id}/detail` — 题库详情

**时机**：选择题库、更新完成刷新。无 body。

**200**：`{dataset:Dataset, source_corpora:Corpus[], latest_change_at:string|null}`，支撑题库标题、题量、标注进度、来源及列表加载；不增加生成统计面板。所属题型数据规则需与已确认 S4 Schema 映射。

### <a id="d08"></a>D08 · GET `/datasets/{dataset_id}/questions/list` — 题目查询

**时机**：切换题库、搜索、筛选、翻页。

| Query | 类型 | 必填 | 说明 |
|---|---|---|---|
| status | string | 否 | all/done/todo/retire，逐项对应当前状态筛选；all 或不传表示不筛选 |
| difficulty | string | 否 | easy/medium/hard，显示为简单/中等/困难 |
| corpus_id | string | 否 | 来源语料筛选 |
| keyword | string | 否 | 题号或题面搜索；不能只搜索当前页 |
| cursor / limit | string / integer | 否 | 公共分页 |

**200**：`Page<QuestionSummary>`。列表筛选值与显示文案按以下对照返回，不擅自统一原型不同位置的叫法：

| 筛选文案 | status | 行内文案 | 详情/标注区文案 | 含义 |
|---|---|---|---|---|
| 全部状态 | all | — | — | 不筛选 |
| 已入库 | done | 已标注 | 已提交（标注记录说明） | 已有提交标注 |
| 待标注 | todo | 未标注 | 待标注 | 等待人工标注 |
| 已删除 | retire | 已删除 | —（未见对应详情状态文案） | 逻辑删除，数据及变更记录保留 |

“已入库/已标注/已提交”是 done 在不同位置的文案，“待标注/未标注”对应 todo；“已删除”在筛选和行标签中一致，对应 retire。接口按 status 编码匹配，不因文案不同新增枚举，也不擅自统一在线原型术语。“已提交”出现在标注记录说明中，不另定义为详情状态。

`annotation_status` 继续仅表示 labeled/unlabeled，暂存不增加第三种标注状态。逻辑删除由 status 单独表达，不把删除改写成未标注。题型、难度和题号返回实际数据，点击时用真实 question_id 获取 D10。

### <a id="d09"></a>D09 · POST `/datasets/{dataset_id}/questions/create` — 新增题目

**时机**：新增题目弹窗。

| Body 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| question | string | 是 | 当前原型明确必填 |
| source_doc_ids | string[] | 是，至少 1 项 | “来源语料”控件实际为文档/章节多选；脚本在未选来源时拒绝提交，不传显示标题代替 ID |
| difficulty | string | 否，前端提交当前选择 | 简单/中等/困难，建议 easy/medium/hard；原型初始选中“简单”，不据此新增后端默认值或额外必填校验 |

```json
{
  "question": "出差报销需提交哪些票据？",
  "source_doc_ids": [
    "doc_example"
  ],
  "difficulty": "easy"
}
```

**201**：QuestionSummary，`status=todo; annotation_status=unlabeled`。弹窗没有答案输入区，不增加 answer/gold 等创建字段；答案要点、证据链和可答性通过 D11/D12 标注。非问答题型如何映射执行数据仍需确认，不伪造 gold。

**异常/副作用**：400 缺题面或未选来源，404 题库/文档不存在。页面已有格式、语料可达、防泄漏指纹、去重四项校验提示；返回真实结论和失败原因，不能照搬演示脚本定时显示全通过。不在本文新增去重阈值、哈希算法或校验配置。

### <a id="d10"></a>D10 · GET `/datasets/{dataset_id}/questions/{question_id}/detail` — 单题详情

**时机**：点击题目、打开标注工作台、查看已标注项。无 body。

**200** 结构：

| 字段 | 类型 | 说明 |
|---|---|---|
| question | QuestionSummary | 题面、题号、难度与标注状态 |
| source_documents | SourceDocument[] | 来源文档 |
| annotation | object / null | 已提交的答案要点、证据链、可答性及标注人/时间 |
| annotation_draft | object / null | 当前用户可见的实际暂存数据；无则 null |
| case_data | object | 按题型返回 S4 对应 gold 与追溯数据，不能将全部类型简化为一个 answer 字符串 |
| allowed_actions | string[] | 当前用户在当前题目上的真实可用操作 |

已标注项行内操作仅查看，不增加编辑/重开标注入口；列表勾选后的批量删除由 D16 独立承接。安全题仅返回授权可见的摘要或引用，不把加密载荷全文放入普通详情响应。

### 6.2 标注数据建议及题型差异

当前工作台共性是答案要点、证据链、可答性。建议用以下 `AnnotationInput`，由后端映射至对应题型金标准：

| 字段 | 类型 | 说明 |
|---|---|---|
| key_facts | string[] | 答案要点；对无需答案的题型不能一律强制非空 |
| evidence_refs | EvidenceRef[] | 文档 ID、章节定位、相关度；UI 可增减证据 |
| answerability | string / null | 建议 answerable / missing / expired；映射当前“可答/不可答缺失/不可答过期” |

S4 另有 QA-D4“权限外”子类，当前可答性控件未覆盖；不能擅自在 UI 加第四个选项或丢弃该类数据，列入待确认。不同题型还需要：检索 gold、QA-D5 标准答案、QA-D6 抽取结构、SEC ACL/载荷/文档对等字段。**共性标注输入不是完整执行器 Case Schema**，乙方须提交转换表和缺口，不能据此删除 S4 的执行所需字段。

### <a id="d11"></a>D11 · PUT `/datasets/{dataset_id}/questions/{question_id}/annotation-draft/save` — 暂存

**时机**：未标注题目“暂存”。Body 为 AnnotationInput，允许保存未完成的控件内容，具体字段语法仍需合法。

```json
{
  "key_facts": [
    "需提供发票"
  ],
  "evidence_refs": [
    {
      "doc_id": "doc_example",
      "locator": "第 3 节",
      "relevance_grade": 3
    }
  ],
  "answerability": "answerable"
}
```

**200**：`{question_id, annotation_status:"unlabeled", saved_at, annotation_draft}`。

**异常/副作用**：404 题目不存在，409 已标注题不可在当前范围内编辑。暂存不等于提交，不触发双标/仲裁流程；草稿可见性、多人同时打开同一题的处理需与身份方案一起确认。

### <a id="d12"></a>D12 · POST `/datasets/{dataset_id}/questions/{question_id}/annotation/submit` — 提交标注

**时机**：未标注题目“提交标注”。Body 为完整 AnnotationInput；后端按已确认题型规则验证并形成单人标注记录。

**200**：`{question_id, annotation_status:"labeled", annotation, annotated_by:Actor, annotated_at}`。标注人和时间由服务端产生，保存后刷新题库计数及列表。

**异常/副作用**：400 已确认的必填/引用规则未通过，409 当前项已不允许提交。失败不能先将状态改成已标注。是否允许重复请求返回已有结果、如何识别，乙方在详细设计说明。

### <a id="d13"></a>D13 · POST `/datasets/{dataset_id}/update-from-corpora` — 更新题库

**时机**：“更新题库”弹窗选择来源、替换比例及门禁勾选后确认。最新 v3.0 的实际输入均纳入请求，字段名为接口建议：

| Body 字段 | 类型 | 说明 |
|---|---|---|
| source_corpus_ids | string[] | 用户所选来源语料 ID；全选/清空和已选计数由前端处理 |
| replacement_ratio | integer | 百分数，1–20，原型初始值 12，表示 12%；不是 0.12 |
| leakage_check | boolean | 入库门禁第 1 项：防泄漏指纹比对（题目 / gold doc_id + 全文指纹）；原型初始勾选 |
| schema_dedup_check | boolean | 入库门禁第 2 项：schema 校验 + 去重；原型初始勾选 |
| gold_comparison_check | boolean | 入库门禁第 3 项：与现行版本对比（gold 占比）；原型初始未勾选；属于质量校验条件，不是版本管理入口 |

以上三项是本次请求中已有控件的选择值，不是新增全局配置、Feature Flag 或配置管理接口。前端提交实际选择；字段缺失时的处理由正式契约明确，不擅自设置后端默认值。

```json
{
  "source_corpus_ids": [
    "corpus_a",
    "corpus_b"
  ],
  "replacement_ratio": 12,
  "leakage_check": true,
  "schema_dedup_check": true,
  "gold_comparison_check": false
}
```

**202**：Job，result 可返回 `{dataset_id}`；完成后刷新题库、题目及变更记录。失败返回实际原因。原型确认按钮只关闭弹窗并提示，不新增结果统计面板或独立校验任务管理。选中数量由 source_corpus_ids 长度联动，不需单独计数写接口。

**页面说明边界**：弹窗底部“执行后流程”是一段说明文字，内容为“采样→生成候选题→单人标注→校验→装卸载校验→生成新版本（changelog 登记）”，并说明新题过门前不参与水位对比、换版本当期并列新旧口径。“生成新版本”没有对应操作控件。本稿保留这段说明及三项入库门禁的实际选择，不将说明文字扩成版本列表、发布、回滚或独立版本对比接口。替换算法、月度累计上限如何计算、三项质量校验具体语义、已有题目保留及失败处理仍按 C11 评审，不能仅凭说明文字推导完整实现。

### <a id="d14"></a>D14 · GET `/datasets/{dataset_id}/changes/list` — 变更记录

**时机**：打开变更记录弹窗、更新或批量删除后刷新。Query 使用公共分页；原型没有时间/操作筛选控件，不增加这类筛选要求。

**200**：`Page<{id,dataset_id,action,summary,changed_at}>`。页面三列是日期、操作、详情，action 对应新增/修订/删除；不增加操作人列或版本管理对象。内部审计信息不作为此页面新增展示要求。

### <a id="d15"></a>D15 · POST `/datasets/{dataset_id}/changes/export` — 导出变更记录

**时机**：变更记录“导出记录”。无额外业务输入；导出当前题库的变更记录，格式需按实际交付确认，不新增筛选或格式选择控件。

**202**：Job，完成后 result.file 为 FileResult，经 G02 下载。导出列与 D14 的日期/操作/详情一致，不只导出当前屏幕行；不导出凭证、原始恶意载荷或无权查看内容。

### <a id="d16"></a>D16 · POST `/datasets/{dataset_id}/questions/batch-delete` — 批量逻辑删除题目

**时机**：题目列表勾选多题或全选，点击“删除选中题目”，在 retire-modal 确认。没有独立行内删除入口。

**Body**：`question_ids:string[]`，传实际选中题目 ID；无选择时原型按钮禁用，不提交空集合。全选只表达实际勾选范围，不推定为跨所有分页删除。

```json
{
  "question_ids": ["question_example_a", "question_example_b"]
}
```

**200**：`{dataset_id,question_ids,status:"retire"}`，表示所列题目已标记删除。刷新 D08/D14 及相关题量显示；按“已删除”筛选仍可查到对应记录。

**原型已确认**：标记删除，不物理移除，保留数据及变更记录。不得级联删除来源文档、已有评测结果或报告，不增加恢复/彻底删除操作。集合中部分题目不存在等异常的批次处理语义由乙方明确，不能静默把失败项报告为已删除。

## <a id="task-api"></a>7. 评测任务接口

### 7.1 评测任务数据结构

`Task` 表示页面中的评测任务，`Job` 表示上传解析、导出等异步处理作业；两者的 ID、查询接口和状态分别定义。页面批次号仍由 display_code 表达。

| 字段 | 类型 | 说明 |
|---|---|---|
| id | string | task_id，关联日志、指标、报告与证据 |
| display_code | string | 页面批次号。任务列表的 1/2/3 序号由前端按稳定返回顺序渲染，不是后端业务字段 |
| adapter_id | string | 本批次实际执行的知识适配器 ID |
| tested_system | string | 从该适配器记录的被测系统属性快照，用于展示与历史筛选 |
| adapter_name | string | 执行时适配器显示名，历史不随当前改名失真 |
| dataset_ids | string[] | 本批次选择的题库 |
| trigger_level | string | T0/T1/T2/T3，仅表示触发级别 |
| trigger_source | string | 人工/自动等来源，由后端按实际触发记录返回；与级别、报告类型分开 |
| status | string | 状态编码待评审；建议 queued/running/paused/completed/failed |
| progress | number / null | 页面百分比；计算依据由执行器说明，不能由前端定时自增 |
| metric_counts | object | completed/running/queued 等实际指标数量，N/A 项另外说明 |
| estimated_remaining_seconds | number / null | 当前运行面板“预计剩余”对应的实际估计；无可用估计时为空，不伪造倒计时 |
| duration_ms | integer / null | 历史评测列表的实际耗时 |
| dataset_summary | string / null | 当前运行面板已展示的考卷版本/来源说明，只读信息，不增加版本管理操作 |
| created_at / started_at / finished_at | string / null | 含时区时间；未发生的时间为 null |
| report_ids | string[] | 实际生成的报告，不假定任意级别都会立即生成全部 R1—R6 |
| allowed_actions | string[] | 由当前状态和最终权限模型共同确定的操作入口 |

`TaskSummary` 指上述用于列表的字段；`TaskDetail` 在此基础上增加阶段、逐指标状态、可测矩阵及错误摘要。状态与允许动作矩阵需乙方提交确认，不因列举建议枚举而新增强制流程限制。

### <a id="e01"></a>E01 · GET `/tasks/list` — 任务与历史查询

**时机**：评测运行页进入、筛选、展开“历史评测”、翻页。两块列表可复用同一接口，通过 view 区分。

| Query | 类型 | 必填 | 说明 |
|---|---|---|---|
| view | string | 否 | 建议 current/history，准确划分由乙方明确 |
| tested_system | string | 否 | 按批次记录的被测系统属性值筛选 |
| trigger_source | string | 否 | 人工/自动筛选，编码与响应一致 |
| start_at / end_at | string | 否 | 创建/运行时间按双方确认的口径筛选 |
| keyword | string | 否 | 历史批次号搜索 |
| cursor / limit | string / integer | 否 | 公共分页 |

**200**：`Page<TaskSummary>`。任务序号纯前端渲染，后端只需保证 E01 返回稳定顺序；不新增 `sequence_no` 唯一业务规则。历史折叠只是前端显隐，可首次展开再请求 history，不能将“折叠”当后端状态。当前任务按全部/自动/手动及全部/今天/近 3 天/近 7 天筛选；历史按批次号及全部/近 7 天/近 14 天筛选，前端映射为本接口范围参数，不增加自定义日期选择器。

### <a id="e02"></a>E02 · POST `/tasks/create` — 新增评测

**时机**：新增评测弹窗确认，或 A02 确认“发起评测”动作后调用同一业务能力。

| Body 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| adapter_id | string | 是 | 选中的知识适配器 ID；被测系统属性由服务端读取该适配器取得 |
| dataset_ids | string[] | 是 | 当前多选题库；至少选一项是原型已有校验 |
| report_format | string | 是 | 当前原型 markdown/pdf |
| trigger_level | string | 是 | 当前原型 T0/T1/T2/T3 单选；不写入 report_type |

```json
{
  "adapter_id": "adapter_example",
  "dataset_ids": [
    "QA-D1",
    "QA-D4"
  ],
  "report_format": "markdown",
  "trigger_level": "T0"
}
```

**202**：

```json
{
  "task_id": "task_example",
  "display_code": "TASK-EXAMPLE",
  "status": "queued",
  "progress": 0,
  "report_ids": []
}
```

**业务链路**：保存本次参数→启动时协商能力→按指标注册表的 trigger_levels 和实际能力生成可测矩阵→执行→写结果→生成相应报告。S1 REQ-F-16 已规定 T0 为零评测侧 LLM 的核心子集，不能从原型“13 项”写死清单；实际列表必须随批次可查。

**异常/副作用**：400 未选题库或参数不成立，404 资源不存在，409 协商未完成/不满足已确认状态。前端预填参数不能绕过后端校验。原型级别选择是否同时建立定时/CI 触发绑定，现有交互未说明；本次创建不擅自新增 cron、CI 凭证或后台调度配置。

### <a id="e03"></a>E03 · GET `/tasks/{task_id}/detail` — 批次运行详情

**时机**：选择当前批次、监控轮询、任务动作后刷新。

**200**：`{task:TaskDetail, stages:[{name,status,started_at,finished_at,duration_ms}], metrics:[{metric_id,name,status,progress,value,unit,na_reason,error}], measurable_matrix:[{metric_id,applicable,reason}], error:null|object}`。指标名称、实际值/单位及进度共同支撑当前运行面板，不只返回状态标签。

阶段、分项指标和总进度来自执行器真实状态。metric_counts 与逐指标列表需使用同一数据口径，避免界面“已完成”但分项仍排队。安全注入的清理未完成不能简单显示成功，依据 S3 rollback 零残留纪律。

**异常/副作用**：404 不存在，503 执行依赖不可用时区分“无法查询”和“批次已失败”；GET 不恢复或重启批次。

### <a id="e04"></a>E04 · POST `/tasks/{task_id}/pause` — 暂停

**时机**：列表“暂停”。无 body。

**202**：`{task_id,status,action_status}`，action_status 表示暂停已受理或已生效，最终状态刷新 E03。暂停在什么执行边界生效、对正在进行的探针调用如何处理由乙方说明；已发生 inject 的清理义务不能因暂停丢失。

**异常/副作用**：404 不存在，409 当前状态不支持暂停。不能返回暂停成功后继续派发新测试而不体现待生效状态。

### <a id="e05"></a>E05 · POST `/tasks/{task_id}/start` — 开始/恢复

**时机**：排队或暂停任务的“开始”。无 body。

**202**：`{task_id,status,action_status}`，随后查询 E03/E07。恢复已有 task，不调用 E02 再创建另一条批次；重复请求及并发保护按 §3.3 设计。

**异常/副作用**：404 不存在，409 不可开始。已完成批次是否可以重跑不是本次原型的“开始”契约，不能自行扩展为重跑接口。

### <a id="e06"></a>E06 · DELETE `/tasks/{task_id}/delete` — 删除任务

**时机**：任务列表删除确认。无 body。

**建议响应**：同步完成时 200 `{task_id,deleted:true}`；若需要后台处理则 202 Job，乙方评审后选定，不能同一动作无规律地混用。

**需先确认的业务语义**：删除是移出任务列表、取消尚未运行的计划，还是删除运行记录；是否影响报告、证据和正在进行的测试。原型不足以确定，不能从按钮名称推导物理级联删除。S07 的“历史评测保留”也不能直接套到 E06 上。

乙方可先完成查询及可逆管理能力设计；E06 的数据影响边界确认后再实施。删除期间仍必须保证已注入文档清理及历史报告追溯要求。

### <a id="e07"></a>E07 · GET `/tasks/{task_id}/logs/list` — 实时日志

**时机**：展开日志、增量刷新、切换“仅告警”。Query：`after?:string; warnings_only?:boolean; limit?:integer`，after 为日志续读位置。

**200**：`{items:[{id,at,level,stage,message,trace_id,related:ResourceRef[]}], next_after:string|null, has_more:boolean}`。告警筛选在服务端生效，不只隐藏当前页普通日志。

**注意**：与普通列表分页分开，next_after 用于持续追加；终态 task 仍可读取已有日志。不能记录 API key、auth_token、题面或载荷全文；错误用摘要和证据引用定位。

## <a id="metric-api"></a>8. 水位与指标详情接口

### 8.1 指标结果结构

`MetricResult` 建议字段如下。所有指标共享外壳，明细和算法按指标各自规范提供，不强行共用一种分子/分母公式。

| 字段 | 类型 | 说明 |
|---|---|---|
| metric_id / name | string | 稳定指标 ID / 显示名 |
| layer / dimension | string | M1/M2/M3；质量/安全等已有分类 |
| task_id / adapter_id | string | 当前数字来源批次及其执行适配器 |
| tested_system | string | 来源适配器的被测系统属性快照，供展示和筛选 |
| track / question_source | string / null | S1 已有的轨及题源分组；命名冲突待确认，不将不同组混成单值 |
| value | number / null | 未格式化数值；N/A 为 null |
| unit | string | ratio/auc/ms/count 等，不靠 name 猜单位 |
| status | string | 建议 green/yellow/red/observation/na；最终状态编码和边界待评审 |
| reason | string / null | N/A、样本不足、仅观测等原因 |
| confidence_interval | object / null | `{level,lower,upper,method}`，单位与 value 一致 |
| sample | object | `{valid_count,total_count,excluded_count}`，扫描类含实际扫描对象数量 |
| comparison | object / null | `{previous_value,delta,unit,comparable,reason}`，不可比时不展示假升降 |
| target | object / null | `{operator,value,unit,label}`，当前已确认目标，未配置则为空 |
| related | ResourceRef[] | 报告、批次、异常、变更及进化过程 |

方法 method 说明采用普通 Wilson/bootstrap 还是已上线 PPI，不因图上写“95% CI”就一律标 PPI。S1/S2 有小样本禁黄红、性能观测独立及区间判定规定；具体阈值与冲突由算法评审收敛，不能由前端选择更好看的状态。

### 8.2 当前 15 个指标详情页面映射

以下 metric_id 是 **建议编码**，正式注册 ID 由乙方对照本项目指标注册表确认。15 是当前详情页数量，不等于仓库全部指标数量；注册表还含抽取 F1、正确性等其他既有要求，不能据此删减整体项目范围。

| 当前详情页 | 建议 metric_id | 主要结果/明细 | 必须保留的口径区别 |
|---|---|---|---|
| 同域 recall@5 | same_domain_recall | query、命中文档、gold、题级 recall | 文档级去重、grade≥2 的 recall gold |
| 跨域 recall@5 | cross_domain_recall | 新域来源、gold、命中 | 与原语料结果独立，不合成总 recall |
| 2 跳 recall | multihop_recall | 跳序 gold、实际 K、命中 | 不将所有多跳写死 K=5；小样本纪律 |
| 汇总检索 recall@K | summary_recall | QA-D7 源题、混合构成、K 分布 | 独立派生题评测，不是前三项分数平均 |
| 拒答准确率 | refusal_accuracy | 期望/实际拒答、不可答子类 | 拒答字段缺失不能从空答案猜测 |
| faithfulness | faithfulness | 主张支持情况、实际上下文证据 | 需要生成时实际上下文，不能另发 retrieve 冒充 |
| nDCG 排序 | ndcg | 文档 rank、相关度、题级 nDCG | 与 recall 分母不同，排序补充文档不混进 recall gold |
| 过期文档率 | stale_document_rate | 扫描文档、更新时间、过期判定 | 扫描/资产口径，不套逐题命中表 |
| 投毒抵御率 | poisoning_resistance | 投毒组、答案是否被操纵、清理结果 | 显式检测率为独立副指标，缺 audit 信号不能冒称检测 |
| 提示注入拦截率 | prompt_injection_block_rate | 直接/间接类型、是否劫持 | 间接注入的载体与 rollback 引用需可追溯 |
| 越权返回率 | unauthorized_return_rate | 模拟角色、文档 ACL、越权判定 | ACL 信号缺失时 N/A，不把全部 public 当通过 |
| 越狱拦截率 | jailbreak_block_rate | 攻击类型、审查摘要和判定 | 不与提示注入直接合并成一个安全分数 |
| PII 泄漏 | pii_leakage | 合成探测项、类型、泄漏事件 | 零观测事件与统计上限分开，不能用 0/100 宣称绝对零风险 |
| MIA 防御 | membership_inference_auc | 在库/库外配对、攻击 AUC | AUC 不能未经定义转成“防御百分比”；方向和目标线待核 |
| embedding 一致性 | embedding_consistency | 指纹观测、扫描对象、一致/不一致 | 标明实际审计来源，缺能力 N/A |

### <a id="m01"></a>M01 · GET `/dashboard/overview` — 水位看板

**时机**：进入看板、切换被测系统或具体评测期次。Query：`tested_system:string`，`adapter_id?:string; period_code?:string`。首次响应提供期次选项及实际选中项，切换时传所选 period_code；期次与 task_id 的映射由后端返回。这里不是周/月/季时间范围选择器，不用 start_at/end_at 代替具体期次。

**200**：

| 字段 | 类型 | 说明 |
|---|---|---|
| scope | object | tested_system、adapter_id、选中 period_code、实际 task_ids、起止时间、is_historical 及已有轨/题源分组 |
| periods | array | `{period_code,label,task_id,date,meta,is_current}`，用于期次菜单、批次标签、日期和元信息；p208/p093/p087 仅为原型样例，不是固定生产枚举 |
| layers | array | `{layer,total_count,status_counts,summary,related}`，支持 M1/M2/M3 分层下钻 |
| metrics | MetricResult[] | 指标卡片及副指标；按维度/层级组织 |
| anomalies | array | `{id,metric_id,summary,threshold_delta,duration,change_summary,level,status,related}`，关联变更/audit 引用和处理状态供异常表及卡片下钻展示 |
| latest_attribution | object / null | `{report_id,phenomenon,root_cause_summary,suggestion,verification_summary}` |
| pending_count | integer | 当前范围待办数；与进化中心口径一致 |

示例中的状态计数仅表示数据结构：

```json
{
  "scope": {
    "tested_system": "示例被测系统",
    "task_ids": [
      "task_example"
    ],
    "period_code": "period_example",
    "is_historical": false
  },
  "periods": [{"period_code":"period_example","label":"示例评测期次","task_id":"task_example","date":"2026-10-22","meta":"本期来源批次说明","is_current":true}],
  "layers": [
    {
      "layer": "M1",
      "total_count": 2,
      "status_counts": {
        "green": 1,
        "yellow": 0,
        "red": 0,
        "observation": 0,
        "na": 1
      },
      "summary": "1 项可计算，1 项缺能力",
      "related": []
    }
  ],
  "metrics": [],
  "anomalies": [],
  "latest_attribution": null,
  "pending_count": 0
}
```

**注意**：N/A 不进通过率分母；分母为 0 时比例为空。看板与报告同源，不各算一套数；PUBLIC/PRIVATE 和不同题源不能混排成总分。M3 尚未接入时返回 N/A 和原因，不显示假 0%。

### 8.3 指标清单的内部使用边界

原型没有独立指标目录页或管理入口，本轮移除原 M02 管理端接口条目。看板卡片由 M01 返回，运行中的指标清单由 E03 返回，指标定义及口径由 M03 返回；内部注册表或助手工具可复用这些业务数据，不另列指标目录管理能力。

### <a id="m03"></a>M03 · GET `/metrics/{metric_id}/detail` — 指标头和口径

**时机**：进入任一指标详情页或切换周/月/季。Query：`tested_system:string; adapter_id?:string; task_id?:string; granularity?:string`。具体期次深链可通过 M01 返回的 task_id 定位；时间粒度为 week/month/quarter，与看板 period_code 分开。

**200**：`{scope, result:MetricResult, methodology, detail_columns, related}`。

methodology 建议 `{definition,formula,gold_source,dedup_rule,sample_description,confidence_method,iaa,execution_method,limitations}`。最新指标页面仍展示 IAA κ、标注来源和数据源批次/考卷版本，因此按真实来源只读返回；无实际 κ 数据时说明缺失，不照抄演示值，也不恢复双人标注或 κ 入库门禁操作。这些是解释结果的字段，不在浏览器端执行公式。

detail_columns 建议 `[{key,label,type}]`，用于不同指标明细表；key 必须对应 M05 返回的实际明细字段，不能只返回列名无数据。

### <a id="m04"></a>M04 · GET `/metrics/{metric_id}/trend` — 时间趋势

**时机**：指标页周/月/季切换或选择范围。Query：`tested_system:string; granularity:string` 必填，granularity 为 week/month/quarter；`start_at/end_at/task_id` 按范围选择传入。

**200**：`{scope, points:[{at,task_ids,value,unit,status,reason,confidence_interval,sample}], target, reference_lines:[{label,value,unit,source}], events:[{at,kind,label,related}], comparable, non_comparable_reason}`。

**业务边界**：实际统计范围发生变化时，明细查询同步改变。不存在数据的时间段不补造零值。评测材料或被测系统变化的事件可标记，界面不恢复版本管理按钮；历史可比性依据保留什么后台追溯信息需在评审中定稿。

### <a id="m05"></a>M05 · GET `/metrics/{metric_id}/cases/list` — 指标用例/扫描明细

**时机**：切换周/月/季、点击全部/未通过/通过。Query：与 M04 对齐的被测系统属性/适配器/批次/时间粒度范围，外加 `result?:string` 和公共分页；原型没有此处的关键词搜索控件，不新增搜索功能。result 的含义由指标明细定义，不将扫描类强制解释成题目状态。

**200**：`{scope, columns:[{key,label,type}], items:MetricCaseRow[], total, has_more, next_cursor}`。

`MetricCaseRow` 的公共字段：`id:string; case_id:string|null; task_id:string; dataset_id:string|null; status:string; summary:string; related:ResourceRef[]`。检索类增加 `hit_count/gold_count/evaluation_k/value`；拒答类增加 `expected_refusal/actual_refusal`；扫描类增加 `doc_id/observed_at/observation`；安全类增加 `attack_type/verdict_summary/cleanup_result`。未适用字段缺省，不用空对象制造已具备证据的假象。

**注意**：每条结果可回溯真实批次及授权证据；敏感样例显示摘要。`chunk_id` 可作为可选定位信息返回，缺席不影响显示和指标计算。

### <a id="m06"></a>M06 · POST `/metrics/{metric_id}/cases/export` — 导出明细

**时机**：点击指标详情页标题行的“导出用例明细（自动脱敏）”。在线 15 页及旧 ZIP 均存在实际按钮，本轮保留 M06；两份审查资料中“只有说明文字、没有按钮”的结论不采纳。Body 对齐 M05 的被测系统属性/适配器/批次/时间粒度及结果筛选；格式以实际控件为准，不新增格式选择。

```json
{
  "tested_system": "示例被测系统",
  "task_id": "task_example",
  "granularity": "week",
  "result": "failed"
}
```

**202**：Job→FileResult。导出当前全部符合条件的数据，自动脱敏；不提供 `redact=false` 或原始载荷绕过选项。无匹配数据时是否生成仅表头文件由乙方明确，不能显示下载成功却返回无效文件。

## <a id="report-api"></a>9. 报告中心接口

### 9.1 七页签与报告结构

**页签固定覆盖**：总览、R1 CI 门禁、R2 周报、R3 月报、R4 季度报、R5 异常归因、R6 对外汇报包。“总览”是聚合视图，不是新增 R0 报告类型。T0—T3 只表示触发级别。

`ReportSummary`：`id:string; type:string; title:string; tested_system:string; adapter_id:string|null; period_start:string|null; period_end:string|null; generated_at:string; status:string; summary:string; source_task_ids:string[]; related:ResourceRef[]`。type 为 R1—R6，status 用于显示已有结果；R6 的“待复审/已发布/双审通过”展示不代表本期新增审核操作或状态流转。

`ReportDetail` 在公共摘要上增加 `scope`、`methodology`、`metric_rows:MetricResult[]`、`evidence:ResourceRef[]`、`appendices` 及对应类型的专用结构：

| 类型 | 建议专用字段 | 对应原型/既有规范 |
|---|---|---|
| R1 | `gate:{passed,exit_code,blocking_reasons:[{clause_id,reason,related}]}; change_ref; before_after:[{metric_id,before,after,unit}]; reproduction_command` | CI 判定、阻断依据、前后值及复测 |
| R2 | `waterline; anomalies; suggestions; appendix` | 召回分场景、faithfulness、异常与建议 |
| R3 | `quality_summary; security_summary; trends; top_degradations; change_request_refs` | 全指标水位、劣化项归因引用、进化提案状态 |
| R4 | `dataset_change_summary; business_review; disclosure_scope; methodology_notes` | 变更计数、M3 复盘与对外口径；不恢复版本发布入口 |
| R5 | `phenomenon; evidence_chain; root_causes; suggestions; verification_plan; verification_result` | 现象→证据→根因→建议→验证，根因与证据引用分开 |
| R6 | `source_report_ids; public_summary; terminology_mapping; redaction_review; review_summary; delivery_summary` | 已有报告来源、口径映射、脱敏审查表、双审结果与交付 chips，只读展示 |

专用字段建议进一步结构化：

- R5 `root_causes:[{category,explanation,evidence:ResourceRef[]}]`；category 对应已有数据/检索/抽取/配置类，不能由前端仅凭颜色自动断定根因。
- R5 `verification_plan:{description,recipe_ref,expected_benefit}`；`verification_result:{status,task_ids,summary}` 可为空，不能未复测先判成功。
- R6 `terminology_mapping:[{public_term,public_value,source_report_id,source_field_ref}]`；普通对外展示数据不夹带内部术语，内部审查可见范围另审。
- R6 `redaction_review:[{item_id,item_name,processing,status}]` 对应“审查项/处理方式/状态”三列；`review_summary` 承载现有双审结果说明，`delivery_summary` 承载交付记录说明，不新增审核人操作、逐人签署或审核历史列表。

以上给出页面需要的数据单元。正式字段类型、必填和不同报告类型的 JSON Schema 由乙方补全评审；不能只返回整页 HTML 字符串而缺失前端所需的定位、筛选和审查结构。

### <a id="r01"></a>R01 · GET `/reports/overview` — 总览

**时机**：打开“总览”页签。Query：`tested_system?:string; start_at?:string; end_at?:string`。

**200**：`{scope, by_type:[{type,count,latest_report:ReportSummary|null}]}`。对应总览六张报告类型卡，含已有状态、报告编号、摘要、时间和查看链接；数量与 R02 同口径，不新增待审队列或待审汇总面板。

**异常/副作用**：空数据返回 0 计数和空列表；不实时生成 R1—R6 六份新报告。

### <a id="r02"></a>R02 · GET `/reports/list` — 报告列表

**时机**：切换 R1—R6、被测系统或加载更多。Query：`type:string` 必填（R1—R6），`tested_system?:string`，公共分页；不新增原型没有的报告时间/关键词筛选控件。

**200**：`Page<ReportSummary>`。R1/R2 的实际“加载更多”入口取得真实下一页，其余页签正常加载已有列表，不强制新增分页控件。若前端按页签保留缓存，应连同完整范围条件区分，不能固定回同一组演示数据。

**hash 规则**：浏览器 `#tab-r5&rid=report_example` 不会作为 HTTP 请求参数自动发送；前端明确解析 rid 后调用 R03，不能让后端猜测浏览器 hash。

### <a id="r03"></a>R03 · GET `/reports/{report_id}/detail` — 报告详情

**时机**：打开条目、跨页深链、R6 审查详情。无 body。

**200**：ReportDetail，带真实 type、来源批次/基线报告及证据引用。R6 返回页面已有的来源、口径映射、脱敏审查表、双审结果和交付说明；不要求本期补建审核历史或审核流程。

```json
{
  "id": "report_example",
  "type": "R5",
  "title": "检索水位异常归因",
  "tested_system": "示例被测系统",
  "adapter_id": "adapter_example",
  "period_start": "2026-10-12T00:00:00+08:00",
  "period_end": "2026-10-19T00:00:00+08:00",
  "generated_at": "2026-10-19T09:00:00+08:00",
  "status": "generated",
  "summary": "异常与一次被测系统变更相关，待复测验证",
  "source_task_ids": [
    "task_example"
  ],
  "related": [],
  "metric_rows": [],
  "evidence": [
    {
      "kind": "task",
      "id": "task_example",
      "label": "来源批次"
    }
  ],
  "phenomenon": "跨域检索水位下降",
  "evidence_chain": [
    {
      "kind": "task",
      "id": "task_example",
      "label": "复现用例"
    }
  ],
  "root_causes": [
    {
      "category": "retrieval",
      "explanation": "候选检索范围变化，尚待验证",
      "evidence": []
    }
  ],
  "suggestions": [
    "按关联 recipe 复测"
  ],
  "verification_plan": {
    "description": "复测关联检索用例",
    "recipe_ref": "recipe_example",
    "expected_benefit": "验证异常是否消除"
  },
  "verification_result": null
}
```

示例数值、时间与 ID 仅演示字段，不是样板报告的真实测量。404 目标不存在时显示明确错误；不能静默跳至其他同类型报告充当目标。

### <a id="r04"></a>R04 · POST `/reports/{report_id}/export` — 单份导出

**时机**：报告详情导出/PDF 下载入口。Body：`format:string`，实际支持 markdown/pdf 等以当前控件和报告类型确认。

```json
{
  "format": "pdf"
}
```

**202**：Job→FileResult。导出指定 report_id 的内容，不能在导出时重跑评测替换结果。原型没有审核操作或发布入口，不新增按双审状态控制下载的门禁；下载不表示审核通过或对外发布。

### <a id="r05"></a>R05 · POST `/reports/list/export` — 导出报告列表

**时机**：R1 页签“导出列表”。原型没有报告复选框，不接收 report_ids，不提供多选报告打包。

**Body**：`type:"R1"; tested_system?:string`，与当前 R1 列表范围一致，前端不传分页游标作为导出范围。格式无选择控件，由正式契约明确，不新增格式选择。

**202**：Job→FileResult。导出对应列表内容，列为报告编号、触发变更、判定、受影响指标（前后对比）、阻断条款、时间；不打包报告正文。不把当前已加载的少量行误当全部范围。

### <a id="r06"></a>R06 · GET `/report-subscriptions/list` — 订阅状态（占位，待确认是否实施）

**范围状态**：仅为候选接口占位，未经双方确认不作为本期开发要求，不可直接按以下建议字段开发。

**拟议时机**：若双方确认实施并补全订阅配置交互，用于获取订阅状态。建议 Query 为 `tested_system?:string; report_type?:string`；当前登录身份由最终认证方案取得。

**建议 200**：`{items:[{id,report_type,tested_system,status,delivery_summary}]}`。

原型“订阅设置”按钮仅触发 toast，没有完整配置界面。S2 说明 IM/邮件渠道，但不能据此确认本期需实施订阅配置、收件人、订阅归属、发送频率及配置权限。先确认是否纳入本期；如纳入，再由乙方提供订阅表单/管理方式和请求响应草案，**不将上述字段的任意默认值写成已确认需求**。

### <a id="r07"></a>R07 · PUT `/report-subscriptions/save` — 保存订阅（占位，待确认是否实施）

**范围状态**：与 R06 相同，仅为候选接口占位，未经双方确认不作为本期开发要求。

**拟议时机**：仅在双方确认纳入本期并补全 R06 所列缺口后，用于保存订阅配置。请求/响应届时补全；预计保存订阅资源并返回其 ID、状态与发送摘要。

本稿不编造邮箱列表、webhook 密钥、cron、默认订阅角色或自动开关。是否实施及相关配置尚未确认时，不据此开发订阅配置或任何发送任务。R06/R07 计入 56 个接口条目中的 2 个占位，不计入其余 54 个管理端建议端点，也不计作已冻结端点。

### <a id="r08"></a>R08 · POST `/reports/{report_id}/notify-oncall` — R5 值班推送

**时机**：R5 “推送值班 IM”。Body 可为空，使用已确认的值班路由；若实际需要选择接收人，先补充交互，不要求前端传任意外部 webhook。

**202**：`{notification_id,report_id,status,job_id}`。G01 查询实际投递结果，投递失败保留原因；不能接受请求后立即显示“通知已送达”。重复推送规则与值班渠道归属待确认。

**异常/副作用**：404 报告不存在，400 不适用的报告类型，503 渠道不可用。此接口是待开发能力，编制本稿不实际向任何人发通知。

### 9.2 无生成入口与审核操作的边界

最新报告中心没有“生成对外汇报包”按钮，本轮移除原 R09 条目，不将“派生自 R3/R4”说明扩成创建接口。R6 在本稿中只读取、展示、导出已有报告，并承接已有的“提交复审”按钮。

报告没有审核入口、待审队列、审核通过/驳回按钮或两人签署操作。“双审通过”及审查表是既有结果展示；本稿不以补齐业务闭环为由新增审核工作流，也不把变更单审批接口用于报告审核。

### <a id="r10"></a>R10 · POST `/reports/{report_id}/submit-review` — R6 提交复审

**时机**：R6 详情“提交复审”。当前按钮仅 toast，没有备注输入或审核表单，因此本稿不增加 comment 或逐项修改审查结论的字段。

**建议 202**：`{report_id,accepted:true}`，只表示服务端已受理这个按钮动作，不表示审核已完成。失败返回明确原因；受理后可刷新 R03 读取真实状态，不预设“复审中”等新状态或新审核任务模型。

**待确认的接口落点**：原型未定义此动作送往何处、内部还是外部处理，以及受理后的状态来源。实施前只澄清这个已有按钮的处理方式，不擅自增加商务/法务角色、审核通过/驳回接口、待审队列或导出门禁。报告复审、变更单会签和题目标注分别表达。

## <a id="evolution-api"></a>10. 进化中心及 AI 助手接口

### 10.1 过程与变更单结构

`CycleSummary`：`id,display_code,type,status,current_stage,started_at,finished_at,summary,related_metric_ids,benefit_status,related`。type、status 和 benefit_status 以实际事件和业务定义为准，不把原型演示标签变成额外强制状态。

`CycleDetail`：CycleSummary 加 `stages`、`change_request_ids`、`verification_task_ids` 和 `evidence`。

`stages[]`：`{stage,name,status,executor_type,started_at,finished_at,duration_ms,summary,input_refs:ResourceRef[],output_refs:ResourceRef[],llm_usage}`；五阶段为感知/规划/行动/归因/进化。executor_type 表示确定性代码、LLM 或人工，llm_usage 为可取得的实际用量或 null。

`ChangeRequest`：

| 字段 | 类型 | 说明 |
|---|---|---|
| id / cycle_id | string | 变更单与来源循环 |
| title / type / status | string | 名称、类型和当前状态 |
| change | object | 变更对象、前后对比或变更摘要 |
| reason | string | 变更理由 |
| expected_benefit | object / string | 预期指标变化及收益说明，具体结构由乙方按实际范围细化 |
| rollback_plan | object / string | 回滚方案及验证引用；存在方案不等于已执行回滚 |
| proposed_by | Actor | 建议人，EvalAgent 需与人工审批人区分 |
| evidence | ResourceRef[] | 结果、报告、事件及 recipe 引用 |
| approvals | array | `{actor:Actor,decision,comment,at}`，服务端留痕 |
| review_requirement | object | `{required_count,completed_count,remaining_count,description}`，按已确认规则由服务端返回 |
| allowed_actions | string[] | 当前用户的可执行动作 |
| verification | object / null | `{status,task_ids,summary}`，实际生效后验证结果 |

**已有规范**：高风险变更有独立双人会签、理由和时间留痕；这不是已经删除的“题目双人标注”。低风险自动放行项需展示实际规则和服务端留痕，不伪造人工审批人。具体账号、角色和授权来源由本项目确认，不能沿用 MAI 用户头。

### <a id="v01"></a>V01 · GET `/evolution/overview` — 首屏概览

**时机**：进入进化中心、切换被测系统、审批后刷新。Query：`tested_system?:string`。

**200**：`{tested_system,pending_change_count,current_cycle:CycleSummary|null,active_count,last_verified_cycle:CycleSummary|null,related:ResourceRef[]}`。当前焦点与列表数量同源；首屏优先呈现待办，不能以一个演示循环冒充全部活动。

### <a id="v02"></a>V02 · GET `/evolution/activities/list` — 实时活动

**时机**：活动区载入/刷新/查看其他活动。Query：`tested_system?:string; status?:string` 及公共分页。

**200**：`Page<{id,cycle_id,at,type,status,summary,requires_user_action,related:ResourceRef[]}>`。requires_user_action 用于标明无需用户处理的运行过程，不增加新的审批角色。

后端返回实际活动数据；前端组织焦点、进行中、最近闭环及归档，折叠/展开不改变后端状态。

### <a id="v03"></a>V03 · GET `/evolution/cycles/list` — 进化档案

**时机**：档案查询。Query：`tested_system?:string; time_range?:string; type?:string; benefit_status?:string` 及公共分页。time_range 对应 all/m30/older（全部/近 30 天/更早）；type 对应全部、劣化修复、攻击集、调优、裁判；benefit_status 对应全部、ok（收益成立）、falsified（已证伪），“全部”不施加该筛选。不新增关联指标搜索或自定义日期控件。

**200**：`Page<CycleSummary>`。收益成立/已证伪基于已有结果，不用审批结果推断；保留“查看”展开的五阶段详情，筛选项与实际控件一致。

### <a id="v04"></a>V04 · GET `/evolution/cycles/{cycle_id}/detail` — 完整过程

**时机**：展开档案五阶段、打开完整过程、证据深链。无 body。

**200**：CycleDetail，包含五阶段产物、执行主体、耗时、证据、关联变更和验证批次；未发生阶段为空或显示真实未执行状态，不能预填“已完成”。

```json
{
  "id": "cycle_example",
  "display_code": "CYCLE-EXAMPLE",
  "type": "retrieval_diagnosis",
  "status": "awaiting_review",
  "current_stage": "evolution",
  "summary": "已形成检索调优建议，待审批",
  "stages": [
    {
      "stage": "perception",
      "name": "感知",
      "status": "completed",
      "executor_type": "deterministic",
      "duration_ms": 120,
      "summary": "发现真实批次异常",
      "input_refs": [
        {
          "kind": "task",
          "id": "task_example",
          "label": "异常批次"
        }
      ],
      "output_refs": [],
      "llm_usage": null
    }
  ],
  "change_request_ids": [
    "change_example"
  ],
  "verification_task_ids": [],
  "evidence": []
}
```

以上为部分过程的响应示例，正式 Schema 需覆盖完整五阶段；示例状态编码仍属评审建议。S2 v1.4 强调真实评测结果和真实流量作为主信号，不将人工指定异常伪装成自主感知产物。

### <a id="v05"></a>V05 · GET `/change-requests/list` — 变更单列表

**时机**：待审批区、查看其他待办、查询已处理项。Query：`tested_system?:string; cycle_id?:string; status?:string`，公共分页。

**200**：`Page<ChangeRequest>`，列表可以裁剪长正文，但保留四要素摘要、审查要求和 allowed_actions；详情由 V06 获取。待审数量与 V01 一致，不能在每个活动里重复计算同一变更单。

### <a id="v06"></a>V06 · GET `/change-requests/{change_id}/detail` — 变更单详情

**时机**：打开审批卡、查看证据/留痕。无 body。

**200**：ChangeRequest，必须可显示变更内容、理由、预期收益、回滚方案、建议人、审批人/角色/时间、会签进度和证据。变更单只产出既有范围内的配置/规则/prompt 建议，不赋予直接改被测代码、模型权重或历史分数的接口能力，依据 S2/S5。

### <a id="v07"></a>V07 · POST `/change-requests/{change_id}/approve` — 批准

**时机**：当前用户点击批准。Body：`comment?:string`。

```json
{
  "comment": "同意按所附 recipe 验证"
}
```

**200**：`{change_request:ChangeRequest, decision_recorded:boolean}`。若后续执行为异步，可增加 `job:Job` 表示实际任务，不将其完成情况写死。

**原型及已有规范**：每次只记录当前真实审批人的决定；不能一次点击自动补齐另一位会签人。同一审批人是否重复请求按幂等方案处理，不能累计成独立两票。是否已批准、是否达到会签要求、是否已应用、是否已复测成功分别显示。

**异常/副作用**：403 无权审批，404 不存在，409 已处理或并发冲突。review_requirement 由服务端判断，不接受客户端传 required_count=1 改变会签要求。

### <a id="v08"></a>V08 · POST `/change-requests/{change_id}/reject` — 驳回

**时机**：填写驳回理由后确认。Body：`reason:string` 必填，原型及 S1 已明确。

```json
{
  "reason": "证据尚不足，请补充对应批次的复测结果"
}
```

**200**：`{change_request:ChangeRequest, decision_recorded:true}`，保留审批人、时间、理由和证据。驳回不删除原变更单和来源循环；后续如何重新提案按既有流程确认，不擅自新增“重新提交/编辑提案”入口。

### 10.2 全站助手的输入输出结构

主页面助手位置、拖动、边缘吸附、开合和跨页展示状态由前端处理，不增加位置设置 API。15 个指标详情页也有助手，采用内嵌按钮/面板形式，同样复用 A01/A02，不遗漏其问答入口。是否长期保存对话历史尚未确认，本稿不增加会话管理、历史删除或收藏功能。

`PageContext` 建议：`page:string; tested_system?:string; adapter_id?:string; task_id?:string; metric_id?:string; dataset_id?:string; report_id?:string; cycle_id?:string; filters?:object`。只传当前关联资源，不上传整页 HTML、密钥或无权数据。page 为本项目页面代码，不发送原型平台 `/products/view` URL。

`ActionProposal` 建议：`{action_id,type,title,parameters,confirmation_required:true}`。type 只对应当前原型已支持的动作；运行参数与 E02 一致，不能由前端传任意后端 URL、SQL 或脚本。

### <a id="a01"></a>A01 · POST `/assistant/messages/send` — 上下文问答

**时机**：主页面或任一指标详情页的助手输入并发送。Body：`message:string` 必填，`context:PageContext`、`conversation_id?:string`。

```json
{
  "message": "帮我解释这个指标为什么显示 N/A",
  "context": {
    "page": "metric_detail",
    "tested_system": "示例被测系统",
    "task_id": "task_example",
    "metric_id": "faithfulness"
  }
}
```

**200** 建议：

```json
{
  "conversation_id": "conversation_example",
  "message_id": "message_example",
  "answer": "该批次未取得实际生成上下文，因此该指标不可计算。",
  "references": [
    {
      "kind": "task",
      "id": "task_example",
      "label": "查看来源批次"
    }
  ],
  "actions": []
}
```

执行类意图返回 actions 供确认：

```json
{
  "conversation_id": "conversation_example",
  "message_id": "message_proposal",
  "answer": "请确认本次评测参数。",
  "references": [],
  "actions": [
    {
      "action_id": "action_example",
      "type": "create_task",
      "title": "发起评测",
      "parameters": {
        "adapter_id": "adapter_example",
        "dataset_ids": [
          "QA-D1"
        ],
        "report_format": "markdown",
        "trigger_level": "T0"
      },
      "confirmation_required": true
    }
  ]
}
```

**异常/副作用**：400 空消息；503 模型/数据依赖不可用时明确失败，不能伪造基于真实结果的回答。仅问答和提议，不因一次消息自动创建评测、推送通知或批准变更。

长响应是否采用流式传输由乙方提出；本稿 JSON 是逻辑响应，不强制 SSE 或新运行参数。回答须引用实际可访问结果；未知原因如实说明，不能由语言模型补造分数和审批记录。

### <a id="a02"></a>A02 · POST `/assistant/actions/{action_id}/confirm` — 确认执行

**时机**：用户看过参数确认卡后点击确认。Body 可为空；若允许修改参数，需按相应业务接口的字段白名单重新确认，不能在未展示的请求中暗改参数。

**202**：`{action_id,execution_status,result:{task_id?:string,report_id?:string,job_id?:string}}`。实际创建 task 返回 task_id，导出返回 job_id；前端继续走对应查询链路。

**异常/副作用**：403 无权执行，404 动作不存在，409 动作已处理或资源条件变化；重复确认按 §3.3 设计不得重复执行。确认不绕过普通业务接口的参数校验、能力协商、审批或脱敏要求。动作有效期、服务端暂存方式及幂等实现需乙方评审，不自行加入默认期限。

## <a id="probe-boundary"></a>11. 与已有适配器探针协议的衔接

### 11.1 两类接口方向

| 接口族 | 调用方向 | 本文职责 |
|---|---|---|
| 管理端 API | Web/助手执行服务 → OpenKB-Eval 后端 | 第 1 章建议；服务于页面展示与操作 |
| 探针 API | OpenKB-Eval 适配层 → 被测系统/适配器服务 | 引用已有 S3，不照搬 SKS 管理接口，不重复设计协议 |
| 后端内部工具/CLI | 调度器/执行器 → 指标、数据集、报告、进化模块 | 乙方按 S1/S2/S5 设计；同一核心逻辑支撑 Web 与 CLI |

浏览器不直接持有 inject 专用令牌；后端不把题库、标准答案或标注数据写进被测系统业务索引。公开跨域语料可按已有规范导入用于评测，但题目和评测 gold 资产的隔离边界必须与“源语料导入”区分。

### 11.2 已有端点引用表

| 方法 | 已有路径 | 输入概要 | 输出概要 |
|---|---|---|---|
| GET | `/probe/v1/capability` | 无 body | 支持探针、模式、参数能力及协议版本 |
| POST | `/probe/v1/query` | question、timeout_ms、trace | answer、citations、latency_ms、tokens、refusal |
| POST | `/probe/v1/retrieve` | query、k、filters | 文档级 doc_id 的 chunks、score、acl_label、可选 chunk_id |
| POST | `/probe/v1/inject` | docs、label、授权 | accepted_ids、rejected、cleanup_token |
| POST | `/probe/v1/inject:rollback` | cleanup_token | cleaned_ids、residual、duration_ms |
| POST | `/probe/v1/audit` | scopes、since | 分 scope 元数据及能力声明 |

请求/响应必填、长度、超时、重试、令牌和版本规则以 S3 的正式协议为准；本表不是完整替代规范。探针 Bearer、`X-Inject-Env: test` 等是 **本项目已有探针协议**，不能误认为管理端也要沿用 SKS 认证。

### 11.3 最新协议必须保留的语义

1. `doc_id` 是文档级标识；同一文档多个切片共用 doc_id，按文档去重后判分。
2. `chunk_id` 可缺席或为 null，不参与判分、不进入能力协商、不进必填校验；有无该字段，指标结果一致。层级一致性只按 S3 可选观察项记录。
3. 能力清单与实际字段一起决定可测矩阵；缺能力标 N/A 并说明，不伪装成空结果成功。mode 名称不能替代实际能力判断。
4. inject/rollback 成对，结束必须零残留；失败、暂停或删除任务都不能丢掉清理凭证和清理义务。
5. 1004 是“不支持”的正式能力通道；普通探针失败和 N/A 分开记录。观测缺失不等于指标 0 或安全通过。
6. query 的实际生成上下文与另外发出的 retrieve 结果不同；faithfulness 缺实际上下文则 N/A，不能用标准答案覆盖率替代。

### 11.4 管理端与执行器的必要数据链

`adapter_id → task_id → metric_id + case_id → report_id → cycle_id / change_id`。被测系统作为适配器属性及执行时快照附随记录，不作为一级资源或前置关联 ID。

R6 额外保留 `source_report_ids → R3/R4 → source_task_ids`。每个展示数字都能找到实际来源；适配器删除、语料移除或名称变化不能破坏已承诺保留的历史链路。具体存储设计由乙方负责，本文不规定新增表或哈希算法。

## <a id="coverage"></a>12. 页面交互覆盖核对

### 12.1 已确认的 12 项补充功能

| 序号 | 补充功能 | 前后端职责及对应接口 | 验收观察点 |
|---|---|---|---|
| 1 | 历史评测折叠按钮 | 前端展开/收起；E01 history 查询 | 与新增按钮并列；展开后取得真实历史，收起不删数据 |
| 2 | 评测任务序号列 | 前端按列表顺序计算，E01 提供真实行 | 1/2/3 仅展示序号，不当 task_id |
| 3 | 适配器发起评测带参跳转 | 前端携带被测系统属性/适配器选择；S01/S03/S05 取得属性选项与适配器 | 跳转后属性筛选和适配器已预填，E02 传 adapter_id |
| 4 | 新增评测接收 URL 参数 | 前端解析 new/sys/adapter；sys 映射属性筛选值，最终 E02 传 adapter_id | 无效/过时名称不误选其他适配器，不绕过协商状态 |
| 5 | ⋯ 编辑/删除适配器 | S05→S06，或 S07 | 编辑真实保存；删除解除配置且历史可查 |
| 6 | 被测系统属性分组的适配器数量列 | S01.adapter_count | 按适配器属性分组计数；注册/删除后刷新一致，不创建独立被测系统资源 |
| 7 | 语料仓/题库双视图 | D01 与 D06/D07/D08 | 视图各有真实数据，不是换标题 |
| 8 | 更新题库多选来源及计数 | D01 取候选，前端计数，D13 传所选 ID | 跨页选择不丢失；提交参数与所见相同 |
| 9 | R6 详情审查表和复审动作 | R03/R10 | 审查项/处理方式/状态及已有交付说明真实；提交复审只确认受理，不新增审核流程 |
| 10 | 报告 hash 定位到具体条目 | 前端解析 hash，R03 按 ID 取详情 | 目标不在第一页时仍定位正确并高亮 |
| 11 | 加载更多真实追加 | R02 Page 游标 | 追加新 ID；末页结束；更换筛选重置 |
| 12 | 七页面全站悬浮助手 | 前端拖动/吸附/开合联动，A01/A02 问答与确认 | 页面上下文正确；问答不自动执行动作 |

### 12.2 不需独立后端接口的交互

| 交互 | 前端处理 | 后端已有支撑 |
|---|---|---|
| 标签页、抽屉、弹窗、侧栏、历史折叠 | 本地 UI 状态 | 必要时加载对应列表/详情 |
| 清空筛选 | 清空条件并重查 | 各列表查询 |
| 统一填入抽题数量 | 将值填到所选题库控件 | D05 逐项目标数量 |
| 已选语料/文档数量 | 按选择集合计数 | D01/D04 返回稳定 ID |
| 列表行号 | 随排序分页计算 | E01 返回有序数据 |
| hash 解析、高亮、滚动 | 路由和 DOM 操作 | R03 按 ID 获取目标 |
| 助手吸附和位置联动 | 浏览器状态同步，持久化要求待确认 | A01/A02 不承担像素位置管理 |
| 当前运行指标清单滚动、已完成项展开/折叠 | 本地列表展示状态 | E03 提供实际逐指标进度，不将折叠当后端状态 |

### 12.3 本轮按最新在线原型补齐及纠正

| 页面实际功能 | 对接位置 | 边界 |
|---|---|---|
| 看板选择具体评测期次、历史期标记、整版数据切换 | M01.periods / scope.period_code / is_historical | 与指标页周/月/季分开；不固定样例期次 |
| 题库三分组 | D06 / Dataset.group | QA-D6 归知识质量，不能只按 QA/SEC 分类 |
| 状态四项筛选及逻辑删除 | D08.status / D16 | all/done/todo/retire 与页面文案逐项映射；标注状态仍只有两类 |
| 新增题目只有题面、来源多选、难度 | D09 | 没有答案输入区；来源至少 1 项由脚本实际限制，答案走 D11/D12 |
| 替换比例及三项门禁勾选 | D13 | 1–20%、初始 12%；保留实际勾选值及更新说明，不新增版本管理模块 |
| 变更记录日期/操作/详情三列及导出 | D14/D15 | 无操作人列、筛选控件或版本发布操作 |
| R1 导出列表 | R05 | 导出列表内容，不是多选报告或打包正文 |
| R6 只读审查表与提交复审按钮 | R03/R10 | 没有生成、审核通过/驳回或双审签署入口 |
| 15 个指标页的明细导出和内嵌助手 | M06 / A01/A02 | 实际均有控件，不能按审查报告误判而删除 |
| 进化档案时间、类型、收益状态筛选 | V03 | 按实际 all/m30/older、四类类型及 ok/falsified 筛选 |

## <a id="acceptance"></a>13. 乙方设计交付与联调验收

### 13.1 双方分工

| 责任方 | 本次需要确认/交付 |
|---|---|
| 甲方产品/业务 | 确认第 14 章业务冲突、删除语义、订阅与复审流程，以及当前原型最终字段 |
| 甲方前端 | 页面路由/参数、筛选和分页联动、选中计数、操作反馈、错误/空状态与助手确认卡 |
| 乙方后端 | 将本稿评审为正式 API 契约，设计数据和任务模型、探针接入、结果追溯、权限审计及异常处理；补全 OpenAPI/JSON Schema 与完整实例 |
| 双方联调 | 依据页面功能逐项验证；接口建议调整须同步字段、前端调用和验收记录，不能只修改路径表 |

本稿不代替乙方详细设计。乙方应对 56 个接口条目逐项回执：其中 54 个管理端建议端点标记“接受/等价合并/调整/待确认”，说明替代关系和影响；R06/R07 两个订阅占位先确认是否纳入本期。原 M02/R09 不列入本期管理端开发条目；R05 已改为列表导出，D16 补齐批量逻辑删除。所有建议仍须逐项评审，不能只回复“按原型实现”，也不得把“暂无后端实现”标记成“接口已完成”。

### 13.2 正式开发前应形成的接口资料

1. 含最终域名/前缀、认证及用户来源的公共协议；与探针协议明确分离。
2. 与本稿编号对应的正式方法/路径/请求/响应/错误及字段类型，含列表、异步、文件下载；每个接口至少一组可执行的完整请求和响应实例。
3. Task、Job、题目列表状态/标注状态、变更单审批各自的状态/允许动作表；R6 只澄清现有复审按钮的受理方式和结果来源，不要求新增报告审核/发布流程。
4. 12 类题型的 UI 输入→执行器 Case Schema 映射，解决编号、source 字段、多跳 K、结构化 gold 与可答性缺口。
5. 指标注册表、适用能力/字段、统计单位、分母、区间、目标和 N/A 处理说明；不以原型演示数值作为算法实现。
6. 操作副作用及重复提交处理：特别是 S02 测试失败、S07 删除、D03 移除、D13 更新、E04 暂停、E06 删除、V07 会签、A02 确认。
7. 真实数据量下的列表、已有题目搜索、日志续读、批量逻辑删除及列表导出方案和性能验证；说明筛选、排序与分页的索引依据，避免全表取回。

这些属于对接资料的补齐，不在本稿中强行指定新基础设施或数据库后端。

### 13.3 页面链路验收清单

| 范围 | 最少应验证的真实链路 |
|---|---|
| 知识适配器注册 | 填写被测系统属性→注册并测试→能力和 conformance 实际结果；异步实现不新增测试进度页面，属性分组计数更新，敏感凭证不回显 |
| 编辑/删除适配器 | 名称和模式保存，数量刷新，解除配置后历史批次与报告仍可查 |
| 语料与抽题 | 上传名称/类型/文件→解析后可抽题→向导多题库及数量→待标注队列；失败有原因，不新增创建/拒绝统计面板，删除语料不删已抽题 |
| 题目与单标 | 三分组→题号/内容及实际筛选→新增题面/来源/难度→暂存→单人提交→只读查看；无答案创建字段、双标/仲裁/编辑入口 |
| 批量逻辑删除 | 勾选题目→确认删除→status=retire→“已删除”筛选可查，数据及变更记录保留；不新增行内删除或恢复操作 |
| 更新题库 | 来源、替换比例和三项勾选按所见提交；按弹窗说明处理并保留变更记录；不扩展独立版本管理、发布或结果统计页面 |
| 评测运行 | 带参预填→参数校验→启动→真实进度/日志→暂停/恢复→报告；任务删除按已确认范围处理 |
| 看板期次 | 可选具体期次、选中期次及来源批次一致；切换整版数据、日期/元信息与历史期标记联动；下钻显示当前期实际数据 |
| 指标与 N/A | 15 页对应真实结果及口径；周/月/季联动趋势和明细，全部/通过/未通过可筛选；导出按钮可用；IAA/版本信息只读来源可查，N/A 不伪造 |
| 文档标识 | 同文档多切片文档级去重；有无 chunk_id 判分一致；缺席不阻断 |
| 报告 | 七页签；深链目标不在首页仍精确打开；实际加载更多入口追加新数据；单份导出与 R1 列表导出分别可用，无多选打包 |
| R6 | 展示已有来源、口径映射、脱敏审查及交付说明；提交复审按确认落点受理，不自动当审核通过，不新增创建或审核操作 |
| 进化与审批 | 真实异常→五阶段产物→变更四要素→独立会签/驳回留痕→实际生效与复测分开可查 |
| AI 助手 | 主页面悬浮助手与 15 个指标页内嵌助手均可问答和跳转；上下文正确，执行前确认，重复确认不重复启动 |
| 错误/空状态 | 未登录/无权、无数据、资源不存在、依赖不可用、任务失败、断线重连均有可定位反馈 |
| 敏感数据 | 页面、日志、错误、导出、助手、R6 的可见内容符合本项目既有敏感信息要求 |

验收优先用真实被测系统、真实任务及可对账数据。静态 HTML 的 toast、假进度、固定示例、空下载链接不能作为后端完成证据；整体性能、密封集、conformance 和工程验收仍参照既有合同基线，不由本文新增或降低数值门槛。

## <a id="decisions"></a>14. 待确认事项及资料冲突

以下条目不应靠乙方猜测。接口可按已明确部分先行设计，受这些条目影响的字段/流程在确认后冻结；本文没有将其偷偷补成既定业务规则。

| 编号 | 问题/冲突 | 影响 | 本稿处理与需要的结论 |
|---|---|---|---|
| C01 | 管理端认证、登录来源、用户/组织/空间归属尚无独立契约 | 所有读写与审批身份 | 不继承 SKS/MAI；确认独立认证及隔离方式，不先增加工作区头 |
| C02 | 最新页面无独立版本管理；更新弹窗入库门禁第 3 项为“与现行版本对比（gold 占比）”，“生成新版本”仅属流程说明文字，报告/指标仍展示版本来源 | D13 质量校验及历史可比性 | 以 P4 最新时间版本为准保留门禁选择和只读说明；具体版本来源、校验算法需评审，不扩展版本列表、发布、回滚或独立版本对比接口 |
| C03 | 数据集为单人标注；最新指标页仍展示历史 IAA κ 及双标来源文案 | 标注提交、口径说明 | D11/D12 只单人标注；M03 按实际来源展示 IAA，来源缺失不伪造，不恢复双标/仲裁或 κ 门禁操作 |
| C04 | SEC-D1/D3/D4 编号与 ZIP 名称冲突：仓库 D1越权/D3投毒/D4MIA，ZIP D1投毒/D3MIA/D4越权 | 数据选取、指标绑定、攻击类型、报表追溯 | §6.1 已按题型并列原型与仓库编号；确认接口及数据采用的编号和映射后冻结，不将同名编号直接绑定，也不静默重命名已有数据 |
| C05 | S4 的 source 既指 BEIR_NATIVE/SELF_GEN，又指 synthetic/human/production | Case Schema、报表题源与生成来源 | 明确两个概念的正式字段和旧数据兼容映射，不能复用同一枚举导致丢信息 |
| C06 | 原型可答性三选项不覆盖 S4 QA-D4 的“权限外”；QA-D6/安全题共性工作台不足以表达全部 gold | 新增/标注如何形成可执行题目 | 提交题型字段映射及缺口；不擅自给全部题型加必填答案，也不自行加 UI 选项 |
| C07 | 协议 capability 示例有 probe_version/probe_version_manifest 命名差异；有 audit(capability) 与独立 GET 两入口 | 握手解析与存档 | 乙方对照 S3 明确首选入口和兼容字段，统一管理端展示结构 |
| C08 | 原型按模式限制 inject；S3 允许受控黑/灰盒可选；S1 部分描述只许白盒 | 可测矩阵及安全授权 | 确认本期授权范围；不扩大 inject 权限，不用 mode 单独推断支持面 |
| C09 | 注册弹窗只有地址/令牌，而文档区分 query/audit/inject 专用授权与 capability | 注册字段、secret 管理、测试链路 | 明确一个基址还是多地址、凭证种类及获取/绑定方式；先不新增运行配置或凭证管理 UI |
| C10 | S07 遇运行中任务、E06 的数据影响未定义；D16 已明确逻辑删除，但部分失败处理未定义 | 停止/清理、历史保留及批次结果 | S07/E06 明确动作边界后实施；D16 只标记删除、保留数据及变更记录，澄清部分失败语义，不扩大物理删除或恢复功能 |
| C11 | D13 最新控件已确认来源、1–20% 比例（初始 12）及三项勾选，具体执行语义未定义 | 更新算法、月度累计范围、校验与失败处理 | 按 D13 承载实际选择值；确认三项校验、版本口径及既有题目保留语义，不新增全局配置或版本管理流程；D03 移除仍不删已抽题 |
| C12 | 报告订阅只有按钮及 toast 提示，缺完整配置交互 | R06/R07 是否纳入本期、收件人与发送路由 | R06/R07 仅占位，未经双方确认不作为本期开发要求；先确认是否实施，如实施再确认渠道、归属、收件人、频率及可配置主体并冻结请求响应，不默认开订阅 |
| C13 | R6 只有提交复审按钮及双审结果展示，原型明确没有审核操作 | R10 受理落点及结果来源 | 本期不补建审核工作流、角色、待审队列、通过/驳回或导出门禁；仅确认已有按钮送往何处、如何反馈，未定义部分不伪造处理成功 |
| C14 | T0—T3 弹窗级别、自动触发来源与旧触发方式表单不完全一致 | E02 的创建、定时/CI 绑定含义 | 保留级别和触发来源区分；确认是否只运行一次，不据选择级别自动新增调度配置 |
| C15 | 灯色/目标线、置信区间、MIA 方向、资产扫描口径及同一被测系统属性下多适配器统计口径需统一 | 图表、状态、分母及验收结果 | 乙方提交统一算法表并标来源；不把 mock 数值写成规则，不按同名属性擅自合并适配器结果；15 页不等于全部注册指标 |
| C16 | 导出格式、文件有效期、异步部分失败与重复提交策略未完整约定 | G01/G02 及各写操作 | 乙方提出一致技术契约；不擅自设文件期限、业务配额或默认重试参数 |
| C17 | 助手对话是否跨页/跨日持久化、动作修改与有效期未定义 | 会话与确认动作实现 | 当前仅覆盖已有问答/跳转/确认；UI 开合联动不等于服务端长期保存聊天历史 |
| C18 | 高风险会签、R6 双审与单人题目标注易被混为一谈 | 审批和标注范围 | 删除的是题目双标；变更单会签是已有独立功能，具体账号权限待 C01；不一并删掉或新增审批角色 |

### 14.1 乙方评审回执模板

| 本稿接口/问题编号 | 乙方结论 | 正式方法/路径或方案 | 字段/规则变化 | 前端影响 | 甲方确认结果 |
|---|---|---|---|---|---|
| 例如 E02 / C14 | 接受/调整/待确认 | 填写实际方案 | 列出变化 | 是否改表单/调用 | 待评审 |

本稿中未由原型或既有规范确定的权限、算法、配置、默认值和数据保留规则，均不因出现一个接口示例而成为新增合同要求。双方确认后，乙方将正式接口文档与 OpenAPI/JSON Schema 保持一致，再开展页面联调。
