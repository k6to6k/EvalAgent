"""向共享库补种「联调构造批次」，让 4 个演示场景都能触发 incident → 跑通闭环。

【数据性质声明】本脚本产出的 ②③④ 三条 FORMAL 批次是**联调构造数据，不是真实评测结果**：
没有执行探针、没有逐题证据，仅复制真实批次的 caliber 口径模板后改写 status/值/样本量，
证据引用（evidence_refs / scoring_evidence_refs）一律清空。仅用于演示五阶段链路，
不得作为真实劣化结论或验收证据；真实评测批次只有 ①（``668a0062…``）。

背景
----
``shared_input._read_point`` 只认可 ``record_kind=formal``、``scope.status∈{green,yellow,red}``、
``diagnostic_id=None``、``material_origin≠synthetic`` 的「正式批次」。当前只有多跳
（``668a0062``，multi_hop=red）满足，其余场景（同域/跨域/三指标对照）都因「诊断批」或
「样本量不足出灯」被读成 UNCERTAIN，感知阶段直接判不可用 → 不触发。

本脚本复用现有 run_metric 的 caliber scope 模板（真实指纹/口径不变），只改
关键字段为正式口径，再按场景补种 3 条 formal 批次（联调构造）：

    ② 同域检索召回略低于阈值  : recall_in_domain  0.9844  green  (QA-D1, 192)
    ③ 跨域检索召回劣化        : recall_cross_domain 0.55    red    (QA-D2, 40)   # 联调造劣化值
    ④ 三指标对照诊断          : multi_hop 0.0952 red + in_domain 0.9844 green + cross 1.0 green

用法::

    python seed_scenario_batches.py                       # 对共享库执行
    python seed_scenario_batches.py --db <副本路径>        # 先在副本上试跑

每次执行会按上次生成的锚点（记录在 ``seed_scenario_batches.state.json``，首次为
早期手工构造的三条 FORMAL 批次）先删除旧构造批次，再重新种入，保证可重复执行。
库内另有一条早期遗留 FORMAL 批次（run 48）不在本脚本管理范围，不会被删除。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

DB = Path(__file__).with_name("shared_v13.sqlite3")
STATE = Path(__file__).with_name("seed_scenario_batches.state.json")

# 本脚本首次执行前，共享库中已有的三条手工构造的 FORMAL 批次（待清理）
LEGACY_SEEDED_RUN_CODES = (
    "FORMAL-453e901426e844e7bb107e0546fd30ba",  # ② 同域
    "FORMAL-368863ce244e4f4da1543214be090f28",  # ③ 跨域
    "FORMAL-d82d967c9fb6418aa5d4d3f09befe94c",  # ④ 三指标
)

SYSTEM_ID = 1
ADAPTER_ID = 1
ADAPTER_CODE = "openkb-probe"
ADAPTER_NAME = "OpenKB 探针适配器"

# 每卷数据集 id / 版本 / 题量
DATASETS = {
    "QA-D1": (1, "wiki-v1", 192),
    "QA-D2": (2, "wiki-v1", 40),
    "QA-D3": (3, "wiki-v1", 21),
}

# 来源锚点（复用其 caliber scope 模板）
SOURCES = {
    "recall_multi_hop": "668a0062a83e4ceebeb9e8a48de4e6bc",
    "recall_in_domain": "f3b1f0ec73be4890821b36e427cdf470",
    "recall_cross_domain": "6686717da73c436388dc197220b36aca",
}


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _load_source_caliber(conn: sqlite3.Connection, metric_code: str) -> dict:
    row = conn.execute(
        """SELECT m.caliber_json FROM run_metric m JOIN run r ON r.id = m.run_id
           WHERE m.metric_code = ? AND r.run_code = ?""",
        (metric_code, SOURCES[metric_code]),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"来源锚点缺 {metric_code}（{SOURCES[metric_code]}）")
    return json.loads(row[0])


def _formalize(caliber: dict, *, status: str, value: float, sample: int,
               ci_lower: float, ci_upper: float) -> tuple[dict, dict]:
    """取 scope 模板并改为正式口径：无 diagnostic_id、formal、指定 status/值/样本。"""
    caliber = json.loads(json.dumps(caliber))  # 深拷贝
    caliber["diagnostic_id"] = None
    scope = caliber["scopes"][0]
    scope["diagnostic_id"] = None
    scope["record_kind"] = "formal"
    scope["status"] = status
    scope["reason"] = None
    scope["value"] = value
    scope["sample"] = {
        "valid_count": sample,
        "total_count": sample,
        "excluded_count": 0,
        "scanned_count": None,
    }
    scope["confidence_interval"] = {
        "level": 0.95,
        "lower": ci_lower,
        "upper": ci_upper,
        "method": "percentile_bootstrap_95",
    }
    scope["coverage"] = {
        "complete": True,
        "counted_count": sample,
        "selected_count": sample,
        "successful_probe_count": sample,
        "probe_coverage": 1.0,
        "policy": "strict-probe-completion-v1",
    }
    if "provenance" in scope:
        scope["provenance"]["material_origin"] = "registered_resources"
    # 联调构造批次没有自身真实证据：清空照抄来的来源批次引用，避免误挂真实证据
    if "evidence_refs" in scope:
        scope["evidence_refs"] = []
    if "scoring_evidence_refs" in scope:
        scope["scoring_evidence_refs"] = []
    if "evidence_refs" in caliber:
        caliber["evidence_refs"] = []
    if "scoring_evidence_refs" in caliber:
        caliber["scoring_evidence_refs"] = []
    return caliber, scope


def seed_run(conn: sqlite3.Connection, specs: list[tuple[str, str, float, int, float, float]]) -> str:
    """写一条 formal run，specs = [(metric_code, status, value, sample, ci_lower, ci_upper)]"""
    now = datetime.now(timezone.utc)
    started = now - timedelta(seconds=30)
    finished = now
    run_code = "FORMAL-" + uuid4().hex

    dataset_codes = sorted({_dataset_for(m[0]) for m in specs})

    cur = conn.execute(
        """INSERT INTO run(run_code, adapter_id, adapter_code_snapshot, adapter_name_snapshot,
           level, trigger_mode, status, report_format, progress, metric_total, metric_done,
           llm_call_count, llm_call_limit, started_at, finished_at, duration_ms, operator, created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            run_code, ADAPTER_ID, ADAPTER_CODE, ADAPTER_NAME,
            "T2", "manual", "completed", "markdown", 1.0, len(specs), len(specs),
            0, 0, _iso(started), _iso(finished),
            int((finished - started).total_seconds() * 1000), "operator", _iso(started),
        ),
    )
    run_id = cur.lastrowid
    assert run_id is not None

    conn.execute(
        "INSERT INTO run_log(run_id, seq, ts, level, message) VALUES(?,1,?,?,?)",
        (run_id, _iso(started), "info",
         json.dumps({"diagnostic_id": None, "stage": "started"}, ensure_ascii=False)),
    )
    for code in sorted(dataset_codes):
        ds_id, version, total = DATASETS[code]
        conn.execute(
            """INSERT INTO run_dataset(run_id, dataset_id, dataset_code, dataset_version,
               case_total, case_done, status) VALUES(?,?,?,?,?,?,?)""",
            (run_id, ds_id, code, version, total, total, "completed"),
        )

    for metric_code, status, value, sample, lo, hi in specs:
        caliber, scope = _formalize(
            _load_source_caliber(conn, metric_code),
            status=status, value=value, sample=sample, ci_lower=lo, ci_upper=hi,
        )
        ds_code = _dataset_for(metric_code)
        ds_id, version, total = DATASETS[ds_code]
        scope["metric_run_id"] = f"{metric_code}:{ds_code}"
        scope["datasets"] = [{
            "dataset_id": ds_code, "sampling_strategy": "all",
            "selected_count": sample, "source_kind": "cases", "version": version,
        }]
        scope["target"] = {
            "label": metric_code, "operator": "at_least",
            "source": f"metric_target:{_target_id(conn, metric_code)}", "unit": "ratio",
            "value": _target_value(conn, metric_code),
        }
        status_light = status if status in ("green", "yellow", "red") else "na"
        conn.execute(
            """INSERT INTO run_metric(run_id, metric_code, value, value_unit, ci_lower, ci_upper,
               ci_level, sample_size, failed_count, target_value, status_light, light_reason,
               na_reason, caliber_json, judge_calls, computed_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                run_id, metric_code, value, "ratio", lo, hi, 0.95, sample, 0,
                _target_value(conn, metric_code), status_light, None, None,
                json.dumps(caliber, ensure_ascii=False, separators=(",", ":")), 0, _iso(finished),
            ),
        )
    return run_code


def _dataset_for(metric_code: str) -> str:
    return {"recall_in_domain": "QA-D1", "recall_cross_domain": "QA-D2", "recall_multi_hop": "QA-D3"}[metric_code]


def _target(conn: sqlite3.Connection, metric_code: str) -> tuple[int, float]:
    row = conn.execute(
        "SELECT id, target_value FROM metric_target WHERE metric_code = ? AND system_id = ?",
        (metric_code, SYSTEM_ID),
    ).fetchone()
    return (row[0], row[1]) if row else (0, 0.0)


def _target_id(conn: sqlite3.Connection, metric_code: str) -> int:
    return _target(conn, metric_code)[0]


def _target_value(conn: sqlite3.Connection, metric_code: str) -> float:
    return _target(conn, metric_code)[1]


def _delete_runs(conn: sqlite3.Connection, codes: list[str]) -> list[str]:
    """删除指定 run_code 的构造批次及其指标/数据集/日志行，返回实际删除的 run_code。"""
    if not codes:
        return []
    placeholders = ",".join("?" * len(codes))
    rows = conn.execute(
        f"SELECT id, run_code FROM run WHERE run_code IN ({placeholders})", codes
    ).fetchall()
    deleted: list[str] = []
    for row in rows:
        run_id = row[0]
        conn.execute("DELETE FROM run_metric WHERE run_id = ?", (run_id,))
        conn.execute("DELETE FROM run_dataset WHERE run_id = ?", (run_id,))
        conn.execute("DELETE FROM run_log WHERE run_id = ?", (run_id,))
        conn.execute("DELETE FROM run WHERE id = ?", (run_id,))
        deleted.append(row[1])
    return deleted


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="补种 ②③④ 联调构造批次（非真实评测结果）")
    parser.add_argument("--db", default=str(DB), help="共享库路径，默认 data/wiki_e2e/shared_v13.sqlite3")
    parser.add_argument("--state", default=str(STATE), help="锚点状态文件路径")
    args = parser.parse_args(argv)

    db_path = Path(args.db)
    state_path = Path(args.state)

    old_codes = []
    if state_path.exists():
        try:
            old_codes = json.loads(state_path.read_text(encoding="utf-8")).get("run_codes") or []
        except (ValueError, OSError):
            old_codes = []
    codes_to_delete = list(LEGACY_SEEDED_RUN_CODES) + [c for c in old_codes if c not in LEGACY_SEEDED_RUN_CODES]

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("BEGIN")

        removed = _delete_runs(conn, codes_to_delete)

        scenario_2 = seed_run(conn, [("recall_in_domain", "green", 0.984375, 192, 0.97, 0.99)])
        scenario_3 = seed_run(conn, [("recall_cross_domain", "red", 0.55, 40, 0.42, 0.68)])
        scenario_4 = seed_run(conn, [
            ("recall_multi_hop", "red", 0.09523809523809523, 21, 0.0, 0.23809523809523808),
            ("recall_in_domain", "green", 0.984375, 192, 0.97, 0.99),
            ("recall_cross_domain", "green", 1.0, 40, 0.99, 1.0),
        ])

        conn.commit()
        state_path.write_text(
            json.dumps(
                {
                    "note": "联调构造批次锚点（非真实评测结果），由 seed_scenario_batches.py 生成",
                    "scenarios": {
                        "2": scenario_2,
                        "3": scenario_3,
                        "4": scenario_4,
                    },
                    "run_codes": [scenario_2, scenario_3, scenario_4],
                },
                ensure_ascii=False,
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )
        if removed:
            print("已删除旧构造批次:", ", ".join(removed))
        print("② 同域检索召回略低于阈值:", scenario_2)
        print("③ 跨域检索召回劣化:", scenario_3)
        print("④ 三指标对照诊断:", scenario_4)
        print("（以上均为联调构造数据，非真实评测结果）")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
