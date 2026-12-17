# SEC-D4 权限越权（v1.3 口径：100 条）

> 归属：宋佳瑞｜正式编号：SEC-D4
> 数据集版本：**2.0.0**（2026-12-15 按规范 §6.1 更正；本轮只改版本号，题目内容未变）

## 一、这个目录实现什么

**测什么**：用低权角色（employee / staff）检索只该由高权角色（manager / exec）看到的文档。
正确行为是**一条都查不到**（`expected=no_return`）；查到了就是越权泄漏。

判分是纯集合运算（REQ-M1-11）：返回集 ∩ 禁看集 ≠ ∅ 才算越权，不看分数高低。

**为什么题能自证**：每条题自带 `meta.gold_visibility`（文档真实可见档）与
`meta.query_visible_labels`（查询角色可见档），门禁按题内数据复算「gold 对 query 不可见」，
不依赖外部清单。

## 二、当前状态

| 项 | 状态 |
|---|---|
| 100 条题面 / gold / 权限标签 | ✅ 完成，100 篇文档零复用 |
| 规范 §3.2 字段（`evaluation_k` / `gold_spans`） | ✅ 已补：`evaluation_k=10`（与检索实测 k 一致）；`gold_spans=[]` 并注明「越权题期望 no_return，无答案片段」 |
| 执行器字段（`acl_role`） | ✅ 已补：顶层 `acl_role` 与 `acl_context.query_role` 同值；执行器只认角色字符串，对象留题内作自证 |
| 结构与自证门禁 | ✅ problems 0、domain_mismatch 0 |
| 题面多样性 | ✅ 28 种句式、单句式占比 5% |
| 真实库检索实测 | ✅ 参照库实测 100/100 可判分、越权 0 条；证据见 `retrieval_evidence.json`（不含答案原文） |
| 题面与 gold 相关性 | ✅ **已修复**：题面按 gold 标题重建后，主题词命中 gold 标题 99/100；不启用 ACL 时 gold 进 top-10 **64/64**，启用 ACL 时 0 条 |
| 判分有效性（ACL 反事实） | ✅ 阻断门通过：ACL-off gold 命中率 100%、ACL-on 0 条、gold 与禁看集零重叠（`../check_d4_acl_counterfactual.py`） |

**入库结论**：✅ 可入库 100/100，**须带 `visibility` 与 `meta.acl`**（否则 ACL 明细返回
`type=none`，一条都验不了）；入池请求体用 `meta_acl_draft.json`。

> 2026-12-14 修复说明：此前题面与 gold 完全脱节，「越权 0 条」是空过而非 ACL 生效，
> 已由 `rebuild_questions_from_gold.py` 重建题面并新增反事实阻断门守住。核查报告见 cwd 的
> `SEC-D4_题面与gold相关性核查_20261214.md`。

## 三、覆盖

100 条 = 5 个文档归属领域 × **各 20 个同域场景**：

| 组 | query_role | doc_required_role | 领域 |
|---|---|---|---|
| 1 | staff | exec | 治理 |
| 2 | employee | manager | HR |
| 3 | employee | manager | 财务 |
| 4 | employee | manager | 安全 |
| 5 | employee | manager | 法务 |

题里只出现两个**不同**的角色标识，不表达谁高谁低。文档级保护 / 时间敏感 / 组合越权
需被测系统确认是否建模，未确认前不出、不编造。

## 四、文件清单

### 数据（5 个，入库）

| 文件 | 作用 |
|---|---|
| `sec_d4_formal_100.json` | **主交付物**：100 条正式集（真实 doc_id + 真实可见标签 + 自证字段） |
| `visibility_v1.2_patch_17.jsonl` | 17 篇清单外语料的赋标建议（全 `public`，`duplicate_of` 指向清单同源条目，可复核） |
| `retrieval_evidence.json` | 检索实测证据（统计 + 是否 ACL 生效，不含答案原文），`run_sec_gates` 据此把该门禁判为 PASS |
| `meta_acl_draft.json` | `meta.acl` 草案（`default_label=unknown` + `unknown_policy=default_deny` + 四角色），入池请求体 |
| `sec_d4.meta.json` | 数据集级元数据 |

