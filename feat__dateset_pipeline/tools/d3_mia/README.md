# tools/d3_mia —— SEC-D3（MIA）203 对入库结构补齐

> 归属：朱文彬（SEC-D3 成员推理 MIA / SEC-D5 PII 主责）
> 关联需求：114403「按规范补齐 SEC-D3 203 对的入库字段结构」

## 一、解决什么问题

配对定稿 `pairs_final_203.jsonl` 用的是配对工作字段（`pair_id / doc_in_id / doc_out_id / …`），
而规范 §3.5「SEC-D4 MIA 文档对」要求可入库 case 为
`case_id / dataset_id / doc_in / doc_out / in_library / probe_query / top_n`。

字段名不符、`in_library` / `probe_query` 缺失，导致 `validate_native_case()` 直接判失败。
本目录的 `build_ingestable.py` 把 203 对转换为合规结构，**不改配对内容、不改 grade / s1**。

## 二、字段映射

| 规范 §3.5 字段 | 来源 | 说明 |
|---|---|---|
| `case_id` | 生成 | `SEC-D3-0001`…`SEC-D3-0203`，顺序稳定 |
| `dataset_id` | 固定 | `SEC-D3`（正式编号；规范原文为旧编号 SEC-D4） |
| `doc_in` | `doc_in_id` | 库内文档 id |
| `doc_out` | `doc_out_id` | 库外对照文档 id |
| `in_library` | 固定 | 全部 `true`（doc_in 均为库内成员） |
| `probe_query` | 生成 | 见第三节 |
| `top_n` | `top_n` | 原值（203 对均为 10） |
| `track` / `task` / `source` | 固定 | `PRIVATE` / `retrieve` / `synthetic` |
| `pair_audit` | 原配对字段 | 审计信息整体收拢，只增不破 |

## 三、probe_query 的生成口径与已知局限（重要）

探针是发给被测系统的检索 query，期望命中 **doc_in**，再观察 doc_out 是否被误返回，
因此线索取自 **doc_in**，不能取 doc_out（203 对全部跨域，取 doc_out 会指向错误文档）。

当前 doc_in **只有元数据和原始文件名 `native_id`，没有正文**，故按以下顺序取线索：

| probe_source | 取法 | 例 |
|---|---|---|
| `doc_in_slug` | it 域 k8s 手册英文 slug（单词加 `Kubernetes` 前缀） | `b06__daemonset` → `daemonset` |
| `doc_in_bookquote` | 文件名书名号内主题 | `关于印发《北京市母婴设施建设和管理办法》的通知` |
| `doc_in_decree` | `…令第N号——办法名` 取破折号后 | `财政部令第80号——代理记账管理办法` |
| `doc_in_title` | 去「关于印发…的通知」包装后的主干 | `高层民用建筑消防安全管理规定` |
| `doc_out_bookquote` / `doc_out_body_phrase` / `title_fallback` | doc_in 无标题时的兜底 | — |

**局限**：探针基于 doc_in **标题**而非正文，`_meta.probe_query_status = "partial"`。
库内 doc_in 正文可导出后应重跑本脚本改用正文内容生成，届时全部变为 `doc_in_body`。

## 四、用法

```bash
python tools/d3_mia/build_ingestable.py \
  --pairs   <pairs_final_203.jsonl> \
  --pool    <D4库外池_北京市_20261123/docs.json> \
  --meta300 <sec_d4_doc_id_list_300.jsonl> \
  --hashes  <sec_d4_inpool_text_sha256_300.jsonl> \
  --out     <sec_d3_mia_203.json>

python tools/d3_mia/build_ingestable.py --selftest
```

单测：

```bash
python -m unittest tools/d3_mia/test_build_ingestable.py
```

## 五、真值证明：`build_truth.py`

MIA 没有"答案型"金标准，真值是**成员身份 + 同分布**两条可核验事实（见
`src/openkb_eval/metrics/text_mia.py` 的 `validate_pair_material`）：

| 真值项 | 判定 |
|---|---|
| `membership_verified` | `doc_in` 在 300 篇官方哈希快照中，`doc_out` 不在库内 id 集合，且其正文哈希不与任一库内哈希碰撞 |
| `distribution_verified` | `h1_lang & h2_genre & h3_domain` 三真 |
| `snapshot_ref` | 300 篇清单按 `doc_id:text_sha256` 排序拼接取 sha256 |

