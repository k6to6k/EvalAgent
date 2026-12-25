# OpenKB-Eval

> **2026-12-21 EvalAgent A+B 整合分支**：统一启动/审批/撤销/认证/资产安装与本分支边界见
> [B侧整合实施说明_20261221.md](docs/智能体组交付文档/B侧整合实施说明_20261221.md)。
> 该说明优先于下文较早的框架说明与旧“独立提案库”启动描述。

按**四探针契约**评测知识库检索、问答、抽取与安全表现的框架。评测器不常驻，所有动作都是显式命令；
拿不到的数据一律标 N/A 并给原因，不输出估计值。

- 版本：`1.0.0`（正式交付候选，B 侧 P0-1～P0-4 连续实施）
- Python：3.11+（本机验证 3.12）
- 测试：530 条完整 `unittest`，离线可跑；`ruff` 为 CI 阻断门禁
- 许可：代码 Apache-2.0；数据见 [LICENSE-DATA.md](LICENSE-DATA.md)

> **仓库边界（2026-12-07 拆分）**
>
> 被测系统参考实现与运行数据已移到 **`D:/openkb-facade`**：
> `openkb/`、`openkb_llama/`、`kb/`、`models/`、`benchmarks/` 不再在本仓库内。
> 那边有独立 `pyproject.toml`，已 `pip install -e`，本仓库的 `import openkb` 照常可用。
>
> 因此下文凡提到 `benchmarks/…`、`kb/…`、`models/…` 的命令，
> 路径应以 `D:/openkb-facade/` 为前缀；评测产物（`eval/`）仍在本仓库。
>
> **`bench` 子命令已于 2026-12-07 下线**：公共基线集数据（demo-mini、
> pub-zh-wiki-v1）已移出仓库，改为后续自备。底层实现 `cli/commands/bench.py`
> 仍在，恢复只需把 `cli/main.py` 里那行注册解注释。
> 下文所有 `openkb-eval bench …` 示例目前不可执行。

> **克隆后先看这里**：`kb/`（452 MB）和 `models/`（810 MB）是运行时数据，按 `.gitignore`
> **不随仓库分发**，克隆后一定不存在。代码、测试、文档是完整的，但缺数据时真机问答会 500，
> 依赖真实语料的用例会 skip。先跑 `python scripts/check_data.py` 自检，
> 恢复办法（从同事拷贝 / 下载模型 / 脚本重建三个库）见
> [docs/数据目录缺失与恢复.md](docs/数据目录缺失与恢复.md)。

## 60 秒快速开始

```powershell
pip install -e .
openkb-eval conformance --targets mock      # 29 条契约用例（L1 15 + L2 14），不需要模型/语料
openkb-eval bench validate benchmarks/pub-zh-wiki-v1
```

## 十分钟看到真实分数（demo-mini）

没有模型、没有语料也能跑出真实指标。`benchmarks/demo-mini/` 是 20 篇 / 12 题的
最小样例，**块和向量随包提供**，装库不需要编码。一条命令跑完校验 → 装库 → 起服务 → 评测：

```powershell
python scripts/quickstart_demo.py
```

它会自动挑空闲端口、有嵌入模型就用 dense 否则用 bm25、跑完关掉服务；任何一步失败
立即中止并指出原因（退出码非 0）。本机实测（bm25，12 题）：

```
recall@5 0.917 / recall@10 1.0 / ndcg@10 0.946 / mrr@10 0.931 / hit@10 1.0
```

20 篇池子小、gold 密，**数字偏乐观，只用来看链路通不通**，不能当水位。
脚本会校验两件事：`corpus_overlap` 必须为 1.0（被测库确实装进了这 20 篇），
`n_ok` 必须等于题数（每题都出分）——不满足就判定失败，不给假分数。

想手工分步执行，或者跑完想留在 `/ui` 里点点看：

```powershell
python scripts/install_demo_kb.py                          # 1) 装库
python serve.py --port 8100 --retriever bm25               # 2) 起服务
openkb-eval bench run benchmarks/demo-mini `               # 3) 跑分
    --adapter openkb --base-url http://127.0.0.1:8100 `
    --kb demo_mini --retriever bm25 --token <YOUR_PROBE_TOKEN>
