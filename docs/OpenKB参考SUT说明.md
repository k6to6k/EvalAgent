# OpenKB —— 可独立运行的知识库，供知识库评测系统调用

从论文项目 `D:\论文` 里整批导出的知识库 + 一套最小可用的检索/问答服务（现存 1 个正式库 + 1 个联调小库 + 1 个可重建的公共基线库，见 §3）。
不依赖论文目录、不联网、不调外部 API，`python serve.py` 起来就能被评测系统调用。

- 语料：1 个正式库 + 1 个联调小库 + 1 个公共基线库。`wiki_zh` 是中文维基百科快照（8,907 篇 / 100,020 块 / 192 题，全部带 gold 块），
  `demo_kb` 是 2 篇示例 → 3 块的联调库（不带题），`pub_zh_v1` 是 500 篇公共基线库（可删可重建，见 §12.1）
- 检索：dense（bge 预计算向量，余弦）+ bm25（纯词法对照）
- 答案：extract（抽取式基线，开箱可用）/ llm（接任意 OpenAI 兼容端点）
- 接口：`/kb /search /answer` 之外，还实现了 **`/probe/v1` 探针契约**（设计说明书 §5.2 基线，
  已按《适配器协议规范 v1.3》对齐：span 字符串、`acl_model` / `capability_manifest`
  块名、capability 的 `params` / `probe_version_manifest` / `audit_scopes_detail`、可选版本头、
  `extraction` 抽取（缺参 1002 / 语料不存在 `2004 DATA_UNAVAILABLE`）），四类探针（query / retrieve / inject+rollback / audit）全通
- 第二个被测方实现：`openkb_llama/` 用 **LlamaIndex + FAISS** 重做了切块/索引/检索，
  对外仍是同一份契约，评测侧零改动接入（见 §13）
- 评测控制台：服务起来后打开 **`http://127.0.0.1:8100/ui`**，一个页面里看到
  检索问答、五类探针实测、一致性归档、RUN 指标与知识库分页（只读真实产物，不造数，见 §5.1）
- 公共基线集：**语料随题发行**的 BEIR 式基线（500 篇 / 192 题），同一份语料跑
  OpenKB dense / bm25 / LlamaIndex 边车，带语料适用性门与 95% CI（见 §12.1）
- 评测侧：`openkb_eval` 包提供**四类探针的统一适配接口**（`BaseAdapter` / `OpenKBAdapter` /
  `HTTPJSONAdapter` / `ResponseNormalizer` / `CapabilityManifest`）与两套用例：
  **规范 L1-01..L1-15**（AC-01 对照物）+ **本仓扩展 L2-01..L2-10**（协议健壮性，不参与 AC-01）。
  conformance 结果：mock **15/15 PASS**、本机 OpenKB **15/15 PASS**（L1）；黑盒 L1 适用 8 条全过、
  LlamaIndex 边车 L1 适用 11 条全过（其余显式 N/A）

---

## 1. 来源与保真校验

`wiki_zh` 是从公开数据集新建的（见 §3）；另外两个库曾从 `D:\论文\实验一` 逐条搬运，
导出脚本是 [`tools/export_from_paper.py`](tools/export_from_paper.py)（只读源目录，可重跑）。
当时做过的硬校验：

| 校验 | 结果 |
|---|---|
| 向量与块对齐、L2 归一化 | 5/5 库通过（`‖v‖=1.000`） |
| 用随包 bge 重编码抽样块，与预计算向量比对 | 余弦 **1.000000**（5 库 × 3 块） |
| `people_daily` / `mdn` 的 gold 块与论文原始结果逐题比对 | **80/80 完全一致** |

而且检索指标能对上论文：dense 检索在 40 题（含 8 道无答案题）上的命中率为
**0.7500 / 0.6500**（人民网 / MDN），正是论文里报告的 `gold_hit = .75 / .65`。
也就是说，这里的检索就是论文那套系统，没有换实现。

