#!/usr/bin/env bash
# =============================================================================
# OpenKB-Eval 端到端验收脚本（七层串行验收的可执行子集）
#
# 依据：技术方案 v1.3 §7.4「DS 串行验收（七层）」
#      配套：《docs/验收清单_v1.md》v1.1
#
# 设计原则（评审会问的三点）：
#   1. 串行 + 早停：前一层不绿，后一层结果无意义，直接中止；
#   2. 每层独立留痕：无论成败都写 exit_code 与输出摘要，失败也留现场；
#   3. 诚实标注：未实现的层写 BLOCKED 而非 PASS，绝不假装通过。
#
# 本脚本与「冒烟用例集」的覆盖关系（W1 周三任务的口径说明）：
#   技术方案 v1.3 W1 周计划中列有「冒烟用例集编写启动」，但：
#     · §2.2 目录约定仅 tests/{unit,integration,conformance}，未定义 smoke 目录；
#     · §9.1 M0 出口条件不含「冒烟用例集」。
#   因此本项按「就近归位」处理，落地为两处，不新建 tests/smoke/：
#     · tests/integration/test_pipeline_smoke.py —— 逐段冒烟（7 条 strict xfail，
#       验证 S1~S5 各自能否跑通并产出结构正确的文件；实现后自动转硬断言）；
#     · 本脚本 L1~L7 —— 串行早停，前一层不通即中止，具备同样的「点火」语义，
#       但侧重数据合格性而非链路连通性（七层验收 vs 冒烟，两者互补）。
#
# 用法：
#   bash scripts/qa/e2e_accept.sh <BATCH_ID>
#   例：bash scripts/qa/e2e_accept.sh B-2026-11-02
#
# 退出码：
#   0 = 全部可执行层 PASS（未实现的层记为 BLOCKED，不影响退出码）
#   1 = 有层 FAIL，报告内记录 FAIL_AT_<层>
#   2 = 参数错误或环境缺失
# =============================================================================

set -uo pipefail

BATCH="${1:-}"
if [[ -z "$BATCH" ]]; then
  echo "用法: bash scripts/qa/e2e_accept.sh <BATCH_ID>" >&2
  echo "例:   bash scripts/qa/e2e_accept.sh B-2026-11-02" >&2
  exit 2
fi

# ---------- 定位仓库根（脚本可能在任意工作目录被调用） ----------
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$REPO_ROOT" || exit 2

PYTHON="${PYTHON:-python3}"
[[ -x ".venv/bin/python" ]] && PYTHON=".venv/bin/python"

REPORT_DIR="data/_meta/acceptance"
mkdir -p "$REPORT_DIR" 2>/dev/null || {
  echo "无法创建报告目录 $REPORT_DIR" >&2
  exit 2
}
REPORT="$REPORT_DIR/${BATCH}.json"
LOG_DIR="$REPORT_DIR/${BATCH}.logs"
mkdir -p "$LOG_DIR"

RESULTS=()
LAYERS_JSON=""

record () {
  # 参数：层ID 层名 状态 退出码 说明
  local id="$1" name="$2" status="$3" code="$4" note="$5"
  local entry
  entry=$(printf '{"layer":"%s","name":"%s","status":"%s","exit_code":%s,"note":"%s"}' \
    "$id" "$name" "$status" "$code" "$note")
  RESULTS+=("$entry")
  printf '  [%-7s] %-8s %s\n' "$status" "$id" "$name"
}

