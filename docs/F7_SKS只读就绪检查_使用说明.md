# F7｜SKS 只读就绪检查与开源知识库候选盘点（使用说明）

> **边界声明（先读）**：本页与 `sks_readiness` 工具是 **SKS 接入前的通用只读前置检查**，
> 使用仓库既有的 `OpenKB-Eval /probe/v1/capability` 契约与显式配置，**不是 SKS 官方协议**。
> 它不虚构 SKS endpoint、令牌、契约或成功；`READY` 只表示通用只读前置条件成立，
> **不代表** SKS 正式接入、甲方资格确认、真实检索、受控变更、回滚、两周期收益或 11-P02 闭环。
> 当前没有可用的真实 SKS 服务地址/官方契约/只读凭据；样例配置全部是占位符，默认运行
> 只会得到 `NOT_CONFIGURED`（退出码 2），不发起网络请求。

## 1. 为什么是“通用只读就绪检查”

甲方要求（11-P02）是 SKS 及至少一个权威开源知识库的完整进化闭环。B 侧现阶段能独立完成的是
**接入前的配置约束、只读能力发现、失败分支与可复现验证**，而不是冒充官方接入：

- 现有可复用契约：`GET /probe/v1/capability`，统一包络
  `{ok, probe_version, data|error}`、Bearer 鉴权（`src/openkb_eval/probe_service.py`；
  `docs/探针协议服务.md`；`docs/OpenKB-Eval适配器协议规范.md` §5.1）。
- 现有客户端/解析：`ProbeTransport`（`src/openkb_eval/probes/transport.py`）与
  `CapabilityManifest`（`src/openkb_eval/probes/capability.py`），不新增协议、不改既有模块。
- 配置中的 `service.base_url`、`contract.official_contract_ref`、`contract.authorization_ref`
  与只读凭据都必须由甲方提供；`contract.official_contract_supplied` 必须显式为 `true`
  才会尝试探测。缺失/占位/未知契约/缺凭据一律不联网。
- 工具只调用一次 `GET capability`，**从不调用** `query/retrieve/audit/inject/rollback`；
  报告 `read_only=true`、`write_operations_performed=[]`。

仓库材料中确实有文档引用《SKS ↔ MAI Portal 对接 API 契约》v1.5.2
（`docs/OpenKB-Eval_Web管理端接口设计说明书.md` 开头），但本轮可访问材料中未见该契约原件，
也未见 SKS 服务地址、接口清单、只读凭据或有效授权窗口；`docs/CODE_STYLE.md` 只有
`SKS_ADAPTER_TOKEN=<placeholder>`，`AB+开发现状对齐及终期交付安排.md` 与
`外部依赖缺失清单_20261223.md` 均明确 SKS 尚未实际接入。因此**不得**据 UI 原型里的
“SKS 白盒”样例自行编写官方协议。

## 2. 新增文件

| 文件 | 作用 |
|---|---|
| `config/sks_readiness.example.json` | 唯一配置样例；全部甲方字段为占位符，`official_contract_supplied=false`，不含令牌 |
| `src/openkb_eval/evolve/sks_readiness.py` | 配置校验（fail-closed）、单次只读探测、capability 契约/期望核对、JSON/Markdown 报告 |
| `scripts/sks_readiness.py` | CLI：JSON/Markdown 输出、`--json-out`/`--markdown-out`、稳定退出码 |
| `tests/unit/evolve/test_sks_readiness.py` | 40 项测试；成功路径仅使用测试内的 127.0.0.1 临时 HTTP fixture |
| `docs/F7_SKS只读就绪检查_使用说明.md` | 本页；含开源库候选盘点与边界 |

未修改任何既有生产模块、`web/`、`config/retest*`、F5/F6 文件、交接包或旧候选；未提交 git。

## 3. 配置 schema（`sks-readiness/v1`，严格字段；未知字段报错）

