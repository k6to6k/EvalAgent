#!/usr/bin/env bash
# 任务 03 阶段 A 演示：生成模拟 S3/S4/S5 材料 → 门禁体检 → 演练签核。
# 全部材料为模拟，不写正式台账；正式入口在真实证据/授权齐备前保持关闭。
# 用法：bash scripts/task03_s5_demo.sh [输出目录]
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
WORK="${1:-$(mktemp -d)}"
mkdir -p "$WORK"
export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
export S5_DEMO_OUT="$WORK"
CLI="python -m openkb_eval.datasets.s5_gate_cli"
FAIL=0
run() {
  local expect="$1"; local title="$2"; shift 2
  echo "### $title"
  "$@"; local code=$?
  echo "exit=$code（预期 $expect）"
  [ "$code" -eq "$expect" ] || FAIL=1
  echo
}

run 0 "1 生成可修改的模拟材料（plan.json / policy.json / evidence/*）" \
  $CLI plan --out "$WORK"

run 0 "2 门禁体检：模拟来源，正式放行必须为否" \
  $CLI run --work "$WORK"

echo "### 3 篡改一条 S3 结论（把某单元改成 fail），重跑应整体拒绝"
python - "$WORK" <<'PY'
import json, sys
from pathlib import Path
path = Path(sys.argv[1]) / "evidence" / "B-2026-11-01" / "s3.json"
data = json.loads(path.read_text(encoding="utf-8"))
data["units"][0]["verdict"] = "fail"
data["payload_sha256"] = ""
path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
print("已篡改", data["units"][0]["unit_id"])
PY
$CLI run --work "$WORK" > "$WORK/tampered.json" 2>"$WORK/tampered.err"; code=$?
echo "exit=$code（预期 0，报告内应为 blocked）"
python - "$WORK" <<'PY'
import json, sys
from pathlib import Path
report = json.loads((Path(sys.argv[1]) / "tampered.json").read_text(encoding="utf-8"))
print("release_authorized =", report["release_authorized"])
print("原因条数 =", len(report["reasons"]))
assert report["release_authorized"] is False
assert report["reasons"]
PY
[ $? -eq 0 ] || FAIL=1
echo

echo "### 4 重新生成材料，并按 v1.3 六文件生成交付包 + 演练签核（rehearsed，不入台账）"
$CLI plan --out "$WORK" >/dev/null
python - "$WORK" <<'PY'
import json, sys
from pathlib import Path
from openkb_eval.datasets import s5_gate as gate, s5_samples as samples

work = Path(sys.argv[1])
data = json.loads((work / "plan.json").read_text(encoding="utf-8"))
plan = gate.DeliveryPlan(
    dataset=data["dataset"],
    version=data["version"],
    units=tuple(data["units"]),
    budget=data["budget"],
    minimum_units=data["minimum_units"],
    delivery_dir=data["delivery_dir"],
)
request = gate.ReleaseRequest(
    batch_id=data["batch_id"], plan=plan, policy=samples.policy(unimplemented_checks=())
)
gate.write_delivery_package(plan.delivery_dir, request)
print("六文件已生成：", sorted(path.name for path in Path(plan.delivery_dir).iterdir()))
PY
[ $? -eq 0 ] || FAIL=1
$CLI rehearse --work "$WORK"; code=$?
echo "exit=$code（预期 0）"
[ "$code" -eq 0 ] || FAIL=1
echo

echo "----"
if [ "$FAIL" -eq 0 ]; then echo "全部步骤符合预期。"; else echo "存在不符合预期的步骤。"; fi
exit "$FAIL"
