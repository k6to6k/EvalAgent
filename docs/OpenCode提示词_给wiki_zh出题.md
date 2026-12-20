# 给 `wiki_zh` 出题：OpenCode + 免费模型的提示词

`kb\wiki_zh` 现在只有语料（8,907 篇 / 100,020 块），没有 `qa.jsonl`，所以 `eval_kb.py` 算不出分。
本文是一段可以直接粘进 OpenCode 的提示词，让免费模型把 200 道题写出来。

人工出 200 道题要读 200 段原文、核 200 次编号，不现实；但出题这件事**每一步都能验**：
答案必须逐字出自那一块、`chunk_id` 必须真的存在、`qid` 不能重。所以流程是"模型写、工具验"：
模型只负责写题，能不能进库由 `scripts\qa_tool.py` 判定。免费模型写坏十道题不要紧，
**一条都进不了库**——比分数虚高强得多。

---

## 一、已经备好的东西

| 东西 | 在哪 | 说明 |
|---|---|---|
| 200 个待出题的块 | `qa_batches\batch_01.txt` … `batch_20.txt` | 每批 10 块，文件头自带规则和模板；块是从 100,020 块里按 `--seed 20261101` 抽的，重跑可复现 |
| 抽样清单 | `qa_batches\index.tsv` | `批次 / chunk_id / 标题` 三列，收尾抽查用 |
| 出题工具 | `scripts\qa_tool.py` | `sample` 抽样、`append` 验后追加、`check` 复核整份 |
| 能出题的块池 | — | 100,020 块里 62,886 块有完整句可出题（其余是列表、表格、残句） |

想换一批（换种子就换 200 个块，`sample` 会自动跳过已经出过题的块）：

```powershell
.\.venv\Scripts\python.exe scripts\qa_tool.py sample --n 200 --per-batch 10 --seed 20261101
```

---

## 二、开跑前 30 秒自检

```powershell
.\.venv\Scripts\python.exe --version          # Python 3.12.4
Test-Path kb\wiki_zh\chunks.jsonl             # True
(Get-ChildItem qa_batches\batch_*.txt).Count  # 20
Test-Path kb\wiki_zh\qa.jsonl                 # False（还没有题）
```

最后一条是 `True` 说明已经出过一部分题了：可以接着做，但**别重跑 `sample` 覆盖同名批次**，
否则新批次和你已经写进 `qa.jsonl` 的题会对不上。

---

## 三、提示词（整段复制给 OpenCode）