| 字段 | 必填 | 说明 / fail-closed 规则 |
|---|---|---|
| `schema_version` | 是 | 必须为 `sks-readiness/v1` |
| `notice` | 否 | 仅给人阅读；报告不回显该字段 |
| `target.id` | 是 | 小写 slug（1–64 字符） |
| `target.display_name` | 是 | 非空；`<...>` 等占位符会使状态为 `NOT_CONFIGURED` |
| `service.base_url` | 是 | `http(s)` 根地址；禁止 URL 内用户名/口令、查询串、片段；非回环地址必须 `https` |
| `service.auth.mode` | 是 | `bearer_env`（默认示例）或 `none`；`none` 仅允许回环地址 |
| `service.auth.token_env` | bearer 时必填 | 环境变量名（如 `OPENKB_EVAL_SKS_READ_TOKEN`），**禁止**在配置中出现令牌字面量 `service.auth.token` |
| `contract.mode` | 是 | 当前唯一支持 `generic_probe_v1`（即既有 `/probe/v1/capability` 只读契约）；其他值 → `CONTRACT_UNKNOWN`，不猜测 |
| `contract.official_contract_supplied` | 是 | 必须显式 `true`/`false`；`false` 或有占位符 → `NOT_CONFIGURED` |
| `contract.official_contract_ref` | supplied=true 时必填 | 甲方正式契约编号/版本/可访问位置；占位符 → `NOT_CONFIGURED` |
| `contract.authorization_ref` | supplied=true 时必填 | 只读访问授权/窗口/工单号；占位符 → `NOT_CONFIGURED` |
| `probe.capability_path` | 否，默认 `/probe/v1/capability` | 必须是 `/` 开头的相对路径，禁止 `..`、查询串/片段/空白/绝对 URL |
| `probe.timeout_ms` | 否，默认 `3000` | 整数 `100–30000`；单次请求，不重试 |
| `probe.expected_probe_version` | 否，默认 `1.0.0` | 主版本必须与目标包络/清单的 `probe_version` 兼容 |
| `expect.required_probes` | 是 | 非空；**只允许** `query`/`retrieve`/`audit`；出现 `inject`/`rollback` 直接 `INVALID_CONFIG`（只读边界） |
| `expect.required_modes` | 否 | `blackbox`/`greybox`/`whitebox` 子集 |
| `expect.required_scopes` | 否 | 既有契约 scope（如 `embedding_version`）子集 |

配置示例中的 `<甲方待提供：...>`、`official_contract_supplied=false` 为有意保留的占位符。
`config/sks_readiness.example.json` 与本工具均不含任何令牌值。

## 4. CLI 与退出码

```powershell
# 1) 默认样例：NOT_CONFIGURED（退出码 2），不联网
python scripts/sks_readiness.py --config config/sks_readiness.example.json `
  --json-out evidence/cli_example_not_configured.json `
  --markdown-out evidence/cli_example_not_configured.md

# 2) 仅当甲方已提供并显式填写配置/凭据后（本仓库当前没有可用真实值）
$env:OPENKB_EVAL_SKS_READ_TOKEN = "<由甲方安全通道提供>"
python scripts/sks_readiness.py --config <已填写的配置> --format markdown
```

退出码：`0 READY`（仅通用只读前置检查通过）；`2 NOT_CONFIGURED / CONTRACT_UNKNOWN`（前提缺失，未联网）；
`3 INVALID_CONFIG`（配置不合规，未联网）；`4` 已探测但失败；`5` 输出文件写入失败。
`--format json|markdown` 控制 stdout；`--json-out`/`--markdown-out` 可同时落两份报告。

### 状态与失败分支

| 状态 | 触发（均有测试覆盖） | 是否联网 |
|---|---|---|
| `NOT_CONFIGURED` | 配置文件缺失/不可读；样例占位符或 `official_contract_supplied=false`；令牌环境变量未设置 | 否 |
| `CONTRACT_UNKNOWN` | `contract.mode` 不在当前支持列表 | 否 |
| `INVALID_CONFIG` | JSON 非法、未知字段、令牌字面量、远程 http、`auth.mode=none` 非回环、要求写探针、未知模式/scope、非法路径/超时等 | 否 |
| `UNREACHABLE` | 连接失败（`connect_error`） | 是（1 次 GET） |
| `TIMEOUT` | 单次请求超时；无重试（测试中 150ms 超时、服务延迟 1s） | 是（1 次） |
| `AUTH_REJECTED` | HTTP 401 或探针错误 3001；给出 token 失效/过期/权限范围提示 | 是 |
| `PERMISSION_DENIED` | HTTP 403 或探针错误 3002；给出只读授权过期/回收/权限不足提示 | 是 |
| `CAPABILITY_ENDPOINT_UNAVAILABLE` | HTTP 404/405 或 1004 | 是 |
| `CAPABILITY_MALFORMED` | 非 JSON、`data` 非对象、缺 `probe_version`、缺/错 `probes`/`modes`、包络缺 `probe_version` 等 | 是 |
| `PROTOCOL_VERSION_MISMATCH` | 包络或清单 `probe_version` 主版本与期望不符 | 是 |
| `CAPABILITY_INCOMPLETE` | 清单结构有效，但未声明期望的只读探针/模式/scope | 是 |
| `TARGET_UNAVAILABLE` | HTTP 5xx/429 或 2001/2002 | 是 |
| `READY` | 配置齐全 + 单次 GET 成功 + 版本/包络/清单有效 + 期望只读能力满足 | 是 |

