import json
from dataclasses import replace

import pytest

from openkb_eval.db.shared import (
    connection,
    initialize,
    instant,
    publish_report,
    publish_run,
    read_logs,
    target_at,
)
from openkb_eval.engine.changelog import changes
from openkb_eval.engine.evidence import ResultStore
from openkb_eval.engine.runner import run_batch
from openkb_eval.metrics.result_policy import compare_results
from openkb_eval.report.center import generate
from openkb_eval.testing.pipeline_fixture import FixtureProbe, fixture_catalog

AT = "2026-12-14T12:00:00+08:00"


@pytest.fixture
def dbs(tmp_path):
    path = str(tmp_path / "shared.sqlite3")
    initialize(path)
    with connection(path) as db:
        db.execute(
            "INSERT INTO system(system_code,name,created_at,updated_at) VALUES('synthetic-full','fixture',?,?)",
            (AT, AT),
        )
        db.execute(
            """INSERT INTO adapter(adapter_code,system_id,name,mode,endpoint,probes_available,created_at,updated_at)
                    VALUES('full-fixture',1,'demo','whitebox','mock','[]',?,?)""",
            (AT, AT),
        )
        for code in ("QA-D1", "QA-D2"):
            db.execute(
                """INSERT INTO dataset(dataset_code,version,track,name,dimension,group_name,total_cases,created_at,updated_at)
                        VALUES(?,'fixture-v1','PRIVATE','demo','quality','retrieval_qa',1,?,?)""",
                (code, AT, AT),
            )
    return path, ResultStore(tmp_path / "store.db")


def execute(path, store, notify=None):
    plan, client, opts = fixture_catalog().setup_request(
        "task-a", dict(adapter_id="full-fixture", dataset_ids=["QA-D1", "QA-D2"])
    )
    plan = replace(
        plan,
        datasets=tuple(
            replace(d, corpus_fingerprint="corpus", dataset_fingerprint=d.dataset_id + "-v1")
            for d in plan.datasets
        ),
    )
    return run_batch(
        plan,
        client,
        check_isolation=opts["check_isolation"],
        trigger_level="T0",
        result_store=store,
        shared_db=path,
        material_origin="synthetic",
        on_batch_started=notify,
    )


def test_shared_end_to_end(dbs):
    import hashlib
    from pathlib import Path

    path, store = dbs
    started = []

    def notify(bid):
        assert read_logs(path, bid)[0]["seq"] == 1
        started.append(bid)

    run = execute(path, store, notify)
    assert started == [run.batch_id]
    assert store.task("task-a")["task"]["batch_id"] == run.batch_id
    rid = publish_run(path, store, run.batch_id)
    doc = generate(store, "R2", run.batch_id)
    report = publish_report(path, store, doc["id"])
    assert publish_report(path, store, doc["id"]) == report
    with connection(path) as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert (
            Path(path).parent / db.execute("SELECT content_path FROM report").fetchone()[0]
        ).is_file()
        for file, digest in db.execute("SELECT payload_ref,payload_digest FROM evidence"):
            assert hashlib.sha256((Path(path).parent / file).read_bytes()).hexdigest() == digest
        assert (
            db.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchone()[0]
            == 28
        )
        assert (
            db.execute("SELECT count(*) FROM run_dataset WHERE run_id=?", (rid,)).fetchone()[0] == 2
        )
        assert db.execute("SELECT count(*) FROM case_result").fetchone()[0] == 4
        assert {e.k for e in run.evidence if e.probe == "retrieve"} == {5, 10}
        assert db.execute("SELECT count(*) FROM probe_call").fetchone()[0] == 4
        assert (
            db.execute(
                "SELECT count(*) FROM report_evidence WHERE report_id=?", (report,)
            ).fetchone()[0]
            == len(doc["evidence"])
            > 0
        )
        assert db.execute("SELECT llm_call_count FROM run").fetchone()[0] == 0
        row = db.execute("SELECT * FROM run_metric WHERE metric_code='ndcg'").fetchone()
        assert row["value"] is None and row["status_light"] == "na"
        scopes = json.loads(row["caliber_json"])["scopes"]
        assert len(scopes) == 2 and scopes[0]["metric_run_id"] != scopes[1]["metric_run_id"]
        assert all(
            x["status"] == "observation" and x["record_kind"] == "diagnostic" for x in scopes
        )
        assert scopes[0]["provenance"]["fingerprints"]["QA-D1"]["corpus"] == "corpus"
        assert not compare_results(run.results[0], run.results[0])["comparable"]
    assert len(read_logs(path, run.batch_id, 1)) == 1
    with pytest.raises(FileExistsError):
        initialize(path)


def test_failures_and_targets(dbs):
    path, store = dbs
    with connection(path) as db:
        sql = "INSERT INTO metric_target(metric_code,system_id,target_value,effective_from,effective_to) VALUES('ndcg',?,?,?,?)"
        db.execute(sql, (None, 0.7, AT, None))
        db.execute(sql, (1, 0.9, AT, "2026-12-15T00:00:00Z"))
        assert target_at(db, 1, "ndcg", AT).value == 0.9
        assert target_at(db, 1, "ndcg", "2026-12-15T00:00:00Z").value == 0.7
        db.execute(sql, (1, 0.8, AT, None))
        with pytest.raises(ValueError, match="重叠"):
            target_at(db, 1, "ndcg", AT)
        db.execute("DELETE FROM metric_target")

    def fail(_):
        raise RuntimeError("interrupted")

    with pytest.raises(RuntimeError, match="interrupted"):
        execute(path, store, fail)
    with connection(path) as db:
        assert db.execute("SELECT status FROM run").fetchone()[0] == "failed"
        db.execute("DELETE FROM dataset")
    with pytest.raises(ValueError, match="题库"):
        execute(path, store)