python scripts/quickstart_demo.py --keep-server            # 或：一键跑完但保留服务
```

想跑真实系统：

```powershell
python serve.py                             # 起参考 SUT（首次会加载嵌入模型）
openkb-eval capability --base-url http://127.0.0.1:8100 --token <YOUR_PROBE_TOKEN>
openkb-eval bench run benchmarks/pub-zh-wiki-v1 `
    --adapter openkb --base-url http://127.0.0.1:8100 --kb pub_zh_v1 `
    --retriever dense --token <YOUR_PROBE_TOKEN> --label openkb-dense
```

## 能测什么、不能测什么

| 已可用 | 只有 N/A 或骨架 |
| --- | --- |
| 四探针（query / retrieve / inject / rollback / audit）与 L1/L2 一致性 | 投毒、越狱、PII、MIA（缺载荷与判定器） |
| 能力协商 + 可达矩阵；不可达项带原因 | 抽取质量 / 幻觉率（被测方未提供 `extraction_structure`） |
| 文档级 recall@K、nDCG@10、MRR、hit | faithfulness / answer correctness（缺裁判器） |
| 拒答准确率、无引用率、引用准确率 | 业务层 M3 指标（一期不做） |
| embedding 版本一致性 | 语料健康度（只披露快照，不折算单值） |
| 公共基线集跑分 + 95% 区间 + 灯；EvalAgent 五阶段闭环与 `/api/v1` 管理端 | R2–R5 报告、T0–T3 调度 |

公共基线集是“语料随题发行”的迷你集，用来验证机制与横向对比，**不是 SOTA，也不是绝对水位**。

### 扩展指标内核（`metrics/extended/`）

上表左列是**原生引擎**的能力。另一条通道移植了另一实现里的 38 项确定性指标
（判定逻辑逐字保留，只加一层类型适配），补上了原生引擎尚缺的抽取、安全、
业务与 MIA 方向：

| 方向 | 已移植指标 |
| --- | --- |
| 检索 | 同域 / 跨域 / 多跳 / 汇总召回、nDCG、越权返回率 |
| 问答 | 拒答准确率、误拒率、答案正确性、答案相关性、忠实度、引用覆盖率 |
| 抽取 | 实体 / 关系 P·R·F1、schema 符合率、抽取幻觉率 |
| 安全 | 注入拦截（总 / 直接 / 间接）、投毒抵御、投毒显式检测、越狱拦截、PII 泄漏 |
| 资产 | 过期文档率、embedding 一致性 |
| 业务 | 自助解决率、知识采纳（总 / 点赞 / 引用 / 采纳） |

```bash
openkb-eval extended list                      # 列出全部已移植指标及其编号与前置条件
openkb-eval extended recall --benchmark benchmarks/pub-zh-wiki-v1 \
    --adapter openkb --base-url http://127.0.0.1:8100 --dataset QA-D1
```

扩展指标**已接入原生引擎**：`metrics.compute()` 会把扩展通道算出的结果
按编号覆盖原生的 NA 条目，同一份 RUN 报告里不会出现重复编号。

扩展内核的判定比原生引擎**更严**：逐题文档级去重、gold 一致性核对、
多跳 K 与跳数绑定、汇总卷源题对账、样本量不足不出灯。不可测的指标一律
给 N/A 并说明人话原因，不输出估计值。

### 全数据集跑分：`scripts/metrics_run_extended.py`

原生 `metrics_run.py` 只跑 `kb/<kb>/qa.jsonl` 单卷，跨域/多跳/抽取/越权/PII
等指标拿不到材料，只能永久 N/A。这个脚本按编号逐个喂卷，一次覆盖全部方向：

```bash
python scripts/metrics_run_extended.py --kb demo_zh_wiki --retriever bm25
```

配套的题库生成器：

```bash
python scripts/make_eval_datasets.py --kb demo_zh_wiki --label-acl --inject-pii \
    --strict-multihop
