"""Shared library for the migrated 18-scenario fault regression on the candidate.

The scenarios are migrated from the original T1-T9 / W6-W8 adapted harnesses.
They start the *actual* candidate ``formal_server.py`` over HTTP, inject
test-only child-process crash points after real side effects, and persist raw
responses + DB/journal/file snapshots for an independent rejudge script.

Nothing here is production code.  All servers bind 127.0.0.1 and run from a
per-case directory; no external network or real target is touched.
"""
from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request as ur
from contextlib import closing
from pathlib import Path

BEFORE = {
    "judge_version": "v1", "prompt_version": "p1",
    "canary_band": {"lower": 0.80, "upper": 1.0}, "iaa_kappa": 0.65,
}
AFTER = {
    "judge_version": "v2", "prompt_version": "p2",
    "canary_band": {"lower": 0.82, "upper": 1.0}, "iaa_kappa": 0.70,
}
TARGET = "s4_candidates"


def seed_pending(root: Path, db_path: Path, evidence_dir: Path, calibration: Path) -> str:
    """Create one high-risk prompt_config/judge order in the candidate's schema.

    Equivalent to the removed release ``_seed_formal_pending`` acceptance
    fixture, but constructed only in this isolated evidence directory.  It
    uses the same production FormalProposalStore and the same evidence code
    (``W5-r1-EV-01``) the original fault scenarios mutate.
    """
    sys.path.insert(0, str(root / "src"))
    from openkb_eval.agent_core.models import (
        ChangeContent, ChangeProposal, EvidenceRef, EvidenceSource, ProposalType, RiskLevel,
    )
    from openkb_eval.evolve.handoff_proposal_store import FormalProposalStore
    from openkb_eval.evolve.handoff_run_store import DEFAULT_DDL
    from openkb_eval.evolve.proposal_store import ProposalSubmission

    before = json.loads(Path(calibration).read_text(encoding="utf-8"))
    after = dict(AFTER)
    conn = sqlite3.connect(db_path)
    conn.executescript(DEFAULT_DDL.read_text(encoding="utf-8"))
    with conn:
        conn.execute(
            "INSERT INTO event (event_code, metric_code, metric_value, target_value, breach_value, "
            "breach_desc, level, created_at) VALUES "
            "('EVENT-W5', 'recall_in_domain', 0.8492063492063492, 0.9, 0.0507936507936508, "
            "'W5 release acceptance fixture', 'T2', '2026-12-20')",
        )
        conn.execute(
            "INSERT INTO evolution_loop (loop_code, event_id, level, trigger_desc, started_at) "
            "VALUES ('LOOP-W5', 1, 'T2', 'W5 release acceptance fixture', '2026-12-20')",
        )
        conn.execute(
            "INSERT INTO attribution_record (attribution_code,event_id,loop_id,status,root_cause_class,"
            "hypothesis,created_at) VALUES ('ATTR-W5',1,1,'SUFFICIENT_EVIDENCE','CONFIG',"
            "'W5 release acceptance fixture','2026-12-20')",
        )
        conn.execute(
            "INSERT INTO evidence (evidence_code,evidence_type,title,detail,created_at) VALUES "
            "('W5-r1-EV-01','metric','W5 release fixture baseline','release baseline metadata','2026-12-20')",
        )
    store = FormalProposalStore(conn, payload_root=evidence_dir)
    submission = ProposalSubmission(
        run_id="W5-RELEASE", round=1, target_id=TARGET, recipe_id="RCP-W5-RELEASE",
        is_mock=False,
        proposal=ChangeProposal(
            proposal_id="PROP-W5-RELEASE", incident_ref="EVENT-W5", attribution_ref="ATTR-W5",
            proposal_type=ProposalType.PROMPT_CONFIG, target_component="s4_candidates.judge",
            change_content=ChangeContent(before=before, after=after),
            rationale="migrated W5 reversible judge calibration fixture",
            evidence_chain=["EV-01"],
            expected_gain="restore exact pre-change target version and archive recovery",
            rollback_plan="restore pre-change judge calibration snapshot",
            risk_level=RiskLevel.HIGH,
        ),
        evidence=(EvidenceRef(
            evidence_id="EV-01", source=EvidenceSource.METRIC_RESULT,
            locator="report-store://release-baseline", supports="W5 release baseline",
            produced_by_step=1, is_mock=False,
        ),),
    )
    evidence_dir.mkdir(parents=True, exist_ok=True)
    store.save_drafts(1, 1, [submission], evidence_codes={"EV-01": "W5-r1-EV-01"})
    queued = store.enqueue([submission])[0].record
    if queued is None:
        raise RuntimeError("failed to initialize formal proposal fixture")
    conn.commit()
    conn.close()
    return queued.proposal_ref


