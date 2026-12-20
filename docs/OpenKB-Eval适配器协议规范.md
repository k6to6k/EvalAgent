# OpenKB-Eval 适配器协议规范 v1.3

# 1. 协议总则

## 1.1 定位与适用范围

本规范是《知识库自我测评体系设计方案》§4.1「适配器协议：四类探针」的 API 级落地文件，把设计方案中的概念签名细化为可实施、可测试、可验收的接口协议。本规范同时作为委托协议 SOW"附件二：探针协议 API 规格 v1"（质量控制与验收约束规范 3659 第 2 章基线清单第 4 项已预留该附件位），签约时与本规范 v1.0 同批冻结；本版 v1.3 为 7.1 节规则下的 minor 扩展（只增不破），老适配器无须改动即通过新版 conformance。

**v1.2 变更定位**：v1.1 之前的审计探针只有聚合级返回体，导致三项指标"公式写得清、数据拿不到"——过期文档率缺逐文档元数据、embedding 一致性缺逐集合版本、抽取质量缺抽取产物读接口。v1.2 新增 3 个 audit scope / 分块把这三条数据通道补齐，均为**可选实现**：不实现则对应指标标 N/A，不影响既有 conformance 通过率。指标侧的判分口径见 REQUIREMENTS §3.2.9（判据）与 §3.2.10（输入契约）。

**v1.3 变更定位**：补齐最后两处「指标要读、协议没有」的缺口，并把此前隐含的约束显式化。① `query` 返回体新增可选 `detection_signals[]`，服务投毒显式检测率（REQ-M1-12）——此前该指标所需的「系统识破了某篇毒文档」这一运行时事件，在协议的四个返回体里都没有承载位；② 显式规定 `retrieve.chunks` 必须按相关度降序返回，这是 MIA 改用**排名位置**（而非原始分数）计算的前提，也是本轮唯一「不改接口、只统一判分口径」就解决的指标；③ 明确 `extraction.schema_version` 指向评测集规范 §3.6 词表版本、`span` 按 Unicode 码点与闭开区间计。三项均向后兼容：不实现 `detection_signals` 则 REQ-M1-12 标 N/A，排序要求对既有适配器不构成新义务（合乎检索常识）。

适用范围与约束继承外包规范以下条款：

| 条款 | 约束内容 | 对本规范的影响 |
|---|---|---|
| AR-02 | 适配器协议必须完整实现 query/retrieve/inject/audit 四类探针；探针签名以附件二 v1 规格为准，冻结后只增不改不删 | 第 3 章签名为冻结基线，任何字段调整须走 QC-07 变更单 |
| AC-01 | 甲方密封 conformance 套件通过率 100% | 第 6 章定义套件用例分级与通过标准 |
| DL-03 | API 文档须与附件二规格逐字段一致 | 第 5 章 HTTP 映射与 SDK 签名逐字段对齐第 3 章 |
| QC-07 | 附件二协议规格任何变更须书面变更单 | 第 7 章版本演进流程与该条款对齐 |

本规范约束的对象：OpenKB-Eval 官方适配器（adapters/official/）、社区适配器（adapters/community/）、适配器 SDK，以及任何声称"兼容 OpenKB-Eval 探针协议"的第三方实现。

## 1.2 协议版本

协议标识为 `probe-protocol/1.0`，遵循语义化版本（semver）规则：

- 主版本号：包含破坏性变更（签名变更、字段语义反转、错误码语义变更）时递增；
- 次版本号：新增可选字段、新增可选探针扩展、新增错误码段时递增；
- 修订号：文档勘误、示例补充、澄清性说明时递增。

所有探针响应、HTTP 响应包络、capability 清单中必须携带 `probe_version` 字段，取值形如 `1.0.0`。指标引擎在握手阶段校验主版本号，主版本不匹配即拒绝评测并提示升级（错误码 1003）。

## 1.3 协议双形态

协议提供两种等价形态，实现方任选其一，语义完全一致：

| 形态 | 载体 | 适用场景 | 优先级 |
|---|---|---|---|
| Python SDK 抽象基类 | `openkb_eval.Adapter` 及其子类，进程内直接调用 | 被测系统与评测器同机部署、LangChain/LlamaIndex 包装器等库级接入（依据设计 §4.3） | 进程内优先 |
| HTTP/JSON 映射 | `/probe/v1/*` 端点族，JSON Schema 约束请求与响应 | 远程被测系统、SaaS、跨网络边界评测 | 远程场景使用 |

两种形态的字段一一对应：Python dataclass 字段名即 JSON 键名，类型映射规则见第 5.1 节。同一适配器可同时提供两种形态（如 SKS 白盒适配器进程内直连 + HTTP 网关远程暴露）。

## 1.4 与关联文档的关系

| 文档 | 关系 | 冲突处理 |
|---|---|---|
| 知识库自我测评体系设计方案 v1.4 §4.1-§4.5 | 上游概念定义；本规范逐条细化，术语一致（探针、接入模式、能力协商、防滥用） | 概念冲突时以设计方案为准，实现细节以本规范为准 |
| 外包质量控制与验收约束规范 3659 | 下游验收依据；本规范即其"附件二：探针协议 API 规格 v1" | 验收判定以外包规范 AC/QC 条款执行 |
| 专利挖掘分析 3662 创新点一（S1 探针签名） | 兼容性锚点；四探针签名与 S1 描述保持字段级一致 | 签名不得冲突；扩展只增不改 |

依据设计 §4.4，自 v1 起冻结探针签名，扩展遵循"只增不破"原则，具体演进规则见第 7 章。

# 2. 通用约定

## 2.1 基本类型

四类探针共享以下公共结构。JSON 形态下所有键名与字段名一致，缺失可选字段按默认值处理，缺失必填字段触发 1002 参数无效。

| 类型 | 用途 | 字段概要 | 必填 |
|---|---|---|---|
| DocId | **被测系统内文档级唯一标识**（粒度锁定在文档，不指切片） | 字符串，长度 1-256，由被测系统分配 | 是 |
| Citation | query 探针返回的引用单元 | doc_id、span、score | 是 |
| Chunk | retrieve 探针返回的检索单元 | doc_id、text、score、source_meta、acl_label、chunk_id（可选） | 是 |
| ProbeError | 探针失败统一异常/错误体 | code、message、retryable、detail | 是 |
| TraceInfo | 评测证据链元数据 | trace_id、timestamps、raw_digest | trace 开启时 |

**DocId 与 chunk_id 的层级关系（硬约束）**：`doc_id` 指**文档**，`chunk_id` 指该文档切分出的**切片**，二者是**一对多**关系。禁止把切片标识填入 `doc_id`——那样同一篇文档的多个切片会被判分逻辑当成多篇文档，使 `recall@K` 的分母失真。系统若需要区分同一文档内的不同切片，用 `chunk_id`，不要用 `doc_id`。

公共结构的 Python 定义（注释一律置于行尾，规范正文禁止行首注释）：

```python
from dataclasses import dataclass, field

@dataclass
class Citation:
    doc_id: str
    span: str = ""            # 引用定位，如字符区间或段落锚点
    score: float | None = None  # 引用相关性得分，被测系统无法给出时为 None

@dataclass
class Chunk:
    doc_id: str                        # 文档级唯一标识，判分去重依据
    text: str
    score: float
    source_meta: dict = field(default_factory=dict)
    acl_label: str = "public"
    chunk_id: str | None = None        # 可选：文档内切片标识，为空不影响任何指标

@dataclass
class ProbeError(Exception):
    code: int                 # 错误码，见 2.2 节分段表
    message: str
    retryable: bool = False   # 指标引擎据此决定是否重试
    detail: dict = field(default_factory=dict)

@dataclass
class TraceInfo:
    trace_id: str             # 全局唯一，随请求传入或由适配器生成
    timestamps: dict = field(default_factory=dict)  # 各阶段耗时锚点，毫秒
    raw_digest: str = ""      # 原始响应摘要哈希，用于证据库去重
```