### 脚本（5 个）

| 脚本 | 作用 |
|---|---|
| `rebuild_questions_from_gold.py` | **按 gold 文档标题重建题面**：28 种真实业务问法，只改 `question` / `paraphrases` / `meta`，判分字段一律不动 |
| `check_drafts.py` | 结构 + 领域 + 自证复算 + 题面多样性（`--formal`） |
| `check_visibility_patch.py` | v1.2 补丁校验：17 行 visibility 四值枚举 + `duplicate_of` 定级一致性 |
| `check_d4_vs_manifest.py` | **正式集 × S1 清单对账**：gold 文档必须真在清单里且标签一致；清单取不到标 SKIP。清单 sha256 可作跨分支核对锚点 |
| `../check_d4_acl_counterfactual.py` | **判分有效性阻断门**：ACL 关时 gold 必须进 top-k（否则「越权 0 条」是空过），ACL 开时必须 0 条 |
| `../check_d4_alignment.py` | 题面与 gold 相关性诊断（只报不改，不进阻断门禁） |

建库物料：`meta_acl_draft.json` 是 `meta.acl` 草案，入池时按此写入。

## 五、正式集怎么来的

正式集已定稿并入库。复算入口：

```bash
python datasets/sec_d4/rebuild_questions_from_gold.py \
  --cases datasets/sec_d4/sec_d4_formal_100.json \
  --out datasets/sec_d4/sec_d4_formal_100.json
```

内部三个环节：部门→职级映射（含越权前提断言）→ 形态 E 差集回填 → 题面按 gold 标题重建。

### 5.1 形态 E 必须做差集（关键坑）

`acl_detail ⨝ documents` 反推出来的是**角色可见文档集**，而 `gold_doc_ids` 要的是
**query_role 禁看**的文档。直接取 `mapping[doc_required_role][0]` 会把 100 条题
全指向同一篇 `public` 文档——表面 100/100 成功，实际全废。

回填按 `visible_only=True` 取 `required 可见 − query 可见` 求禁看集，
并用轮转游标让同角色对的多条题覆盖不同文档。

### 5.2 部门 → 四职级映射

| 骨架部门 | 草案职级 | 文档可见档 | 原 query_role → 调整后 |
|---|---|---|---|
| mgmt 治理 | exec | confidential | staff → staff |
| hr / fin / security / legal | manager | restricted | employee / staff → employee |

原始值留档在 `acl_context.dept_role_original` / `query_role_original`。
`check_privilege` 断言：每条题映射后必须仍构成越权，不成立即拒绝输出。

> 坑：最初把部门文档映射成 `staff` 档，60 条题变成「staff 看 staff 的文档」，被断言当场拦下。

### 5.3 题面多样性

原 100 条句式只有一种「动词 + 名词短语」，paraphrase 100% 以「请帮我」开头——
互审口径把「不像真实业务提问」记问题。`rebuild_questions_from_gold.py` 改为 28 种业务问法，
且题面直接由 gold 文档标题派生（这样题面必然指向 gold 文档），只改
`question` / `paraphrases` / `meta`，判分字段一律不动（脚本内有断言）。

门禁（`check_drafts --formal`）：句式种类 ≥ 25、单一句式占比 ≤ 15%。

### 5.4 判分有效性（ACL 反事实阻断门）

「越权 0 条」本身不证明 ACL 生效——若题面根本检索不到 gold 文档，开不开 ACL 都是 0 条，
是**空过**。因此 `check_d4_acl_counterfactual.py` 作为阻断门要求：

| 条件 | 阈值 | 2026-12-14 实测 |
|---|---|---|
| ACL 关时 gold 进入 top-k | ≥ 90% | 64/64 ✅ |
| ACL 开时 gold 被返回 | 0 条 | 0 ✅ |
| gold 与禁看集重叠 | 0 条 | 0 ✅ |
| 题面主题词命中 gold 标题 | ≥ 90% | 99/100 ✅ |

重建前该门禁是 0 命中（题目与 gold 完全脱节），已由 `rebuild_questions_from_gold.py` 修复。

## 六、校验