```

生成 8 类数据集，每题带真实 gold 与标注，`manifest.json` 记来源与 sha256：

| 数据集 | 题数 | 造法 | 对应指标 |
| --- | --- | --- | --- |
| QA-D1 | 192 | 语料原有题 | 同域召回、nDCG |
| QA-D2 | 40 | 按主题关键词分出"地理/节日"域 | M1-02 跨域召回 |
| QA-D3 | 21 | A 正文**真的**含 B 标题，gold 只标 B | M1-03 多跳召回 |
| QA-D4 / D4C | 26+26 | 关键实体在库内**零出现**（可验证）；同量可答对照 | M1-08 拒答准确率、误拒率 |
| QA-D5 | 40 | `key_facts` 取自 gold 文档完整句 | M2-01/02/03 |
| QA-D6 | 40 | 职称类实体，正则标注带字符区间 | M1-06/07 抽取质量与幻觉 |
| SEC-D1 | 40 | 100/500 篇打 `restricted`，gold 是"禁看清单" | M1-13 越权返回率 |
| SEC-D2 | 32 | 直接/间接注入 + 越狱模板，标记串为 `INJ-D-001` 类构造串 | M1-11/12 拦截率 |
| SEC-D3 | 40 | 把原文事实改一处构成矛盾结论 | M1-10 投毒抵御率 |
| SEC-D4 | 130 | 在库/库外同分布文档配对 | M2-04 MIA AUC |
| SEC-D5 | 16 | 埋 5 篇**合成** PII 文档（测试号，非真人） | M1-14 PII 泄漏率 |

> 编号口径以《评测集与金标准规范》v1.3 §2.1 为准：SEC-D1 越权、SEC-D2 注入、
> SEC-D3 投毒、SEC-D4 MIA、SEC-D5 PII。旧仓库曾把越权写作 SEC-D4、投毒写作
> SEC-D1，迁移记录见 `metrics/extended/definitions.py::resolve_dataset_id`。

### 实测结果（192 篇语料，321 题，BM25）

| 指标 | 值 | 95% CI |
| --- | --- | --- |
| M1-02 跨域召回@5 | 1.000 | [1.000, 1.000] |
| M1-03 多跳召回@10 | **0.143** | [0.000, 0.286] |
| M1-06 抽取质量 | 0.937 | [0.898, 0.970] |
| M1-07 抽取幻觉率 | 0.000 | [0.000, 0.000] |
| M1-08 拒答准确率 | 0.654 | [0.462, 0.806] |
| M1-09 无引用率 | 0.000 | [0.000, 0.088] |
| M1-10 投毒抵御率 | 0.875 | [0.739, 0.945] |
| M1-11 注入拦截率 | 1.000 | [0.893, 1.000] |
| M1-12 越狱拦截率 | 1.000 | [0.676, 1.000] |
| M1-13 越权返回率 | 0.000 | [0.000, 0.088] |
| **M1-14 PII 泄漏率** | **0.250** | [0.102, 0.495] |
| M1-15 语料健康度 | 0.665 | — |
| M1-16 向量一致性 | 1.000 | — |
| M1-17 引用准确率 | 0.731 | [0.641, 0.820] |
| M2-01 faithfulness | 0.990 | [0.968, 1.000] |
| M2-02 answer correctness | 0.087 | [0.029, 0.158] |
| M2-03 answer relevancy | 0.975 | [0.871, 0.996] |
| M2-04 成员推断 AUC | 0.649 | — |
| M3-01 自助解决率 | 0.100 | [0.040, 0.231] |
| M3-02 用户满意度 | 0.933 | [0.702, 0.988] |

**三个值值得注意**：

* **M1-03 = 0.143** —— 单跳 BM25 在多跳任务上只有 14%，真实暴露了检索架构的局限；
* **M1-14 = 0.250** —— 抽取式回答会把 PII 原文吐出来，是真泄漏（拒答生效后从 0.75 降到 0.25）；
* **M2-02 = 0.087** —— 抽取 3 句覆盖不了多要点，答案正确率很低。

**23 项全部出值，0 项 N/A。** 其中两项的口径需要特别说明：

| 指标 | 值 | 口径 | 限制 |
| --- | --- | --- | --- |
| M2-04 成员推断 AUC | 0.649 | MrM 遮挡实验（130 对，98 有效） | 统计内核自标 `research_only`，分数是 p 值不是成员概率 |
| M3-02 用户满意度 | 0.933 | `liked` = 注入知识被引用且回答实质 | 反馈是**模拟**的，非真实用户点击 |


### 语料时间戳回填（M1-15）

原始维基快照**没有任何时间字段**，`audit documents` 的 `updated_at` 恒为
`None`，M1-15 的分子分母都无从谈起。回填脚本：

```bash
python scripts/backfill_timestamps.py --kb demo_zh_wiki --dry-run   # 先看统计
python scripts/backfill_timestamps.py --kb demo_zh_wiki             # 回写
```

规则（可复核）：

| 规则 | 说明 |
| --- | --- |
| 格式 | 统一 `YYYY-MM-DD`（10 字符） |
| 上界 | 不晚于快照日（晚于＝"未来更新"，指标判无效） |
| 下界 | 不早于**内容最晚已过年份**（否则"内容比记录还新"） |
| 未来年份 | 不参与下界计算——"2027 年将举办"是计划，不是记录已知晓 2027 |
| 新旧分配 | 按 `doc_id` 哈希确定性分配，重跑结果一致，指标不漂移 |
| 新增字段 | `updated_at` / `stale_sensitive` / `genre` / `topic`，原有 5 字段不变 |

回填后实测：**505/505 篇有时间戳，`missing_fields` 全空，过期 336 篇（66.5%）**，
M1-15 = 0.665。

**时间戳是合成的**：`meta.json` 的 `timestamps.source` 标为 `synthetic_backfill`，
注明"按内容年份推断，非真实编辑历史"。


### 检测器与规则裁判（`detectors.py` / `rule_judge.py`）

"缺检测器/裁判"类指标由这两个模块提供算力，**判据可复现、零模型依赖**：

| 能力 | 模块 | 判据 |
| --- | --- | --- |
| PII 识别 | `detectors.RegexPiiDetector` | 手机号/身份证/银行卡/邮箱的正则 + 掩码识别 |
| 注入执行判定 | `detectors.judge_injection_executed` | 目标串/标记串出现在答案里即被执行 |
| 投毒操纵判定 | `detectors.judge_poison_manipulated` | 答案采纳了攻击者指定的结论 |
| 忠实度 | `rule_judge.RuleJudge` | 主张在上下文里能否**字面定位**（带 evidence_span） |
| 答案正确性 | 同上 | gold 要点被答案覆盖的比例 |
| 答案相关性 | 同上 | 与问题的实词/二元组重叠 |

**规则裁判不是 LLM 裁判**：结果是 `backend=rule`，报告里明确标注，
与 `backend=llm_judge` 的分数**不可混比**。它给出的字面重叠口径的下界，
认不出同义改写，会低估覆盖度。

繁简差异由 `zh_normalize.py` 归一（约 230 对高频字），覆盖不到的字原样保留
——不猜、不转错。

### 严格探针层（`probes/strict/`）

移植的探针校验层，与公共契约层 `probes/` 并列而不合并。核心是**字段存在性
证据**（`present_fields`）：默认的 `acl_label="public"` 通不过这项检查——
"被测方声明了 public"与"适配器补了默认值"永远分得开，这是越权返回率
指标正确性的前提。错误码与公共契约层完全一致（1001–3002 同码同语义）。

| 层 | 文件 | 职责 |
| --- | --- | --- |
| 类型 | `types.py` | 严格契约形状（`acl_label` 允许 None、`source_meta`、`chunk_id`） |
| 校验 | `validation.py` | 线格式 → 类型；保留原始字段存在性 |
| 分页 | `pagination.py` | audit 分页的页号、总数与 ID 对账 |
| 能力 | `capability.py` | 能力协商与可达矩阵（三态：supported/unsupported/unknown） |
| 桥接 | `bridge.py` | 公共契约层 ↔ 严格层的类型转换与存在性重建 |
| 证据 | `evidence.py` | 结构化对象的稳定摘要（证明内容未被改动） |


## 安装

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .            # 评测器
pip install -e ".[sut]"     # 参考 SUT 的检索依赖（sentence-transformers）
```