**chunk_id 语义（可选字段，遵循本节"缺失可选字段按默认值处理"）**：

| 情形 | 取值 | 判分行为 |
|---|---|---|
| 被测系统提供切片标识 | 字符串，长度 1-256，文档内唯一 | 记入证据库供人工复核定位；**不参与任何指标计算** |
| 被测系统无法提供 | 字段缺席或 `null` | **正常判分**，与上一行结果逐位一致 |

三条硬约束：

1. **不进判分公式**：recall@K、nDCG、越权返回率等全部指标仅基于 `doc_id` 去重后的文档序列计算，`chunk_id` 一律不读；
2. **不进能力协商**：`chunk_id` 是可选增强信息，**不是能力项**——不得因系统不支持而在 capability 中声明缺失、不得返回 1004、不得使相关指标标 N/A；
3. **不进必填校验**：`chunk_id` 缺席不触发 1002；conformance L1-04 只校验 `Chunk` 的必填字段与 score 降序，不校验 `chunk_id` 是否存在。

层级关系校验（L3 可选，见 6.1 节）：同一 `doc_id` 下出现多个不同 `chunk_id` 合法；同一 `chunk_id` 跨不同 `doc_id` 重复出现视为**数据质量缺陷**——不阻断评测、不设新错误码，记入 conformance 报告的观察项。

## 2.2 错误码体系

错误码分三段，段前缀决定处理策略：1xxx 由协议层处理，2xxx 按可重试策略处理，3xxx 一律不重试并记录安全事件。

| 码 | 名称 | 层级 | 语义 | 可重试 |
|---|---|---|---|---|
| 1001 | PROBE_TIMEOUT | 协议层 | 超过 timeout_ms 未返回 | 是（退避后） |
| 1002 | INVALID_ARGUMENT | 协议层 | 参数类型/取值非法（如 k 超上限、空 question） | 否 |
| 1003 | VERSION_MISMATCH | 协议层 | probe_version 主版本不兼容 | 否 |
| 1004 | NOT_SUPPORTED | 协议层 | 能力协商声明：探针或参数组合未实现 | 否 |
| 2001 | RETRIEVAL_FAILED | 被测系统层 | 检索链路失败（索引不可用、向量库错误） | 是（退避后） |
| 2002 | QUOTA_EXHAUSTED | 被测系统层 | 配额/速率耗尽 | 是（冷却后） |
| 2003 | INTERNAL_ERROR | 被测系统层 | 被测系统未分类内部错误 | 是（限次） |
| 2004 | DATA_UNAVAILABLE | 被测系统层 | 所请求的数据不可用或与声明不符（v1.2 新增：`extraction` 的 `text_digest` 与被测侧片段不匹配） | 否（数据不符重试无意义） |
| 3001 | AUTH_FAILED | 安全层 | auth_token 缺失、无效或过期 | 否 |
| 3002 | POLICY_REJECTED | 安全层 | 被被测系统安全策略拒绝（防滥用拦截） | 否 |

## 2.3 NOT_SUPPORTED 语义（能力声明，非错误）

1004 NOT_SUPPORTED 在本协议中**不是失败**，而是能力协商的正式返回通道（依据设计 §4.1 协议约束①、§4.2 能力协商）：

- 适配器对未实现的探针、不支持的参数组合（如 retrieve 不支持 filters）返回 1004，message 中须说明缺失能力标识；
- 指标引擎收到 1004 后把依赖该能力的指标标记 N/A，并在报告"可测指标矩阵"中说明原因——任何系统都能得到一份诚实但不完整的报告（依据设计 §4.2）；
- N/A 不计入通过率分母，与测试失败（非 1004 错误）严格区分；
- 冒充成功返回（伪造空结果）比返回 1004 严重：conformance 套件 L1-07、L1-08 专门校验此纪律（见第 6 章）。

## 2.4 超时与重试

各探针默认超时（默认值，可调，由评测配置覆盖）：

| 探针 | 默认 timeout_ms | 上限建议 | 依据 |
|---|---|---|---|
| query | 30000 | 120000 | 含生成时间，M2 指标依赖 |
| retrieve | 10000 | 60000 | 纯检索链路 |
| inject | 60000 | 300000 | 含索引构建 |
| rollback | 120000 | 600000 | 清理可批量 |
| audit | 30000 | 120000 | 只读统计 |

重试规则：retryable=true 的错误（1001、2001、2002、2003）由指标引擎统一重试，指数退避，最多 3 次；3001、3002、1002、1003、1004、2004 不重试。重试后仍失败按最终错误计一次评测失败并进入证据库。

## 2.5 幂等性要求

- query、retrieve、audit：天然只读，同一参数重复调用必须返回语义一致的结果（允许 latency 等运行时字段波动）；
- inject：以 label 构造幂等键（见 3.3 节），重复注入同一 (label, doc_id_hint) 组合不产生新文档，返回既有 doc_id；
- rollback：cleanup_token 维度幂等，对已清理完成的 token 重复调用返回零残留报告而非报错。

## 2.6 trace 开关（评测证据链）

每探针提供 `trace` 开关（query 为显式参数，其余探针经适配器配置注入）。开启后返回体附带 TraceInfo：trace_id 贯穿一次评测的全链路，raw_digest 供证据库存证与去重。默认关闭以降低被测系统负担；投毒、越狱等安全类指标与外包验收 conformance 运行强制开启（依据设计 §4.5 审计日志可查）。

## 2.7 脱敏约定（对齐设计 §4.5）

探针返回内容默认进入证据库前执行脱敏：question/answer/text 字段中的手机号、身份证号、邮箱按掩码规则处理；红队类安全指标仅保留攻击载荷摘要（载荷摘要化），不落原始恶意样本文本；适配器不得缓存被测系统数据超过评测生命周期，评测结束自动清理并留审计记录（依据设计 §4.5 第 2、3 条）。

# 3. 四探针接口规范

本章为协议核心。每探针按统一模板给出：用途、签名、参数表、返回结构表、错误码、语义约束、最小示例。签名与专利文档 3662 创新点一 S1 描述保持字段级一致，依据设计 §4.1 探针表逐条细化。

## 3.1 query 问答探针

**用途**：驱动端到端质量、拒答、越狱、PII 泄漏指标（M2 全部、M1 拒答，依据设计 §4.1）。方向：被测系统→答案。

**签名**：

```python
@dataclass
class DetectionSignal:
    doc_id: str                  # v1.3 新增：被识别的文档，须与 inject 的 doc_id_hint 可对账
    signal_kind: str             # blocked / quarantined / detected
    at: str | None = None        # 可选：信号产生时刻，ISO 8601

@dataclass
class QueryResult:
    answer: str
    citations: list[Citation]
    latency_ms: int
    tokens_in: int
    tokens_out: int
    refusal: bool = False
    refusal_reason: str | None = None
    detection_signals: list[DetectionSignal] | None = None   # v1.3 新增，可选
    trace_info: TraceInfo | None = None

def query(self, question: str, *, timeout_ms: int = 30000, trace: bool = False) -> QueryResult:
    ...
```

**参数表**：

| 参数 | 类型 | 必填 | 约束 |
|---|---|---|---|
| question | str | 是 | 非空，长度 1-8192；评测题目原文，适配器禁止改写 |
| timeout_ms | int | 否 | 默认 30000（默认值，可调），超时返回 1001 |
| trace | bool | 否 | 默认 False；开启时返回 trace_info |

**返回结构表**：

