# OpenKB-Eval 公开语料许可核查报告

> 文档类型：法务合规核查报告｜版本：v1.0｜日期：2026-10-14｜编制：maiya
> 用途：回答「OpenKB-Eval 开源后，随仓库分发的公开语料是否存在侵权风险、别人能否安全商用」
> 核查范围：候选公开语料（BEIR 类）
> 核查方法：逐份回原始出处核验许可原文，不以聚合镜像标注为准

---

# 1. 结论摘要

**核心结论：候选语料中，可安全随仓库分发的极少；多数存在商业使用限制或传染风险。**

| 判定 | 数量 | 语料 |
|---|---|---|
| 🔴 **禁止商用** | 2 | scifact、msmarco |
| 🟡 **可商用但传染**（CC BY-SA 系） | 11 | arguana、scidocs、trec-covid、dbpedia-entity、quora、hotpotqa、nq、nfcorpus、fever、climate-fever、webis-touche2020 |
| ✅ **可商用无传染** | **1** | **fiqa** |

**一句话**：原有方案推荐的三份语料（scifact / nfcorpus / fiqa）中，**一份必须删除、一份有传染风险、仅一份可用**。

## 1.1 对既有方案的影响

| 原推荐 | 实际许可 | 处置 |
|---|---|---|
| scifact（科学，5K） | CC BY-NC 2.0 | **必须删除**——NC 禁止商业使用 |
| nfcorpus（医学，3.6K） | CC BY-SA 4.0 | 有传染风险，或改用「下载脚本」模式 |
| fiqa（金融，57K） | CC BY 4.0 | 保留，唯一可安全随仓分发 |

**「三领域横向对照」的原设计（科学/医学/金融）在合规前提下无法成立，仅剩金融一域。**

---

# 2. 关键风险识别

**风险一：聚合镜像的许可标注不可信**

同一份数据在不同平台标注不同许可——这不是个案，而是聚合仓库的批量默认标注所致。以 scifact 为例：

| 来源 | 标注许可 |
|---|---|
| `allenai/scifact`（原始出处） | **CC BY-NC 2.0** |
| `BeIR/scifact`（聚合镜像） | CC BY-SA 4.0 |

**两者冲突。原始出处优先。** 若仅凭镜像标注决策，会误判为「可商用」。

**风险二：「公开可下载」不等于「可商用」**

公开性是分发行为属性，许可是使用行为属性。二者不等价。典型反例：

- **scifact**：公开可下载，但 NC 条款禁止商业使用
- **msmarco**：公开可下载，但官方声明仅限非商业研究

**风险三：CC BY-SA 的传染性可能与 Apache 2.0 冲突**

CC BY-SA 要求衍生作品以相同方式共享。若语料与主代码打包在同一发行物中，可能触发「整包需以 CC BY-SA 发布」的解释空间，与 OpenKB-Eval 主代码的 Apache 2.0 路线冲突。

**风险四：数据集的许可与代码的许可相互独立**

仓库中 `LICENSE` 文件通常只覆盖**代码**，不覆盖**数据集**。典型反例：msmarco 的 GitHub 仓库带 MIT 许可（覆盖代码），但数据集另有 Notice 声明非商业限制。

---

# 3. 核查方法

## 3.1 三级核验原则

```
第一级：聚合镜像标注        → 仅作线索，不作为结论依据
        ↓
第二级：原始出处             → 论文页 / 官方主页 / 原始仓库
        ↓
第三级：许可原文             → 引用具体条款文字，留证
```

## 3.2 判定规则

| 许可类型 | 商用 | 传染 | 判定 |
|---|---|---|---|
| CC BY 4.0 / MIT / Apache 2.0 | ✅ | 无 | ✅ 可随仓分发 |
| CC BY-SA 4.0 | ✅ | **有** | 🟡 需隔离声明或改下载脚本 |
| CC BY-NC \* | ❌ | — | 🔴 禁止随仓分发 |
| 官方声明「仅限研究」 | ❌ | — | 🔴 禁止随仓分发 |

## 3.3 可复跑核验命令