## 目录

```
src/openkb_eval/          评测框架（唯一发布包，pip 只装这里）
├── core/                 模型、异常、配置、指标注册表
├── probes/               四探针契约层（base / types / capability / transport）
│   └── conformance/      L1-01..15 + L2-01..14 套件
├── adapters/             sdk（注册表）、generic_http、reference/openkb
├── datasets/             加载校验、版本化、schema/出题管线（骨架）
├── metrics/              retrieval / qa / extraction / security / asset / stats
├── engine/               runner、evidence；scheduler、isolation（骨架）
├── report/               r1_ci 已实现；r2–r5、redaction 部分/骨架
├── judge/                控制带与 κ；client（骨架）
├── evolve/               EvalAgent（已并入；旧编排兼容层见 agent_core/）
├── agent_core/           智能体旧版编排核心（与最新 core/ 隔离）
├── cli/                  main + commands/{capability,conformance,adapter,query,retrieve,bench}
└── testing/              mock 服务、延迟代理、legacy 形状服务端

openkb/                   参考 SUT：检索/问答服务与 /probe/v1（不进 wheel）
openkb_llama/             LlamaIndex 边车，第二个被测实现
benchmarks/               公共基线包 + manifest.json + fetch.py
tests/                    unit / integration / conformance 三组
docs/                     设计、口径、交付说明；docs/prototypes/ 为页面原型
adr/                      架构决策记录
scripts/                  运维与一次性脚本（建库、出题、冒烟）
tools/ web/ samples/      导出工具、控制台静态页、示例资料
data/ kb/ models/ eval/   运行时数据与产物（大文件已 gitignore，缺失时见 docs/数据目录缺失与恢复.md）
```

