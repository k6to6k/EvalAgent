#!/usr/bin/env bash
# 任务 02 演示：满额控制、来源复用、旧计划失效、替换通道、未接入类别。
# 在仓库根目录执行；台账/控制库写到临时目录，不污染仓库。
# 用法：bash scripts/task02_control_demo.sh [输出目录]
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
WORK="${1:-$(mktemp -d)}"
mkdir -p "$WORK"
export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
GEN="examples/generation"
LEDGER="$WORK/ledger.sqlite"
CONTROL="$WORK/control.sqlite"
Q="$GEN/quotas_generation.json"
CTL="python -m openkb_eval.datasets.generation_control_cli"
CONFIG="examples/generation/quotas_generation.json"
FAIL=0

run() {
  local expect="$1"; local title="$2"; shift 2
  echo "### $title"
  "$@"; local code=$?
  echo "exit=$code（预期 $expect）"
  [ "$code" -eq "$expect" ] || FAIL=1
  echo
}

# 1. 按可修改样例构造种子台账（seed_ledger.json 的 seed 数量 + 内容指纹由 make_unit 决定）
python - "$LEDGER" "$GEN/seed_ledger.json" "$Q" <<'PY'
import json, sys
from pathlib import Path
from openkb_eval.datasets import ledger as lg

db, seed_file, quota_file = sys.argv[1:4]
seed = json.loads(Path(seed_file).read_text(encoding="utf-8"))
quotas = lg.load_quotas(json.loads(Path(quota_file).read_text(encoding="utf-8")))
with lg.Ledger(db) as ledger:
    for dataset, count in seed["seed"].items():
        count = int(count)
        if count <= 0:
            continue
        record = lg.BatchRecord(
            batch_id=f"SEED-{dataset}",
            state="released",
            dataset=dataset,
            version=seed.get("version", "1.0.0"),
            units=tuple(lg.seed_units(dataset, 1, count)),
            review=lg.mock_review(f"SEED-{dataset}"),
            reason="demo seed",
        )
        ledger.submit(record, quotas=quotas, mode="mock")
    print(json.dumps(lg.summarize(ledger), ensure_ascii=False))
PY

run 0 "1 建计划：QA-D1 已 397/400，QA-D4C 由 QA-D1 派生" \
  $CTL plan --ledger "$LEDGER" --control "$CONTROL" --plan "$GEN/plan_full_mixed.json" --quotas "$Q" --config-version "$CONFIG"
run 0 "2 派发 D4C 2 个（来源题 QA-D1-0001）" \
  $CTL dispatch --ledger "$LEDGER" --control "$CONTROL" --plan-id PLAN-DEMO-001 --dataset QA-D4C --count 2 --quotas "$Q" --config-version "$CONFIG" --origin-unit QA-D1-0001 --request-id demo-d4c
run 0 "3 派发 D1 3 个（余额只剩 3）" \
  $CTL dispatch --ledger "$LEDGER" --control "$CONTROL" --plan-id PLAN-DEMO-001 --dataset QA-D1 --count 3 --quotas "$Q" --config-version "$CONFIG" --request-id demo-d1
run 1 "4 再派发 D1 1 个（余额已占满）" \
  $CTL dispatch --ledger "$LEDGER" --control "$CONTROL" --plan-id PLAN-DEMO-001 --dataset QA-D1 --count 1 --quotas "$Q" --config-version "$CONFIG" --request-id demo-d1-extra
run 0 "5 结果：D4C 1 个通过" \
  $CTL result --control "$CONTROL" --plan-id PLAN-DEMO-001 --result-id "PLAN-DEMO-001#QA-D4C#1" --dataset QA-D4C --state passed --unit-id QA-D4C-0001
run 0 "6 同一结果重复回调（不计两次）" \
  $CTL result --control "$CONTROL" --plan-id PLAN-DEMO-001 --result-id "PLAN-DEMO-001#QA-D4C#1" --dataset QA-D4C --state passed --unit-id QA-D4C-0001