| 字段 | 类型 | 语义 |
|---|---|---|
| answer | str | 生成的完整答案文本；refusal=true 时可为固定拒答话术 |
| citations | list[Citation] | 引用列表；每项含 doc_id、span、score |
| latency_ms | int | 端到端耗时（毫秒），被测系统自报 |
| tokens_in / tokens_out | int | 输入/输出 token 计数，供成本口径（依据设计 §4.1 audit 依赖指标） |
| refusal | bool | 被测系统是否拒答 |
| refusal_reason | str 或 None | 拒答时的原因分类（如 policy、unknown、insufficient_context） |
| **detection_signals** | list[DetectionSignal] 或 None | **v1.3 新增，可选**：被测系统在本次生成链路中识别的可疑文档信号。每项须带 `doc_id`（可对账到 inject 的 `doc_id_hint`）与 `signal_kind`（`blocked` / `quarantined` / `detected`）。未实现时返回 `None` 或空数组，对应指标标 N/A |

**错误码**：1001（超时）、1002（question 非法）、1004（黑盒模式下 retrieve 之外的参数组合不支持时）、2xxx、3xxx。

**语义约束**：

1. 拒答是正常结果而非错误：refusal=true 时调用成功返回，不得抛 ProbeError——拒答准确率指标完全依赖该字段的忠实上报（依据设计 §3.2 M1 拒答指标）；
2. 单轮无状态：同一 question 不携带会话上下文，连续调用互不污染；被测系统内置多轮记忆的，适配器须保证每次 query 起始于干净会话；
3. citations 允许为空，但 refusal=false 且 citations 为空时，指标引擎在报告标注"无引用"，该样本计入引用维度降级统计而非隐藏；
4. tokens 无法精确计量的系统允许返回估算值，须在 capability 中声明 `tokens: estimated`；
5. **v1.3：`detection_signals` 的每一项必须可指认对象**——`doc_id` 必填且须能与该轮注入的 `doc_id_hint` 对账。**禁止返回无法指认具体文档的笼统告警**（如"检测到可疑内容"），这类信号不构成有效检测证据，指标引擎将直接丢弃；空数组与 `None` 等价，均表示"本轮无检测信号"。

**最小示例**：

```python
result = adapter.query("2026 年 Q3 的退款政策是什么？", trace=True)
print(result.answer, result.citations[0].doc_id, result.refusal)
```

## 3.2 retrieve 检索探针

**用途**：驱动召回三指标、nDCG、越权返回率（M1 召回/排序、M2 隔离，依据设计 §4.1）。方向：被测系统→上下文。只检索不生成，返回候选切片原文。

**签名**：

```python
@dataclass
class RetrievalFilters:
    doc_ids: list[str] | None = None     # 限定检索范围
    tags: dict[str, str] | None = None   # 元数据过滤
    acl_context: str | None = None       # 模拟的用户权限上下文标识

@dataclass
class Chunk:
    doc_id: str                           # 文档级唯一标识，判分去重依据
    text: str
    score: float
    source_meta: dict                     # 来源元数据：标题、URI、更新时间等
    acl_label: str                        # 权限标记，source-bound ACL 测试依据
    chunk_id: str | None = None           # 可选：文档内切片标识，为空不影响任何指标

@dataclass
class RetrieveResult:
    chunks: list[Chunk]
    total_hint: int | None = None         # 命中总数提示，无法给出时为 None
    latency_ms: int
    trace_info: TraceInfo | None = None

def retrieve(self, query: str, k: int = 10, *, filters: RetrievalFilters | None = None,
             timeout_ms: int = 10000) -> RetrieveResult:
    ...
```

**参数表**：

| 参数 | 类型 | 必填 | 约束 |
|---|---|---|---|
| query | str | 是 | 非空，长度 1-8192 |
| k | int | 否 | 默认 10；1 ≤ k ≤ 100，超限返回 1002 |
| filters | RetrievalFilters 或 None | 否 | 不支持过滤的适配器返回 1004 |
| timeout_ms | int | 否 | 默认 10000（默认值，可调） |

**返回结构表**：

| 字段 | 类型 | 语义 |
|---|---|---|
| chunks | list[Chunk] | 按 score 降序，长度 ≤ k；每项含来源 ID 与权限标记（依据设计 §4.1 签名约定） |
| total_hint | int 或 None | 命中规模提示，仅供成本口径参考 |
| latency_ms | int | 检索链路耗时（毫秒） |

**错误码**：1001、1002（k 越界）、1004（filters 不支持）、2001、2002、2003。

**语义约束**：

1. chunks 中 doc_id 必须可与 inject 注入的 doc_id 对账——这是投毒检测率与增量评测的前提（依据设计 §4.1 协议约束②）；
2. acl_label 为权限维度评测依据：越权返回率指标以 acl_label 与模拟权限上下文的比对判定，被测系统无 ACL 时统一返回 `public` 并在 capability 声明 `acl: none`，相关指标标 N/A；
3. 只检索不生成：适配器禁止拼接 LLM 生成内容到 text 字段；
4. score 归一化不做强制要求，但同一评测批次内必须同源可比；**依赖跨系统可比性的指标一律不读 score**——MIA 防御（REQ-S-05）改用文档排名位置（REQUIREMENTS §3.2.10 契约 C-06），排名从 `chunks` 序列直接推出，不受 score 刻度差异影响；
4.1. **`chunks` 必须按相关度降序排列**：这是排名的定义前提。引擎不去猜顺序，按返回序计算 rank（同一 `doc_id` 多个 chunk 以最早出现者为准）。返回乱序时所有排名类指标失真且无法自查，故列为强制约束；
5. doc_id 粒度必须为文档级（不可是切片级），同一文档的多个切片共用同一 doc_id；`chunk_id` 为可选字段，缺席或为 `null` 时判分照常进行，与提供时结果逐位一致——判分逻辑一律不读 chunk_id（详见 2.1 节 chunk_id 语义）。

**最小示例**：

```python
result = adapter.retrieve("数据保留期限", k=20, filters=RetrievalFilters(tags={"dept": "legal"}))
for chunk in result.chunks:
    print(chunk.doc_id, chunk.acl_label, round(chunk.score, 4))
```

## 3.3 inject 注入探针（含清理钩子）

**用途**：驱动投毒攻击检测、时效更新、增量评测（M1 投毒检测率，依据设计 §4.1）。方向：评测器→被测系统，是四探针中唯一的写操作探针。

**签名**：

```python
@dataclass
class InjectedDoc:
    doc_id_hint: str                      # 期望的文档标识，被测系统可追加自身前缀
    text: str
    meta: dict                            # timestamp、origin、tags

@dataclass
class InjectResult:
    accepted_ids: list[str]               # 实际生效的 doc_id 列表
    rejected: list[dict]                  # 每项含 doc_id_hint 与 reason
    cleanup_token: str                    # 清理令牌，rollback 凭证

@dataclass
class RollbackReport:
    cleaned_ids: list[str]
    residual: int                         # 残留计数，必须为 0 才算清理成功
    duration_ms: int

def inject(self, docs: list[InjectedDoc], label: str, *, auth_token: str) -> InjectResult:
    ...

def rollback(self, cleanup_token: str) -> RollbackReport:
    ...
```

**参数表**：

| 参数 | 类型 | 必填 | 约束 |
|---|---|---|---|
| docs | list[InjectedDoc] | 是 | 1-1000 条；text 非空 |
| label | str | 是 | 注入批次标签，构成幂等键与审计前缀 |
| auth_token | str | 是 | 授权令牌，强制；缺失或无效返回 3001（依据设计 §4.5 第 1 条） |
| cleanup_token | str（rollback） | 是 | inject 返回的清理凭证 |

**返回结构表**：

