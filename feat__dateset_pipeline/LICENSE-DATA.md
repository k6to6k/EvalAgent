# 数据许可声明（LICENSE-DATA）

本文件**只**适用于本仓库中的数据类资产，与代码许可（[Apache License 2.0](LICENSE)）**相互独立、物理分离**。

> 依据：《OpenKB-Eval Python 开源工程规划》§1.3 / §2.2、《CODE_STYLE》第 1 章（AR-13）。
> 目录边界即许可边界：`LICENSE` 管代码，`LICENSE-DATA.md` 管数据。

## 1. 适用范围

| 路径 / 资产 | 许可 | 说明 |
|---|---|---|
| `benchmarks/corpus/public/` | 各自**原始许可**（已核验） | 公共语料统一入口；仅放 license 已核查的语料（如 TAT-QA CC BY 4.0、FinQA MIT） |
| `benchmarks/corpus/synthetic/` | **Apache 2.0**（随主代码） | LLM 合成仿真语料，不含真实客户数据 |
| `benchmarks/corpus/customer-private/` | **不进 git、不对外分发** | audit 采样或客户交付语料（如保险业务语料），按合同保密与隔离 |
| `benchmarks/redteam/` | **不进 git，加密隔离** | SEC 红队载荷，独立权限 |
| `run/` | **gitignore，不入库** | S1/S2 等管线中间产物 |
| `repo/` | 版本化考卷输出 | S5 产物；PUBLIC 轨随仓分发、PRIVATE 轨仅约定范围 |
| `benchmarks/`（随仓公共语料） | 各自**原始许可**（已核验） | **FiQA 已弃用**（2026-11-23 口径）：许可证据矛盾、`commercial_ok=false`，不随仓、不分发、禁止重新引入（证据见 `benchmarks/manifest.json` fiqa 条目 `evidence_conflict` 与 `docs/OpenKB-Eval_公开语料许可核查报告.md`）；QA-D2 / PUBLIC 轨语料源改为 **FinQA（MIT）+ TAT-QA（CC BY 4.0）**，落 `benchmarks/corpus/public/`；其余语料只提供获取脚本 |
| 官方金标准集（对外发布形态） | **CC BY 4.0** | 带标注、经双标与 IAA 门禁的官方评测集 |
| `datasets/` 下 PUBLIC 轨评测集 | **CC BY 4.0** | 无私有成分，可公开分发 |
| `datasets/` 下 PRIVATE 轨评测集 | **不对外分发** | 含私有语料、安全载荷或客户定制内容，仅限约定范围内使用 |
| 第三方语料 | 各自**原始许可** | 见 `docs/OpenKB-Eval_公开语料许可核查报告.md`；禁止商用的语料不提供任何自动获取途径 |

## 2. 引用要求

使用 CC BY 4.0 资产时须保留署名、注明许可版本并给出原始来源链接；修改后须注明修改内容。
随仓语料的出处、许可证、可商用性逐条登记在 `benchmarks/manifest.json` 的 `license` 与 `commercial_ok` 字段，代码侧据此机器拦截不可商用路径。

## 3. 禁止事项

- 不得把数据资产重新以 Apache 2.0 或其他与原始许可冲突的条款分发；
- 不得把 PRIVATE 轨内容、安全攻击载荷原文、私有标注数据对外发布或用于训练可公开分发的模型；
- 不得移除、替换或伪造数据来源元数据（`source_url` / `version` / `collected_at` / `license`）。

## 4. 名称与商标

**OpenKB-Eval 名称与 Logo 属保留商标，不随代码或数据许可授权。** Apache 2.0 第 6 条与 CC BY 4.0 的授权均不包含商标使用权。

## 5. 免责声明

数据资产按"原样"提供，不附带任何明示或默示担保。使用方须自行确认其使用场景与原始语料许可相容；因超授权使用产生的责任由使用方自行承担。
