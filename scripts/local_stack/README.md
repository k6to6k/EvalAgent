# 本地装配完整服务栈（非生产）

用途：在没有评测侧 tailnet 访问时，用 **真实本地/真实模型** 服务装配出可运行的五阶段链路与真实浏览器证据。它不是 FastGPT 目标，也不替代 G5 同单收益；FastGPT 仍须评测侧 8110/8900 与受控能力。

## 组成（本机回环）

| 端口 | 服务 | 来源 |
|---|---|---|
| 8120 | openkb_llama 探针（真实 WikiIndex；896 文档/11870 块） | `python -m openkb_llama` + 原 B 工作树 `kb/`、`models/`（通过未跟踪 junction 挂入本工作树，不入 git） |
| 8090 | OpenAI 兼容本地转发网关（真实 DeepSeek API，`key.env` 只在进程内读取，不写日志/仓库） | `scripts/local_stack/gateway.py` |
| 8782 | 指标管理服务（真实报告/任务/变更状态机） | `feat__metrics-probes/tools/management_service.py` |
| 8790 | 数据集目录服务 | `data/wiki_e2e/catalog_service.py` |
| 8123 | 裁判校准消费端 | `judge_consumer.py` |
| 8127 | 候选 `formal_server.py`（本地 isolated 入口；真实 runner） | `release/control.py` + `config/agent.wiki.local.yaml` + `config/adapter.openkb_probe.local.yaml` |

## 准备（一次性，运行目录放在仓库外）

1. 准备 `runtime/`：`release/control.py init --profile isolated --acceptance-mode formal --agent-config config/agent.wiki.local.yaml --shared-path <runtime外的 agent_shared_v13.sqlite3> --shared-run 668a0062a83e4ceebeb9e8a48de4e6bc --no-retest-config --judge-consumer-url http://127.0.0.1:8123 --formal-port 8127 --fresh`。
2. 共享库与指标资产：复制 `data/wiki_e2e/shared_v13.sqlite3` 两份（agent / metric）；复制 `data/wiki_e2e/{resources.json,probe_bridge.py,QA-D1.cases.jsonl,QA-D2.cases.jsonl,QA-D3.cases.jsonl}` 到一个 assets 目录；用 `make_accounts.py` 等价逻辑为 5 个指标角色生成随机令牌（明文只存运行目录 `.secrets/metric_tokens.json`，`accounts.json` 只存 SHA-256）。
3. Junction：`New-Item -ItemType Junction -Path kb -Target <原B>\kb`、`models` 同理（candidate 的 `.gitignore` 忽略；不复制 400MB 模型进仓库/交接）。
4. 启动顺序：8120 → 8790 → 8782 → 8090 → 8123 → `control start`（先设 `OPENKB_EVALAGENT_PROBE_TOKEN=openkb-test-token`、`OPENKB_EVAL_PROBE_TOKEN=openkb-test-token`、`OPENKB_EVALAGENT_METRIC_TOKEN=<operator>`、`OPENKB_EVALAGENT_LLM_API_KEY=local-loopback`、`NO_PROXY=127.0.0.1,localhost`）。

## 实测（2026-12-21）

- 真实模型：`gateway` 转发到 `https://api.deepseek.com` 的 `deepseek-flash`，返回 `"本地完整栈真实模型调用成功"`；`deepseek-v4.1-flash` 在网关内映射到上游 `deepseek-flash`。
- 真实五阶段：`RUN-20261221-0001`（QA-D3，2 轮，`completed`，121.7s）、`RUN-20261221-0002`（浏览器触发，3 轮，`completed`，135.3s）；真实 LLM 4 次、真实探针调用、真实指标任务。
- 浏览器：Chrome 抓到 PLANNING/ACTING/ATTRIBUTING 多个轮次、提案详情、登录/登出/未登录 401；截图见交接 `08_本地完整服务与实时五阶段/browser/`。
- 同单：真实 run 生成高风险提案 `proposal:bcaa95cf…`，QA1/Ops1 双签 → 目标从 `sha256:66fd36f8…` 变为 `sha256:a02f55bb…`（真实物理写入）→ Ops1 撤销 → 回滚到 `66fd36f8…`（账本 apply/rollback 各 1 次、回执非 mock）。
- 复测：因 Wiki 多跳卷只有 21 题（<100 最小可报样本，基线 `record_kind=diagnostic`），基线与新测量均不可作正式收益；`POST /retest` 返回 409 `METRIC_BASELINE_UNUSABLE`。**未用 220 条 FastGPT-gold 错配卷伪造正式基线/收益。**
- 能力预检（formal profile）：除 `baseline` 外，`probe/dataset/metric/llm/fresh_measurement/retest_config/judge_consumer/retrieval_config/retrieval_executor` 等全部可用；formal 就绪仍为 false，且 fail-closed。

## 脚本

- `gateway.py`：真实模型转发网关；密钥文件用 `--key-env` 或 `OPENKB_LOCAL_KEY_ENV` 指定（默认 `<仓库根>/key.env`，须含 `DEEPSEEK_BASE_URL` 与 `DEEPSEEK_API_KEY`，缺失时报错退出）。不含密钥。
- `browser_live.py`：真实浏览器触发并轮询五阶段、抓图；`browser_logout.py`：登录/登出/401 验证。基址用 `OPENKB_LOCAL_BASE_URL`（默认 `http://127.0.0.1:8127`），运行目录用 `OPENKB_LOCAL_STACK_DIR`（默认 `<仓库根>/_local_stack`），证据目录用 `OPENKB_LOCAL_OUT_DIR`，账号文件用 `OPENKB_LOCAL_ACCOUNTS_FILE`；浏览器可用 `--browser` / `OPENKB_BROWSER_EXECUTABLE` 指定，否则自动探测 Playwright/Chrome/Edge。
- `collect_evidence.py`：把运行 DB 摘要、操作账本、目标快照、基线摘要、服务健康、LLM 调用证明复制到交接 `08_…`（不复制账号/令牌）；输入输出用 `--stack-dir` / `OPENKB_LOCAL_STACK_DIR`、`--handoff` / `OPENKB_HANDOFF_DIR`、`--out` / `OPENKB_LOCAL_EVIDENCE_DIR` 指定。

> 运行目录、`.secrets`、指标存储、runtime 账号、日志里的敏感上下文均不进入 git/交接；不要提交 `results/evidence/wiki/*.json`（本地运行产物，已在交付前清理）。