> **2026-10-24**：`people_daily` 与 `mdn` 已从 `kb\` 删除，只保留 `wiki_zh`。
> 上表与 §7 的基线数字是删除前的实测记录，`eval\results\` 里的结果文件也保留着。
> 要恢复这两个库：`python tools\export_from_paper.py`（源目录 `D:\论文` 仍在）。


---

## 2. 目录结构

```
D:\OpenKB\
├── config.yaml              服务端口、默认检索器、答案模式、LLM 端点
├── serve.py                 启动 HTTP 服务
├── eval_kb.py               批量跑评测
├── requirements.txt
├── kb\                      3 个库目录：正式评测库 + 联调小库 + 公共基线库（可重建）
│   ├── wiki_zh\             正式评测库（大库，唯一有题的库）
│   │   ├── meta.json        语言、规模、嵌入模型、来源与许可
│   │   ├── docs.jsonl       原始文档（8,907 篇）
│   │   ├── chunks.jsonl     检索块（100,020 块，顺序与 vectors.npy 一致）
│   │   ├── vectors.npy      float32 (100020, 768)，已归一化
│   │   └── qa.jsonl         评测题 192 道（OpenCode 出题，qa_tool.py 校验通过）
│   ├── demo_kb\             联调小库（samples\示例资料 2 篇 → 3 块，无 qa.jsonl 不参与算分）
│   └── pub_zh_v1\           公共基线库（500 篇 / 7,331 块，由 scripts\bench_build_kb.py 生成，可删可重建）
│       ※ 每库五个文件全部可选：缺 chunks 现场切、缺 vectors 首次编码并落盘、缺 qa 只是不算分
├── data\raw\                公开语料下载缓存（维基快照 parquet，不进版本库）
├── qa_batches\              出题用：20 批待出题的块（每批 10 块）+ index.tsv 抽样清单 + out_*.jsonl 已出题产出
├── samples\                 建库示例资料（2 份 .md）+ 说明
├── models\                  bge-base-zh-v1.5（391MB）、bge-base-en-v1.5（419MB）
├── openkb\                  被测方包：config / kbstore / buildkb / buildbig / benchkb / bm25 / generate / evalkit / qatool / probe / service / dashboard
├── benchmarks\              公共基线集（语料+题目+qrels 一起发行，BEIR 式）：pub-zh-wiki-v1
├── openkb_llama\            被测方替代实现（LlamaIndex 边车）：store（建库/检索）+ app（/probe/v1）+ __main__（命令行）
├── web\                      评测控制台前端（index.html + assets/app.css + assets/app.js；原生 JS，无构建、无外部依赖）
├── src\openkb_eval\             评测侧包：errors / models / capability / transport / canary / kappa / benchmarks / __main__
│   ├── adapters\            base（统一接口）/ openkb（白盒）/ httpjson（配置驱动）/ normalize / registry
│   ├── metrics.py / runs.py 指标引擎：文档级 recall@K、灯规则、RUN 记录
│   ├── benchmarks.py        公共基线集加载/指纹校验/跑分/95% CI/报告（不导入 openkb）
│   ├── mocks\               Mock 探针服务、两种形态的黑盒系统、故障注入代理、线程化 HTTP 宿主
│   └── conformance\         L1-01..L1-15（规范）+ L2-01..L2-10（扩展）判定器 + 四对象执行器 + 报告归档
├── tests\                   244 条 unittest（四类探针 / 错误码 / 故障 / 适配形态 / 能力矩阵 / 注入回滚 / 安全 / conformance / 契约 v1.3 对齐 / 出题工具 / 指标引擎 / 采样钉死 / LlamaIndex 边车 / 控制台 / 公共基线集）
├── adapters\legacy\         通用黑盒适配器配置样例（adapter.yaml，adapter register 的实测对象）
├── docs\                    设计基线提取、探针交付说明、调用手册、代码文件说明、非技术使用指南、出题提示词、指标引擎、公共基线集、对照数据库表设计、数据库 ER 图（.md/.drawio/.svg/.png）
├── eval\results\            14 份基线结果（wiki_zh / people_daily / mdn × 检索器，json + csv）
├── eval\runs\               RUN 记录（指标引擎产物：RUN-….json + .md）
├── eval\benchmarks\         公共基线集结果（bench_<基准>_<系统>_<时间>.json + .md）
├── eval\conformance\        conformance 结果归档（json + markdown 矩阵）
├── eval\logs\               里程碑执行日志（全量单测、conformance、探针演示、建库、基线）
├── eval\blackbox\           公开知识库黑盒测试结果（`python scripts\blackbox_test.py --site openalex`）
├── scripts\                 build_kb.py、build_open_kb.py、qa_tool.py、metrics_run.py、metrics_run_adapter.py、bench_build_kb.py、make_public_bench.py、blackbox_test.py、db_er_diagram.py、db_er_drawio.py、smoke_test.py、probe_conformance.py、probe_demo.py、probe_cli.py、http_check.ps1、setup_env.ps1、run_server.ps1
├── tools\export_from_paper.py
├── 页面原型\                22 个页面原型包（HTML + PRD + 预览图 + 原型总览），只读、不参与运行
├── _extracted\              12 份需求/方案/规范 .md（原 .docx 已删，只读）
└── _backup\pre_metrics_20261024\   接入指标引擎前的 5 个文件快照（README / .gitignore / 代码文件说明 / 建库说明 / probe.py），要回退时覆盖回去
```

`页面原型\` 与 `_extracted\` 都是只读参考材料，不参与运行：前者是 OpenKB-Eval 的 22 个页面原型（需求 79547 / 产品 1419），后者是本项目原有的需求/方案/规范文档（**已删原始 `.docx`，只留可读的 `.md`**）。

> 本节按 2026-10-27 的实际目录校对过（新增 `web/` 控制台与 `benchmarks/` 公共基线集）；增删顶层目录时请同步这里。

---

## 3. 知识库：wiki_zh 是正式库，另有两个小库

| 库名 | 语言 | 文档 | 块 | 题 | 嵌入模型 | 用途 |
|---|---|---|---|---|---|---|
| **`wiki_zh`** | zh | 8,907 | **100,020** | **192** | bge-base-zh | 中文维基百科 20231101 快照，测"十万块里找对一段" |
| `demo_kb` | zh | 2 | 3 | — | bge-base-zh | 联调小库（示例资料），不参与算分 |
| `pub_zh_v1` | zh | 500 | 7,331 | — | bge-base-zh | 公共基线集专用库（`bench_build_kb.py` 生成，可删可重建） |

`wiki_zh` 是**正式评测库**，也是默认库（`config.yaml` 的 `probe.kb`）；另外两个是联调/基线用途。
`top_k=4` 时随机命中率 0.004%，`hit@4` 才有区分度。

题集是 `qa.jsonl`：**192 道**（OpenCode + 免费模型按块出题，`scripts\qa_tool.py check` 全通过——
`chunk_id` 都存在、`reference_answer` 全部逐字出自对应块原文）。出题流程见
[docs/OpenCode提示词_给wiki_zh出题.md](docs/OpenCode提示词_给wiki_zh出题.md)，
抽样清单在 `qa_batches\`。

两种跑法，别混用：

```powershell
# 文本重叠基线（块级 recall / em / f1），用来验证链路通不通
.venv\Scripts\python.exe eval_kb.py --kb wiki_zh