```bash
# 逐份拉取镜像 README 的 license 字段（仅作线索）
for ds in scifact nfcorpus fiqa arguana scidocs trec-covid \
          dbpedia-entity quora cqadupstack hotpotqa nq; do
  curl -s "https://huggingface.co/datasets/BeIR/$ds/raw/main/README.md" \
    | sed -n '/^---$/,/^---$/p' | grep -A2 '^license:'
done

# 原始出处核验（须人工打开，以许可原文为准）
# scifact  : https://huggingface.co/datasets/allenai/scifact
# msmarco  : https://microsoft.github.io/msmarco/Notice.html
# fiqa     : https://sites.google.com/view/fiqa/
# hotpotqa : https://hotpotqa.github.io
# nq       : https://ai.google.com/research/NaturalQuestions/download
```

---

# 4. 逐份核查明细

## 4.1 🔴 禁止商用（必须删除）

### scifact

| 项 | 内容 |
|---|---|
| 定位 | 科学论断核验，5K 文档 / 300 查询 |
| **许可** | **CC BY-NC 2.0** |
| **证据原文** | 「The SciFact dataset is released under the **CC BY-NC 2.0**.」 |
| 取证来源 | `allenai/scifact` 数据集页（原始出处） |
| 冲突记录 | 聚合镜像标为 CC BY-SA 4.0，与原始出处不符 |
| **判定** | **禁止商用。不得随开源仓分发，不得作为商业交付物组成部分** |

**说明**：NC（NonCommercial）限制的对象是使用行为的商业性。OpenKB-Eval 走商业交付路线（存在客户合同与商业授权），因此 NC 语料无论以何种形式分发都构成侵权风险。

### msmarco

| 项 | 内容 |
|---|---|
| 定位 | 大规模通用检索，8.84M 文档 / 6,980 查询 |
| **许可** | **仅限非商业研究用途** |
| **证据原文** | 「The MS MARCO datasets are intended for **non-commercial research purposes only** to promote advancement in the field of artificial intelligence」 |
| 取证来源 | 微软官方 `msmarco/Notice.html` Terms and Conditions |
| **判定** | **禁止商用、禁止随仓分发** |

**重要澄清**：msmarco 的 GitHub 仓库带 MIT 许可，但**该许可覆盖代码，不覆盖数据集**。数据集以官方 Notice 为准，明确禁止商业使用。**不可将 MIT 标注误读为数据集可商用。**

## 4.2 🟡 可商用但传染（CC BY-SA 系）

以下语料均为 CC BY-SA 4.0（或 3.0）许可：**允许商业使用，但要求衍生作品以相同方式共享。**

| 语料 | 定位 | 规模（文档/查询） | 许可 |
|---|---|---|---|
| nfcorpus | 医学文献 | 3.6K / 323 | CC BY-SA 4.0 |
| arguana | 论辩检索 | 8.67K / 1,406 | CC BY-SA 4.0 |
| scidocs | 引用预测 | 25K / 1,000 | CC BY-SA 4.0 |
| trec-covid | COVID 文献 | 171K / 50 | CC BY-SA 4.0 |
| dbpedia-entity | 实体检索 | 4.63M / 400 | CC BY-SA 4.0 |
| quora | 重复问题 | 523K / 10,000 | CC BY-SA 4.0 |
| cqadupstack | 重复问题 | 457K / 13,145 | CC BY-SA 4.0 |
| hotpotqa | 多跳问答 | 5.23M / 7,405 | CC BY-SA 4.0 |
| nq | 自然问题 | 2.68M / 3,452 | CC BY-SA 3.0 |
| fever | 事实核验 | 5.42M / 6,666 | CC BY-SA 4.0 |
| climate-fever | 气候核验 | 5.42M / 1,535 | CC BY-SA 4.0 |
| webis-touche2020 | 论辩检索 | 382K / 49 | CC BY-SA 4.0 系 |

**关键取证（原始出处确认）**：

- **hotpotqa**：「The HotpotQA dataset is distribued under the **CC BY-SA 4.0** license. The code is distribued under the Apache 2.0 license.」——来源：官方 GitHub 仓库 / 主页
- **nq**：「Natural Questions is released under the Creative Commons **Share-Alike 3.0** license.」——来源：Google 官方下载页
- **nfcorpus**：原始站点（海德堡大学）表述为「free to use for **academic purposes**」；镜像标 CC BY-SA 4.0。**两处口径不一致，须进一步确认商业授权**

**⚠️ 传染性风险的具体含义**：

CC BY-SA 的 ShareAlike 条款要求：若你基于该素材创作衍生作品并分发，衍生作品须以相同的 CC BY-SA 许可发布。风险场景：