def make_accounts() -> dict[str, dict]:
    return {
        name: {
            "username": name, "password": secrets.token_urlsafe(24),
            "role": role, "approver": name != "reader",
        }
        for name, role in (
            ("QA1", "quality"), ("QA2", "quality"), ("Ops1", "ops"),
            ("reader", "viewer"), ("EvalAgent", "quality"),
        )
    }


WRAPPER = r'''
import os,sys,runpy,time
from pathlib import Path
sys.path.insert(0,str(Path.cwd()/'src'))
from openkb_eval.evolve.judge_calibration_executor import JudgeCalibrationExecutor as Judge
from openkb_eval.evolve.change_executor_router import ChangeExecutorRouter as Router
from openkb_eval.evolve.management.service import ManagementService as M
mode=sys.argv.pop(1)
test=Path(sys.argv[sys.argv.index('--db')+1]).parent
def stop(point):
 if mode==point:
  (test/'point').write_text(point)
  os._exit(42)
old_write=Judge.write_state
def write(self,content):
 old_write(self,content)
 with (test/'writes.txt').open('a') as f: f.write(content['judge_version']+'\n')
 stop('C' if content['judge_version']=='v2' else 'R2')
Judge.write_state=write
old_approve=M.approve_change_request
def approval(self,*a,**kw):
 result=old_approve(self,*a,**kw)
 if result.body.get('data',{}).get('status')=='approved':stop('A')
 return result
M.approve_change_request=approval
old_lookup=Router.lookup_implementation
def lookup(self,req):
 stop('B')
 return old_lookup(self,req)
Router.lookup_implementation=lookup
old_apply=Router.apply
def apply(self,*a,**kw):
 if mode=='delay':time.sleep(.6)
 result=old_apply(self,*a,**kw)
 stop('D')
 return result
Router.apply=apply
old_roll=Router.execute_rollback
def undo(self,*a,**kw):
 stop('R1')
 result=old_roll(self,*a,**kw)
 stop('R3')
 return result
Router.execute_rollback=undo
runpy.run_path('formal_server.py',run_name='__main__')
'''