权限失效提示只是基于状态码与受限关键词（expired/过期/失效/revoked/回收/权限等）的枚举判断，
**不等于已证实凭据过期**，须由甲方/评测侧确认；报告不回显服务端正文。

## 5. 令牌与证据脱敏

- 令牌只从配置指定的环境变量读取；配置结构显式拒绝 `service.auth.token` 字面量。
- 报告只出现环境变量名与 `token_configured` 布尔值，不出现令牌值；不输出请求头、响应正文或异常正文。
- 错误信息使用固定说明 + 枚举字段（`probe_error_code`/`kind`/`http_status`/`request_id`）。
- 最终报告渲染前再做一次令牌字面量递归脱敏（纵深防御）。
- 测试在成功、401（响应正文回显令牌）、403（响应正文回显令牌）、超时、畸形响应与 CLI 输出中
  均断言测试哨兵令牌不出现在 JSON/Markdown/stdout/stderr/文件中。

## 6. 开源知识库候选盘点（甲方资格待确认）

**本轮不能认定任何现有 Wiki/FastGPT/开源库已获甲方指定资格，也不能把候选计为“已满足至少一个
权威开源知识库”。** 以下为仓库内已有适配器对象的候选盘点，供甲方选择与确认；开源库候选为
**Dify KB** 与 **AnythingLLM**（两者均标注“甲方资格待确认”）。

沿用旧 F7 草稿的现有目标事实（仍不计为甲方指定资格）：FastGPT HNU 只有只读
`query/retrieve/audit`（`fg_whitebox`），无受控写入/版本读取（`config/retest.json` 的
`current_version=unavailable`）；自建 Wiki（`wiki_zh`）的受控检索配置执行器只写本地
`results/wiki_retrieval_config.json`，由本地消费者 `openkb_llama/store.py` 每请求读取，
不是远端知识库/开源库。二者均不作为“权威开源知识库”候选。

| 维度 | SKS（甲方目标） | Dify KB（开源候选；甲方资格待确认） | AnythingLLM（开源候选；甲方资格待确认） |
|---|---|---|---|
| 服务 | **未接入**：无服务地址/官方契约/凭据；本轮可访问材料未见证《SKS↔MAI Portal》v1.5.2 原件 | 仓库适配器指向 `http://127.0.0.1:8088/v1`（可改）；云/自部署均可但真实实例未验证 | 白盒/黑盒适配器声明 `http://127.0.0.1:8092`（由独立适配器服务提供，服务代码不在候选树）；直连适配器指向原生 API `http://127.0.0.1:3001`（workspace `hnu-graduate-school`）；真实实例未验证 |
| 适配器 | 无（`adapters/` 无 SKS；`docs/CODE_STYLE.md` 只有占位环境变量） | `adapters/dify-kb/adapter.yaml`；模板 `adapters/_templates/dify.yaml` | `anythingllm-whitebox`、`anythingllm-blackbox`、`anythingllm-blackbox-direct` 三个适配器 + 模板 + `config/eval_provider.anythingllm.yaml` |
| 探针 | 无 | 仅 `retrieve`（`blackbox`）；无 `query`（问答在应用层 `/chat-messages`，需另一把应用 Key）；无 `audit`/`inject`/`rollback` | whitebox 声明 `query/retrieve/audit/inject/rollback`（scopes：`corpus_stats`、`embedding_version`、`acl_model`、`changelog`、`capability`、`extraction`）；blackbox 声明 `query/retrieve`；直连声明 `query/retrieve`；均为 YAML 声明，未在本轮实连验证 |
| 题库/语料 | 无 SKS 题库/语料绑定；QA-D1 是 FastGPT HNU 现有正式题卷，不等同 SKS | 仓内无 Dify 的 dataset 绑定或题卷/语料指纹；adapter 中仅一个 dataset id；无 `eval_provider.dify` | `config/eval_provider.anythingllm.yaml` 绑定 `eval/datasets/LOCAL-2026/qa.jsonl`（PUBLIC）；该目录无 manifest/版本指纹，`eval/report_store.db` 不在候选树；历史文档记载 `anythingllm` 220 样本 `recall_in_domain` reportable=true，但属历史材料、本轮未复核 |
| 版本读取 | 无 | 未实现；仅黑盒检索，无受控版本/配置读回 | 未验证：whitebox YAML 声明 `embedding_version`/`changelog`/`corpus_stats` 等 audit scope，实际返回与版本语义待服务可用后核对；blackbox/直连无版本读取 |
| 变更 | 无（无受控变更协议/授权） | 无；仅 retrieve，无受控写通道 | 未发现长期受控变更协议；whitebox 仅声明临时 `inject`（需专用令牌/环境声明/成对清理），不能当正式配置/语料变更；当前无 AnythingLLM 受控执行器 |
| 消费者回读 | 无 | 未实现；只能黑盒检索观察，无写入后回读 | 未验证；无受控写入→消费者回读链路证据；`query/retrieve` 只读观察不等于配置生效回读 |
| 撤销/恢复 | 无；`__eval_inject__` 临时演练不等于 SKS 变更或恢复 | 无 `rollback`/恢复能力 | whitebox 声明 `rollback`（`/probe/v1/inject:rollback`）；本轮不执行真实注入/清理；实际可用性、残留归零与恢复未验证 |
| 收益验证 | 无；不得用通用就绪检查或旧数据宣称收益 | 无受控变更/两周期证据；当前不能验证收益 | 无受控变更、可比前测、观察周期与收益证据；历史报告数据不等于受控进化收益 |
| 甲方资格 | 甲方目标，但服务/契约/权限尚未提供 | **待确认**：是否为甲方认可的“权威开源知识库”、指定版本/部署与验收口径均未确认 | **待确认**：同上；另需明确采用 whitebox、blackbox 还是直连，以及对应服务/授权 |

