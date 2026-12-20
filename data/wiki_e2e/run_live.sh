# 【已脱敏】原件含明文令牌（探针 / 指标两个服务令牌），发布副本已改为占位符。
# 【已脱敏】运行前请先 export OPENKB_EVALAGENT_PROBE_TOKEN / OPENKB_EVALAGENT_METRIC_TOKEN。
# 【已脱敏】除上述令牌外，脚本逻辑与原件逐字一致。
#!/bin/bash
# wiki_zh 五阶段真实联调：真实模型 + 真实 Probe + 真实 Dataset + 真实 Metric
# 前置：8120 探针、8782 指标、8790 目录三个服务已启动（见第 7 节）
set -euo pipefail
cd "$(dirname "$0")/../.."
export OPENKB_EVALAGENT_PROBE_TOKEN="${OPENKB_EVALAGENT_PROBE_TOKEN:-<请填写：探针服务令牌>}"
export OPENKB_EVALAGENT_METRIC_TOKEN="${OPENKB_EVALAGENT_METRIC_TOKEN:-<请填写：指标服务令牌>}"
export PYTHONPATH=src
RUN_ID="${1:-RUN-WIKI-LIVE-009}"
python3 -m openkb_eval demo \
  --config data/wiki_e2e/agent.wiki.yaml \
  --rules data/wiki_e2e/wiki_multi_hop_rules.yaml \
  --run-id "$RUN_ID" \
  --trigger-level T2 \
  --replay-run data/wiki_e2e/RUN-20261215-WIKI-E2E.json \
  --replay-questions data/replay/adapter-20261208/eval/datasets/QA-D3/cases.jsonl \
  --replay-metric recall_multi_hop \
  --result-json "results/${RUN_ID}.json"