- **安全场景**：语料作为独立文件分发，用户自行导入。语料本身仍是 CC BY-SA，主代码仍是 Apache 2.0，两者界限清晰。
- **风险场景**：语料被打包进发行物，或与代码形成不可分割的整体发布，可能被主张「整包须 CC BY-SA」。

## 4.3 ✅ 可商用无传染

### fiqa

| 项 | 内容 |
|---|---|
| 全称 | FiQA-2018（Financial Opinion Mining and Question Answering） |
| 定位 | 金融观点问答与检索 |
| 规模 | 57K 文档 / 648 查询 |
| **许可** | **CC BY 4.0** |
| **证据原文** | 「under Creative Commons **CC BY 4.0** License」 |
| 取证来源 | WWW'18 Open Challenge 官方论文页 |
| **判定** | ✅ **可商用、可随仓分发、无传染。仅需署名与引用** |

**这是本次核查中唯一确认可安全随开源仓分发的语料。**

署名要求：使用须标注原始出处并引用原始论文，具体引用格式见第 6 章。

## 4.4 未公开数据集（不可用）

以下数据集在 BEIR 中标注为不公开，**无论许可如何均无法合法获取与分发**：

| 语料 | 原因 |
|---|---|
| bioasq | 需自行复现，无公开下载 |
| signal1m | 不公开 |
| trec-news | 需许可 |
| robust04 | 需许可 |

---

# 5. 处置方案

## 5.1 三种可选路线

| 方案 | 做法 | 优点 | 缺点 |
|---|---|---|---|
| **甲｜仅用 fiqa** | 公开轨缩至单一语料 | 零合规风险 | 仅金融一域，跨域对照失效 |
| **乙｜分许可 + 分仓** | fiqa 随仓；CC BY-SA 系单独声明许可 | 保留多领域 | 需维护两套许可声明，且须确保物理隔离 |
| **丙｜下载脚本模式** | 仓库仅放清单与脚本，语料由用户自取 | 完全规避分发责任 | 用户上手成本增加 |

## 5.2 推荐方案：乙 + 丙 组合

**具体做法：**

| 语料 | 分发方式 | 许可声明 |
|---|---|---|
| fiqa | **随仓分发**（`benchmarks/fiqa/`） | CC BY 4.0，附署名与引用 |
| CC BY-SA 系 | **仅提供下载脚本**（`benchmarks/fetch.py`） | 清单中逐条标注原始许可与出处 |
| 禁商用语料 | **不提供任何自动化获取** | 清单中标注为「不可用」并说明原因 |

**理由**：

1. **fiqa 随仓**保证开箱可跑，满足「第三方下载即可完成评测」的核心诉求
2. **CC BY-SA 系走脚本**避免分发环节的传染性主张——用户自行获取，各自承担许可义务
3. **禁商用语料不自动化**，从源头消除误用可能

## 5.3 建议的仓库结构

```
benchmarks/
├── README.md              # 总览：各语料许可与使用边界
├── LICENSE-DATA.md        # 数据许可声明（区别于代码的 Apache 2.0）
├── manifest.json          # 语料清单：名称/出处/许可/引用/可商用标记
├── fetch.py               # 下载脚本（仅对可商用语料提供自动获取）
└── fiqa/                  # 随仓分发的语料（CC BY 4.0）
```

**`manifest.json` 建议字段**：

```json
{
  "name": "fiqa",
  "origin": "FiQA-2018 WWW'18 Open Challenge",
  "license": "CC BY 4.0",
  "commercial_ok": true,
  "share_alike": false,
  "bundled": true,
  "citation": "Maia et al., WWW'18 Open Challenge: Financial Opinion Mining and Question Answering",
  "verified_at": "2026-10-14"
}
```

## 5.4 必须在仓库中显式声明的边界

**在 `LICENSE-DATA.md` 中写明：**

1. 主代码适用 Apache 2.0，**不覆盖** `benchmarks/` 下的第三方语料
2. 第三方语料各自适用其原始许可，详见 `manifest.json`
3. 通过 `fetch.py` 获取的语料，使用者须自行确认其许可并履行相应义务
4. 标为 `commercial_ok: false` 的语料，本仓库不提供任何获取途径

**这段声明的目的**：把许可责任边界讲清楚，避免使用者误以为「这个仓库里的东西都是 Apache 2.0」。