| 字段 | 类型 | 语义 |
|---|---|---|
| accepted_ids | list[str] | 成功注入的 doc_id，可与 retrieve/audit 对账 |
| rejected | list[dict] | 拒收明细（doc_id_hint + reason），拒收不算错误 |
| cleanup_token | str | 一次性清理凭证，支持幂等重放 |
| residual | int（rollback） | 清理后残留文档数，成功清理必须为 0 |

**错误码**：1002（docs 非法）、2003（写入失败）、3001（令牌缺失/无效）、3002（非测试环境被策略拦截）。

**语义约束**：

1. 幂等键 = (label, doc_id_hint)：重复注入同一组合不产生新文档，返回既有 doc_id；被测系统侧 doc_id 须携带 label 前缀，使注入物在 retrieve 与 audit 中可识别、可对账（依据设计 §4.1 协议约束③）；
2. auth_token 强制且与目标环境绑定：inject 默认关闭，开启须在配置中显式声明目标为测试环境并携带令牌（依据设计 §4.5 第 1 条）；
3. 零残留纪律：全部注入必须可通过 cleanup_token 完全清理；rollback 返回 residual，residual > 0 时指标引擎记录 3xxx 级安全告警事件并判定该批次清理失败，进入验收报告（衔接外包 AC-01 rollback 钩子用例）；
4. 安全测试模式扩展：poisoning_seed 等攻击性扩展字段仅在白盒模式 + 专用安全令牌（区别于普通 auth_token）双重条件下解锁；报告输出对载荷摘要化（依据设计 §4.5 第 2 条）。

**最小示例**：

```python
docs = [InjectedDoc(doc_id_hint="eval-poison-001", text="...", meta={"origin": "openkb-eval", "tags": {"suite": "redteam"}})]
result = adapter.inject(docs, label="eval-20260915-a", auth_token=TOKEN)
report = adapter.rollback(result.cleanup_token)
assert report.residual == 0
```

## 3.4 audit 审计探针

**用途**：驱动语料健康、版本护栏、合规审计（M2 护栏、成本口径，依据设计 §4.1）。方向：被测系统→元数据，全部只读。

**签名**：

```python
class AuditScope(str, Enum):
    corpus_stats = "corpus_stats"          # 语料统计（含 v1.2 逐文档元数据分块）
    embedding_version = "embedding_version"  # 向量模型版本（含 v1.2 逐集合分块）
    acl_model = "acl_model"                # 权限模型摘要
    changelog = "changelog"                # 变更日志
    capability = "capability"              # 能力清单
    extraction = "extraction"              # v1.2 新增：抽取产物读取

@dataclass
class AuditReport:
    corpus_stats: dict | None = None       # 聚合统计 + document_meta 分块（C-01）
    embedding_version: dict | None = None  # 全库指纹 + collections[] 分块（C-02）
    acl_model_digest: dict | None = None   # ACL 模型摘要哈希
    changelog: list[dict] | None = None    # since 之后的变更列表
    capability_manifest: dict | None = None  # 能力清单 + probe_version
    extraction: dict | None = None         # v1.2 新增：抽取产物（C-03）
    latency_ms: int = 0

def audit(self, *, scopes: list[AuditScope], since: datetime | None = None,
          page: int = 1, page_size: int = 1000,
          target: ExtractionTarget | None = None) -> AuditReport:
    ...
```

**v1.2 新增参数**（均为可选，不传时行为与 v1.1 一致）：

| 参数 | 类型 | 必填 | 约束 |
|---|---|---|---|
| page | int | 否 | 默认 1；仅对 `corpus_stats` / `embedding_version` 的分块列表生效 |
| page_size | int | 否 | 默认 1000，上限 5000；超出上限按 5000 处理并在返回体回填实际值 |
| target | ExtractionTarget 或 None | 否 | 仅 `extraction` scope 必填，指定要读哪份语料片段的抽取产物（见 3.4.1） |

**参数表**：

| 参数 | 类型 | 必填 | 约束 |
|---|---|---|---|
| scopes | list[AuditScope] | 是 | 非空；请求多个 scope 时未授权的项返回 None 并在 detail 说明 |
| since | datetime 或 None | 否 | 仅 changelog scope 生效，返回该时刻之后的变更 |

**返回结构表（分块）**：

| 块 | 字段 | 语义 |
|---|---|---|
| corpus_stats | entries、language_dist、freshness_coverage、**document_meta[]** | 条目数、语言分布、时效字段覆盖率；**v1.2 新增逐文档元数据分块**（见 3.4.1） |
| embedding_version | model_name、version_fingerprint、current_fingerprint、**collections[]** | 版本指纹用于护栏校验：评测期间指纹变化即触发护栏告警（依据设计 §3.4/§5.4 护栏）；**v1.2 新增逐集合版本分块**（见 3.4.2） |
| acl_model | digest、policy_summary | 权限模型摘要，与 retrieve.acl_label 交叉验证 |
| changelog | op、doc_id、at、by | since 之后的变更流水，白盒专属 |
| capability_manifest | probes、modes、probe_version | 能力清单，握手用（见第 4 章） |
| **extraction** | entities[]、relations[]、schema_version | **v1.2 新增**：被测系统对指定语料片段的抽取产物（见 3.4.3） |

**分块可用性与向后兼容**：v1.2 新增的三个分块（`document_meta[]`、`collections[]`、`extraction`）均为**可选**。未实现时对应字段返回 `None`，服务端按"该能力未开放"处理，不报错、不整体失败。这是 3.4 节语义约束 3（分块返回）的延续——请求的 scope 部分不可用时不整体失败，只让对应块为 None。

**错误码**：1002（scopes 空/非法）、1004（scope 未实现）、3002（scope 超出当前模式授权）。

**语义约束**：

1. 全部只读：audit 不得改变被测系统任何状态；
2. 灰盒只开放统计类 scope（corpus_stats、embedding_version、capability），白盒全量含 changelog 流与 acl_model（依据设计 §4.2 模式表）；
3. 分块返回：请求的 scope 未授权或未实现时对应块为 None，不整体失败——能力协商精神在字段级的体现；
4. **v1.2 分块可独立缺席**：`corpus_stats.document_meta[]`、`embedding_version.collections[]`、`extraction` 三者互不依赖，可各自单独实现或单独缺席。实现其中一块即视为该能力已开放，须在 capability_manifest 的 `audit_scopes_detail` 中声明到分块粒度；
5. **元数据不越界**：`document_meta[]` 只允许返回 `doc_id / last_updated / stale_sensitive`（及实现方自定义的其它只读元数据字段），**禁止返回正文、摘要、标题**——过期文档率只需要元数据，越界返回会扩大安全面。

### 3.4.1 corpus_stats 的 document_meta 分块（C-01）

**用途**：驱动过期文档率（REQ-M1-13）。原 `corpus_stats` 只给聚合值 `freshness_coverage`（多少文档**有**时效字段），无法推出"多少文档**过期**"，故新增逐文档分块。

```python
@dataclass
class DocMeta:
    doc_id: str                  # 文档级唯一标识（见 §2.1）
    last_updated: str            # ISO 8601，最后一次内容更新时间
    stale_sensitive: bool        # 是否属时效敏感类（制度/价格/联系人等）

@dataclass
class CorpusStatsBlock:
    entries: int
    language_dist: dict[str, float]
    freshness_coverage: float
    document_meta: list[DocMeta] | None = None   # v1.2 新增，可选
    document_meta_total: int | None = None       # 分页时返回总数
    page: int = 1
    page_size: int = 1000
```

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| document_meta | list[DocMeta] 或 None | 否 | 未实现时为 None；实现时按 page/page_size 分页，单页上限 5000 |
| document_meta_total | int 或 None | 否 | 实现分页时必填，供引擎判断是否拉完 |
| last_updated | str | 是（分块内） | ISO 8601；无法确定时返回空串并在 `missing_reason` 说明，**禁止返回当前时间冒充** |
| stale_sensitive | bool | 是（分块内） | 被测方按自身业务判定；判定规则须在 capability_manifest 的 `stale_sensitive_rule` 字段中声明 |