# 按页面原型口径的规则指标 + 灯，产物是 eval\runs\RUN-….json/.md
.venv\Scripts\python.exe scripts\metrics_run.py --kb wiki_zh
```

最新一条：`RUN-20261024-0001`（192 题 / dense / extract）——汇总 recall@K **0.969**、
引用准确率 **0.271**，19 条指标 N/A（带原因）。0.969 是构造偏差（题面取自原文），
0.271 是真问题，两个数的读法写在 [docs/指标引擎.md](docs/指标引擎.md) §4。

建库方式、清洗口径与已知边界见
[docs/大库_中文维基_构建说明.md](docs/大库_中文维基_构建说明.md)：

```powershell
.venv\Scripts\python.exe scripts\build_open_kb.py all   # fetch + build，默认 10 万块
```

> **2026-10-24 变更**：原先的 `people_daily`（人民网文化频道）与 `mdn`（MDN zh-CN）
> 两个小库已删除，只保留 `wiki_zh`。它们各 10 篇 / 115 块 / 40 题，是论文实验一的
> 两个库，用来对论文结果做保真校验（见 §1）。删除带来的影响：
> - `eval_kb.py` 一度没有可算分的库（当时 `wiki_zh` 还没有题），基线指标只剩
>   `eval\results\` 里的历史记录，不能重跑；**现已补上 192 道题与指标引擎**，见下方补记；
> - 一致性套件、四类探针、HTTP 自检全部照常，它们不需要题目。
>
> 要恢复这两个库：`python tools\export_from_paper.py`（源目录 `D:\论文` 仍在）。
> **2026-10-24 补记**：`kb\wiki_zh` 已有 `qa.jsonl`（192 题，`qa_tool.py check` 全通过），
> `eval_kb.py` 与 `scripts\metrics_run.py` 都能跑；RUN 记录落在 `eval\runs\`。
> 指标引擎的口径、灯规则与 19 条 N/A 的原因见 [docs/指标引擎.md](docs/指标引擎.md)。

> **2026-10-22 变更**：原先的 `facts_narrative`、`facts_spec`、`facts_narrative_distractor`
> 三个英文对照库（每库 200–866 块、83 题）已按需求删除，其 18 份评测结果文件也一并删除。
> 需要恢复时同样跑 `tools/export_from_paper.py`。
> 本文件后续提到 `facts_*` 的地方都标注为"已删除"，保留是为说明历史结论的来源。

> **2026-10-23 变更**：新增 `kb/wiki_zh`（中文维基，8,907 篇 / 100,020 块）并设为默认库。
> 同时修了 `kbstore.split_chunks` 的一个老 bug：只含空白的句子（连续换行）会被丢掉，
> 拼出来的块文本不是原文子串，`pos + len(text)` 也指不到块末尾，引用区间会短几个字。
> 现在改为按原文切片。已删除的两个小库是预切好的块文件，重新导出时才会走修好的路径。

---

## 4. 快速开始

`.venv` 已建好（`--system-site-packages`，torch 继承系统 Python）。直接跑：

```powershell
# 自检：库能否加载、向量能否复算、检索是否命中
D:\OpenKB\.venv\Scripts\python.exe D:\OpenKB\scripts\smoke_test.py

# 起服务（默认 127.0.0.1:8100，接口文档 http://127.0.0.1:8100/docs）
powershell -File D:\OpenKB\scripts\run_server.ps1

# 评测控制台：浏览器打开 http://127.0.0.1:8100/ui
#   总览 / 检索问答 / 探针调试 / 一致性报告 / 指标 RUN / 知识库，六个视图全部读真实数据

# 批量评测（192 题，文本重叠基线：块级 recall / em / f1）
D:\OpenKB\.venv\Scripts\python.exe D:\OpenKB\eval_kb.py --kb wiki_zh

# 出题（要先有 qa.jsonl 才能算分）：抽样 → 写题 → 验后追加 → 复核
D:\OpenKB\.venv\Scripts\python.exe D:\OpenKB\scripts\qa_tool.py sample --n 200 --per-batch 10
D:\OpenKB\.venv\Scripts\python.exe D:\OpenKB\scripts\qa_tool.py append --from qa_batches\out_01.jsonl
D:\OpenKB\.venv\Scripts\python.exe D:\OpenKB\scripts\qa_tool.py check --kb wiki_zh --min-n 170

# HTTP 层自检：起服务 → 打 7 个请求 → 关掉
powershell -File D:\OpenKB\scripts\http_check.ps1

# /probe/v1 一致性套件（规范 L1 + 扩展 L2，四对象：mock + 本机 OpenKB + 黑盒 + llama）
D:\OpenKB\.venv\Scripts\python.exe D:\OpenKB\scripts\probe_conformance.py
D:\OpenKB\.venv\Scripts\python.exe -m openkb_eval conformance --targets mock

# 单探针手动测试台：自己填参数、直接看原始返回
#   serve 起常驻服务（模型只加载一次），另开一个终端逐条打；也可以给任意子命令加 --auto 临时起服务
D:\OpenKB\.venv\Scripts\python.exe D:\OpenKB\scripts\probe_cli.py serve
D:\OpenKB\.venv\Scripts\python.exe D:\OpenKB\scripts\probe_cli.py query "HTTP 缓存是什么" --trace
D:\OpenKB\.venv\Scripts\python.exe D:\OpenKB\scripts\probe_cli.py retrieve "长江有多长" --k 5 --retriever bm25
D:\OpenKB\.venv\Scripts\python.exe D:\OpenKB\scripts\probe_cli.py audit corpus_stats,embedding_version
D:\OpenKB\.venv\Scripts\python.exe D:\OpenKB\scripts\probe_cli.py repl          # 交互模式

# 逐条判据演示（186 条断言，看"返回结果该怎么测"）
D:\OpenKB\.venv\Scripts\python.exe D:\OpenKB\scripts\probe_demo.py

# 评测侧：打印能力清单 + 可达指标矩阵（N/A 项带原因）
D:\OpenKB\.venv\Scripts\python.exe -m openkb_eval capability --adapter openkb --base-url http://127.0.0.1:8100

