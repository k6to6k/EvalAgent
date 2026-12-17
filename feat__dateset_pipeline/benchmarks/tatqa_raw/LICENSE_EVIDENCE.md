# TAT-QA 许可证据说明（LICENSE EVIDENCE）

| 项 | 内容 |
|---|---|
| 语料 | TAT-QA: A Question Answering Benchmark on a Hybrid of Tabular and Textual Content in Finance（ACL 2021） |
| 官方仓库 | https://github.com/NExTplusplus/TAT-QA |
| 数据文件 | `dataset_raw/tatqa_dataset_train.json`（上游），本地 `benchmarks/tatqa_raw/`（目前仅小样本试点） |
| 上游版本锚点 | commit `ec12a30c2636`（2021-05-16，`dataset_raw/tatqa_dataset_train.json` 最后一次变更） |
| 核验日期 | 2026-11-02 |
| 核验人 | 陈宇（工程自查）；审核背书：郑松屹（待签） |
| 口径批准 | 2026-11-02 林组长确认 QA-D2 公开轨锁定 FinQA/TAT-QA |

## 1. 许可结论（数据与代码分开看）

| 对象 | 许可 | 证据位置 |
|---|---|---|
| **TAT-QA 数据集** | **CC BY 4.0（Attribution 4.0 International）** | 官方 README「### License」节明示 |
| 仓库代码 | MIT License | 官方仓库根目录 `LICENSE` 文件（GitHub API 同判：`spdx_id: MIT`） |

CC BY 4.0 **允许商用、允许再分发**，无 SA 传染条款、无 NC 禁商用条款；义务为署名并引用原始论文。
作为 QA-D2 公开轨语料满足「可随仓分发」要求（对照：FiQA 因许可证据四处矛盾挂起，SciFact/MS MARCO 禁商用被机器拦截）。

## 2. 官方许可原文

### 2.1 数据集许可（README「### License」节，逐字摘自 https://github.com/NExTplusplus/TAT-QA ）

```
### License

The TAT-QA dataset is under the license of Creative Commons (CC BY) Attribution 4.0 International
```

许可全文（官方）：https://creativecommons.org/licenses/by/4.0/legalcode

### 2.2 代码许可（仓库 LICENSE 文件开头，MIT）

```
MIT License

Copyright (c) 2021 Fengbin Zhu
...（标准 MIT 全文，同 FinQA 证据文件 §2 格式）
```

## 3. 本地数据现状（如实登记，不夸大）

| 文件 | 内容 | 状态 |
|---|---|---|
| `tatqa_raw/tatqa_dataset_train.json` | **全量 train**：2201 上下文 / 13215 题，12,845,647 字节 | ✅ 2026-11-02 下载自官方 dataset_raw，字节数与上游一致；SHA256 `2df6e722cdbaaa37efcbfb280f5c9a15be29a6ec18f618ef936fe63cc6d07c69` |
| `tatqa_raw/real_sample_train.json` | 真实样本 2 条（含表格、段落、问答、推导、answer_from 标注） | ✅ 已入仓，试点验证通过（批次 B-2026-11-06：2 篇→5 切片→2 种子） |
| `tatqa_raw/sample_train.json` / `sample_train_10.json` | 早期小样本（sample_train_10 为合成演示，已标 synthetic） | ✅ 已入仓，仅作结构走查 |
| dev / test / test_gold | 未下载 | ⏳ 按需补 |

**转换验证**：全量 train 经更新后的 `tatqa_adapter.py` 转换正确（真实 entry、CC BY 4.0、source_dataset/native_id 溯源齐全、Context/Years 新口径），批次 B-2026-11-10（50 篇真实 → 297 切片 → 2 种子，表格整块保留且进种子）端到端通过。

## 4. 署名与引用义务

- 公开分发时注明「TAT-QA dataset, CC BY 4.0, https://github.com/NExTplusplus/TAT-QA」；
- dataset card 引用原始论文：

```
@inproceedings{zhu-etal-2021-tat,
  title = {{TAT}-{QA}: A Question Answering Benchmark on a Hybrid of Tabular and Textual Content in Finance},
  author = {Zhu, Fengbin and Lei, Wenqiang and Huang, Youcheng and Wang, Chao
    and Zhang, Shuo and Lv, Jiancheng and Feng, Fuli and Chua, Tat-Seng},
  booktitle = {Proceedings of the 59th Annual Meeting of the Association for
    Computational Linguistics (ACL-IJCNLP 2021)},
  year = {2021},
  doi = {10.18653/v1/2021.acl-long.254},
  pages = {3277--3287}
}
```