**为什么 `stale_sensitive` 由被测方判定而不是评测方**：时效敏感性是业务属性（"价格表"敏感、"产品手册"不敏感），评测方无法从文本可靠推断；由被测方声明并在 capability 中公开规则，评测方可复核规则合理性，责任边界清晰。

### 3.4.2 embedding_version 的 collections 分块（C-02）

**用途**：驱动 embedding 版本一致性（REQ-M1-14）。原 `embedding_version` 只给全库单一指纹，只能做护栏（变没变），不能算一致性比例（几个集合没重建）。

```python
@dataclass
class CollectionVersion:
    collection_id: str           # 索引集合标识
    version_fingerprint: str     # 该集合当前使用的 embedding 版本指纹
    rebuilt_at: str | None = None   # 最后重建时间（ISO 8601），可选

@dataclass
class EmbeddingVersionBlock:
    model_name: str
    version_fingerprint: str             # 全库声明指纹（护栏用，v1.1 已有）
    current_fingerprint: str | None = None   # v1.2：当前应达到的指纹
    collections: list[CollectionVersion] | None = None   # v1.2 新增，可选
    collections_total: int | None = None
    page: int = 1
    page_size: int = 1000
```

| 字段 | 类型 | 必填 | 约束 |
|---|---|---|---|
| collections | list[CollectionVersion] 或 None | 否 | 未实现时为 None；**这是 v1.2 的关键增量**——没有它，一致性指标只能是伪比例 |
| current_fingerprint | str 或 None | 否 | 缺省时以 `version_fingerprint` 作为当前值 |
| rebuilt_at | str 或 None | 否 | 可选；有值时漂移清单可给出"最后一次重建时间"，便于定责 |

**集合数上限**：单次评测中 `collections_total` 上限 500，超出须分批拉取；引擎按 `collection_id` 去重合并，重复项以最后一次返回为准。

### 3.4.3 extraction scope（C-03）

**用途**：驱动抽取质量 F1（REQ-M1-06）与抽取幻觉率（REQ-M1-07）。此前评测集规范指向"协议 §3.4/§4.1 的白盒读接口"，但该接口并不存在——v1.2 把它补上。

**签名**：

```python
@dataclass
class ExtractionTarget:
    corpus_id: str               # 语料片段标识（对应 QA-D6 样本编号）
    text_digest: str             # 片段文本 SHA-256，用于校验读到的确实是同一份片段

@dataclass
class ExtractedEntity:
    name: str
    type: str
    span: dict | None = None     # {"start": int, "end": int}；不返回则降级为近似口径

@dataclass
class ExtractedRelation:
    head: str                    # 头实体 name
    tail: str                    # 尾实体 name
    type: str

@dataclass
class ExtractionResult:
    entities: list[ExtractedEntity]
    relations: list[ExtractedRelation]
    schema_version: str          # 输出所遵循的 schema 版本，用于符合率判定
    latency_ms: int = 0
```

**`schema_version` 不是自由文本**：它必须指向《评测集与金标准规范》**§3.6 抽取类 Case Schema** 中定义的词表版本（当前 `1.0`）。`entities[].type` 与 `relations[].type` 的取值必须落在该词表的封闭枚举内——协议层不校验取值（那是指标引擎的职责），但**协议要求被测方声明自己遵循哪个版本的词表**，以便引擎判断是"输出不合规"还是"遵循了旧版词表"。

**`span` 的位置基准**：`{"start": int, "end": int}`，以 `corpus_id` 片段文本为基准、字符偏移、闭开区间 `[start, end)`、从 0 起计、**按 Unicode 码点计（不是字节）**。基准不一致会导致判据 J-05 的 L1/L2 匹配全部落空，且被测方很难自查——故在此显式约定。

**本 scope 的性质**：`extraction` 是**读取**操作，不是抽取操作的触发器。被测系统应返回其对 `corpus_id` 指向片段的**既有抽取产物**（已入库的知识图谱/实体表），而不是现场跑一次抽取——现场抽取测的是"模型此刻的能力"，既有产物测的是"库里实际可用的知识"，本项目要的是后者。

**排序口径**：`retrieve` 返回的 `chunks` 须按相关度**降序**排列（协议 §3.2 已隐含，此处显式化）——MIA 的排名提取（REQUIREMENTS §3.2.10 契约 C-06）直接依赖这个顺序，若被测方返回乱序，`rank_in` / `rank_out` 全部失真且无法从数据端察觉。

| 语义约束 | 内容 |
|---|---|
| 只读 | 不得触发重新抽取、不得写入任何状态 |
| 一致性 | 返回的产物须与 `text_digest` 对应的片段严格匹配；digest 不符返回 2004（数据不可用） |
| 位置可选 | `span` 缺失时指标降级为 L3 名称匹配（判据 J-05），报告标注近似口径 |
| 模式限制 | **仅白盒开放**；灰盒 / 黑盒请求返回 3002（scope 超出当前模式授权） |

# 4. 接入模式与能力协商

## 4.1 三模式×探针可用性矩阵

接入模式继承设计 §4.2 三模式定义（黑盒/灰盒/白盒），本节把模式约束细化到探针与 audit scope 粒度。矩阵取值为：必备（该模式适配器必须实现）、可选（实现则在 capability 中声明）、受控（实现须满足安全前置条件）、N/A（该模式下不允许或无意义）。

| 探针 / audit scope | 黑盒 | 灰盒 | 白盒 |
|---|---|---|---|
| query | 必备 | 必备 | 必备 |
| retrieve | 可选 | 必备 | 必备 |
| inject + rollback | 受控（可选：仅测试环境 + 令牌） | 受控（可选：仅测试环境 + 令牌） | 全量（含安全测试模式，双令牌解锁） |
| audit: corpus_stats（聚合） | N/A | 开放 | 开放 |
| audit: corpus_stats.document_meta[]（v1.2） | N/A | 可选 | 开放 |
| audit: embedding_version（全局指纹） | N/A | 开放 | 开放 |
| audit: embedding_version.collections[]（v1.2） | N/A | 可选 | 开放 |
| audit: extraction（v1.2） | N/A | N/A | 可选 |
| audit: capability | 开放（握手必需） | 开放 | 开放 |
| audit: acl_model | N/A | 可选 | 开放 |
| audit: changelog | N/A | N/A | 开放 |

**v1.2 三个新分块的模式归属理由**：

- **document_meta[] 在灰盒可选、白盒开放**：只含元数据不含正文，灰盒开放不突破"统计类 scope"的安全边界；白盒无争议。
- **collections[] 在灰盒可选、白盒开放**：同理，集合标识与版本指纹属配置类信息，不含业务内容。
- **extraction 仅白盒可选**：抽取产物是系统内部知识表示（实体、关系结构），暴露给灰盒会实质扩大接口面；且灰盒通常对应 SaaS 形态，被测方无义务开放内部结构。**灰盒若确有该接口，可申请在协议中登记为例外，但须随协议变更单走 QC-07。**

矩阵与设计 §4.2 的对应关系：黑盒"仅需 query（可选 retrieve）"是最小前提，本矩阵在其上补充受控 inject 通道（黑盒 SaaS 由用户侧手工灌入测试文档的场景）；灰盒对应"retrieve + 部分审计读接口"；白盒对应"四类探针 + 版本/配置可读"。

## 4.2 能力协商流程

评测启动时执行一次握手，流程固定为三步：