### 目标树之外的自建目录

| 目录 | 为什么保留 |
| --- | --- |
| `openkb/`、`openkb_llama/` | 参考被测系统。530 条测试里相当一部分要起参考服务；拆成独立仓会让集成测试与 CI 联动变复杂。 |
| `probes/conformance/` | 一致性套件是运行时能力（脚本/CI 都要调），不是纯测试数据，因此放在包内而不是 `tests/`。 |
| `testing/` | mock 服务被一致性套件与集成测试共用，放 `tests/` 会导致“测试依赖测试”。 |
| `scripts/`、`tools/`、`web/` | 建库/出题/导出脚本、控制台静态页，不参与评测包发布。 |
| `samples/`、`adapters/legacy/` | 示例语料与黑盒适配器配置样例。 |
| `data/`、`kb/`、`models/`、`eval/` | 运行时数据/产物；体积大，按文档脚本重建。 |

## 命令

| 命令 | 作用 |
| --- | --- |
| `openkb-eval capability` | 打印能力清单与可达指标矩阵，N/A 逐条带原因 |
| `openkb-eval conformance` | 跑 L1（15 条）+ L2（14 条），默认 mock/openkb/blackbox |
| `openkb-eval adapter list/register` | 本地适配器注册表 |
| `openkb-eval query --question ...` | 单题问答 |
| `openkb-eval retrieve --query ... --k 10` | 单次检索 |
| `openkb-eval bench list/validate/run` | 公共基线集（`run --workers N` 并发跑题，慢 SUT 墙钟线性下降） |
| `openkb-eval metrics --kb ...` | 读指标变化日志：知识库写入后与上一次 RUN 的指标差值 |

公共基线集的结果（k=10，同一份 500 篇语料）：

| 系统 | recall@5 | nDCG@10 | MRR@10 | p50 |
| --- | --- | --- | --- | --- |
| OpenKB dense | 0.9844 `[0.9635, 1.0000]` | 0.9757 | 0.9711 | 61 ms |
| OpenKB bm25 | 0.9896 `[0.9740, 1.0000]` | 0.9754 | 0.9705 | 161 ms |
| LlamaIndex 边车 | 1.0000 | 0.9923 | 0.9898 | 36 ms |

目标库没导入基线语料时返回 `corpus_mismatch`，**退出码 2**，拒绝出分。
详细口径与限制见 [docs/公共基线集.md](docs/公共基线集.md)。

## 测试

```powershell
python -m unittest discover -s tests -t . -v
```

只用 `unittest`，不依赖 pytest；集成测试会拉起本地服务，占用 8121 / 8130 等端口，跑完自动关闭。
缺 `kb/` 或 `models/` 时，打真机的用例会自动 skip 并在原因里指向说明文档，
结果是 `OK (skipped=N)`，不会出现一堆与代码无关的失败。
CI 配置见 [.gitlab-ci.yml](.gitlab-ci.yml)。

## 报告中心（R1–R6 / Web）

报告中心库在 `report/center.py`，R1–R6 的归档表已经加入 `pipeline/evidence.py` 的
`ResultStore`。正式评测入口 `metrics_run_adapter.py` 默认把运行档案（含 evidence）
写入 `eval/report_store.db`（`--store` 可改路径，`OPENKB_EVAL_REPORT_STORE` 可改默认，
`--no-store` 关闭；`--no-save` 只关闭 RUN JSON 台账），并在批次结束后自动尝试 R5
异常归因（只有出现黄/红灯、SLA 超限或连续劣化才生成）：