echo "### 7 用任务 01 批次入账 QA-D4C-0001（演示账本，模拟审核证据）"
python - "$LEDGER" "$Q" <<'PY'
import json, sys
from pathlib import Path
from openkb_eval.datasets import ledger as lg
db, quota_file = sys.argv[1:3]
quotas = lg.load_quotas(json.loads(Path(quota_file).read_text(encoding="utf-8")))
unit = lg.make_unit("QA-D4C", 1)
with lg.Ledger(db) as ledger:
    ledger.submit(
        lg.BatchRecord(batch_id="DEMO-D4C", state="released", dataset="QA-D4C",
                       version="1.0.0", units=(unit,), review=lg.mock_review("DEMO-D4C")),
        quotas=quotas, mode="mock")
print("admitted", unit.unit_id)
PY
run 0 "7b 任务 01 已入账后结算待入账结果" \
  $CTL settle --control "$CONTROL" --ledger "$LEDGER" --plan-id PLAN-DEMO-001
run 0 "8 查看预算" \
  $CTL budget --ledger "$LEDGER" --control "$CONTROL" --plan-id PLAN-DEMO-001 --quotas "$Q" --config-version "$CONFIG"

echo "### 9 用其他批次让 QA-D1 满额"
python - "$LEDGER" "$Q" "$GEN/seed_ledger.json" <<'PY'
import json, sys
from pathlib import Path
from openkb_eval.datasets import ledger as lg
db, quota_file, seed_file = sys.argv[1:4]
quotas = lg.load_quotas(json.loads(Path(quota_file).read_text(encoding="utf-8")))
seed = json.loads(Path(seed_file).read_text(encoding="utf-8"))
seed_version = str(seed.get("version", "1.0.0"))
seed_count = int(seed["seed"].get("QA-D1", 0))
fill = int(quotas["QA-D1"]) - seed_count
with lg.Ledger(db) as ledger:
    ledger.submit(
        lg.BatchRecord(batch_id="OTHER", state="released", dataset="QA-D1", version="1.1.0",
                       previous_version=seed_version, change_kind="expand",
                       units=tuple(lg.seed_units("QA-D1", seed_count + 1, fill)),
                       review=lg.mock_review("OTHER")),
        quotas=quotas, mode="mock")
PY
run 1 "10 用旧计划继续派发（台账已变化，应拒绝）" \
  $CTL dispatch --ledger "$LEDGER" --control "$CONTROL" --plan-id PLAN-DEMO-001 --dataset QA-D1 --count 1 --quotas "$Q" --config-version "$CONFIG" --request-id demo-d1-extra
echo "### 11 PRIVATE 等量替换计划（QA-D3 退役 0001/0002，等量新增 2 个）"
  $CTL plan --ledger "$LEDGER" --control "$CONTROL" --plan "$GEN/plan_private_swap.json" --quotas "$Q" --config-version "$CONFIG"
run 0 "12 派发替换候选 2 个" \
  $CTL dispatch --ledger "$LEDGER" --control "$CONTROL" --plan-id PLAN-DEMO-002 --dataset QA-D3 --count 2 --quotas "$Q" --config-version "$CONFIG" --request-id demo-swap
run 2 "13 SEC 生成器未接入（明确拒绝）" \
  $CTL plan --ledger "$LEDGER" --control "$CONTROL" --plan "$GEN/plan_unwired_sec.json" --quotas "$Q" --config-version "$CONFIG"
run 1 "14 同一 request_id 改参数重试（冲突拒绝）" \
  $CTL dispatch --ledger "$LEDGER" --control "$CONTROL" --plan-id PLAN-DEMO-001 --dataset QA-D4C --count 1 --quotas "$Q" --config-version "$CONFIG" --request-id demo-d4c
run 0 "15 计划状态" \
  $CTL status --ledger "$LEDGER" --control "$CONTROL" --plan-id PLAN-DEMO-001

echo "----"
if [ "$FAIL" -eq 0 ]; then echo "全部步骤符合预期。"; else echo "存在不符合预期的步骤。"; fi
exit "$FAIL"