@contextlib.contextmanager
def serve(root: Path, case_dir: Path, accounts: dict[str, dict], mode: str = "normal"):
    """Start candidate formal_server with a test-only crash-point wrapper."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    cfg = case_dir / "accounts.json"
    cfg.write_text(json.dumps(list(accounts.values()), ensure_ascii=False), encoding="utf-8")
    wrapper = case_dir / "wrapper.py"
    wrapper.write_text(WRAPPER, encoding="utf-8")
    env = {
        k: v for k, v in os.environ.items()
        if k.upper() in (
            "PATH", "SYSTEMROOT", "TEMP", "TMP", "WINDIR", "LOCALAPPDATA",
            "USERPROFILE", "PYTHONUTF8", "PYTHONNOUSERSITE", "APPDATA", "COMSPEC",
        )
    }
    env["PYTHONPATH"] = str(root / "src")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    # The old harness used target s4_candidates.  Candidate binding now
    # validates target against the agent config, so provide a per-case copy of
    # the wiki config whose services.target is s4_candidates (without touching
    # the repository's own config).
    wiki_cfg = (root / "data" / "wiki_e2e" / "agent.wiki.yaml").read_text(encoding="utf-8")
    case_cfg = re.sub(
        r"(?m)^(\s*target:\s*)wiki_zh\s*$", r"\1s4_candidates", wiki_cfg,
    )
    agent_cfg = case_dir / "agent.yaml"
    agent_cfg.write_text(case_cfg, encoding="utf-8")
    retrieval = case_dir / "retrieval.json"
    if not retrieval.exists():
        retrieval.write_text("{}", encoding="utf-8")
    cmd = [
        str(sys.executable), "-B", str(wrapper), mode,
        "--db", str(case_dir / "handoff.sqlite"),
        "--accounts", str(cfg),
        "--calibration", str(case_dir / "calibration.json"),
        "--config", str(agent_cfg),
        "--retrieval-config", str(retrieval),
        "--port", str(port),
    ]
    with (case_dir / "server.log").open("ab") as log:
        proc = subprocess.Popen(
            cmd, cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    try:
        started = time.monotonic()
        for _ in range(240):
            if proc.poll() is not None:
                tail = (case_dir / "server.log").read_text(encoding="utf-8", errors="replace")[-1200:]
                raise RuntimeError(f"server start exit={proc.poll()}: {tail}")
            try:
                with ur.urlopen(base + "/", timeout=1) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.12)
        else:
            raise RuntimeError("server start timeout")
        with (case_dir / "server_start.json").open("w", encoding="utf-8") as stream:
            json.dump({"port": port, "startup_s": round(time.monotonic() - started, 3)},
                      stream, ensure_ascii=False)
        yield base, proc
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        cfg.unlink(missing_ok=True)


def request(base: str, accounts: dict[str, dict], ref: str, action: str = "",
            who: str = "Ops1", timeout: float = 8, reason: str = "test") -> list:
    path = "/api/v1/change-requests/" + urllib.parse.quote(ref, safe="")
    if action:
        path += "/" + action
    headers = {"Content-Type": "application/json", "X-Role": "operator"}
    if who:
        headers["Authorization"] = "Basic " + base64.b64encode(
            (who + ":" + accounts[who]["password"]).encode()
        ).decode()
    payload = None
    if action:
        payload = json.dumps({"note": "check"} if action == "approve" else {"reason": reason}).encode()
    try:
        response = ur.urlopen(ur.Request(base + path, data=payload, headers=headers), timeout=timeout)
    except urllib.error.HTTPError as exc:
        response = exc
    except Exception as exc:
        return [0, type(exc).__name__]
    with response:
        try:
            data = json.loads(response.read())
        except Exception:
            data = {}
        return [response.status, (data.get("data") or {}).get("status") or data.get("code", "-")]


def state(case_dir: Path) -> dict:
    db = case_dir / "handoff.sqlite"
    with closing(sqlite3.connect(db)) as conn:
        row = conn.execute(
            "select status,current_approvals,rollback_status from change_request"
        ).fetchone()
        events = dict(conn.execute(
            "select event_type,count(*) from proposal_lifecycle_event group by event_type"
        ))
        audit = conn.execute(
            "select 1 from sqlite_master where name='handoff_recovery_audit'"
        ).fetchone()
        audit_count = conn.execute("select count(*) from handoff_recovery_audit").fetchone()[0] if audit else 0
    journal = case_dir / "calibration.json.operations.sqlite3"
    ops: list[list] = []
    if journal.exists():
        with closing(sqlite3.connect(journal)) as conn:
            ops = [list(row) for row in conn.execute(
                "select kind,coalesce(json_extract(receipt,'$.status'),'no-receipt') from operation order by kind"
            )]
    writes_file = case_dir / "writes.txt"
    writes = writes_file.read_text(encoding="utf-8").splitlines() if writes_file.exists() else []
    cal = json.loads((case_dir / "calibration.json").read_text(encoding="utf-8"))
    return {
        "status": row[0], "signatures": row[1], "rollback": row[2],
        "events": events, "audit": audit_count, "journal": ops,
        "writes": writes, "file": cal.get("judge_version"),
    }


def damage_evidence(case_dir: Path) -> int:
    with closing(sqlite3.connect(case_dir / "handoff.sqlite")) as conn, conn:
        return conn.execute(
            "update evidence set evidence_code='MISSING' where evidence_code='W5-r1-EV-01'"
        ).rowcount


def snapshot(case_dir: Path, label: str) -> None:
    """Persist byte copies of the DB/journal/target for independent rejudge."""
    out = case_dir / "snapshots" / label
    out.mkdir(parents=True, exist_ok=True)
    for name in ("handoff.sqlite", "calibration.json.operations.sqlite3"):
        src = case_dir / name
        if src.exists():
            # Consistent copy including any WAL pages left by the stopped
            # server process.
            src_conn = sqlite3.connect(src)
            dst_conn = sqlite3.connect(out / name)
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
                src_conn.close()
    for name in ("calibration.json", "writes.txt", "point"):
        src = case_dir / name
        if src.exists():
            shutil.copy2(src, out / name)
    (out / "state.json").write_text(
        json.dumps(state(case_dir), ensure_ascii=False, indent=2), encoding="utf-8",
    )