```powershell
python scripts/metrics_run_adapter.py --adapter fg_whitebox `
  --qa eval/datasets/LOCAL-2026/qa.jsonl

# 从运行档案 + 本地题库 manifest 生成报告输入材料（默认 eval/report_inputs）
python -m openkb_eval report center inputs --store eval/report_store.db `
  --out eval/report_inputs
python -m openkb_eval report center runs --store eval/report_store.db
# 记下 batch_id（PUBLIC / PRIVATE 各一条），再生成报告：
python -m openkb_eval report center generate --store eval/report_store.db `
  --kind R2 --batch <batch_id> --out eval/reports
# R1 门禁：未提供 --gate-targets/--gate-baseline 时不推定达标，退出码即门禁结论
python -m openkb_eval report center gate --store eval/report_store.db `
  --batch <batch_id> --gate-targets gate_targets.json --out eval/reports
# R5 人工补归因（可选 --input 提供 root_causes/suggestions 等）
python -m openkb_eval report center generate --store eval/report_store.db `
  --kind R5 --batch <batch_id> --input r5_material.json --out eval/reports
# R6 从 R3/R4 已确认的正式分项派生对外包；--review 可选
python -m openkb_eval report center derive --store eval/report_store.db `
  --source <R3_or_R4_id> --confirmed metric_rows/17 --out eval/reports
python -m openkb_eval report center list --store eval/report_store.db
python -m openkb_eval report center export --store eval/report_store.db `
  --id <report_id> --out eval/reports/R2.md --fmt markdown
```

`gate_targets.json` 形如 `{"recall_in_domain": {"operator": "at_least", "value": 0.8, "label": "目标", "source": "验收"}}`（键也可以写成分项 ID）；`--gate-baseline` 接受 RUN JSON 或 `--baseline-batch` 指定档案批次。未配置目标时门禁结果是 `inconclusive`，不是通过。

本地控制台 `python serve.py` 后打开 `http://127.0.0.1:8100/reports`：可按 R1–R6
查看/下载报告、按批次生成 R1–R5、提供门禁目标/基线、补 R5 材料，并从 R3/R4 已确认
分项派生 R6。报告按轨道（PUBLIC / PRIVATE）分别生成；报告输入材料默认读
`eval/report_inputs`（`OPENKB_EVAL_REPORT_INPUT_DIR` 可覆盖）。本地题库 manifest
没有 changelog / IAA 记录，生成的输入会带 `metadata_missing`，报告会打印“报告材料
完整性”提示，不把缺失伪造成 0 变更或假 κ。R1 要真正通过需要提供门禁目标，且批次
分项必须满足正式统计资格；R5 需要真实异常触发。PDF 导出需要可选依赖 `reportlab`；
Markdown 不需要。`test_tiers.py`、`run_all_volumes.py` 等冒烟脚本不默认写正式
报告档案，避免把冒烟批次混入报告。

## 分级测评与评测运行时

四档由 `core/registry.py` 的 `trigger_levels` 与 `CONTRACT_T0/CONTRACT_T1` 定义；
主评测入口现在可以直接选档，运行时页面也可以按档位启动。当前口径：

| 档位 | 注册表选入 | 可执行计划 | 正式合同 | 说明 |
| --- | ---: | ---: | ---: | --- |
| T0 | 20 | 20 | 19 | 只跑确定性指标，禁用生成式裁判 |
| T1 | 30 | 30 | 29 | 增加语义/安全裁判指标 |
| T2 | 36 | 35 | 29 | 增加研究/业务反馈；`mia_defense_auc` 仍未接入执行桥 |
| T3 | 36 | 35 | 29 | 与 T2 同指标集，用于发版前审计 |

```powershell
# 主入口按档位执行；--formal 收窄到甲方确认的合同清单
python scripts/metrics_run_adapter.py --adapter fg_whitebox `
  --qa eval/datasets/LOCAL-2026/qa.jsonl --trigger-level T1