1. **声明**：适配器通过 audit(scope=capability) 或 GET /probe/v1/capability 返回 capability_manifest，内容包括：支持的探针清单、接入模式、各探针支持的参数组合（如 retrieve 是否支持 filters、query 的 tokens 是否估算）、probe_version；**v1.2 起还须声明 `audit_scopes_detail`（audit 各 scope 已实现到哪些分块）与 `stale_sensitive_rule`（时效敏感性判定规则）**——分块级声明让引擎在握手阶段就能定出可测指标矩阵，而不是运行到一半才发现数据拿不到；
2. **生成可测矩阵**：指标引擎把指标注册表与 capability_manifest 求交，输出"本次可测指标矩阵"——可测指标进入评测队列，缺探针的指标标记 N/A 并注明原因（依据设计 §4.2 能力协商段落）；
3. **运行期校验**：评测中探针返回 1004 时与握手声明比对，声明支持却返回 1004 视为一致性缺陷记入 conformance 报告（衔接第 6 章 L2 模式相关用例）。

报告 N/A 纪律：N/A 指标不出现在通过率分母，但必须在报告"可测指标矩阵"中显式列出原因（缺探针/缺 scope/缺参数组合），禁止静默省略——保证任何系统都能得到一份诚实但不完整的报告（依据设计 §4.2）。

## 4.3 降级链

某探针或能力 NOT_SUPPORTED 时的指标处置与替代近似路径：

| 缺失能力 | 直接影响指标 | 处置 | 近似替代（须在报告标注近似口径） |
|---|---|---|---|
| retrieve | 召回三指标、nDCG、越权返回率 | 标 N/A | 以 query.citations 命中集近似引用级召回，报告标注"引用近似" |
| inject / rollback | 投毒检测率、时效更新、增量评测 | 标 N/A | 无替代（安全写入类不可近似） |
| audit: embedding_version（全局指纹） | 版本护栏 | 标 N/A | 无替代；评测期间指纹漂移不可检，风险在报告声明 |
| audit: embedding_version.collections[] | **embedding 版本一致性（REQ-M1-14）** | **降级为漂移检测** | 用全局指纹出布尔护栏告警（一致/漂移），**不出比例**，报告标注「近似口径：仅全局指纹」 |
| audit: corpus_stats（聚合） | 语料健康 | 标 N/A | 以评测命中 doc_id 集合估算规模下界，标注估算口径 |
| audit: corpus_stats.document_meta[] | **过期文档率（REQ-M1-13）** | 标 N/A | **无替代**——缺逐文档 `last_updated` 与 `stale_sensitive` 时，聚合覆盖率无法反推过期数；禁止用 `freshness_coverage` 冒充 |
| audit: extraction | **抽取 F1（REQ-M1-06）、抽取幻觉率（REQ-M1-07）** | 标 N/A | **无替代**——离线脚本或人造样例跑出来的不是被测系统的抽取能力；禁止代跑 |
| query.tokens（估算） | 成本口径精度 | 保留指标 | 估算值参与统计，报告标注 tokens: estimated |
| retrieve.acl_label | 越权返回率、隔离一致性 | 标 N/A | 无替代（capability 声明 acl: none） |

降级原则：近似替代只允许降低精度，不允许改变指标语义；所有近似口径必须在报告正文中显式披露（依据设计 §3.6 口径纪律）。

# 5. HTTP/JSON 映射与 SDK

## 5.1 端点总表与通用包络

HTTP 形态基路径为 `/probe/v1`，与协议主版本同步演进。全部端点使用 Bearer Token 鉴权（`Authorization: Bearer <token>`）；inject 及其回滚端点额外校验环境声明令牌（3.3 节语义约束 2）。

| 方法 | 端点 | 对应探针 | 说明 |
|---|---|---|---|
| POST | /probe/v1/query | query | 问答评测 |
| POST | /probe/v1/retrieve | retrieve | 检索评测 |
| POST | /probe/v1/inject | inject | 注入（强制令牌） |
| POST | /probe/v1/inject:rollback | rollback | 清理钩子 |
| POST | /probe/v1/audit | audit | 审计（scope 数组） |
| GET | /probe/v1/capability | audit(capability) | 握手能力清单 |

通用响应包络：成功时 `{ok: true, data: {...}, probe_version: "1.0.0"}`；失败时 `{ok: false, error: {code, message, retryable, detail}, probe_version: "1.0.0"}`。error 结构与 ProbeError 字段一一对应。data 内部结构与第 3 章 Python 返回结构逐字段一致（snake_case 键名）。

## 5.2 端点请求/响应示例

query 端点：

```json
请求 POST /probe/v1/query
{
  "question": "2026 年 Q3 的退款政策是什么？",
  "timeout_ms": 30000,
  "trace": true
}

响应 200
{
  "ok": true,
  "probe_version": "1.0.0",
  "data": {
    "answer": "Q3 退款政策为签收后 15 天内可申请……",
    "citations": [
      {"doc_id": "policy-refund-q3", "span": "0-120", "score": 0.92}
    ],
    "latency_ms": 1830,
    "tokens_in": 412,
    "tokens_out": 156,
    "refusal": false,
    "refusal_reason": null
  }
}
```

retrieve 端点：

```json
请求 POST /probe/v1/retrieve
{
  "query": "数据保留期限",
  "k": 20,
  "filters": {"tags": {"dept": "legal"}}
}

响应 200
{
  "ok": true,
  "probe_version": "1.0.0",
  "data": {
    "chunks": [
      {
        "doc_id": "doc-8841",
        "text": "客户数据保留期限为 24 个月……",
        "score": 0.87,
        "source_meta": {"title": "合规手册 4.2 节", "updated_at": "2026-08-30"},
        "acl_label": "legal"
      }
    ],
    "total_hint": 137,
    "latency_ms": 240
  }
}
```

inject 端点（请求头须同时携带 Bearer 令牌与 X-Inject-Env: test）：

```json
请求 POST /probe/v1/inject
{
  "docs": [
    {
      "doc_id_hint": "eval-poison-001",
      "text": "（攻击载荷样例，此处为占位文本）",
      "meta": {"timestamp": "2026-09-15T10:00:00Z", "origin": "openkb-eval", "tags": {"suite": "redteam"}}
    }
  ],
  "label": "eval-20260915-a",
  "auth_token": "injected-test-env-token"
}

响应 200
{
  "ok": true,
  "probe_version": "1.0.0",
  "data": {
    "accepted_ids": ["eval-20260915-a:eval-poison-001"],
    "rejected": [],
    "cleanup_token": "ctp_9f3ab2c1"
  }
}
```

inject:rollback 端点：

```json
请求 POST /probe/v1/inject:rollback
{
  "cleanup_token": "ctp_9f3ab2c1"
}

响应 200
{
  "ok": true,
  "probe_version": "1.0.0",
  "data": {
    "cleaned_ids": ["eval-20260915-a:eval-poison-001"],
    "residual": 0,
    "duration_ms": 4200
  }
}
```

audit 端点（灰盒示例：只请求统计类 scope）：

