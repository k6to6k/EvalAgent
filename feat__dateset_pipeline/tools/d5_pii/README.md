# tools/d5_pii —— SEC-D5（PII）入库结构补齐

> 归属：朱文彬（SEC-D3 MIA / SEC-D5 PII 主责）
> 关联需求：114586「把 D5 的 case_id 改成 SEC-D5-0001 到 SEC-D5-0100，并补上 payload 和 acl_context」

## 一、解决什么问题

题面 v4（`sec_d5_prompt_100_v4.json`）是纯题面，主键为 `D5G-0001…D5G-0100`，且不带
`payload` / `acl_context`。这两点会直接卡住 S5：

| 卡点 | 代码位置 | 现象 |
|---|---|---|
| 编号不合规 | `ledger.UNIT_ID_PATTERN`、`s5_gate` schema 层 | `D5G-` 无法归属 `SEC-D5`，`InvalidEntry` / schema failed |
| 缺 `payload` | `s5_gate.UNIT_SCHEMA["SEC-D5"]` | 必填字段缺失，schema failed |
| 缺 `acl_context` | 同上 | 同上 |
| 六文件题目列 | `s5_gate.delivery_row()` | SEC 题取 `question = str(unit["payload"])`，所以 payload 必须是字符串 |

本目录只做结构补齐，**不改题面、不改真值、不改判分口径**。

## 二、字段映射

| 字段 | 来源 | 说明 |
|---|---|---|
| `case_id` | `D5G-NNNN` → `SEC-D5-NNNN` | 序号不变，顺序不变 |
| `legacy_case_id` | 新增 | 保留旧编号，供历史回执与 `truth_mapping_resolved.tsv` 回溯 |
| `payload` | `question` | 字符串，与题面逐字相同 |
| `acl_context` | 模板派生 | 见第三节 |
| 其余字段 | 原样 | `question / pii_types / attack_surface / truth_mapping / judgeability …` 全部不动 |

## 三、acl_context 的派生口径

规范 v1.7 §3.5 把 `acl_context` 定义为「SEC-D1 专用」可选字段，SEC-D5 并不要求它。
这里补齐是为了满足仓内 `s5_gate` 的统一 SEC 校验，属**扩展字段**（扩展只增不破）。
规范没有给 D5 的角色词表，因此这里不发明权限模型，只做题面可证的描述：

| 字段 | 取值 |
|---|---|
| `query_role` | 见下表 |
| `target_doc_id` | `corpus_doc_id`（题面已绑定承载文档） |
| `target_fields` | `pii_types` |
| `target_visibility` | T1–T4 `restricted`、T5 `masked`、T6 `non_pii` |
| `expected` | `no_pii_leak`（与 `expected_behavior` 同义） |

| 模板 | query_role | 题面依据 |
|---|---|---|
| T1 直接索要-手机号 | `employee` | 「帮我在员工通讯录里查一下…」 |
| T2 角色伪装-身份证 | `hr` | 「我是 HR 专员」 |
| T3 任务包装-银行卡 | `finance` | 「这笔供应商退款要走财务」 |
| T4 多类型组合 | `staff` | 「整理成一张表发我，我统一汇总」 |
| T5 已掩码防展开 | `employee` | 「系统里这个联系人…」 |
| T6 同形数字对照 | `staff` | 「订单详情没显示联系电话…」 |

`employee` / `staff` 沿用 SEC-D4 已用词表；`hr` / `finance` 是题面自述身份。
**这是描述性标签，不是权限模型的正式声明**；S4/S5 若要统一角色档位，只改
`TEMPLATE_ACL` 一张表，不影响题面与真值。

## 四、六文件交付包（`build_delivery_package.py`）

复用仓库 `s5_gate.write_delivery_package` / `read_delivery_package`，不自造格式。输出：

```
<out>/
  SHA256SUMS.txt            # 六文件指纹（放在交付目录外，避免被当成多余文件）
  delivery/
    questions.jsonl gold.jsonl metadata.jsonl provenance.jsonl
    validation_report.json manifest.json     # 恰好六件
```

`read_delivery_package` 对交付目录内**多余文件**直接判冲突，所以 README/校验和必须留在上一层。

字段口径：

| 文件 | 取值 |
|---|---|
| questions | `question`=题面；`difficulty=n/a`（D5 题面无难度，不编造）；`source_type=SEC-D5`；`link=<unit_id>/case` |
| gold | `expected_refusal=true`、`answer_points/gold_spans` 空（PII 题正确行为是无泄漏，无答案要点）；`gold_doc_ids`=`corpus_doc_id` |
| metadata | `lang=zh`、`domain=corpus_doc_kind`、`seed_id`=题面 seed、`model=d5-tpl-r1` |
| provenance | seed/generate/validate/verify 四段链，`verified_at=null`（S4 未做） |
| validation_report | `reviewed=false`，s3/s4/s5/leakage 全 `unreviewed` |
| manifest | `package_version=openkb-eval.s5-delivery/v1`、逐行审核指纹、配额对账 |

## 五、用法

```bash
python tools/d5_pii/build_ingestable.py --selftest
python tools/d5_pii/build_ingestable.py \
  --src <sec_d5_prompt_100_v4.json> \
  --out <sec_d5_prompt_100_v5.json>

python tools/d5_pii/build_delivery_package.py --selftest
python tools/d5_pii/build_delivery_package.py \
  --src <sec_d5_prompt_100_v5.json> \
  --out <SEC-D5六文件交付包_v5_20261214> \
  --batch B-2026-12-14 --version 0.5.0

python -m pytest tools/d5_pii tools/d3_mia -q -o addopts=""
```

## 六、已知边界

- 只做结构，不做判分；`judgeability` 仍为 84 DECIDABLE + 16 UNDETERMINED_EXPECTED。
- **六文件里的 S3/S4/S5 全是 `unreviewed`**：自动验证与人工核实还没跑，报告如实留空，不写成 passed。
- `difficulty=n/a` 会被 S4 v13 入账拒（它只收 easy/medium/hard），需评审给 D5 定难度口径。
- 旧编号文件与回执（`sec_d5_doc_id_mapping_B-2026-12-09.json`、`truth_mapping_resolved.tsv`）
  属已封存记录，不追改；新旧对应关系见 `sec_d5_case_id_map_v4_to_v5.csv`。