```text
你在 D:\OpenKB 里给知识库 wiki_zh 出一份评测题 qa.jsonl，目标 200 道。所有命令都在 D:\OpenKB 下执行。

## 背景
- kb\wiki_zh 是中文维基百科：8,907 篇文档、100,020 个检索块。chunks.jsonl 有 72MB，不要打开它。
- 待出题的块已经抽好了：qa_batches\batch_01.txt 到 batch_20.txt，每批 10 块，每块给出 chunk_id、title、原文。
- 你的循环是：读一批 → 出 10 道题 → 追加进 kb\wiki_zh\qa.jsonl → 校验 → 读下一批。

## 环境
- Python 一律用 .\.venv\Scripts\python.exe，不要用系统 python。
- 校验工具已经写好，不要自己另写一套：
    .\.venv\Scripts\python.exe scripts\qa_tool.py append --from qa_batches\out_01.jsonl
    .\.venv\Scripts\python.exe scripts\qa_tool.py check --kb wiki_zh
- 不要重建知识库；不要改 kb\wiki_zh 下的 docs.jsonl / chunks.jsonl / vectors.npy / meta.json；
  不要改 config.yaml；不要改 qa_batches\batch_*.txt。

## 一道题的格式：一行一个 JSON 对象
{"qid": "wz-0001", "question": "……", "type": "number", "answerable": true, "reference_answer": "……", "gold_chunk_ids": ["wiki_xxxx_c000"]}

- qid：wz-0001、wz-0002 … 按批次顺序顺延，全库不许重复。
- question：简体中文问句，不超过 40 字；必须带上这一块 title 里的实体名（title 不是实体名时，
  带上块里反复出现的人名、地名或机构名）。
- type：只能是 fact（人、物、地点、身份、归属）、number（年份、数量、长度、比例、排名）、
  relation（A 与 B 的关系）。
- answerable：永远写 true，本库不出无答案题。
- reference_answer：从该块原文里逐字抄「一个完整句」，规则见下。
- gold_chunk_ids：只有一个元素的数组，里面就是这一块的 chunk_id，原样复制。

## 抠句规则（最容易错，逐条照做）
1. 只能从这一块的 text 里抄；不许用你自己的知识补，不许改字、缩写、合并两句。
2. 抄一整句，连句末的 。？！； 一起抄。整句超过 80 字时，只抄其中一处完整的短句，仍然逐字。
3. 块的第一句可能是从上一块接过来的半句（开头没主语，或从"并且""但是"起头），
   不要拿它出题，往后找完整句。
4. 原文是繁体就照抄繁体，不要转成简体；数字、年份、百分比照原样。
5. 优先选"能对上号"的句子：句子里有明确的人、地、时间、数量、身份或因果。
6. 这一块只有列表、表格、小标题、半句话时，跳过它，那一号空着，不要拿下一块顶这个号。

## 出题规则
1. 问句里要有具体的实体或限定，让人一看就知道在问谁；不要问"这一段讲了什么"。
2. 不要把答案原样写进问题（不要问"长江全长约6300公里吗？"）。
3. 同一批 10 道题换着问法，fact / number / relation 三种都来一点。
4. 不要写"该条目""本文""上面"这类没有信息量的指代。

## 工作流程（一批一批来，不要想一次全做完）
第 1 批：
  1) 读 qa_batches\batch_01.txt（文件头部写着规则和模板）。
  2) 把这一批的 10 道题写成 qa_batches\out_01.jsonl，一行一个 JSON 对象。
  3) 跑 .\.venv\Scripts\python.exe scripts\qa_tool.py append --from qa_batches\out_01.jsonl
     看到「写入 10 题」才算进库。有 ✗ 就按它指出的问题改 out_01.jsonl，再跑一次；
     只要有一条不合格，这一批一条都不会写进去。
  4) 跑 .\.venv\Scripts\python.exe scripts\qa_tool.py check --kb wiki_zh
     必须「✓ 全部通过」才能继续。
第 2 批起：把 01 换成 02、03……重复 1)～4)，直到 batch_20 做完。

如果发现前面某一批的题写错了，不要删 qa.jsonl 重来，也不要手动编辑它——
停下来告诉我错在哪，我来处理。

## 收尾
1. 跑 .\.venv\Scripts\python.exe scripts\qa_tool.py check --kb wiki_zh --min-n 170 --update-meta
   必须 0 个 ✗。题数少于 170 说明漏了批次或跳过太多块，回去补。
2. 跑 .\.venv\Scripts\python.exe eval_kb.py --kb wiki_zh --retriever dense
3. 用 6 行以内汇报：题数、类型分布、覆盖文档数、hit@4、recall@4、mrr、f1。
   hit@4 低于 0.3 时，先从 qa_batches\index.tsv 抽 5 行，核对你写的 gold_chunk_ids
   和标题对不对得上，再怀疑题目写得太空泛。
```

---

## 四、正常跑起来是什么样

每批都该有这两行回显，看到 `✓ 全部通过` 再进下一批：

| 动作 | 回显 |
|---|---|
| 第 1 批 `append` | `写入 10 题，现在共 10 题` |
| 每批 `check` | `[qatool] D:\OpenKB\kb\wiki_zh\qa.jsonl：10 题` + `✓ 全部通过` |
| 第 20 批 `append` | `写入 10 题，现在共 195 题`（跳过几个残块是正常的） |
| 收尾 `check --min-n 170` | `：195 题` + `✓ 已更新 wiki_zh/meta.json：n_qa=195` |

20 批大约 40～60 次工具调用。免费模型中途被限流就停下，重开后让它从

```powershell
.\.venv\Scripts\python.exe scripts\qa_tool.py check --kb wiki_zh
```

