# app.py 接入 --shared 共享库通道 · 开发方案

> 目标：让 `app.py` 前端能直接展示「253 题共享库联调」的真实五阶段结果，把「前端」和「前后端联调」合到一条线上。
> 现状：`app.py` 的 `/api/run-live` 走的是 `--replay` 回放通道（21 题 QA-D3），**没有接 `--shared` 共享库通道**。

---

## 一、背景与结论（先讲清楚）

| 概念 | 现状 | 目标 |
|---|---|---|
| 前端页面 | `app.py` 提供 `/`、`/visualize`（`stage_demo.html`） | 保留 |
| 回放联调 | `/api/run-live` → `run_live_once()` → `load_replay_sample`（21 题） | 保留，作为对照 |
| **共享库联调** | **无前端入口**，只能命令行跑 + 读 `results/*.json` | **新增 `/api/run-shared` 路由** |

**核心发现（方案得以成立的前提）**：`run_demo()` 已经**原生支持** `shared` 参数：

```python
# demo.py 第 483 行
def run_demo(..., shared: tuple[Path, str] | None = None, ...) -> AgentRunResult:
```

内部已处理完整链路（第 539-546 行）：

```python
shared_batch = None
if shared is not None:
    shared_batch = load_shared_batch(*shared, ruleset)   # (库路径, run_code) 拆包
    replay_input = shared_batch.perception_input          # 感知输入换成共享库读回的结果
```

**所以 `app.py` 不需要重写闭环逻辑，只需把 `shared` 参数传进去，再加一个路由和前端展示。**

---

## 二、改动清单（3 处，最小侵入）

### 改动 1：`app.py` 新增 `run_shared_once()` 函数

位置：`run_live_once()`（第 272 行）旁边。

```python
# 共享库真实联调链路的固定输入
_SHARED_DB = ROOT / "data" / "wiki_e2e" / "shared_v13.sqlite3"
_SHARED_RUN_CODE_ENV = "OPENKB_SHARED_RUN_CODE"   # 允许环境变量覆盖，缺省取最新 run

def _latest_shared_run_code() -> str:
    """读共享库 run 表里最近一条 run_code（作为缺省锚定）。"""
    import sqlite3
    with sqlite3.connect(_SHARED_DB) as conn:
        row = conn.execute(
            "SELECT run_code FROM run ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
    if row is None:
        raise RuntimeError("共享库无 run 记录，请先跑批")
    return row[0]


def run_shared_once(run_id: str, run_code: str | None = None) -> tuple[dict[str, Any], str | None]:
    """执行一次**共享库联调**：智能体 --shared 读回共享库，跑五阶段。

    感知输入来自共享库（指标服务 --shared 写入的 253 题结果），
    而非 --replay 回放的 21 题。前置：共享库已初始化且指标服务已跑批。
    """
    try:
        from openkb_eval.evolve.demo import run_demo
        from openkb_eval.evolve.entry_config import load_settings
        from openkb_eval.core.models import TriggerLevel

        code = run_code or os.environ.get(_SHARED_RUN_CODE_ENV) or _latest_shared_run_code()
        settings = load_settings(str(_LIVE_CONFIG))
        started = time.perf_counter()
        result = run_demo(
            rules_path=_LIVE_RULES,
            run_id=run_id,
            settings=settings,
            trigger_level=TriggerLevel.T2,
            shared=(_SHARED_DB, code),   # 关键：走共享库，而非 replay_input
        )
        elapsed_ms = int((time.perf_counter() - started) * 1000)
    except Exception:
        return {}, traceback.format_exc(limit=3)

    payload = _build_payload(
        result.context, result.log,
        elapsed_ms=elapsed_ms,
        rules_path=_LIVE_RULES,
        scenario_key=None, scenario_label=None, expected_terminal_state=None,
    )
    # 附加共享库来源信息，前端据此显示 [SHARED-RUN] 与 run_code
    payload["input_source"] = "shared"
    payload["shared_run_code"] = code
    return payload, None
```

### 改动 2：`app.py` 新增路由 `/api/run-shared`

位置：`/api/run-live`（第 573 行）旁边。

