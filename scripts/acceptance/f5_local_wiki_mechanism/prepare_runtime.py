"""Prepare F5 isolated runtimes from prepared local assets (never touches originals).

Creates:
  f5/assets/                 copies of _local_stack assets + baseline_report_store.db + QA-D3 (baseline-consistent)
  f5/config/                 local-stack agent/adapter configs (ports 28090/28123/28127/28220/28482/28490)
                             and retest.mechanism.json (formal=false, allow_unreportable=true, gain_period_s=90)
  f5/runtime_new/            empty formal DB + fresh QA1/Ops1 accounts + target + retest config
  f5/runtime_compat/         copy of historical _gain_mechanism_1222 runtime DB (WAL-safe backup) + target/accounts

Run:  python prepare_runtime.py --fresh
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import pathlib
import shutil
import sqlite3

F5 = pathlib.Path(os.environ.get("F5_WORKDIR") or pathlib.Path(__file__).resolve().parent)
HERE = pathlib.Path(__file__).resolve()
CAND_DEFAULT = HERE.parents[3]
KEYAN_PARENT = CAND_DEFAULT.parent
SRC = pathlib.Path(os.environ.get("F5_SRC_ROOT") or (KEYAN_PARENT / "openkb-eval_src"))
CAND = pathlib.Path(os.environ.get("F5_CANDIDATE_ROOT") or CAND_DEFAULT)
KB_ROOT = pathlib.Path(os.environ.get("F5_KB_ROOT") or (KEYAN_PARENT / "EvalAgent_AB_PR_20261222_2135"))
OLD_STACK = SRC / "_local_stack"
OLD_GAIN = SRC / "_gain_mechanism_1222"
OLD_QA_D3 = pathlib.Path(os.environ.get("F5_OLD_QA_D3") or (KEYAN_PARENT / "EvalAgent_B_P0_5至P0_8_20261221" / "eval" / "datasets" / "QA-D3" / "cases.jsonl"))


def sha(p: pathlib.Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def backup(src: pathlib.Path, dst: pathlib.Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect("file:" + str(src).replace("\\", "/") + "?mode=ro", uri=True)
    out = sqlite3.connect(dst)
    try:
        con.backup(out)
    finally:
        out.close(); con.close()


def prepare_assets() -> None:
    assets = F5 / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    if not (assets / "agent_shared_v13.sqlite3").is_file():
        shutil.copytree(OLD_STACK / "assets", assets, dirs_exist_ok=True)
    shutil.copy2(OLD_STACK / "baseline_report_store.db", assets / "baseline_report_store.db")
    shutil.copy2(OLD_QA_D3, assets / "QA-D3.cases.jsonl")
    print("assets ready; QA-D3 sha256:", sha(assets / "QA-D3.cases.jsonl"))


def prepare_configs() -> None:
    cfg = F5 / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    text = (CAND / "config" / "agent.wiki.local.yaml").read_text(encoding="utf-8")
    text = (text.replace("http://127.0.0.1:8120", "http://127.0.0.1:28220")
                .replace("http://127.0.0.1:8782/api/v1", "http://127.0.0.1:28482/api/v1")
                .replace("http://127.0.0.1:8790", "http://127.0.0.1:28490")
                .replace("http://127.0.0.1:8090/v1", "http://127.0.0.1:28090/v1")
                .replace("timeout_s: 60\n  max_retries: 0\n  max_output_tokens: 0",
                         "timeout_s: 150\n  max_retries: 0\n  max_output_tokens: 0"))
    (cfg / "agent.yaml").write_text(text, encoding="utf-8")
    adapter = (CAND / "config" / "adapter.openkb_probe.local.yaml").read_text(encoding="utf-8")
    (cfg / "adapter.yaml").write_text(adapter.replace("http://127.0.0.1:8120", "http://127.0.0.1:28220"), encoding="utf-8")
    rc = json.loads((SRC / "B侧真实两周期归档验证_DeepSeek_20261222" / "01_真实运行记录" / "config" / "retest.wiki.mechanism.json").read_text(encoding="utf-8-sig"))
    rc.update({
        "baseline_store": str(F5 / "assets" / "baseline_report_store.db"),
        "qa_path": str(F5 / "assets" / "QA-D3.cases.jsonl"),
        "dataset_version": "9f255200622a7c2b",
        "adapter_config": str(F5 / "config" / "adapter.yaml"),
        "base_url": "http://127.0.0.1:28220",
        "dependency_root": str(CAND),
        "runner_script": str(CAND / "scripts" / "metrics_run_adapter.py"),
        "current_version": {"kind": "retrieval_config", "path": str(F5 / "runtime_new" / "targets" / "wiki_retrieval_config.json"), "target_id": "wiki_zh"},
        "retests_dir": str(F5 / "runtime_new" / "retests"),
        "gain_period_s": 90, "timeout_s": 300, "max_polls": 10,
    })
    (cfg / "retest.mechanism.json").write_text(json.dumps(rc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("configs ready")


def prepare_fresh_runtime() -> None:
    spec = importlib.util.spec_from_file_location("ctl", str(CAND / "release" / "control.py"))
    ctl = importlib.util.module_from_spec(spec); spec.loader.exec_module(ctl)
    rt = F5 / "runtime_new"
    if rt.exists():
        shutil.rmtree(rt)
    (rt / "targets").mkdir(parents=True); (rt / "retests").mkdir(); (rt / "logs").mkdir()
    ctl._initialize_empty_formal(CAND, rt / "formal.sqlite", config_path=F5 / "config" / "agent.yaml")
    (rt / "accounts.json").write_text(json.dumps(ctl._new_accounts(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (rt / "calibration.json").write_text(json.dumps(ctl._initial_calibration(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    target = rt / "targets" / "wiki_retrieval_config.json"
    target.write_text(json.dumps(ctl._default_retrieval_state(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (rt / "retest_config.json").write_text((F5 / "config" / "retest.mechanism.json").read_text(encoding="utf-8"), encoding="utf-8")
    config = {
        "schema": "evalagent-release-runtime/v2", "layout": "a-unified", "root": str(CAND), "runtime": str(rt),
        "host": "127.0.0.1", "formal_port": 28127, "profile": "isolated", "db": "formal.sqlite",
        "accounts": "accounts.json", "calibration": "calibration.json",
        "retrieval_config": "targets/wiki_retrieval_config.json", "retest_config": "retest_config.json",
        "agent_config": str(F5 / "config" / "agent.yaml"), "target_id": "wiki_zh",
        "shared_path": str(F5 / "assets" / "agent_shared_v13.sqlite3"),
        "shared_run": "668a0062a83e4ceebeb9e8a48de4e6bc", "max_rounds": None,
        "judge_consumer_url": "http://127.0.0.1:28123", "session_ttl_seconds": 28800,
    }
    (rt / "config.json").write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("runtime_new ready; target sha256:", sha(target))


def prepare_compat_runtime() -> None:
    rt = F5 / "runtime_compat"
    if rt.exists():
        shutil.rmtree(rt)
    (rt / "targets").mkdir(parents=True); (rt / "retests").mkdir(); (rt / "formal.sqlite.evidence").mkdir()
    backup(OLD_GAIN / "runtime" / "formal.sqlite", rt / "formal.sqlite")
    shutil.copy2(OLD_GAIN / "runtime" / "targets" / "wiki_retrieval_config.json", rt / "targets" / "wiki_retrieval_config.json")
    shutil.copy2(OLD_GAIN / "runtime" / "accounts.json", rt / "accounts.json")
    shutil.copy2(OLD_GAIN / "runtime" / "calibration.json", rt / "calibration.json")
    cfg = json.loads((F5 / "config" / "retest.mechanism.json").read_text(encoding="utf-8"))
    cfg["current_version"]["path"] = str(rt / "targets" / "wiki_retrieval_config.json")
    cfg["retests_dir"] = str(rt / "retests")
    (rt / "retest_config.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("runtime_compat ready; db sha256:", sha(rt / "formal.sqlite"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fresh", action="store_true", help="recreate runtime_new and runtime_compat from scratch")
    args = ap.parse_args()
    if args.fresh:
        prepare_assets()
        prepare_configs()
        prepare_fresh_runtime()
        prepare_compat_runtime()
    else:
        prepare_assets(); prepare_configs()
        if not (F5 / "runtime_new" / "formal.sqlite").is_file():
            prepare_fresh_runtime()
        if not (F5 / "runtime_compat" / "formal.sqlite").is_file():
            prepare_compat_runtime()
    print("PREPARED", F5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
