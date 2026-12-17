#!/usr/bin/env bash
# 任务 01 CLI 演示（v2）：在仓库根目录执行，台账写到临时目录，不污染仓库。
# 用法：bash scripts/task01_cli_demo.sh [输出目录]
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
WORK="${1:-$(mktemp -d)}"
mkdir -p "$WORK"
DB="$WORK/ledger.sqlite"
Q="examples/ledger/quotas_sample.json"
CLI="python -m openkb_eval.datasets.ledger_cli"
# 未安装本包时也能在仓库根目录直接运行
export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
FAIL=0

run() {
  local expect="$1"; local title="$2"; shift 2
  echo "### $title"
  "$@"; local code=$?
  echo "exit=$code（预期 $expect）"
  [ "$code" -eq "$expect" ] || FAIL=1
  echo
}

echo "台账：$DB"
run 0 "1 首版入账（4 个单元，模拟账本）"       $CLI submit --db "$DB" --batch "examples/ledger/01_首版_正式入账.json" --quotas "$Q"
run 0 "2 重复提交同一批（只计一次）"           $CLI submit --db "$DB" --batch "examples/ledger/01_首版_正式入账.json" --quotas "$Q"
run 2 "3 只改汇总数量（明细 2 / 汇总 6）"      $CLI submit --db "$DB" --batch "examples/ledger/02_只改汇总数量_应被拒绝.json" --quotas "$Q"
run 0 "4 扩容 2 个（1.1.0）"                  $CLI submit --db "$DB" --batch "examples/ledger/03_扩容_多2个.json" --quotas "$Q"
run 0 "5 等量替换（退役 2 新增 2，1.1.1）"     $CLI submit --db "$DB" --batch "examples/ledger/04_等量替换_退役2新增2.json" --quotas "$Q"
run 0 "6 草案（不计入有效规模）"               $CLI submit --db "$DB" --batch "examples/ledger/05_草案_不计入有效规模.json" --mode mock
run 2 "7 正式账本 + 自报审核策略（应被拒绝）"   $CLI submit --db "$WORK/official.sqlite" --batch "examples/ledger/06_正式账本_无生效审核策略_应被拒绝.json" --quotas "$Q" --mode official
run 0 "8 历史版本快照 1.0.0（4 个）"           $CLI effective --db "$DB" --dataset SEC-D1 --version 1.0.0
run 0 "9 历史版本快照 1.1.1（6 个）"           $CLI effective --db "$DB" --dataset SEC-D1 --version 1.1.1
run 0 "10 草案预检（可执行性）"                $CLI preview --db "$DB" --batch "examples/ledger/05_草案_不计入有效规模.json" --mode mock
run 0 "11 汇总"                                $CLI summary --db "$DB"
run 0 "12 历史批次"                            $CLI history --db "$DB" --dataset SEC-D1
run 0 "13 退役单元"                            $CLI retired --db "$DB" --dataset SEC-D1

echo "----"
if [ "$FAIL" -eq 0 ]; then echo "全部步骤符合预期。"; else echo "存在不符合预期的步骤。"; fi
exit "$FAIL"