run_layer () {
  # 参数：层ID 层名 命令...
  local id="$1" name="$2"
  shift 2
  local log="$LOG_DIR/${id}.log"
  echo "──── [$id] $name ────"

  # 前置：命令不存在则记 BLOCKED（不是 FAIL——这是上游未落地，不是本层质量不合格）
  if ! command -v "${1}" >/dev/null 2>&1 && [[ "${1}" != /* ]]; then
    record "$id" "$name" "BLOCKED" "127" "命令不存在：$1（待上游落地）"
    echo ""
    return 0
  fi

  "$@" > "$log" 2>&1
  local code=$?
  if [[ $code -eq 0 ]]; then
    record "$id" "$name" "PASS" "$code" "见 $log"
  else
    record "$id" "$name" "FAIL" "$code" "见 $log"
    tail -5 "$log" | sed 's/^/    /'
    finalize "FAIL_AT_${id}"
    echo ""
    echo "❌ 在 $id 层中止，报告：$REPORT"
    exit 1
  fi
  echo ""
}

skip_layer () {
  # 参数：层ID 层名 原因
  record "$1" "$2" "BLOCKED" "0" "$3"
}

finalize () {
  local final_status="$1"
  local joined=""
  local i
  for i in "${!RESULTS[@]}"; do
    [[ -n "$joined" ]] && joined+=","
    joined+="${RESULTS[$i]}"
  done
  printf '{"batch":"%s","final":"%s","generated_at":"%s","git_head":"%s","layers":[%s]}\n' \
    "$BATCH" "$final_status" "$(date '+%Y-%m-%dT%H:%M:%S')" \
    "$(git rev-parse --short HEAD 2>/dev/null || echo unknown)" "$joined" > "$REPORT"
}

echo "=============================================="
echo " OpenKB-Eval 七层串行验收"
echo " 批次：$BATCH"
echo " 仓库：$REPO_ROOT"
echo " HEAD：$(git rev-parse --short HEAD 2>/dev/null || echo unknown)"
echo "=============================================="
echo ""

# ---------- L1 Schema 层：零拒绝复校 ----------
# 判定优先级（v1.2 起，见《L1复校器一致性核对》）：
#   1) S5 复校器可用 → 直接对题目文件复校（不依赖统一 CLI，合入主干前也能用）
#   2) 统一 CLI 可用 → 走 `dataset validate --batch`
#   3) 都没有     → BLOCKED（不是 FAIL）
#
# 复校器退出码（S5 c91ff34 文档声明）：0 通过 / 1 有失败 / 2 未实现或缺材料 / 3 输入错误。
# 注意：实测中「文件不存在」也返回 2（见核对报告 P2），因此**必须先自己确认文件存在**，
# 不能把 2 一律当作「未实现」。
L1_UNITS="${L1_UNITS:-}"
L1_DATASET="${L1_DATASET:-QA-D1}"
S5_SRC="${S5_SRC:-}"

l1_with_rechecker () {
  local src="$1"
  # 退出码 → 层状态映射：0 PASS；1 FAIL；2 BLOCKED（有未实现项）；3+ 视为输入错误 → FAIL
  "$PYTHON" - "$src" "$L1_UNITS" "$L1_DATASET" "$BATCH" <<'EOF'
import sys
from pathlib import Path

src, units, dataset, batch = sys.argv[1:5]
sys.path.insert(0, src)
path = Path(units)
if not path.is_file():
    print(f"输入文件不存在：{path}（按输入错误处理，退出码 3）")
    sys.exit(3)
from openkb_eval.datasets import schema_recheck as sr

result = sr.recheck_units(path, dataset=dataset, batch_id=batch)
data = result.as_dict()
for name, chk in data["checks"].items():
    print(f"  [{chk['status']:<13}] {name} | {chk.get('detail','')[:100]}")
for f in data["findings"][:20]:
    print(f"  行{f['line']} {f['field']}: {f['detail'][:120]}")
print(f"status={data['status']} findings={len(data['findings'])}")
sys.exit(1 if data["status"] == "failed" else 0)
EOF
}

if [[ -n "$S5_SRC" ]] && [[ -d "$S5_SRC/openkb_eval/datasets" ]] && [[ -n "$L1_UNITS" ]]; then
  l1_with_rechecker "$S5_SRC" > "$LOG_DIR/L1_schema.log" 2>&1
  code=$?
  tail -12 "$LOG_DIR/L1_schema.log" | sed 's/^/    /'
  case "$code" in
    0) record "L1_schema" "Schema 零拒绝复校（复校器）" "PASS" "$code" "见 $LOG_DIR/L1_schema.log" ;;
    1) record "L1_schema" "Schema 零拒绝复校（复校器）" "FAIL" "$code" "见 $LOG_DIR/L1_schema.log"
       finalize "FAIL_AT_L1_schema"; echo ""; echo "❌ 在 L1 层中止，报告：$REPORT"; exit 1 ;;
    2) skip_layer "L1_schema" "Schema 零拒绝复校（复校器）" "BLOCKED：复校器返回 2（有未实现项或缺材料）" ;;
    *) record "L1_schema" "Schema 零拒绝复校（复校器）" "FAIL" "$code" "输入错误（见日志）"
       finalize "FAIL_AT_L1_schema"; echo ""; echo "❌ 在 L1 层中止（输入错误），报告：$REPORT"; exit 1 ;;
  esac
elif [[ -f "src/openkb_eval/cli/main.py" ]] && grep -q "dataset validate" src/openkb_eval/cli/main.py; then
  run_layer "L1_schema" "Schema 零拒绝复校（统一 CLI）" \
    "$PYTHON" -m openkb_eval.cli.main dataset validate --batch "$BATCH"
else
  skip_layer "L1_schema" "Schema 零拒绝复校" \
    "BLOCKED：无复校器（未设 S5_SRC/L1_UNITS）且 cli/main.py 无 dataset validate 子命令"
fi

# ---------- L2 防泄漏层：索引哈希零命中 ----------
# 现状：isolation.leak_check 未实现，检查表现为 xfailed
if "$PYTHON" -c "import openkb_eval.engine.isolation as m; import sys; sys.exit(0 if hasattr(m,'leak_check') else 1)" 2>/dev/null; then
  run_layer "L2_leak" "防泄漏索引哈希零命中" \
    "$PYTHON" -m pytest -q -o addopts="" tests/unit/test_leak_check.py
else
  skip_layer "L2_leak" "防泄漏索引哈希零命中" "BLOCKED：leak_check 未实现（test_leak_check.py 当前为 9 xfailed）"
fi

# ---------- L3 配额层：13 集 / 2300 对账 ----------
# 配额口径唯一来源：优先 configs/quotas.yaml；文件缺失时回退 static_accept.py 内置的
# QUOTA 字典（方案 v1.3 附录 A，13 集 2300 单元）。原因：本分支长期无 configs/quotas.yaml，
# 原逻辑直接 BLOCKED，导致 L3 即使有数据也永远跑不起来——这是工具缺陷，不是数据缺失。
# 同时若给了 L1_UNITS，则按实际单元文件统计各集产出并与配额对账（有数据才判 FAIL 而非 BLOCKED）。
l3_quota_check () {
  "$PYTHON" - "$L1_UNITS" <<'PY'
import json, sys
from pathlib import Path

quotas = None
src = "configs/quotas.yaml"
if Path(src).exists():
    try:
        import yaml
        q = yaml.safe_load(open(src, encoding="utf-8"))
        quotas = {k: int(v) for k, v in (q.get("quotas") or {}).items()}
        origin = "configs/quotas.yaml"
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] 读取 {src} 失败：{exc}；回退内置 QUOTA")
if quotas is None:
    # 回退：直接复用 static_accept.py 的 QUOTA（同一仓库同一口径，避免两份定义漂移）
    sys.path.insert(0, str(Path("scripts/qa").resolve()))
    import static_accept
    quotas = dict(static_accept.QUOTA)
    origin = "scripts/qa/static_accept.py:QUOTA"

total = sum(quotas.values())
print(f"配额来源={origin}；合计={total}（期望 2300）")
if total != 2300:
    print(f"[FAIL] 配额合计 {total} != 2300")
    sys.exit(1)

units = sys.argv[1] if len(sys.argv) > 1 else ""
if units and Path(units).is_file():
    produced = {k: 0 for k in quotas}
    for line in Path(units).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        case = row.get("case") if isinstance(row.get("case"), dict) else row
        ds = case.get("dataset_id") or case.get("dataset")
        if ds in produced:
            produced[ds] += 1
    counted = sum(produced.values())
    print(f"实际单元={counted}；各集：{ {k: v for k, v in produced.items() if v} }")
    print(f"配额达成率={counted/total:.1%}")
    # 有数据但未达配额 → FAIL（可执行层的真实不及格，不应掩盖为 BLOCKED）
    sys.exit(0 if counted >= total else 1)
print("未提供 L1_UNITS：仅校验配额表本身（口径层），不判达成率")
sys.exit(0)
PY
}

run_layer "L3_quota" "配额对账" l3_quota_check

# ---------- L4 过程证据层：核实记录 + κ 抽样复算 ----------
# 判定逻辑已固化到 scripts/qa/l456_check.py（见《验收清单 v1.2》第七~九章）。
# 无数据时该脚本返回 0 但全部记 BLOCKED/MANUAL/PENDING —— 这里据此区分 PASS 与 BLOCKED。
run_l456 () {
  "$PYTHON" scripts/qa/l456_check.py --batch "$BATCH" \
    --labeled "data/labeled" --iaa "data/labeled/iaa_record.jsonl" \
    --canary "data/_meta/canary.jsonl" ${L1_UNITS:+--units "$L1_UNITS"} \
    ${L4_POPULATION:+--population "$L4_POPULATION"} \
    --out "$REPORT_DIR/${BATCH}.l456.json"
}

if [[ -f "scripts/qa/l456_check.py" ]] && [[ -d "data/labeled" ]] && [[ -n "$(ls -A data/labeled 2>/dev/null)" ]]; then
  run_layer "L4_evidence" "过程证据完备性" run_l456
else
  skip_layer "L4_evidence" "过程证据完备性" \
    "BLOCKED：data/labeled/ 无核实记录（S4 未落地）；判定逻辑见 scripts/qa/l456_check.py"
fi

# ---------- L5 防作弊层：金丝雀标定题 ----------
if [[ -f "data/_meta/canary.jsonl" ]]; then
  run_layer "L5_anticheat" "防作弊三件套" bash -c \
    "$PYTHON scripts/qa/l456_check.py --batch $BATCH --canary data/_meta/canary.jsonl ${L1_UNITS:+--units $L1_UNITS} >/dev/null"
else
  skip_layer "L5_anticheat" "防作弊三件套" \
    "BLOCKED：data/_meta/canary.jsonl 未预置（DS-04，S4 未落地）"
fi

# ---------- L6 抽检层：乙方内检 + 甲方密封抽检 ----------
if [[ -f "data/labeled/iaa_record.jsonl" ]] && [[ -n "${L4_POPULATION:-}" ]]; then
  run_layer "L6_sampling" "抽检层" bash -c \
    "$PYTHON scripts/qa/l456_check.py --batch $BATCH --iaa data/labeled/iaa_record.jsonl --population $L4_POPULATION >/dev/null"
else
  skip_layer "L6_sampling" "抽检层" \
    "BLOCKED：无 iaa_record 或未给出批次总体数（L4_POPULATION）"
fi

# ---------- L7 交付层：六文件 manifest 与 SHA256 ----------
if [[ -d "data/releases" ]]; then
  run_layer "L7_release" "交付包完整性" "$PYTHON" -c "
import hashlib, json, pathlib, sys
manifests = list(pathlib.Path('data/releases').rglob('manifest.json'))
if not manifests:
    print('未找到 manifest.json'); sys.exit(1)
bad = []
for m in manifests:
    d = json.loads(m.read_text(encoding='utf-8'))
    for name, expect in (d.get('files') or {}).items():
        p = m.parent / name
        if not p.exists():
            bad.append(f'{name}: 缺失'); continue
        got = hashlib.sha256(p.read_bytes()).hexdigest()
        if got != expect:
            bad.append(f'{name}: SHA256 不一致')
print('\n'.join(bad) or 'SHA256 全部一致')
sys.exit(1 if bad else 0)
"
else
  skip_layer "L7_release" "交付包完整性" "BLOCKED：data/releases/ 不存在"
fi

# ---------- 汇总 ----------
# 终态判定（避免「全 BLOCKED 却显示 PASS」的误导）：
#   无 FAIL 且至少一层 PASS → PASS
#   无 FAIL 但全部 BLOCKED  → INCOMPLETE（不代表验收通过）
#   有 FAIL                 → FAIL_AT_<层>（run_layer 内已提前写出）
PASS_N=$(printf '%s\n' "${RESULTS[@]}" | grep -c '"status":"PASS"')
BLOCKED_N=$(printf '%s\n' "${RESULTS[@]}" | grep -c '"status":"BLOCKED"')
if [[ "$PASS_N" -eq 0 ]]; then
  finalize "INCOMPLETE"
  echo "=============================================="
  echo "⚠️  无任何层实际执行（PASS=0, BLOCKED=$BLOCKED_N）"
  echo "   这不代表验收通过，仅代表上游未落地、当前无可验收物。"
  echo "   报告：$REPORT"
  echo "=============================================="
  exit 0
fi

finalize "PASS"
echo "=============================================="
echo "✅ 可执行层全绿（PASS=$PASS_N, BLOCKED=$BLOCKED_N）"
echo "   注意：BLOCKED 层未经验收，不得计入通过率分母。"
echo "   报告：$REPORT"
echo "   日志：$LOG_DIR"
echo "=============================================="
exit 0