的题数接着做下一批（`--min-n` 会兜住"做了一半就说完成"）。

---

## 五、免费模型常犯的错，谁挡住

| 错法 | 后果 | 谁挡住 |
|---|---|---|
| 把原文转成简体再抄 | 答案在原文里找不到，题作废 | `append` / `check` 报"原文里找不到" |
| 编一个 `chunk_id` | 分数全错 | `append` / `check` 报"在本库不存在" |
| 只写 3 题就说这批完了 | 题数凑不够 | `check --min-n 170` |
| 把多句话拼成"一个答案" | 仍然能过（只要拼出来是连续原文），但句子越长 f1 越吃亏 | 提示词要求整句；过长的会触发字数提醒 |
| 把答案抄进问题 | hit@4 虚高 | 只能人工抽查 |
| 覆盖写 `qa.jsonl` | 前几批丢了 | 提示词禁止手写该文件，只许 `append` |

`append` 是"全有或全无"：一批 10 题里只要有 1 条不合格，10 条都不写，改完重跑即可——
所以中途放弃也不会在库里留下半批坏数据。

---

## 六、出完题之后

```powershell
.\.venv\Scripts\python.exe scripts\qa_tool.py check --kb wiki_zh --min-n 170 --update-meta
.\.venv\Scripts\python.exe eval_kb.py --kb wiki_zh --retriever dense
```

`--update-meta` 只改 `meta.json` 里的 `n_qa` 和 `gold_rule`，其余字段（来源、许可、维度）原样保留。

指标怎么读：

| 指标 | 怎么读 |
|---|---|
| `hit@4` | 主指标。top-4 里有没有这道题的金标块 |
| `recall@4` | 每题一个金标块时与 `hit@4` 相等 |
| `mrr` | 金标块排多高，1.0 = 每次都排第一 |
| `f1` | **别按 1.0 期待**。`extract` 每次拼 3 句（`answer.max_sentences: 3`），预测长度约是参考句的 3 倍 |
| `em` | 同上，几乎恒为 0，不是 bug |

f1 的量级可以估出来：我用两题试跑过一次（参考答案各 10 字左右），
`hit@4=1.0 recall@4=1.0 mrr=1.0` 而 `f1=0.1776`——预测是 3 整句、参考是 10 字短语。
答案抄成 30～60 字的整句，f1 会明显高一档，这也是提示词反复强调"抄一整句"的原因。

> 想让 f1 变成有区分度的指标，把 `config.yaml` 的 `answer.max_sentences` 改成 1 再跑——
> 那是改了系统口径，别和改之前的数混进同一张表。

---

## 七、这批题的边界（写进结论时别忘）

1. **测的是检索，不是切块**。金标块就是抽中的那一块，答案必然在里面；`recall@4` 只反映检索。
2. **题不是用户真会问的问题**。块是随机抽的、题目照着原文写，措辞天然贴近原文，
   比真实用户问句更容易命中。真实场景的 `hit@4` 会比这个低。
3. **覆盖约 190 篇文档**，是 8,907 篇里的 2%，不能代表整库。
4. **繁简混排**。zhwiki 有繁体段落（日文人物、台湾条目等），题和答案会跟着是繁体，
   这是语料事实，不是出题错误。
5. **一题一个金标块**。"同一事件散在多个条目"的题没做，所以 `precision@4` 偏低不代表检索差。
6. 出完题之后，README 和 `docs\大库_中文维基_构建说明.md` 里"没有 `qa.jsonl`"的说法就过期了，
   要我一起改就说一声——别让文档和库对不上。

---

## 八、断点、加题、重来

| 情况 | 怎么做 |
|---|---|
| 中途断了 | `check --kb wiki_zh` 看已有多少题，从下一批接着做 |
| 想加到 400 题 | 再跑一次 `sample --n 400`；工具会跳过已经出过题的块，不会撞车 |
| 整批作废重来 | 删 `kb\wiki_zh\qa.jsonl`，重跑 `sample`（**会重新抽块**，不是原来那 200 个） |
| 只想看某批写得怎么样 | 直接读 `qa_batches\out_03.jsonl` 和 `batch_03.txt` 对照 |