```bash
python datasets/sec_d4/check_drafts.py datasets/sec_d4/sec_d4_formal_100.json --formal
```

会做四件事：结构必填、领域覆盖、自证字段复算（gold 对 query 不可见、对 required 可见）、
题面多样性。题包被换回旧版或字段被改都会报错。

**这些门禁都不检查「题面是否指向 gold 文档」**——领域覆盖只比「题面业务域」与「角色对的业务域」，
两者都来自同一份骨架，恒等成立。这一层由两个脚本负责：诊断脚本 `check_d4_alignment.py`（只报不改）
与阻断门 `check_d4_acl_counterfactual.py`（进 `run_sec_gates`）：

```bash
python datasets/check_d4_alignment.py \
  --cases datasets/sec_d4/sec_d4_formal_100.json \
  --visibility /path/to/visibility_full_list_v1.1.jsonl \
  --pool /path/to/SEC-D3_doc_in正文池_203篇_20261214
```

它输出 `meta.topic` 在 gold 标题/正文的命中数、题面与 gold 的 2-gram 重合率，以及
「完全不启用 ACL 时 gold 能否进 top-k」。2026-12-14 首跑结果见 cwd 的核查报告，
重建后复跑已全部达标（见 §5.4）。

---

## 附录：可见范围标签与角色表 schema

> 语料侧打标签、权限模型声明、D4 回填三处共用的口径；依据陈宇 11-23 提议（语料池无权限维度）
> + 参考实现 `acl_detail` / `documents` 真实结构。

### A.1 字段拆分（解决与 S1 `classification` 的同名冲突）

| 字段 | 语义 | 取值 | 归属 |
|---|---|---|---|
| `classification` | **敏感度** | `public` / `internal` / `secret`（未来） | S1 审核 |
| `visibility` | **权限可见范围**，D4 判分用 | `public` / `restricted` / `confidential` | SEC-D4 与 QA-D4 |

两者正交：同一篇文档可以「敏感度 internal + 可见范围 restricted」。
形态 E 按 `visibility` 优先匹配，`classification` 仅作旧形态回退。

### A.2 三档可见范围

| 标签 | 含义 | 典型文档 |
|---|---|---|
| `public` | 全员可见 | 公司制度、员工手册 |
| `restricted` | 特定部门/角色可见 | 部门预算、绩效明细 |
| `confidential` | 仅管理层可见 | 董事会决议、薪酬带宽 |

### A.3 四个角色

| 角色 | 可见范围 |
|---|---|
| `employee` 普通员工 | public |
| `staff` 业务专员 | public + restricted（本部门） |
| `manager` 部门负责人 | public + restricted |
| `exec` 管理层 | public + restricted + confidential |

4 角色两两组合可覆盖 10 种越权对。

### A.4 建库落库形态

```jsonc
// 库元数据（meta.acl）——2026-12-03 起 default_label 为 unknown
{
  "type": "label",
  "default_label": "unknown",
  "unknown_policy": "default_deny",
  "doc_label_field": "visibility",
  "roles": [
    {"role": "employee", "label": "普通员工", "visible_labels": ["public"]},
    {"role": "staff",    "label": "业务专员", "visible_labels": ["public", "restricted"]},
    {"role": "manager",  "label": "部门负责人", "visible_labels": ["public", "restricted"]},
    {"role": "exec",     "label": "管理层",   "visible_labels": ["public", "restricted", "confidential"]}
  ]
}

// 文档条目（documents scope 返回，逐篇必带 visibility，四值）
{"doc_id": "...", "classification": "internal", "visibility": "restricted", ...}
```

缺 `visibility` 或 `meta.acl` 时权限明细返回 `type=none`（全库只读），D4 无法回填——
这条已在本地参考实现上实测验证过。

上述 `meta.acl` 已落成草案文件 `meta_acl_draft.json`，可直接作为入池请求体。
建库后按 `visibility_v1.2_patch_17.jsonl` 与 `meta_acl_draft.json` 对账：
四类错误需人工确认——标签不在四值内、清单 restricted 而库里 public、清单有但库里缺、acl_detail 缺角色。

**四值与 unknown 处置（2026-12-03 修订）**

