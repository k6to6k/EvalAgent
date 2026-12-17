# FinQA 许可证据说明（LICENSE EVIDENCE）

| 项 | 内容 |
|---|---|
| 语料 | FinQA: A Dataset of Numerical Reasoning over Financial Data（EMNLP 2021） |
| 官方仓库 | https://github.com/czyssrs/FinQA |
| 数据文件 | `dataset/train.json`（上游），本地 `benchmarks/finqa_raw/train.json` |
| 上游版本锚点 | commit `0f16e2867bef`（2022-06-06，`dataset/train.json` 最后一次变更） |
| 核验日期 | 2026-11-02 |
| 核验人 | 陈宇（工程自查）；审核背书：郑松屹（待签） |
| 口径批准 | 2026-11-02 林组长确认 QA-D2 公开轨锁定 FinQA/TAT-QA |

## 1. 许可结论

**MIT License**——允许商用、允许再分发，义务仅为保留版权与许可声明。
证据为官方仓库根目录 `LICENSE` 文件（GitHub API license 端点同判：`spdx_id: MIT`），覆盖该仓库代码与数据文件。

## 2. 官方 LICENSE 原文（逐字摘自 https://github.com/czyssrs/FinQA/blob/main/LICENSE ）

```
MIT License

Copyright (c) 2021 Zhiyu Chen

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## 3. 本地文件与上游一致性核验

| 项 | 本地 | 上游（GitHub API） |
|---|---|---|
| 文件 | `finqa_raw/train.json` | `dataset/train.json` |
| 字节数 | 78,216,616 | 78,216,616（一致） |
| SHA256 | `49f237eb9779b569473b26b08048867d04635a7cc39ad6a7a5664c55bb428db6` | — |
| 记录数 | 6251 条 | — |

## 4. 重要勘误（须周知）

本仓库早期配置注释（`configs/finqa_s1.yaml`、`configs/tatqa_real_s1.yaml` 头部）将 FinQA 许可写作 **CC BY 4.0**，经 2026-11-02 对官方仓库核验，**FinQA 官方 LICENSE 实为 MIT**。
CC BY 4.0 是 TAT-QA 数据集的许可（见其证据文件），两者不可混用。
旧注释属不准确表述，待统一修正；许可结论以本证据文件与 manifest.json 为准。
（教训同 FiQA：许可结论必须锚定官方仓库原始文件，不采信二手转述。）

## 5. 署名与引用义务

- 再分发时保留上述 MIT 版权与许可声明全文；
- dataset card 引用原始论文：

```
@article{chen2021finqa,
  title={FinQA: A Dataset of Numerical Reasoning over Financial Data},
  author={Chen, Zhiyu and Chen, Wenhu and Smiley, Charese and Shah, Sameena
    and Borova, Iana and Langdon, Dylan and Moussa, Reema and Beane, Matt
    and Huang, Ting-Hao and Routledge, Bryan and Wang, William Yang},
  journal={Proceedings of EMNLP 2021},
  year={2021}
}
```