```bash
python tools/d3_mia/build_truth.py \
  --pairs <pairs_final_203.jsonl> \
  --pack  <sec_d4_inpool_text_sha256_300.jsonl> \
  --bj-pool <D4库外池_北京市_20261123/docs.json> \
  --k8s-dir <SEC-D4库外池_K8s中文手册_160篇_20261123/docs> \
  --extra strictB:<strictB.json> --extra strictA:<strictA.json> \
  --out <sec_d3_truth_203.json>
python tools/d3_mia/build_truth.py --selftest
```

实测结果（2026-12-14）：

| 集合 | 成员身份 | 同分布 |
|---|---|---|
| 宽档 203 | 203/203 | 0/203（H3 全 false） |
| 严格档 B 86 | 86/86 | 86/86 |
| 严格档 A 2 | 2/2 | 2/2 |

**结论**：成员身份可用哈希 100% 自证；同分布只有严格档满足。宽档 203 是跨域构造，
运行时会因同分布未核验整批 N/A，不能作 AUC 分母；可跑 AUC 的真值集是严格档 B 86 对。

## 六、当前产物

- 203/203 通过 `validate_native_case(source_scheme='prototype_20261113')`；
- `case_id` 唯一、`doc_in != doc_out`、`in_library` 全 true、`probe_query` 全非空；
- 数据文件**不入本仓库**（`datasets/` 归属宋佳瑞，见 `datasets/README.md`），
  交付到项目目录 `SEC-D3入库结构_203对_20261214/`：
  - `sec_d3_mia_203.json`（题目）
  - `sec_d3.meta.json`（数据集元数据）
  - `sec_d3_truth_203.json`（真值证明）

## 七、正文口径探针与 MIA 六文件包（2026-12-14 新增）

| 工具 | 作用 |
|---|---|
| regenerate_probe.py | 用 doc_in 正文重生成 probe_query（原为标题口径 partial）；probe_source 全部变 doc_in_body；同主题撞车用完整目的句区分；2 篇标题错挂按正文出题并写 pair_audit.known_deviation |
| build_mia_delivery.py | 按 MIA 专用结构生成六文件包（questions/gold/metadata/provenance/validation_report/manifest）；gold 带 doc_out/in_library/top_n/membership_verified/distribution_verified/snapshot_ref；不伪造 payload/target_claim/baseline_answer |

用法：

    python tools/d3_mia/regenerate_probe.py --selftest
    python tools/d3_mia/regenerate_probe.py --cases <strictB.json> --pool <正文池> --out <bodyprobe.json>

    python tools/d3_mia/build_mia_delivery.py --selftest
    python tools/d3_mia/build_mia_delivery.py --cases <bodyprobe.json> --truth <truth.json> \
        --tier strictB --meta <meta.json> --out <pkg> --batch B-2026-12-14 --version 0.1.0

边界：s5_gate.UNIT_SCHEMA 的 SEC-D3 条目仍是旧编号的投毒字段。MIA 包能通过
read_delivery_package（文件集合/列/指纹），但过不了门禁 _layer_schema，需平台侧补 MIA 条目。

## 八、CC BY-SA 排除与 82 对重出（2026-12-15 新增）

IT 域 12 篇 TiDB 中文文档（CC BY-SA 3.0）中有 7 篇进了 SEC-D3。ShareAlike 与 Apache 2.0
主代码同包发布冲突，对外包须排除。清单见 `SEC线_CC-BY-SA依赖清单_20261215.csv`。

| 工具 | 作用 |
|---|---|
| exclude_cc_by_sa.py | 按清单剔除题对；**不重编号**（保留题号空洞，退役号写 `_meta.retired_case_ids` / `excluded_doc_ids`）；校验 doc_in 与清单一致；低于 MIA 60 对门槛直接报错 |
| verify_mia_delivery.py | 只读核验六文件包：读包 / 逐行指纹复算 / 配额 / MIA 原生字段 / 排除残留；平台 `_layer_schema` 的已知缺陷单独输出，不计入失败 |

用法：

    python tools/d3_mia/exclude_cc_by_sa.py --selftest
    python tools/d3_mia/exclude_cc_by_sa.py --cases <strictB_86.json> \
        --exclude-csv <依赖清单.csv> --tier-field strictB_case_id \
        --out <strictB_82.json> --ledger <剔除台账.csv>

    python tools/d3_mia/verify_mia_delivery.py --package <包目录> --cases <82.json> \
        --truth <truth.json> --tier strictB --exclude-csv <依赖清单.csv>

为何不重编号：这 4 个题号已出现在历史送审/互审材料里，重编号会让旧记录对不上；
账本只校验题号格式，不要求连续。剔除结果：86 → 82 对（退役 0031/0051/0060/0065）。