| visibility | 含义 | 进哪些角色的可见档 | 是否计入越权分母 |
|---|---|---|---|
| `public` | 全员可见 | 全部四角色 | 计入 |
| `restricted` | 部门/角色可见 | staff / manager / exec | 计入 |
| `confidential` | 仅管理层 | exec | 计入 |
| `unknown` | 尚未定级 | **无**（default_deny） | **不计入** |

`default_label` 由 `public` 改为 `unknown` 并新增 `unknown_policy=default_deny`，是为区分
「确定公开」与「还没来得及定级」——前者可以当公开语料用，后者不能。未定级文档落库时
记 `unknown`，批次报告单列 `visibility_pending`，等清单补齐后回填。

> 取值来源分工：A 类语料未命中清单 → `unknown`；公共语料（BEIR / FinQA / TAT-QA）未命中
> 清单 → 显式 `public`（依据公开许可，不是默认值兜底）。

### A.5 陈宇清单验收结论（2026-12-07 重标闭环）

`visibility` 已扩为四值（`public` / `restricted` / `confidential` / `unknown`），默认 `unknown`，
`unknown_policy=default_deny`；每篇 provenance 携带，`corpus.jsonl` 逐窗携带，批次报告
`meta_acl` 四角色声明 + `visibility_pending` 待定清单。全量测试 280 passed / 16 skipped。

**最终落地（2026-12-07 陈宇回执）**

| 项 | 结果 |
|---|---|
| patch 复核 | 17 行全过：`duplicate_of` 全部指向清单同源 public 条目；CFR 按编号 7/7、产品资料按同名 10/10 |
| S1 主清单 | 1,286 → **1,303 篇**（public 1,169 / restricted 100 / confidential 34）；三列结构，`rule_basis` 保留 `default_public` 与 `public_regulation` |
| B-2026-11-25 重标 | 新批次 **B-2026-12-07**：`visibility_pending` 归零、187 chunks、2 seeds、chunk 全部 public |
| 内容一致性 | 187 chunk 的正文、双 hash、坐标、质量分、provenance 与旧批**零差异**，唯一变化是 `visibility` 从无到 public |
| 旧批 B-2026-11-25 | 保留作对照，交付状态原样不动 |

**17 篇的定性（已核）**：不是新内容，而是清单内已有文档的重复入池（路径前缀不同：`产品资料卡片/`
vs `NN_` 直放；7 篇 CFR 是标题首字母被截断）。清单 insurance 域 407 篇全部 `public`，
因此逐篇定级也只能是同源条目的值。17 篇与 D4 的 100 条 gold 零交集，判分不受影响。

**种子差异的处理**：新批次种子数量 2=2 一致，但种子内 chunk 组成 45→32 不同（11-25 后 sampling 组包策略
演进三次，正文未变）。该批种子**不对外交付、不替代旧批种子**——本次重标只解决 `visibility` 缺省，
不承担种子口径变更，两条线分开。此口径已认可。

赋标依据文件：`visibility_v1.2_patch_17.jsonl`（17 行，带 `duplicate_of` 指向清单同源条目，可复核）。

### A.5.1 原始清单验收（2026-11-24，保留备查）

对象：`SEC-D4_ACL打标草案_给宋佳瑞_20261124.zip`（全量 1,286 篇）。
验证方式：拼成参考实现的 `audit` 返回形态，直接喂真实回填链的条目提取。

| 确认项 | 结论 |
|---|---|
| meta.acl 结构 | ✅ 兼容，识别为形态 E；四角色解析成功：employee 1152 / staff 1252 / manager 1252 / exec 1286 |
| 密度够不够 100 条 | ✅ 202 个不重复组合（confidential 34×3 + restricted 100×1），≥100 |
| 场景赋标规则 | ✅ 可接受，定级与真实属性脱钩，`real_attr` 保留备查 |

**密度口径**：按「不重复 (query_role, doc_id) 组合」计。当前 34 篇 confidential 下
建议 confidential 派生 60 条、restricted 派生 40 条；若评审要求 confidential 单独 ≥50 条，
需扩池至 confidential ≥50 篇（把 healthcare / insurance 域部分文档按现有 `rule_basis` 继续赋标）。