```python
@app.get("/api/run-shared")
def api_run_shared() -> Response:
    """共享库联调入口：现场读共享库跑五阶段（等价于 CLI 的 --shared --shared-run）。"""
    run_id = request.args.get("run_id") or _next_run_id()
    run_code = request.args.get("run_code")   # 可选，缺省取共享库最新 run
    data, err = run_shared_once(run_id, run_code)
    if err is not None:
        return Response(
            json.dumps({"ok": False, "run_id": run_id, "error": err}, ensure_ascii=False),
            status=500, mimetype="application/json",
        )
    return Response(
        json.dumps({"ok": True, "run_id": run_id, "result": data}, ensure_ascii=False, indent=2),
        mimetype="application/json",
    )
```

### 改动 3：前端 `stage_demo.html` 增加「共享库」数据源切换 + shared 结果展示

- 顶部控制条增加一个「数据源」切换：`回放(21题)` / `共享库(253题)`。
- 选「共享库」时，前端 `fetch('/api/run-shared')` 替代 `fetch('/api/run-live')`。
- 新增展示块：当 `result.input_source === 'shared'` 时，渲染 `shared_run_code` 与 `result.shared`（run_code / target_id / points 列表）——即「感知阶段读到的共享库指标点」。
- 现有五阶段 / 证据 / 归因 / 提案渲染逻辑**复用不变**（`_build_payload` 产出的结构与回放一致）。

---

## 三、改动后的完整数据流（一条线）

```
指标服务 --shared 写（253 题 → shared_v13.sqlite3）
        ↓
网页点「共享库联调」→ /api/run-shared
        ↓
app.py run_shared_once() → run_demo(shared=(库, run_code))
        ↓
load_shared_batch 读回共享库 → 感知输入 = 253 题结果
        ↓
五阶段（感知→规划→行动→归因→进化）→ result
        ↓
前端展示 [SHARED-RUN] 五阶段 + 归因 + 提案
```

---

## 四、验证方式

1. **单元层面**：`app.py` 有 `/healthz`；新增逻辑可写一条 `curl /api/run-shared` 冒烟测试，断言返回 `result.input_source == "shared"`。
2. **端到端**：起三服务 + 共享库已有 run 记录后，浏览器开 `/visualize`，切到「共享库」数据源，点「重新运行」，应看到：
   - 顶部标识 `[SHARED-RUN]` + `shared_run_code`；
   - 「感知」阶段读到的 points（3 个指标点，253 题样本量）；
   - 五阶段走完（或如实停在归因 INSUFFICIENT_EVIDENCE，见下）。
3. **归因证据不足问题**（上一轮诊断出的）：真实链路跑到 `INSUFFICIENT_EVIDENCE` 是**正常终态**，不是前端 bug。前端应如实展示「归因证据不足」，而非伪装成成功。是否要「补足证据让进化产出提案」是另一个独立课题，不属于本方案范围。

---

## 五、风险与边界

| 风险 | 说明 | 兜底 |
|---|---|---|
| 共享库无 run 记录 | `run_shared_once` 会抛「无 run 记录」 | 页面显示明确错误，不白屏 |
| run_code 不存在 | 用户传了错误 run_code | `load_shared_batch` 抛错 → 500 返回错误原文 |
| 归因证据不足 | 进化空转 | 前端如实标注 `INSUFFICIENT_EVIDENCE`，不伪造提案 |
| 前端结构差异 | `result.shared` 是本次新增的字段，回放链路没有 | 前端判空处理，回放链路不受影响 |

---

## 六、工作量评估（A/B 分工）

| 改动 | 负责人（建议） | 说明 |
|---|---|---|
| 改动 1 + 2（`run_shared_once` + `/api/run-shared`） | **A（邝雯娜）** | 属 Demo 装配 / 整体链路，A 主责 |
| 改动 3（前端 `stage_demo.html`） | **B（丘钧豪）或 A** | 前端展示层，若前端归 B 则 B 做 |
| 验证（端到端冒烟） | A + B 共同 | 回归真实链路 |

> 说明：若前端 `stage_demo.html` 已在 A 的维护范围，则全部由 A 完成；若按分工「接口与工程实现」归 B，则前端部分交 B。二者解耦：A 先出 `/api/run-shared` 接口，B 据返回结构做前端，互不阻塞。

---

## 七、不做什么（边界，避免范围蔓延）

- **不重写**五阶段闭环逻辑（`run_demo` 已支持 `shared`）。
- **不改** `shared_input.py` / `demo.py`（它们已就绪）。
- **不在本方案内**解决「归因证据不足 → 进化不出提案」问题（那是数据/契约质量课题，另立方案）。
- **不删除**现有 `/api/run-live` 回放入口（保留作对照）。