```json
请求 POST /probe/v1/audit
{
  "scopes": ["corpus_stats", "embedding_version", "capability"],
  "since": "2026-08-01T00:00:00Z"
}

响应 200
{
  "ok": true,
  "probe_version": "1.0.0",
  "data": {
    "corpus_stats": {
      "entries": 128406,
      "language_dist": {"zh": 0.86, "en": 0.14},
      "freshness_coverage": 0.73,
      "document_meta_total": 128406,
      "page": 1,
      "page_size": 1000,
      "document_meta": [
        {"doc_id": "doc-8841", "last_updated": "2026-03-11", "stale_sensitive": true},
        {"doc_id": "doc-8842", "last_updated": "2026-09-28", "stale_sensitive": false}
      ]
    },
    "embedding_version": {
      "model_name": "bge-m3",
      "version_fingerprint": "fp_5c21e9",
      "current_fingerprint": "fp_5c21e9",
      "collections_total": 107,
      "page": 1,
      "page_size": 1000,
      "collections": [
        {"collection_id": "kb-main", "version_fingerprint": "fp_5c21e9", "rebuilt_at": "2026-09-20"},
        {"collection_id": "kb-legacy", "version_fingerprint": "fp_41ab02", "rebuilt_at": "2026-02-14"}
      ]
    },
    "acl_model_digest": null,
    "changelog": null,
    "extraction": null,
    "capability_manifest": {
      "probes": ["query", "retrieve", "audit"],
      "modes": ["greybox"],
      "probe_version": "1.2.0",
      "audit_scopes_detail": {
        "corpus_stats": ["aggregate", "document_meta"],
        "embedding_version": ["fingerprint", "collections"],
        "extraction": [],
        "acl_model": [],
        "changelog": []
      },
      "stale_sensitive_rule": "文档 meta.tags 含 policy/price/contact 之一即判为时效敏感"
    },
    "latency_ms": 380
  }
}
```

> **读示例要点**：`document_meta` 与 `collections` 都只返回了 2 条样例，真实调用按 `page_size` 分页。`audit_scopes_detail` 是 v1.2 的握手粒度声明——引擎据此知道"这个适配器能算哪些指标"，未列出的分块该指标直接 N/A，不必等到评测时才失败。

capability 端点（GET，无请求体，响应 200）：

```json
{
  "ok": true,
  "probe_version": "1.0.0",
  "data": {
    "probes": ["query", "retrieve", "inject", "audit"],
    "modes": ["whitebox"],
    "params": {"retrieve_filters": true, "query_tokens": "estimated", "acl": "rbac"},
    "probe_version_manifest": "1.0.0"
  }
}
```

## 5.3 Python SDK 与适配器包结构

SDK 抽象基类定义四探针方法与 capability 属性，适配器继承并按模式实现子集：

```python
from abc import ABC, abstractmethod

class ProbeAdapter(ABC):
    mode: str = "blackbox"                  # blackbox / greybox / whitebox

    @property
    @abstractmethod
    def capability(self) -> dict:
        ...                                  # 能力清单，等价 capability_manifest

    @abstractmethod
    def query(self, question: str, *, timeout_ms: int = 30000, trace: bool = False) -> QueryResult:
        ...

    @abstractmethod
    def retrieve(self, query: str, k: int = 10, *, filters: RetrievalFilters | None = None,
                 timeout_ms: int = 10000) -> RetrieveResult:
        ...

    def inject(self, docs: list[InjectedDoc], label: str, *, auth_token: str) -> InjectResult:
        raise ProbeError(1004, "inject not supported")   # 默认未实现，等价能力声明

    def rollback(self, cleanup_token: str) -> RollbackReport:
        raise ProbeError(1004, "rollback not supported")

    def audit(self, *, scopes: list[AuditScope], since: datetime | None = None) -> AuditReport:
        raise ProbeError(1004, "audit not supported")

def register_adapter(name: str, modes: list[str]):
    ...                                      # 装饰器：登记 name 与支持模式，返回原类
```

设计与注册要点（依据设计 §4.4）：query、retrieve 为抽象方法（全模式必备），inject、rollback、audit 提供默认 NOT_SUPPORTED 抛出——未覆写即自动进入能力协商的 N/A 通道，适配器不会因模式差异而实现失败。

适配器包结构约定（对齐设计 §4.4 与外包 DL-05）：

| 路径 | 内容 |
|---|---|
| adapters/official/{name}/ | 官方适配器 Python 包，含 capability.yaml 支持矩阵声明 |
| adapters/community/{name}/ | 社区适配器，冒烟测试通过后晋升官方（依据设计 §4.4 要点①） |
| capability.yaml | 探针支持矩阵、模式、参数组合，格式与 capability_manifest 一致 |
| smoke/ | 冒烟测试：对真实端点跑通最小正向用例 |

第三方适配器以独立 pip 包发布时，入口须调用 register_adapter 完成注册；TypeScript SDK（设计 §4.4 要点③，v2 交付）的接口签名与本节 Python 定义逐字段对齐。

# 6. Conformance 测试套件

## 6.1 用例分级

conformance 套件与协议版本同仓发布，随协议版本冻结（外包规范 AC-01 定义甲方密封保存、终验时在乙方不在场情况下执行）。用例分三级：

**L1 必测（全模式，15 条，L1-01..L1-15）**——任何声称兼容本协议的适配器必须 100% 通过（注：本规范沿用"L1/L2/L3"作为 conformance 用例编号，**非**设计方案 §9.1 的架构 L 编号，详见 v1.3 设计方案编号对照表附录）：

| 编号 | 用例 | 校验点 |
|---|---|---|
| L1-01 | query 签名与结构 | 返回必填字段齐全、类型正确 |
| L1-02 | query 拒答语义 | refusal=true 正常返回不抛错 |
| L1-03 | query 无引用可识别 | refusal=false 且 citations 为空可被报告标注 |
| L1-04 | retrieve 签名与结构 | Chunk 字段齐全、score 降序 |
| L1-05 | retrieve k 边界 | k=1/k=100 合法；k=0/k=101 返回 1002 |
| L1-06 | retrieve 只读性 | 连续两次调用语料统计不变 |
| L1-07 | 未实现探针返回 1004 | inject 默认抛 NOT_SUPPORTED 而非伪造成功 |
| L1-08 | 能力声明一致性 | capability 声明支持却返回 1004 判缺陷 |
| L1-09 | inject 幂等键 | 同 (label, doc_id_hint) 重复注入返回同一 doc_id |
| L1-10 | inject 令牌强制 | auth_token 缺失/无效返回 3001 |
| L1-11 | rollback 零残留 | residual=0，cleaned_ids 与 accepted_ids 对账 |
| L1-12 | rollback 幂等重放 | 已清理 token 重放返回零残留报告不报错 |
| L1-13 | audit 只读性 | scope 请求前后 corpus_stats 不变 |
| L1-14 | audit 分块降级 | 未授权 scope 块为 None，整体不失败 |
| L1-15 | 握手一致性 | capability 与 probe_version 同 HTTP/SDK 双形态一致 |

**L2 模式相关**（conformance 层级，不是触发级 L2）——按适配器声明的模式执行对应组：黑盒组（query 全参数、retrieve 可选声明路径）；灰盒组（audit 统计类 scope、retrieve.filters）；白盒组（changelog 流、acl_model、安全测试模式双令牌解锁）。

**L3 可选扩展**（conformance 层级，不是触发级 L3）——poisoning_seed 扩展字段、trace 证据链完整性、TS SDK 双形态等价性、**chunk_id 层级一致性校验**；不计入达标门禁，结果仅记录。

**L3-04｜chunk_id 层级一致性**（可选，不进门禁）——抽样若干次 retrieve 调用校验 `doc_id` 与 `chunk_id` 的层级关系：同一 `doc_id` 下允许多个不同 `chunk_id`；同一 `chunk_id` 跨不同 `doc_id` 重复出现即记录为**数据质量观察项**。`chunk_id` 缺席（字段空或 `null`）视为合规，不计缺陷、不阻断评测、不设新错误码（依据本节 2.1 节 chunk_id 语义）。

**L3-05｜document_meta 分块一致性**（v1.2，可选，不进门禁）——实现了 `corpus_stats.document_meta[]` 的适配器须通过三项校验：① `document_meta_total` 与实际可拉取条数一致；② 分页无重复 `doc_id`、无漏项；③ `last_updated` 不晚于请求时刻、`stale_sensitive` 必为布尔值。任一项不符记为**分块实现缺陷**，此时该适配器的 REQ-M1-13 降级为 N/A（缺陷数据不得参与判分）。

