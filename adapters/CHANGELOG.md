# Changelog

格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [Semantic Versioning](https://semver.org/lang/zh-CN/)。

## [Unreleased]

### Added

- `preview.py` 改为**真实后端**入口：直接跑 `openkb/service.py` 的 FastAPI 应用
  （检索 / 问答 / `/probe/v1` / `/ui/api/*` 全部现场计算），缺嵌入模型时自动把
  `retrieval` 与 `probe` 的检索器切到 bm25，页面里同步置灰 dense 选项。
  原快照回放版保留为 `preview_snapshot.py`（离线只读演示）。
- `scripts/upload_to_maiya.py` 新增 `--skip`（按通配符跳过文件），用于只传知识库
  文本、不传 `vectors.npy` 与备份。
- 控制台新增「指标算法」页签：`GET /ui/api/algorithms` 用 `inspect.getsource`
  自省真实计算函数（扩展内核 38 语义 + 原生 no_citation/citation_accuracy +
  探针 p95 + bench 通道 recall/ndcg/mrr/hit/bootstrap_ci），并关联最新 RUN 的
  取值。页面展示的算法与 RUN 实际执行的逐字相同，杜绝"页面公式与实现漂移"。
- 控制台新增「智能体」三个页签：`快照趋势`（SNAP + 单指标趋势）、`根因证据`（R5 归因）、
  `提案案例`（提案审批与归因案例，含 JSON 新建入口）。全部调用 `/agent/v1/*` 真实接口，
  不再只覆盖 bench 与 RUN 两条通道。
- `scripts/metric_change_from_runs.py`：把两条 `metrics_run_extended.py` 的 RUN
  写成 MCH 指标变化记录，覆盖全部 23 个编号（原来 `bench run` 通道只产出 5 个检索指标，
  控制台「指标变化」页因此只有 5 行）。RUN 的 naive 时间戳会补本机时区，
  避免与 UTC 的 changelog 窗口错开 8 小时；同 (op, at) 的事件去重。
- `docs/预览部署说明.md`：子路径托管的坑（内联资源、`_pv` 令牌、bm25 退化）与排障。
- RUN 记录新增 `components`：一个编号下的**全部**语义拆解（38 项），不再只留代表项。
  `M1-06` 现在带 8 项（实体/关系 P·R·F1、schema 符合率），`M3-02` 带 4 项。
  台账仍是"一个编号一行"以便跨 RUN 对比，拆解挂在行下，供看口径细节。
- 控制台「指标 RUN」支持展开子项，行名后标 `原生` / `扩展` 表示取值来源；
  总览与产物列表同时显示"编号数 / 计算项数"。
- 报告 markdown 新增「扩展指标全量（N 个计算项）」附录。
- `openkb/probe.py` 新增 `SCOPE_HANDLERS`：audit 的 scope → 实现函数映射，
  **"某个 scope 实现没实现"从此只有这一处事实源**。`UNIMPLEMENTED_SCOPES`、capability 的
  `audit_scopes_detail[].implemented`、请求期的 1004 判定都由它推导。
- `tests/unit/test_scope_declaration.py`（10 条）：锁死"实现表 ⊎ 未实现集 = 已知枚举"、
  "声明 == 代码事实"、"没有 handler 不许静默返回 null"三条不变量。
- 智能体组（EvalAgent）数据与接口：指标快照 `SNAP-…`、子集派生与 `run subset` 补测、
  R5 归因**证据包**（指标变化 + changelog + 探针错误，不下结论）、
  提案/案例存储与 schema 校验（`PROP-…` / `CASE-…` / `APL-…` / `decisions.jsonl`）、
  R2 水位周报。
- CLI：`snapshot` / `dataset` / `run` / `evolve` / `report` / `agent`；
  HTTP：`/agent/v1/*`（契约清单、Schema、快照、证据、提案、案例、报告），
  可选 `OPENKB_AGENT_TOKEN` Bearer 鉴权。
- 契约文档：[docs/智能体组接口契约.md](docs/智能体组接口契约.md)。
- 说明：感知规则、规划、LLM 归因与提案起草由智能体组负责，评测侧仅提供数据与接口。

### Changed

- `conformance` L1-07：不再写死"`extraction` 未实现"。改为从被测方 capability 的
  `audit_scopes_detail` 推导能力缺口——声明了 `implemented=false` 的必须回 1004；
  目标声明全实现时改用反向断言（已实现的 scope 不得回 1004），不留空过。
  这条修复的是一次真实漂移：`extraction` 实现之后，用例仍按"未实现"去打它，
  拿到 `2004` 判 FAIL，而 mock 仍声明未实现，所以只在真实服务上暴露。
- `audit` 的错误码优先级：能力缺口（1004）先于参数校验（1002）。某个 scope 没实现时，
  调用方不必知道它的入参长什么样，也不该因为"没带 target"被怪成参数错。
- 按《接口表 2026-11-07》对齐探针：rollback 新路径 `/probe/v1/inject/rollback`；
  `source_meta` → `source_metadata`；`chunk_id` 顶层化；返回序列即排名，不再按 score 重排；
  audit 增加 `page`/`page_size`/`target`，`acl_model` 块名；capability 不再加载 KB。
- `QueryResult.detection_signals`；`AuditReport` 增加分页与 target。

### Fixed

- `/ui/api/algorithms` 的函数去重范围错了：跨编号共用计算函数时（M1-01..M1-04
  都用 `compute_recall`），全局去重让 M1-02 起掉进「未映射到计算函数」兜底；
  同编号多语义（M1-06 的 8 项）也没归并上——组件里存的是解析后的全名，
  而比对用的是 mapping 短名。改为编号内去重 + `ref` 短名归并，并补 3 条回归测试。
- 控制台在**第三方 iframe**（IDE 预览面板）里全部 401：平台的进站令牌被 302 换成
  `pv_<id>` cookie（`SameSite=Lax`），iframe 里浏览器不发送，而 `?_pv=` 已从地址栏
  抹掉，页面无从得知令牌。改为服务端从请求 Cookie 头取令牌、渲染进 `window.__PV__`，
  页面垫片再补到同源请求与链接上。顺带加 `/_pvh` 诊断端点（只回键名）。
- 控制台总览把 **mock 固定装置**的能力当成被测服务的契约展示：归档按时间倒序时，
  最后跑的是 `--targets mock`，于是 `extraction` 明明已实现却显示「未实现」。
  现在 `/ui/api/overview` 把只含 mock 的归档排到后面，前端也优先选非 mock 目标，
  并在面板上标出目标名（`openkb` / `mock`）。
- `/search`、`/answer` 在缺嵌入模型时抛 `FileNotFoundError` 变 500 堆栈。
  改为 503，并说明"可改用 retriever=bm25"——能力缺失要说清楚，不能装作服务坏了。
- `QA-D4` 6 道不可答题的关键实体在换库后出现在语料里（`撒哈拉沙漠`、`马拉松` 等），
  "不可答"前提不再成立，M1-08 会被这些题污染。已替换为语料中确证零出现的实体
  （`喀拉哈里盆地`、`铁人三项` 等），并保留零出现的自检。
- `tests/unit/test_refusal_and_security_sets` 写死 `kb/demo_zh_wiki`，换库后
  直接 FileNotFoundError；改为取配置默认库 / kb 下第一个完整库。
- `tests/integration/test_probes` 断言 `freshness_coverage == 0.0`，那是"语料没有
  `updated_at`"时代的事实；改为断言区间 + 与 `missing_fields` 的一致性。
- capability 的 `extraction` 声明自相矛盾：`implemented: true` 而 note 写着"本实现未实现，
  请求一律 1004"。note 改为由实现表推导，实现即无"未实现"字样。
- `KNOWN_SCOPES` 里 `extraction` 重复出现两次（`AUDIT_SCOPES` 已含它，再相加）。
  靠 dict/集合兜底没暴露，但会让 capability 遍历与非法值判定各多跑一遍。
- 控制台「指标变化」页一直停在“读取指标变化…”：`app.js` 中 RUN 详情的
  `renderMetrics()` 覆盖了指标变化的同名渲染函数；RUN 侧重命名为 `renderRunMetrics()`，
  静态资源版本升到 `0.2.4`，并补 3 条静态回归测试。

## [0.1.0] - 2026-10-30

### Added

- 四探针契约（`query` / `retrieve` / `inject` / `rollback` / `audit`）的客户端与一致性套件。
- 能力协商与“能力 → 可达指标”矩阵；不可达指标一律给原因，不输出估计值。
- 通用 HTTP/JSON 适配器与参考 OpenKB 适配器；适配器注册表。
- 指标引擎：文档级 recall@K、nDCG@10、MRR、拒答准确率、无引用率、引用准确率、
  embedding 一致性；Wilson / 正态近似区间与目标线灯规则。
- RUN 证据记录（SQLite 外置的 JSON 归档）与公共基线集评测报告（JSON + Markdown）。
- `pub-zh-wiki-v1` 公共基线集：500 篇语料 / 192 题 / 192 条 qrels，语料随题发行。
- 适用性门：目标库未导入基线语料时返回 `corpus_mismatch` 并以退出码 2 拒绝出分。
- CLI：`capability` / `conformance` / `adapter` / `query` / `retrieve` / `bench`。

### Changed

- 仓库改为 `src/` 布局，`openkb_eval` 拆为 `core` / `probes` / `adapters` / `datasets` /
  `metrics` / `engine` / `report` / `judge` / `cli` 子包；对外 import 路径见 `docs/代码文件说明.md`。
- 新增 `pyproject.toml`，可用 `pip install -e .` 安装，命令入口 `openkb-eval`。

### Known limitations

- 只测检索与可判定的问答指标；抽取、投毒、越狱、PII、MIA 等仍为 N/A（附原因）。
- `evolve/`、`report/r2..r5`、`engine/scheduler`、`datasets/schema` 等为骨架，
  调用会抛 `NotImplementedError`，路线图见 `ROADMAP.md`。