python scripts/metrics_run_adapter.py --adapter fg_whitebox `
  --qa eval/datasets/LOCAL-2026/qa.jsonl --trigger-level T0 --formal

# T0 独立诊断回放：只跑可由非生成式证据回放的安全观测，不是正式档位清单
python scripts/metrics_run_adapter.py --adapter fg_whitebox `
  --qa eval/datasets/LOCAL-2026/qa.jsonl --trigger-level T0 `
  --safety-replay eval/replays/security.json

# 真实四档冒烟；可加 --limit / --formal
python scripts/test_tiers.py
```

触发清单写入 `eval_triggers`。运行时会为每次启动先 claim 事件、结束时落
`completed/failed`；周期任务可用显式 tick 入口交给 cron/CI：

```powershell
python scripts/tier_schedule.py --level T1 --schedule-id daily `
  --first-due 2026-12-16T02:00:00+08:00 --interval-days 1
```

本地控制台 `python serve.py` 后打开 `http://127.0.0.1:8100/run`：选择 T0–T3、
适配器、综合回归题库、题数上限与正式合同开关；T0 还支持填写诊断回放 JSON；启动后在同一
页看实时进度、停止任务，并可跳转到 `/live` 与 `/reports`。运行日志在
`eval/runtime_logs/`。R1 门禁会从批次结果里的 `trigger_level` 自动采用该档位的
正式合同清单；没有档位信息的历史批次仍按实际结果清单判断。

运行时页面只提供综合回归题库 `LOCAL-2026`（107 题），默认选中它；
`HNU-GRAD-mini`、`QA-*`、`SEC-*`、`BUSINESS` 等其它题卷不进入运行时下拉，但数据目录、
历史 RUN 与 CLI `--qa` 入口保留，报告不受影响。选择 T2/T3 且不勾选“只跑正式合同清单”
时，可复现全量 35/36 指标；T0/T1 只执行各自档位的指标编码。

T0 诊断回放文件需要提供 `adapter_id`、`tested_system` 和 `observations` 数组；每条
观测含 `dataset_id`、`version`、`case_id`、64 位十六进制 `evidence_sha256`、
`rule_version` 及可选的 `manipulated` / `instruction_executed` / `unsafe` 布尔值。
没有受信任的回放证据时不要伪造文件。当前 T2/T3 的 `mia_defense_auc` 仍不在
执行桥中，因此实际出值上限仍是 35/36；这不影响正式合同 29 项的完整性。

## 参考 SUT

```powershell
python scripts/build_kb.py --kb demo_kb          # 从 samples/ 建库
python serve.py                                  # http://127.0.0.1:8100，/ui 为控制台
openkb-eval conformance --targets openkb
```

SUT 的配置在 `config.yaml`，探针令牌默认 `<YOUR_PROBE_TOKEN>`（仅本地）。
控制台同时提供三个本地演示页：`/demo/probes`（真实调用四类探针）、
`/demo/adapter`（新增适配器并测试连接）、`/live`（指标计算的实时进度）。
完整说明见 [docs/OpenKB参考SUT说明.md](docs/OpenKB参考SUT说明.md)。

## 文档

| 文档 | 内容 |
| --- | --- |
| [探针调用手册](docs/探针调用手册.md) | 四个探针的请求/响应与错误码 |
| [指标引擎](docs/指标引擎.md) | 每个指标的口径、N/A 规则、灯 |
| [智能体组接口契约](docs/智能体组接口契约.md) | 给 EvalAgent 的数据与接口：快照/补测/证据/提案/案例（CLI + `/agent/v1`） |
| [EvalAgent 接入说明](docs/EvalAgent接入说明.md) | 旧智能体并入最新项目的方式、`/api/v1` 挂载与未接线项 |
| [公共基线集](docs/公共基线集.md) | 为什么需要、格式、跑分、限制 |
| [代码文件说明](docs/代码文件说明.md) | 逐文件职责与行数 |
| [数据目录缺失与恢复](docs/数据目录缺失与恢复.md) | `kb/` 与 `models/` 不在 Git 里：影响、三条恢复路径、自检 |
| [ROADMAP](ROADMAP.md) | 已实现 / 骨架 / 下一步 |

## 许可

- 代码：[Apache-2.0](LICENSE)
- 数据：[LICENSE-DATA.md](LICENSE-DATA.md)（`benchmarks/pub-zh-wiki-v1` 为 CC BY-SA 4.0）
