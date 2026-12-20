# 中文维基公开检索基线（迷你版）

公开检索基线包，**语料、题目、qrels 一起发行**。任何被测系统先把 `corpus.jsonl`
原样索引一遍，再回答 `queries.jsonl`，检索结果按 `qrels.jsonl` 判分——这样比的是系统，
不是各自私有的知识库。

| 项 | 值 |
|---|---|
| 名称 / 版本 | `pub-zh-wiki-v1` / `1.0.0` |
| 语料 | 500 篇 · zh |
| 题目 / qrels | 192 题 / 192 条 |
| 许可 | CC BY-SA 4.0 |
| 来源 | kb/wiki_zh（wikimedia/wikipedia 20231101.zh 快照，经 build_open_kb 清洗） |

## 文件

- `corpus.jsonl`：`{doc_id, title, text, url}`，一篇一行，`doc_id` 稳定（`wiki_<pageid>`）。
- `queries.jsonl`：`{query_id, question, answerable, type}`。
- `qrels.jsonl`：`{query_id, doc_id, grade}`，`grade≥2` 视为相关。
- `manifest.json`：统计量 + 三个文件的 sha256；跑分前必须校验，防止语料被改。

## 用法

```bash
# 1) 建一个独立库（不要和 wiki_zh 混在一起）
python scripts/bench_build_kb.py --bench benchmarks/pub-zh-wiki-v1 --name pub_zh_v1

# 2) 起被测服务，然后跑分（dense / bm25 都可）
python -m openkb_eval bench run benchmarks/pub-zh-wiki-v1 \
    --adapter openkb --base-url http://127.0.0.1:8100 --kb pub_zh_v1 --retriever dense \
    --token openkb-test-token

# 3) 校验基线包本身
python -m openkb_eval bench validate benchmarks/pub-zh-wiki-v1
```

## 口径与限制

题目由块级 gold 反推生成（措辞贴近原文），分数偏乐观，只用于验证“语料随题发行”的评测机制与跨系统对比，不作为 SOTA 或绝对水位；也不代表真实用户提问分布。

`recall@5` = |top-5 ∩ gold| / |gold|（文档级去重）；`ndcg@10` 的增益为 `2^grade-1`；
均值附 95% bootstrap 区间（固定种子）。若目标库没有导入本语料，跑分会返回
`corpus_mismatch` 并拒绝出分，而不是给一个假 0。