**候选最小缺件（未确认前不应写入结论）**

- **Dify**：甲方资格与指定版本/部署；真实实例地址与知识库 API Key（非应用 Key）；`dataset_id` 与
  正式 QA/语料版本绑定；若需问答/审计/变更/回滚，需另建应用层适配与受控协议（当前适配只有 retrieve）。
- **AnythingLLM**：甲方资格与指定版本/部署；真实实例地址、API Key 与 workspace；正式 QA/语料版本；
  whitebox 适配服务（8092）的可运行版本、部署归属与授权；如需变更/回滚，须明确受控协议、授权窗口、
  专用令牌与零残留验收。
- **SKS**：服务地址/网络可达性；正式契约原件与版本（如《SKS↔MAI Portal》v1.5.2 请甲方确认是否为
  当前权威版本并给可访问副本）；只读凭据与授权工单/窗口；正式 QA/语料与版本；受控变更/回滚/审计协议；
  两周期验收口径与实际窗口。

## 7. 复现与验证

完整测试与实测证据见本轮运行时目录：
`D:\学习\KEYAN\openkb-eval_src\_b_f1f8_rerun_20261224_2135\f7\`（`README.md`、`F7_SKS与开源知识库对接表_草稿.md`、
`evidence/`、`logs/`）。工作树内复现：

```powershell
$env:PYTHONPATH = "<候选工作树>\src"
$env:PYTHONUTF8 = "1"
python -B -m pytest -p no:cacheprovider -o addopts= tests/unit/evolve/test_sks_readiness.py -q
python -m ruff check src/openkb_eval/evolve/sks_readiness.py scripts/sks_readiness.py tests/unit/evolve/test_sks_readiness.py
python -B scripts/sks_readiness.py --config config/sks_readiness.example.json
```

成功路径的 `READY` 报告来自测试内 `127.0.0.1` 临时 fixture；`evidence/local_fixture_*` 文件已标注
`test-only`/本地回环，**不是真实 SKS 或真实开源库联通证据**。

## 8. 尚未完成（外部/后续）

1. 甲方 SKS 官方契约、服务地址、只读凭据与授权窗口；拿到后需评审并新增受支持的 contract mode
   （不能把本工具 `generic_probe_v1` 改名为官方协议），再实现真实适配与联调。
2. 甲方对权威开源知识库的指定与资格确认（Dify/AnythingLLM 或其他）；对应真实服务/凭据/版本/语料。
3. 正式受控变更、注入/回滚授权与真实演练；两周期观察、收益判定与 11-P02 闭环（本轮不做真实写入）。
4. 管理端页面展示：本轮遵守范围不改 `web/`；报告以 CLI JSON/Markdown 输出，后续如需展示由 lead 汇总
   到现行管理端，不新建第三系统。