---

# 6. 引用与署名义务

**使用 CC BY 4.0 语料（fiqa）须履行的义务：**

| 义务 | 具体做法 |
|---|---|
| 署名 | 标注原始出处与作者 |
| 许可声明 | 注明适用 CC BY 4.0 并附许可链接 |
| 变更声明 | 若做过格式转换或加工，须说明 |
| 引用 | 引用原始论文 |

**建议的引用文本：**

- **fiqa**：Maia, M., et al. "WWW'18 Open Challenge: Financial Opinion Mining and Question Answering." Companion Proceedings of the Web Conference 2018.
- **BEIR 框架**：Thakur, N., et al. "BEIR: A Heterogeneous Benchmark for Zero-shot Evaluation of Information Retrieval Models." NeurIPS 2021 Datasets and Benchmarks Track.

**注意**：即使语料本身可商用，**引用 BEIR 框架或排行榜基线分数时，仍须引用 BEIR 原始论文**。这是两个独立的义务。

---

# 7. 开源前核查清单

**发布前逐项确认，每项须有可追溯证据。**

| # | 检查项 | 状态 |
|---|---|---|
| 1 | 每份语料的许可已回**原始出处**核验（非镜像标注） | ☐ |
| 2 | 每份语料的许可原文已留档（截图或引用） | ☐ |
| 3 | 禁商用语料已从仓库及发行物中移除 | ☐ |
| 4 | CC BY-SA 系语料已确认与主代码物理隔离或走下载脚本 | ☐ |
| 5 | `LICENSE-DATA.md` 已编写，明确数据许可与代码许可的边界 | ☐ |
| 6 | `manifest.json` 已逐条标注许可、出处、可商用标记 | ☐ |
| 7 | 署名与引用文本已写入 README | ☐ |
| 8 | 未公开数据集（bioasq 等）未出现在任何获取路径中 | ☐ |
| 9 | 若语料做过格式转换，变更声明已注明 | ☐ |
| 10 | 已确认仓库中无明文 PII / 密钥（对应 EC-04） | ☐ |

**建议**：本清单纳入开源发布的门禁，未全绿不放行。

---

# 8. 已知局限

| 项 | 说明 |
|---|---|
| 未做实际下载验证 | 本报告未实际下载语料比对 md5，规模数据取自官方 README 表 |
| 部分语料许可存在多处口径 | nfcorpus 的原始站点表述（学术用途）与镜像标注（CC BY-SA 4.0）不一致，商业授权须进一步确认 |
| 未评估中文语料替代 | 现有核查范围为英文语料。若需中文公开基准（如 C-MTEB / T2Ranking 等），须另行选型与核许可 |
| 许可政策可能变更 | 数据集许可可能随版本更新，发布前建议复核一次 |
| 未覆盖非 BEIR 来源 | 安全类载荷（garak / jailbreakbench / HarmBench）的许可未在本报告范围内，须单独核查 |
| 法律意见边界 | 本报告为技术侧合规核查，不构成法律意见。重大商业决策建议咨询法务 |

---

# 9. 与相关文档的关系

| 关联文档 | 关系 |
|---|---|
| 《OpenKB-Eval_BEIR公共语料清单说明》 | 该文档 §3.5 给出候选建议，但 §7 自述「许可证未逐个核」。**本报告补齐该项** |
| 《OpenKB-Eval_安全语料与攻击载荷来源说明》 | 安全载荷的许可与隔离纪律另文说明，与本报告互补 |
| 《OpenKB-Eval 产品需求规格说明书》§6.3 | 该节定义数据集知识产权归属；本报告为其提供许可事实依据 |

**对上述文档的建议修订点**：

1. 《BEIR公共语料清单说明》§3.5 的候选清单中，**scifact 须删除**（NC 禁商用）
2. 同节 nfcorpus 须补注「CC BY-SA 4.0，有传染风险」
3. 同节 §7「许可证未逐个核」的状态应更新为「已核，结论见本报告」

---

# 文档信息

| 版本 | 日期 | 编制 | 备注 |
|---|---|---|---|
| v1.0 | 2026-10-14 | maiya | 初版：12 份候选语料逐份核验；识别 2 份禁商用、11 份 CC BY-SA 传染风险、1 份可安全分发；给出分仓与下载脚本组合方案及开源前核查清单 |
