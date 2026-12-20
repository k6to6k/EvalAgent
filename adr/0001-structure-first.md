# ADR 0001：先做仓库形态，再补功能缺口

- 状态：已接受
- 日期：2026-10-30

## 背景

仓库里已有一套能跑的实现（`openkb_eval/` 25 个模块、244 条测试、公共基线集评测），
但目录是平铺的，与发布形态（`src/` 布局、`core/probes/adapters/...` 分层）不一致，
无法直接作为一个评测框架仓库发布。

同时，目标形态里有约一半模块今天没有实现（`evolve/`、`report/r2..r5`、
`engine/scheduler`、`datasets/schema` 等）。如果先补功能再整理结构，改动面会互相纠缠。

## 决策

1. **先结构、后功能**：本阶段只搬移与拆分已有代码，不改变评测行为；244 条测试必须保持全绿。
2. **缺口建骨架，不造假**：目标树里有、今天没有的模块，建立带 docstring 的模块，
   调用即 `NotImplementedError`；不返回假数据，也不在 `__init__` 里默认导入。
3. **保留参考 SUT**：`openkb/`、`openkb_llama/` 不在评测包内，作为并列的参考被测系统保留；
   `pip install` 只打包 `src/openkb_eval`，SUT 不进 wheel。
4. **自建目录要说明**：`probes/conformance/`、`testing/`、`scripts/`、`web/` 等不在目标树里的目录，
   在 `README.md` 的目录说明和 `docs/仓库结构迁移方案.md` 里注明用途。

## 后果

- 对外 import 路径变化（`openkb_eval.models` → `openkb_eval.probes.types` 等），
  旧路径不保留 shim；本仓尚无外部用户，迁移成本可接受。
- `report/`、`evolve/` 等骨架会出现在 `import` 结果里，但不会影响现有流程。
- 后续每个骨架模块落地时，需要同时补测试与 `CHANGELOG`。
