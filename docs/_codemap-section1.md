## 1 评测框架 · 顶层

顶层只放**入口与服务**，不放业务逻辑。业务在 `src/openkb_eval/`，数据在 `eval/`，
前端在 `web/`。**2026-12-07 清理后只剩一个可执行入口。**

### 1.1 唯一入口：`serve.py`

| 项 | 值 |
|---|---|
| 行数 | 约 120 |
| 入口函数 | `main()` |
| 作用 | 起只读控制台（:8100），拉 `openkb_eval.service.app` |

它做四件事，顺序不能乱：

```python
1. sys.path 注入 src/          # 否则 RUN 详情页 ModuleNotFoundError
2. 设两个环境变量                # OPENKB_WEB_DIR / OPENKB_EVAL_ROOT
3. _preflight()                # 检查嵌入模型与 kb/ 在不在
4. 定检索器 → 预热 → uvicorn
```

2026-12-08 起控制台**不再依赖被测系统**：原来的 `dashboard.py` 在被测系统包里
（起控制台必须先装 openkb，交付包里起不来），现已重写为 `src/openkb_eval/service.py`，
只依赖 fastapi / uvicorn / pyyaml。

第 3 步 `_preflight()` 不阻止启动，而是把“缺什么、怎么补”直接打出来：

```
！运行时数据不完整：/ui 能打开，但真实问答、检索与部分测试会失败。
  - 缺嵌入模型：D:/openkb-facade/models/bge-base-zh-v1.5
    影响：dense 检索与向量建库；bm25 不受影响
    下载：huggingface-cli download BAAI/bge-base-zh-v1.5 --local-dir ...
```

第 4 步有降级：模型 `config.json` 不在 → 自动退 `bm25`，并明说“缺嵌入模型”，
**不假装 dense 可用**。

### 1.2 配置文件

`config.yaml` 六段，全部有默认值（`openkb/config.py` 的 `_DEFAULTS` 兜底）：

| 段 | 关键键 | 作用 |
|---|---|---|
| `server` | `host: 127.0.0.1`、`port: 8100` | 服务监听 |
| `embedding` | `device: auto`、`batch_size: 32` | 嵌入模型运行参数 |
| `retrieval` | `retriever: dense`、`top_k: 4` | 默认检索器与深度 |
| `answer` | `mode: extract`、`abstain_threshold: 0.0`、`min_top_score: 0.5` | 被测方的答案口径与拒答阈值 |
| `llm` | `base_url`、`model`、`api_key`、`temperature: 0`、`seed: 42` | 生成式答案所需配置（留空则只能用 extract） |
| `probe` | `enabled`、`token`、`version`、`inject.{enabled,token}`、`audit_scopes[8]` | `/probe/v1` 契约开关 |

两个坑：

- `answer.abstain_threshold: 0.0` 等于**永不拒答**，拒答准确率必然为 0——配置事实，不是 bug。
- `probe.inject.enabled` + 专用令牌，三者同时满足才允许注入；默认关闭是刻意的。

`pyproject.toml` 只打包 `src/openkb_eval`。`openkb` 不在包内，走
`pip install -e D:/openkb-facade` 安装。

### 1.3 目录：谁写、谁读

| 目录 | 内容 | 谁写 | 谁读 |
|---|---|---|---|
| `web/` | `console.html`（单文件控制台） | 手写 | `openkb_eval/service.py` 靠 `OPENKB_WEB_DIR` |
| `adapters/` | 4 个真实适配器 + `_templates/` 5 个平台模板 | 手写 | `scripts/metrics_run_adapter.py` |
| `eval/` | 8 个子目录（见下） | 各评测脚本 | 控制台、报告模块 |
| `docs/` | 设计、交付、周报、ER 图、契约 | 手写 | 人 |
| `adr/` | `0001-structure-first.md` | 手写 | 人 |

**已移除**：`data/`（语料移 `D:/openkb-facade/hnu_grad_src/`，快照移 _trash）、
`logs/`、`tools/`、`samples/`（最小示例资料，2026-12-08 移出，后续重建）。

**`eval/` 现存 8 个子目录**：

```
runs/         29 项  RUN-*.{json,md}，一次评测一份
datasets/     14 套  题库：HNU-GRAD-mini、QA-D1..D6、SEC-D1..D5、BUSINESS
conformance/   8 项  一致性套件归档
changelog/     3 项  各库变更日志
metrics/       2 项  指标变化日志
snapshots/     1 项  指标快照时序
proposals/     2 项  进化提案队列与决策
samples/       1 项  样例题
```

**`web/` 只有 8 个容器**（`nav`、`railFoot`、`title`、`subtitle`、`topbarRight`、
`view`、`mask`、`drawer`），所有视图由 `app.js` 按 `location.hash` 渲染进 `view`。
加页签通常只改 `app.js`，不动 HTML。

### 1.4 依赖链

```
serve.py
 └─ openkb.service.app        FastAPI（在 facade）
     └─ openkb.dashboard      读 eval/ 与 adapters/（靠 OPENKB_EVAL_ROOT）
         └─ web/              静态资源（靠 OPENKB_WEB_DIR）
```

`serve.py` 不实现任何接口，只做路径准备与降级决策，然后交给 uvicorn。
