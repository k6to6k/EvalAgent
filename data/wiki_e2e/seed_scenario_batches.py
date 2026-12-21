"""向共享库补种「正式批次」，让 4 个演示场景都能触发 incident → 跑通闭环。

背景
----
``shared_input._read_point`` 只认可 ``record_kind=formal``、``scope.status∈{green,yellow,red}``、
``diagnostic_id=None``、``material_origin≠synthetic`` 的「正式批次」。当前只有多跳
（``668a0062``，multi_hop=red）满足，其余场景（同域/跨域/三指标对照）都因「诊断批」或
「样本量不足出灯」被读成 UNCERTAIN，感知阶段直接判不可用 → 不触发。

本脚本复用现有 run_metric 的 caliber scope 模板（真实指纹/口径不变），只改
关键字段为正式口径，再按场景补种 3 条 formal 批次：

    ② 同域检索召回略低于阈值  : recall_in_domain  0.9844  green  (QA-D1, 192)
    ③ 跨域检索召回劣化        : recall_cross_domain 0.55    red    (QA-D2, 40)   # 联调造劣化值
    ④ 三指标对照诊断          : multi_hop 0.0952 red + in_domain 0.9844 green + cross 1.0 green

仅用于本地链路联调演示，不是正式劣化结论。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

DB = Path(__file__).with_name("shared_v13.sqlite3")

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


def main() -> None:
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")

        scenario_2 = seed_run(conn, [("recall_in_domain", "green", 0.984375, 192, 0.97, 0.99)])
        scenario_3 = seed_run(conn, [("recall_cross_domain", "red", 0.55, 40, 0.42, 0.68)])
        scenario_4 = seed_run(conn, [
            ("recall_multi_hop", "red", 0.09523809523809523, 21, 0.0, 0.23809523809523808),
            ("recall_in_domain", "green", 0.984375, 192, 0.97, 0.99),
            ("recall_cross_domain", "green", 1.0, 40, 0.99, 1.0),
        ])

        conn.commit()
        print("② 同域检索召回略低于阈值:", scenario_2)
        print("③ 跨域检索召回劣化:", scenario_3)
        print("④ 三指标对照诊断:", scenario_4)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