def test_changelog_window(monkeypatch):
    def audit(self, *, scopes, since):
        return self.ok(
            dict(
                changelog=[
                    dict(op="update", doc_id="d", at=s, by="private")
                    for s in [AT, "2026-12-14T05:00:00Z", "2026-12-14T05:00:01Z"]
                ]
            )
        )

    monkeypatch.setattr(FixtureProbe, "audit_envelope", audit)
    args = (
        fixture_catalog(),
        "synthetic-full",
        "full-fixture",
        instant(AT),
        instant("2026-12-14T05:00:00Z"),
    )
    assert changes(*args) == [dict(op="update", doc_id="d", at="2026-12-14T05:00:00Z")]
    monkeypatch.setattr(FixtureProbe, "mode", "greybox")
    with pytest.raises(ValueError, match="白盒"):
        changes(*args)


@pytest.mark.parametrize("level", ["T0", "T1"])
def test_full_contract(dbs, level):
    from openkb_eval.core.registry import CONTRACT_T0, CONTRACT_T1, default_registry
    from openkb_eval.engine.policy import JUDGE_CALLBACKS
    from openkb_eval.engine.scheduler import plan_for_level
    from openkb_eval.testing.pipeline_fixture import FixtureJudgeClient

    path, local = dbs
    store = ResultStore(local.path, shared_db=path)
    from openkb_eval.judge.budget import count_request

    class CountingJudge(FixtureJudgeClient):
        def complete(self, **kwargs):
            count_request()
            return super().complete(**kwargs)

    judge = CountingJudge()
    res = fixture_catalog(judge)
    plan, client, opts = res.setup_request(
        "t0", dict(adapter_id="full-fixture", dataset_ids=list(res.datasets))
    )
    reg = default_registry()
    plan = plan_for_level(plan, reg, level, formal=True)
    if level == "T0":
        for k in JUDGE_CALLBACKS:
            opts.pop(k, None)
    with connection(path) as db:
        for d in plan.datasets:
            if d.source_kind == "audit":
                continue
            db.execute(
                """INSERT OR IGNORE INTO dataset(dataset_code,version,track,name,dimension,group_name,total_cases,created_at,updated_at)
                VALUES(?,?,'PRIVATE','demo',?,'retrieval_qa',?,?,?)""",
                (
                    d.dataset_id,
                    d.version,
                    "security" if d.dataset_id.startswith("SEC-") else "quality",
                    len(d.cases),
                    AT,
                    AT,
                ),
            )
    run = run_batch(plan, client, result_store=store, trigger_level=level, **opts)
    codes = {r["metric_id"] for r in run.results}
    assert {e.requirement_id for e in reg.entries if e.code in codes} == (
        CONTRACT_T0 if level == "T0" else CONTRACT_T1
    )
    if level == "T0":
        assert judge.judge_calls == 0
    else:
        assert judge.judge_calls > 0
    doc = generate(store, "R2", run.batch_id)
    with connection(path) as db:
        assert db.execute("SELECT report_code FROM report").fetchone()[0] == doc["id"]
        assert db.execute("SELECT llm_call_count FROM run").fetchone()[0] == judge.judge_calls
        assert (
            db.execute("SELECT sum(judge_calls) FROM run_metric").fetchone()[0] == judge.judge_calls
        )
        assert db.execute("SELECT count(*) FROM run_metric").fetchone()[0] == len(codes)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        if level == "T0":
            assert len(run.results) == 21 and len(codes) == 19 and run.status == "completed"
            assert all(r["status"] == "observation" for r in run.results)


def test_shared_timeline_and_resync(dbs):
    from openkb_eval.db.shared import timeline

    path, store = dbs
    with pytest.raises(ValueError, match="内部"):
        ResultStore(path)
    run = execute(path, store)
    with connection(path) as db:
        db.execute(
            """INSERT INTO event(event_code,metric_code,run_id,metric_value,target_value,breach_value,breach_desc,level,created_at,outcome)
            VALUES('e','ndcg',1,0.5,0.8,0.3,'mock','T2',?,'INPUT_INVALID')""",
            (AT,),
        )
        db.execute(
            """INSERT INTO evolution_loop(loop_code,event_id,level,trigger_desc,started_at,stages_json)
            VALUES('loop',1,'T2','mock',?,'[{"stage":1}]')""",
            (AT,),
        )
    view = timeline(path, "loop")
    assert view["original_batch_id"] == run.batch_id and view["stages"] == [{"stage": 1}]
    with pytest.raises(LookupError):
        timeline(path, "other")


def test_shared_recover_after_write_error(dbs):
    import sqlite3

    path, store = dbs
    with connection(path) as db:
        db.execute(
            "CREATE TRIGGER stop_cases BEFORE INSERT ON case_result BEGIN SELECT RAISE(ABORT,'simulated error'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        execute(path, store)
    bid = store.runs()[0]["batch_id"]
    with connection(path) as db:
        assert db.execute("SELECT count(*) FROM evidence").fetchone()[0] == 0
        assert db.execute("SELECT status FROM run").fetchone()[0] == "failed"
        db.execute("DROP TRIGGER stop_cases")
    publish_run(path, store, bid)
    with connection(path) as db:
        assert db.execute("SELECT count(*) FROM case_result").fetchone()[0] == 4
        assert db.execute("SELECT status FROM run").fetchone()[0] == "completed"