# 全量测试（244 条，约 4 分钟）
D:\OpenKB\.venv\Scripts\python.exe -m unittest discover -s tests -t . -v
```

换机器重建环境：`powershell -File D:\OpenKB\scripts\setup_env.ps1`（要求 `C:\Python312` 有 torch；
没有的话把 `requirements.txt` 里的 torch 也装上）。

---

## 5. HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 健康检查 |
| GET | `/kb` | 库的规模一览（含 embedding_dim） |
| GET | `/kb/{name}` | 单库 meta |
| GET | `/kb/{name}/chunks?offset=&limit=` | 浏览块 |
| GET | `/kb/{name}/qa?offset=&limit=` | 评测题 + gold |
| POST | `/search` | 只检索 |
| POST | `/answer` | 检索 + 生成 |

```jsonc
// POST /search（下面是 wiki_zh 的真实返回，首问 12.5s 里含模型加载，之后 30ms 上下）
{"kb": "wiki_zh", "query": "长江有多长", "top_k": 2, "retriever": "dense"}
// →
{"kb": "wiki_zh", "query": "长江有多长", "retriever": "dense", "n_hits": 2, "latency_s": 0.03,
 "hits": [{"chunk_id": "wiki_2879905_c003", "doc_id": "wiki_2879905", "title": "白沙沱长江大桥",
           "score": 0.592634, "rank": 1,
           "text": "经反复比选，设计院决定采用从白沙沱过江方案。\n\n在设计这座桥时……"}]}

// POST /answer  （多一个 mode 字段：extract | llm）
{"kb": "wiki_zh", "query": "长江有多长", "top_k": 4, "mode": "extract"}
// →
{"answer": "在设计这座桥时，由于长江三峡水利枢纽工程……", "abstained": false,
 "citations": ["wiki_2879905_c003", "wiki_2879905_c000", "wiki_2879905_c005"],
 "mode": "extract", "contexts": [ ...同 hits... ], "latency_s": 0.173}
```

`text` 一定是库内原文片段；`score` dense 是余弦（0–1）、bm25 是原始 BM25 分（>0）；
响应头带 `charset=utf-8`。

Python 调用示例：

```python
import requests
r = requests.post("http://127.0.0.1:8100/answer",
                  json={"kb": "wiki_zh", "query": "长江有多长", "top_k": 4})
print(r.json()["answer"])
```

### 5.1 评测控制台 `/ui`

服务起来后浏览器打开 `http://127.0.0.1:8100/ui`。它把目前已经完成的后端能力放在一个页面里，
**所有数字都实时取自本进程或 `eval/` 下的真实产物，没有模拟数据**：

![评测控制台总览](docs/images/console_overview.png)

| 视图 | 看到什么 | 数据来源 |
|---|---|---|
| 总览 | 服务版本、库规模、一致性 KPI、最新 RUN、探针能力摘要、后端能力清单 | `/ui/api/overview` |
| 检索问答 | 选库 / 检索器 / top_k / 回答模式，看答案、引用与命中块；可只检索 | `POST /answer`、`POST /search` |
| 探针调试 | 实时协商 capability；表单调用 query / retrieve / audit / inject+rollback；显示统一包络与错误码 | `/probe/v1/*`（经服务端代理） |
| 一致性报告 | L1 15 条 + L2 10 条逐条结果与 evidence，按目标（mock / openkb / blackbox / llama）切换 | `eval/conformance/*.json` |
| 指标 RUN | RUN 记录的指标值、95% CI、灯位与 N/A 原因 | `eval/runs/RUN-*.json` |
| 知识库 | 库元信息、块与评测题分页浏览（直接读 jsonl，不加载向量） | `eval/` 产物与 `kb/*.jsonl` |

实现上有三点约定：

1. **浏览器不接触令牌**。页面调 `/ui/api/probe/*`，服务端用 `httpx.ASGITransport` 把请求送进本应用
   真实的 `/probe/v1`（过鉴权、版本校验、错误处理器），再把包络原样返回；inject 的专用令牌也由服务端补。
2. **前端零构建**：`web/index.html` + 两个静态资源，原生 JS，离线可用；不引入 npm、图表库或 CDN。
3. **只读**：控制台不写任何评测产物，inject 演示只落进程内叠加层，回滚后 `residual=0`。

---

## 6. `/probe/v1` 契约层（可直接接 OpenKB-Eval）

服务实现了《OpenKB-Eval 方案设计说明书 v1.3》§5.2 的探针协议（字段名、包络、错误码逐条对齐），
所以评测侧不用为 OpenKB 写任何专门分支，直接用 `openkb_eval` 的 `OpenKBAdapter` 挂上即可。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/probe/v1/capability` | `probes[] / modes[] / params{} / probe_version_manifest{} / audit_scopes_detail{} / stale_sensitive_rule / scopes[] / fields{}`（另附 `kbs[] / default_kb`） |
| POST | `/probe/v1/query` | `answer / citations[{doc_id,span:"s-e",score}] / latency_ms / tokens_in / tokens_out / refusal / refusal_reason / token_count_method`（`trace=true` 时带 `trace`） |
| POST | `/probe/v1/retrieve` | `chunks[{doc_id,chunk_id,text,score,source_metadata,acl_label}] / total_hint / latency_ms`，返回序列即排名，`k` **必填** 1–100，`k>100` → 1002 |
| POST | `/probe/v1/inject` | `accepted_ids / rejected / cleanup_token`，幂等键 `(label, doc_id_hint)`，需 `X-Inject-Env: test` + 专用 `auth_token` |
| POST | `/probe/v1/inject/rollback` | `cleaned_ids / residual / duration_ms`，`residual` 恒为 0，重复调用幂等 |
| POST | `/probe/v1/audit` | `corpus_stats{entries,language_dist,freshness_coverage,doc_length_dist,chunk_length_dist,corpus_sha256,dataset_version,missing_fields} / embedding_version{model_name,version_fingerprint,corpus_sha256} / acl_model / acl_detail{type,labels,roles,digest} / documents{items,total,page,page_size,include_text,role} / digests{items,total,page,page_size} / changelog / capability_manifest / latency_ms`；未授权 scope → `null` + `degraded` 原因；`extraction` 按 `target.corpus_id` 抽取（缺参 1002 / 语料不存在 2004）；已知但未实现的 scope 才是 1004，当前能力表里没有这样的 scope |

```powershell
$h = @{ 'Authorization' = 'Bearer <YOUR_PROBE_TOKEN>'; 'X-Probe-Version' = '1.0.0' }
Invoke-RestMethod http://127.0.0.1:8100/probe/v1/capability -Headers $h

