# ADR-0002：Web 管理端独立成仓

- 状态：已接受（依据既有文档落地，最终仍需商务/法务确认开源范围）
- 日期：2026-10-26
- 依据：《OpenKB-Eval_Python开源工程规划》§1.5 方案甲、《OpenKB-Eval_Web管理端接口设计说明书 v1.0》、《CODE_STYLE》§1

## 背景

REQUIREMENTS 把 Web 管理端列为一期交付，`docs/` 内已有 22 个页面的 PRD、72 个后端端点的接口设计说明书，以及 25 张表的 SQLite 库设计。

但开源评测工具的核心诉求是 **"pip 装完、一行命令跑通"**，不是"先起一个 Web 服务"。

## 决策

**主仓只提供 CLI + SDK，Web 管理端拆独立仓 `openkb-eval-console`。**

| 方案 | 做法 | 结论 |
|---|---|---|
| 甲：独立仓 | 主仓只留 CLI/SDK，Console 独立演进 | **采用** |
| 乙：extras 分组 | `pip install openkb-eval[console]` | 不采用 |
| 丙：全部进主仓 | FastAPI + 前端构建链进主仓 | 不采用 |

理由：

1. **依赖爆炸**：FastAPI / ORM / 前端构建链会让 `pip install` 从秒级变成分钟级；
2. **第一印象**：开源用户第一眼看到的应是能跑的评测结果，而不是空管理后台；
3. **生命周期不同**：评测内核（协议冻结、低变更频率）与管理界面（高频迭代）不该绑在同一发布节奏上；
4. **存储边界**：主仓用 SQLite 单文件；企业级并发评测由 Console 配 PostgreSQL 承担。

## 后果

- 主仓 `pyproject.toml` **不引入** FastAPI、SQLAlchemy、pandas，依赖清单保持在 5 个核心包以内；
- 主仓保留 `src/openkb_eval/db/`，承载 SQLite 结果库与评测证据链（这是评测内核的一部分，不属于 Console）；
- `docs/` 中的 Web 端 PRD 与接口说明书仍作为**内部契约文档**留在本仓，供 Console 仓实现时引用；
- 两仓联调成本需由接口契约（v1.0，72 端点）兜底，接口变更须同步本仓说明书版本号；
- **待决**：`docs/` 的对外开源范围（是否仅发布 `docs/public/` 子集）需商务与法务确认后再定，本 ADR 不代为决定。