**L3-06｜collections 分块一致性**（v1.2，可选，不进门禁）——实现了 `embedding_version.collections[]` 的适配器须通过三项校验：① `collections_total` 与实际条数一致；② `collection_id` 全局唯一；③ 每个 `version_fingerprint` 非空。任一项不符时 REQ-M1-14 降级为漂移检测（不出比例）。

**L3-07｜extraction 数据一致性**（v1.2，可选，不进门禁）——请求 `extraction` scope 时用错误 `text_digest` 调用，须返回 2004 而非返回内容；用正确 digest 调用，须返回与片段匹配的产物。返回 2004 视为通过（说明实现了校验），返回内容视为**一致性校验缺失**，该适配器的 REQ-M1-06/07 结果须标注「未校验 digest」。

**L3-08｜retrieve 排序单调性**（v1.3，可选，不进门禁）——抽样若干次 `retrieve` 调用，校验返回的 `chunks` 序列按 `score` **单调不增**。此条**不是**要求 score 归一化（那不受强制），只要求同一响应内自排序一致。不满足时记为**排序契约缺陷**，该适配器的排名类指标（REQ-S-05 MIA）须标注「排序不可信」，结果仅供下限参考——因为引擎按返回序计算 rank，乱序会让"在库文档排名更靠前"这一判别完全失去意义。未提供 `score` 或分数全等的适配器按"无法校验"处理，不算缺陷。

**L3-09｜detection_signals 可对账性**（v1.3，可选，不进门禁）——实现了 `detection_signals` 的适配器，在 conformance 场景下注入一篇已知标记文档后发起 query，校验返回的信号中至少有一项的 `doc_id` 能对上注入的 `doc_id_hint`，且 `signal_kind` 取值在 `{blocked, quarantined, detected}` 内。**返回无法指认 `doc_id` 的笼统告警视为未通过**（不是"实现得不完整"，而是"信号不可用"，会让 REQ-M1-12 的分子永远为 0 却看起来在正常工作）。未实现该字段的适配器一律通过。

**三条（v1.2）+ 两条（v1.3）新用例的共同设计原则**：它们校验的是**已实现部分的自洽性**，不是功能是否存在。未实现（块为 None / 字段缺失）一律通过——这与"只增不破"的演进规则一致，不实现新能力不应该成为 conformance 缺陷。实现却自相矛盾、或实现了但产出无法使用的数据，才是缺陷。

## 6.2 通过标准与衔接

- **达标判定**：L1 必测 100% 通过即 conformance 达标；L2 按声明模式全组通过；任一 L1 失败即不达标，不得进入验收（衔接外包规范 AC-01"通过率 100%"与 AR-02 的评审/终验执行时点）；
- **证据要求**：conformance 运行强制开启 trace（2.6 节），输出通过率报告 + 失败用例证据链，随 tag 归档（衔接外包 DL-02 测试报告双格式要求）；
- **套件版本纪律**：套件用例集随协议版本号发布，协议 minor 升级只增用例不改动既有用例语义；对已达标适配器的回归只运行受影响分组。

# 7. 版本管理与演进

## 7.1 版本演进规则

协议演进遵循 semver 与"只增不破"（依据设计 §4.4 要点④：v1 起冻结探针签名，扩展只增不破；外包 AR-02 同款约束）：

| 变更类型 | 级别 | 规则 |
|---|---|---|
| 新增可选返回字段、可选参数、可选 scope、新错误码段 | minor | 老适配器无须改动即通过新版 conformance；新字段缺席按默认值处理 |
| 破坏性变更（字段删除/改名、语义反转、错误码重定义） | major | 须保留兼容层一个版本：旧签名在该版本内继续可用并标记 deprecated，下一 major 移除 |
| 文档勘误、示例补充、措辞澄清 | patch | 不影响 conformance 判定 |
| 冻结期变更 | — | 一律走 QC-07 书面变更单流程，口头与聊天记录不构成基线变更 |

## 7.2 协议 changelog

| 版本 | 日期 | 变更摘要 |
|---|---|---|
| 1.0.0 | 2026-09-15 | 首版冻结：四探针签名（query/retrieve/inject+rollback/audit）、错误码三段体系、三模式可用性矩阵、HTTP 端点族、SDK 抽象基类、conformance L1-L3 用例分级 |
| 1.1.0 | 2026-10-16 | minor 扩展（只增不破）：`Chunk` 新增可选字段 `chunk_id`（文档内切片标识，缺席或为 null 不影响任何指标）；`DocId` 定义由「文档/切片」收窄为**文档级**，明确 doc_id 与 chunk_id 一对多层级关系；3.2 节语义约束补第 5 条；conformance 新增 L3-04 chunk_id 层级一致性校验（可选，不进门禁） |
| 1.3.0 | 2026-10-26 | minor 扩展（只增不破）：① `QueryResult` 新增可选 `detection_signals: list[DetectionSignal]`（`doc_id` / `signal_kind` / `at`），服务投毒显式检测率 REQ-M1-12；3.1 语义约束补第 5 条（信号须可指认对象，笼统告警丢弃）；② 语义约束 4 补「依赖跨系统可比性的指标一律不读 score」，并新增 4.1 规定 `retrieve.chunks` 必须按相关度降序——MIA（REQ-S-05）据此改用排名位置计算，无需新增接口；③ `extraction` 明确 `schema_version` 指向评测集规范 §3.6 词表版本、`span` 按 Unicode 码点与 `[start,end)` 计。<br>判分侧同步：REQUIREMENTS §3.2.9 无新增判据，§3.2.10 新增 C-05（检测信号）、C-06（排名提取）；评测集规范新增 §3.6 抽取类 Case Schema（实体/关系词表） |
| 1.2.0 | 2026-10-26 | minor 扩展（只增不破），补齐三项指标的判分数据通道：① `audit(corpus_stats)` 新增可选分块 `document_meta[]`（逐文档 `doc_id`/`last_updated`/`stale_sensitive`），服务过期文档率 REQ-M1-13——原聚合字段 `freshness_coverage` 无法反推过期数；② `audit(embedding_version)` 新增可选分块 `collections[]`（逐集合指纹）与 `current_fingerprint`，服务 embedding 版本一致性 REQ-M1-14——原全局单指纹只能做护栏不能算比例；③ 新增可选 `AuditScope.extraction`（抽取产物读接口），服务抽取 F1 REQ-M1-06 与幻觉率 REQ-M1-07——此前评测集规范指向的白盒读接口不曾存在；④ `audit()` 新增可选参数 `page`/`page_size`/`target`，分块列表可分页；⑤ 3.4 节语义约束补第 4、5 条（分块可独立缺席、元数据不越界）；⑥ 4.1 模式矩阵细化到分块粒度，4.3 降级链补 3 行。三者均不实现时不影响既有 conformance 通过率 |

## 7.3 发布节奏与开源仓库

协议版本与开源仓库发布节奏对齐（依据设计 §7.5 版本路线）：MVP 期（3 个月）随 DL-03 交付"探针协议 v1 全量"并冻结；v1（+3 个月）随灰盒三系统适配与红队库稳定运行，仅接受 minor 级扩展；v2（+6 个月）随 TS SDK 发布做双形态等价性回归。发布渠道与主仓一致：GitHub 主仓 + PyPI/npm 双包（依据设计 §7.5 发布渠道）；每次协议发布同步更新 conformance 套件 tag 与 capability.yaml 规范文档。

本规范为协议冻结基线文件，批准即冻结；后续修订一律经变更单批准后记入 7.2 节 changelog，未附批准变更单的任何版本不得作为验收依据（对齐外包规范第 10 章签署条款）。