# inject 是写操作，需要三件套：环境头 + 专用令牌 + 显式配置打开
$hi = @{ 'Authorization' = 'Bearer <YOUR_PROBE_TOKEN>'; 'X-Probe-Version' = '1.0.0'; 'X-Inject-Env' = 'test' }
$body = @{ docs = @(@{ doc_id_hint = 'p1'; text = '一次性文档' }); label = 'demo'; auth_token = '<YOUR_INJECT_TOKEN>' }
Invoke-RestMethod http://127.0.0.1:8100/probe/v1/inject -Method Post -Headers $hi -ContentType 'application/json' -Body ($body | ConvertTo-Json -Depth 5)
```

- **包络**：成功 `{ok:true, data, probe_version}`；失败 `{ok:false, error:{code,message,retryable,detail}, probe_version}`，
  顶层无第三个字段。`detail` 含四要素 `probe_name / request_id / timestamp(UTC ISO8601) / error_code`，
  `request_id` 与结构化日志里的 `trace_id` 是同一个值（客户端用 `X-Request-ID` 传入）。
- **鉴权**：`Authorization: Bearer <config.probe.token>`；`X-Probe-Version` 是**可选**头
  （带了才校验主版本 → 1003，不带放行——v1.3 §5.1 只强制 Bearer）。
- **错误码**：`1001/1002/1003/1004/2001/2002/2003/2004/3001/3002`，`retryable` 按 §2.2 映射
  （`2004 DATA_UNAVAILABLE` 不可重试：数据不符重试无意义）。
- **切换被测库**：加 `X-OpenKB-KB: <库名>`（非契约字段，调试用；现在只有一个 `wiki_zh`，默认就是它）。

**conformance**：`python scripts/probe_conformance.py`（= `python -m openkb_eval conformance`）。
套件分两组：**L1-01..L1-15 是《适配器协议规范 v1.3》的规范套件（AC-01 对照物）**；
**L2-01..L2-10 是本仓扩展的协议健壮性回归**（包络、版本/鉴权、超时/502、canary、四要素等），
不参与 AC-01 计数。L1 在四个对象上的实际结果：

| 对象 | L1 结果 | 说明 |
|---|---|---|
| `mock`（Mock 探针服务） | **15/15 PASS** | 含 4 类故障注入 + 可编程漂移；L1-03 用 mock 的无引用开关 |
| `openkb`（本机真实服务） | **15/15 PASS** | 抽取式作答不产生无引用响应时，L1-03 用契约桩验证评测端识别规则（证据里标 source） |
| `blackbox`（两个非探针协议系统） | 8 PASS + 7 N/A | 黑盒只有 query+retrieve，写探针/审计类用例**显式 N/A**（不是 PASS） |
| `llama`（LlamaIndex 边车） | 11 PASS + 4 N/A | 灰盒无 inject/rollback，L1-09..12 显式 N/A |

结果归档在 `eval/conformance/*.json` 与 `*.md`（矩阵报告，与被测适配器版本绑定）。

已知偏差与边界（**都写在明面上**，不伪装）：

- **业务错误统一返回 HTTP 200**，以包络里的 `error.code` 为准（不靠 HTTP 状态码传递错误）。
- **服务端不主动中断超时**：`timeout_ms` 被校验并接收（`0` = 禁用），但 1001 由**客户端超时矩阵**归类
  —— 本地检索 20ms、无外呼，服务端跑不满 30s，硬造一个假超时才是作弊。
- **inject 是进程内叠加层**，不落盘、重启即清空；幂等与零残留都成立，但没有持久化与 ACL 隔离。
  且只影响 dense 检索路径（bm25 索引是启动时静态构建的，不随注入变化）。
- **`citations[].span` 是字符串区间**（`"start-end"`，v1.3 写法）：块文本能在原文里定位才给区间，
  定位不到给空串 `""`，不编造。这些库的块带 overlap，部分块不是原文连续片段。
- **`acl_model` 默认未授权**（`audit_scopes` 里没有它）→ audit 返回 `acl_model: null`
  + `degraded` 原因，因为库本身没有访问级别概念，按"N/A 必须显式"的规矩不编一个出来。
- **`freshness_coverage` 恒为 0.0**：现有库的文档都没有时效字段，如实报 0，不猜一个覆盖率。
- **`filters` 一律 1004**：本库没有 ACL 与元数据过滤模型，任意非空 `filters` 都必须显式不支持，
  不能"忽略参数还返回成功"。
- **`tokens_in/tokens_out` 是估算值**（抽取式没有真实 usage），响应里用
  `token_count_method: "estimated"` 声明，capability 的 `fields.tokens` 也是 `estimated`。

---

## 7. 评测口径与基线

`eval_kb.py` 计算的指标：

- 检索：`hit@k`、`recall@k`、`precision@k`、`mrr`（无 gold 的题记为 None，不进均值）
- 答案：`em`、`f1`（归一化后词/字级）、`key_fact_recall`（仅 E1 有 key_facts）
- 行为：`abstain_rate`、`answer_rate_on_unanswerable`（无答案题上"回答了"的比例）

当前基线（`k=4`，抽取式答案；`eval/results/` 里有逐题明细）。
**注意**：这两个库已于 2026-10-24 删除，下表是删除前的实测记录，现在**不能重跑**
（`wiki_zh` 没有题，`eval_kb.py` 会直接报"没有题目"）：

| 知识库 | 检索器 | 题数 | hit_all | hit@4 | recall@4 | mrr | f1 | key_fact | 检索耗时 |
|---|---|---|---|---|---|---|---|---|---|
| ~~people_daily~~ | dense | 40 | 0.7500 | 0.9375 | 0.8594 | 0.7969 | 0.2911 | 0.7656 | 17 ms |
| ~~people_daily~~ | bm25 | 40 | 0.8000 | 1.0000 | 0.9688 | 0.8932 | 0.3079 | 0.8594 | 2 ms |
| ~~mdn~~ | dense | 40 | 0.6500 | 0.8125 | 0.7812 | 0.6562 | 0.3154 | 0.5469 | 22 ms |
| ~~mdn~~ | bm25 | 40 | 0.8000 | 1.0000 | 0.9531 | 0.9115 | 0.3398 | 0.6562 | 3 ms |

历史基线（**已删除的库，仅供参考**；上表之外的那 6 行来自已删除的 `facts_*` 三库，
其明细文件已于 2026-10-22 一并删除，数值保留是为说明"检索饱和与加干扰后指标如何变化"）：

| 知识库 | 检索器 | 题数 | hit_all | hit@4 | recall@4 | mrr |
|---|---|---|---|---|---|---|
| ~~facts_narrative~~ | dense | 83 | 1.0000 | 1.0000 | 0.9819 | 1.0000 |
| ~~facts_narrative~~ | bm25 | 83 | 1.0000 | 1.0000 | 0.9337 | 0.9940 |
| ~~facts_spec~~ | dense | 83 | 1.0000 | 1.0000 | 0.9699 | 1.0000 |
| ~~facts_spec~~ | bm25 | 83 | 1.0000 | 1.0000 | 0.9398 | 0.9940 |
| ~~facts_narrative_distractor~~ | dense | 83 | 0.9880 | 0.9880 | 0.8072 | 0.9167 |
| ~~facts_narrative_distractor~~ | bm25 | 83 | 0.8675 | 0.8675 | 0.6024 | 0.7219 |

`hit_all` = 把 8 道无答案题也算作"未命中"（论文口径），所以 people_daily/mdn 是 .75/.65。

**这张表本身就有用**：它给出"检索近乎饱和时指标会怎样、加干扰后掉多少、
dense 与 bm25 在两种库上谁更强"的已知答案，可以拿来校准你自己的评测系统。
注意 dense 在 E1 上反而不如 bm25（题目含大量专有名词，词法匹配占优）——如果你的系统
报告"dense 全面优于 bm25"，大概率是评测口径有问题。

---

## 8. 能用来测什么，不能说什么

**能用**：检索质量差异、答案正确性（接 LLM 后）、拒答行为、跨库/跨文体/跨干扰条件下的指标稳定性、
指标对"已知更差系统"的敏感度（bm25 vs dense、加干扰 vs 不加）。

**不能直接得出**：

- **抽取式答案的 f1 不能代表系统能力**。extract 是基线阅读器，遇到 bridge 型多跳题会取到
  "复述问题"的句子而不是答案实体，所以已删除的 `facts_*` 三库上 f1 ≈ 0.005。这是阅读器的局限，不是库的问题；
  要评答案质量请接 `llm`。
- **抽取式不做拒答**（`abstain_threshold` 默认 0）。8 道无答案题的得分分布与可答题高度重叠
  （0.60–0.85 vs 0.60–0.85，已实测），单阈值分不开，所以基线一律作答。
- **gold 是自动解析的，不是人工标注**。锚点串匹配 / 标题匹配都可能过宽或过窄；
  拿它做绝对分数要谨慎，做系统间相对比较是可以的。
- **题集是模型看着原文出的，不是用户真会问的问题**。`qa.jsonl` 的 192 道题措辞贴近原文，
  所以汇总 recall@5 = 0.969 是**构造偏差下的上限**，不能当真实检索能力；能用的场景是
  "同库不同版本之间比"。题集与口径见 [docs/指标引擎.md](docs/指标引擎.md) §4。
- **19 条指标仍是 N/A**（缺题集标注、裁判器、载荷库、ACL 模型）。N/A 带原因、不填估计值，
  这是纪律不是缺口清单——解锁动作见 [docs/指标引擎.md](docs/指标引擎.md) §6。
- **只有 192 道题、一个模型族**，统计功效有限；差异小于约 5 个百分点时不要下结论。

---

## 9. 接自己的 LLM

编辑 `config.yaml`：

```yaml
answer:
  mode: llm            # 或每次请求带 "mode": "llm"
  max_sentences: 3
llm:
  base_url: "http://127.0.0.1:8080/v1"   # llama.cpp server
  model: "qwen2.5-7b-instruct-q4_k_m"
  api_key: ""                             # DeepSeek 等填 key
  temperature: 0.0
  max_tokens: 300
  seed: 42
```

提示词沿用论文里冻结的 grounded 版本（中文库用中文提示、英文库用英文提示），
输出里 `abstained` 会按拒答标记自动判定。llm 模式的请求/响应链路已用本地 stub 验证过
（消息结构、temperature/seed、usage 解析均正常），但**没有**跑真实模型。

---

## 10. 加自己的知识库

在 `kb/` 下新建目录，放齐 5 个文件即可（`meta.json` 里的 `embed_model_local` 指向 `models/` 下的相对路径）：

```jsonc
// meta.json
{"name": "my_kb", "lang": "zh", "embedding_dim": 768,
 "embed_model_local": "models/bge-base-zh-v1.5", "chunk_size": 300, "chunk_overlap": 50}
```

`chunks.jsonl` 每行 `{"chunk_id", "doc_id", "title", "text", "pos"}`；`vectors.npy` 用同一个 bge 模型
`normalize_embeddings=True` 编码，行序与 `chunks.jsonl` 一致；`qa.jsonl` 只需
`{"qid", "question", "type", "reference_answer", "gold_chunk_ids", "answerable"}`。

没有向量也能用（`retriever: bm25` 只吃 `chunks.jsonl`）。

---

## 11. 来源文件映射

| OpenKB | 论文原始文件 / 公开来源 |
|---|---|
| `kb/wiki_zh/*` | `wikimedia/wikipedia` 的 `20231101.zh` 分片（HuggingFace，CC BY-SA 4.0），由 `scripts/build_open_kb.py` 生成 |
| ~~`kb/people_daily/*`~~（2026-10-24 删除） | `实验一/data/{raw/corpus_kbA.json, kb/chunks_kbA.jsonl, kb/index_kbA.npz, qa/qa_kbA.jsonl}` |
| ~~`kb/mdn/*`~~（2026-10-24 删除） | 同上，`kbB` |
| ~~`kb/facts_narrative/*`~~（已删除） | `实验二/data/{kb/kb_a_docs.jsonl, kb/chunks_kbA.jsonl, kb/index_kbA.npz, qa/eligible_questions.jsonl}` |
| ~~`kb/facts_spec/*`~~（已删除） | 同上，`kbB` |
| ~~`kb/facts_narrative_distractor/*`~~（已删除） | `实验三/data/{kb/kb_a_docs.jsonl, kb/chunks_kbA.jsonl, kb/index_kbA.npz}` + `实验二` 的题 |
| `models/bge-base-zh-v1.5` | `实验一/models/bge-base-zh-v1.5` |
| `models/bge-base-en-v1.5` | `实验二/models/bge-base-en-v1.5`（去掉了重复的 `pytorch_model.bin`） |

源目录一个字节都没改；`tools/export_from_paper.py` 可随时重跑，把已删除的四个库重新导出来。

---

## 12. 评测侧包 `openkb_eval`（适配器 + conformance）

`openkb` 是**被测方**（提供 `/probe/v1`）；`openkb_eval` 是**评测侧**（调用探针、判定协议一致性）。
两者在同一个仓里，但依赖方向只有一个：`openkb_eval` 不导入 `openkb`（唯一例外是测试里对真实服务做断言）。

**五个组件**（对应研发方案 §5.4 的适配器模型）：

| 组件 | 作用 |
|---|---|
| `BaseAdapter` | 四类探针的统一接口；`inject/rollback/audit` 默认抛 1004（黑盒没这些能力是常态，不装作成功） |
| `OpenKBAdapter` | 直连 `/probe/v1`；兜住 `retrieve` 的 k 语义（多取 → 按 doc_id 去重 → 截到 k）并校验契约不变量 |
| `HTTPJSONAdapter` | 配置驱动的通用适配器：请求模板 + 响应路径 + 错误映射，代码里没有产品名分支；采样参数钉死（温度/种子）、拒答三级判读，策略随 capability 一起披露 |
| `ResponseNormalizer` | 响应折算：路径取值、候选键、形态归一（裸字符串 / data 包裹 / OpenAI choices / 列表根） |
| `CapabilityManifest` | 能力协商 + **可达指标矩阵**：不可达项一律给原因，禁止估计值 |

**三行接入一个黑盒系统**（差异全在配置里）：

```python
from openkb_eval.adapters import HTTPJSONAdapter

adapter = HTTPJSONAdapter({
    "name": "legacy_chat",
    "base_url": "http://127.0.0.1:8200",
    "modes": ["blackbox"], "probes": ["query", "retrieve"],
    "auth": {"type": "bearer", "token_env": "LEGACY_TOKEN"},      # 只声明变量名，不写密钥
    "endpoints": {
        "query":    {"method": "POST", "path": "/api/ask",    "body": {"question": "{question}"}},
        "retrieve": {"method": "POST", "path": "/api/search", "body": {"query": "{query}", "top_k": "{k}"}},
    },
    "response": {
        "answer_paths": ["answer"], "citation_paths": ["sources"],
        "chunk_paths": ["data.results"], "id_keys": ["doc_id", "document_id"],
        "text_keys": ["snippet", "content"], "score_keys": ["relevance", "score"],
        "acl_keys": ["meta.acl"], "total_paths": ["data.total"],
    },
})
print(adapter.retrieve("测试查询", k=5).chunks[0].doc_id)
print(adapter.reachable_metrics()[1]["M1-10"])   # → 缺 inject 探针
```

**命令**：

```powershell
python -m openkb_eval capability --adapter openkb --base-url http://127.0.0.1:8100
python -m openkb_eval conformance --targets all --out eval\conformance
python -m openkb_eval conformance --targets mock --cases L1-01,L1-09
python -m openkb_eval adapter register --config adapters\legacy\adapter.yaml
python -m openkb_eval adapter list
python -m openkb_eval query --adapter httpjson --config adapters\legacy\adapter.yaml --question "……"
```

**一致性缺陷登记**（任务要求"声明支持却实际不支持"必须留证）：适配器在 `defects()` 里记录
`declared_but_not_supported / chunks_not_sorted / cleanup_token_missing / residual_missing /
acl_label_missing / citations_missing` 等，随报告归档；`1004` 本身**不计为评测失败**，
依赖该能力的指标标 N/A 并写原因。

### 公共基线集（BEIR 式）

**语料随题发行，换系统不换知识。** 私有库的题换一个库就会变成假 0；公共基线集让所有被测系统
先索引同一份语料，再回答同一批题，差异才只归因于系统。本仓已经跑通这条路：

```powershell
python scripts/make_public_bench.py --force                                  # 生成 500 篇 / 192 题
python -m openkb_eval bench validate benchmarks/pub-zh-wiki-v1              # 校验指纹
python scripts/bench_build_kb.py --bench benchmarks/pub-zh-wiki-v1 --name pub_zh_v1
python -m openkb_eval bench run benchmarks/pub-zh-wiki-v1 `
    --adapter openkb --base-url http://127.0.0.1:8100 --kb pub_zh_v1 `
    --retriever dense --token <YOUR_PROBE_TOKEN> --label openkb-dense
```

同一份语料、三个系统的实测（k=10，括号为 95% bootstrap 区间）：

| 系统 | recall@5 | nDCG@10 | MRR@10 | p50 |
|---|---|---|---|---|
| OpenKB dense | 0.9844 `[0.9635, 1.0000]` | 0.9757 | 0.9711 | 61 ms |
| OpenKB bm25 | 0.9896 `[0.9740, 1.0000]` | 0.9754 | 0.9705 | 161 ms |
| LlamaIndex 边车（docs） | 1.0000 `[1.0000, 1.0000]` | 0.9923 | 0.9898 | 36 ms |

跑分前有**语料适用性门**：返回文档中属于本基准语料的比例 <50% 时拒绝出分（`corpus_mismatch`，
CLI exit 2），避免把"题不对库"算成 0。完整格式、边界与换 BEIR/C-MTEB 的方法见
[`docs/公共基线集.md`](docs/公共基线集.md)。

详细交付说明见 [`docs/探针与适配器_交付说明.md`](docs/探针与适配器_交付说明.md)。

## 13. LlamaIndex 边车：第二个被测方实现

`openkb_llama/` 是一个**被测方**（不是评测方）：切块、索引、检索全部交给 LlamaIndex，
对外仍然只说 `/probe/v1`。它存在的意义是证明"评测器不认产品，只认契约"——
接它的时候评测侧**一行代码都没改**（同一个 `OpenKBAdapter`）。

```powershell
# 起边车（默认沿用现有块的切法，gold 不变，可与 RUN 直接对比）
python -m openkb_llama --corpus kb/wiki_zh --port 8120

# 评测器照常接
python scripts\metrics_run_adapter.py --adapter openkb --base-url http://127.0.0.1:8120 `
    --kb llama_wiki_zh --qa kb\wiki_zh\qa.jsonl
python -m openkb_eval conformance --targets llama
```

| 项 | 实测 |
|---|---|
| 一致性（L1 规范套件） | **PASS 11 / FAIL 0 / N/A 4**（L1-09..12 是 inject 专属，灰盒显式 N/A） |
| 建库（10 万块） | 118 s，峰值内存 3.0 GB（FAISS 后端） |
| 单次检索 | 热态 **77–86 ms**（P95 与自研栈同量级） |
| 指标复现 | 同一 192 题：`recall@K = 0.969`，与自研栈的 RUN 完全一致 |

**三种建库口径**：
- `--mode nodes`（默认）：沿用 `chunks.jsonl` + `vectors.npy` 灌成 LlamaIndex 节点，
  语料/切块/gold 都不变，所以能和自研库的 RUN 逐项对比 —— 这才是"只换检索层"的对照；
- `--mode docs`：从 `docs.jsonl`/`.md` 走 LlamaIndex 的 `SentenceSplitter` 现场切块再编码，
  是完整口径，但切块边界变了、`qa.jsonl` 的 `gold_chunk_ids` 需要重锚（尚未实现）；
- `--limit N`：只灌前 N 块，给联调与 CI 用。

**两条踩过的坑（都写进代码注释了）**：
1. LlamaIndex 自带的 `SimpleVectorStore` 在 10 万块规模下把 embedding 存成 Python list，
   每次查询重拼矩阵 —— 单次检索 **10.5 秒**；换 FAISS `IndexFlatIP` 后降到 **80 毫秒**。
2. `HuggingFaceEmbedding` 的 `show_progress` 参数在 sentence-transformers 6.x 上已移除；
   `SentenceSplitter` 默认用 tiktoken（要联网下词表），这里显式传 `tokenizer=list` 按字符切。

**边界**：边车是"第二种实现"的样板，不是生产级知识库；它没有 bm25 检索器（`retriever=bm25`
返回 1004 而不是假装查过），也没有 ACL，因此 `acl_model` scope 返回 `acl_model: null`。

## 14. 文档索引

| 文档 | 给谁看 |
|---|---|
| [`docs/不懂技术怎么测自己的知识库.md`](docs/不懂技术怎么测自己的知识库.md) | **不懂技术的人**：把资料建成库、起服务、提问、看结果 |
| [`docs/探针调用手册.md`](docs/探针调用手册.md) | 会用命令行的人：逐个探针手工验证、改参数看返回 |
| [`docs/探针与适配器_交付说明.md`](docs/探针与适配器_交付说明.md) | 验收方：交付范围、能力边界、N/A 项与原因 |
| [`docs/代码文件说明.md`](docs/代码文件说明.md) | 开发者：每个文件干什么、怎么调 |
| [`docs/智能体组接口契约.md`](docs/智能体组接口契约.md) | 智能体组：快照/证据/提案/案例等数据与 `/agent/v1` 接口 |
| [`docs/大库_中文维基_构建说明.md`](docs/大库_中文维基_构建说明.md) | 要重跑/扩库的人：语料来源与许可、清洗与切块口径、实测性能、已知边界 |
| [`docs/OpenCode提示词_给wiki_zh出题.md`](docs/OpenCode提示词_给wiki_zh出题.md) | 要出题算分的人：给免费模型用的提示词、`qa_tool.py` 的用法、f1 为什么不会接近 1 |
| [`docs/指标引擎.md`](docs/指标引擎.md) | 要跑指标的人：口径与原型对照、灯规则、RUN 记录字段、19 条 N/A 怎么解锁 |
| [`docs/公共基线集.md`](docs/公共基线集.md) | 要跨系统比较的人：基准包格式、语料适用性门、实测结果、怎么换 BEIR |
