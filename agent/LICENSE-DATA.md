# 数据许可声明(LICENSE-DATA)

> 本声明与代码许可 `LICENSE`(Apache 2.0) **物理分离**,仅对仓库内数据资产生效。
> 生效范围:`benchmarks/` 目录(唯一随仓数据);第三方语料各自遵循原始许可。

## 许可矩阵

| 内容 | 许可 | 生效范围 |
|---|---|---|
| 核心代码 / 适配器 | Apache 2.0(见 `LICENSE`) | `src/` `tests/` |
| 公共基准集(含 fiqa 语料) | **CC-BY-4.0** | `benchmarks/` |
| 官方金标准集 | CC-BY-4.0(发布时生效) | 数据集发布物 |
| 第三方语料 | 各自原始许可 | 见 `benchmarks/manifest.json` 逐条登记 |

## 硬约束

1. **禁商用语料不提供任何自动获取途径**——`benchmarks/fetch.py` 仅对
   `manifest.json` 中 `commercial_ok: true` 的语料生效(R5 风险应对)。
2. 新增随仓语料必须先过许可核查并在 `manifest.json` 登记,否则 CI license-check 拦截。
3. 依据:《OpenKB-Eval_公开语料许可核查报告》。
