"""97463：公开面导出边界严格回归。

- ①content_level 入口仅接受 public/controlled；非法值在创建任何产物前 ValueError。
- ②public 白名单文件/字段：failures 投影（message/note/fail_reason 不入）、summary 最小投影
  （批级任务条目 note/kp/angle 不入）、candidates/facts/源chunk/完整调用档案仅 controlled。
- ③受控路径以相对引用表示（controlled_archive_ref），不暴露本机绝对目录。
- 哨兵覆盖：非法 content_level、失败 message、异常回显、任务 note/fail_reason、私有候选/源文。
"""

from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest  # noqa: E402
from test_s2_insurance_d1_private_e2e_93161 import _make_private_batch, _trial_env  # noqa: E402
from test_s2_pack_runner_94893 import _StubProvider  # noqa: E402

from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec,
    build_handover_package,
    run_batch,
)

SENTINEL = "97463-SECRET-SENTINEL"


def _batch(tmp_path: Path) -> tuple[Path, list[str]]:
    sandbox = tmp_path / "pc"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    return batch, ["ins-prodA-terms-v1#c1"]


def _spec(batch: Path, run_id: str, keep: list[str]) -> TaskSpec:
    return TaskSpec(
        task_id="T",
        batch_dir=batch,
        seed_id="SEED-000001",
        run_id=run_id,
        keep_chunks=keep,
        knowledge_point=f"kp-{SENTINEL}",
        angle=f"angle-{SENTINEL}",
        est_input_tokens=25,
    )


def _setup_run(tmp_path: Path) -> Path:
    """真实 FAILED 路径 + 哨兵注入 failures/notes/candidates/源 chunk。"""
    batch, keep = _batch(tmp_path)
    root = tmp_path / "root"
    reg = tmp_path / "reg"
    reg.mkdir()

    class _Provider(_StubProvider):
        def __init__(self) -> None:
            super().__init__([])

        def complete(self, prompt, **kw):
            raise RuntimeError(f"gateway error: {SENTINEL}")

    with _trial_env():
        run_batch(
            [_spec(batch, "run-s463", keep)],
            output_root=root,
            id_scan_root=reg,
            declare_new_registry="97463 fixture",
            provider=_Provider(),
            pre_call_cap=99_999,
            est_verify=False,
        )
    led_path = root / "task_ledger.json"
    led = json.loads(led_path.read_text(encoding="utf-8"))
    led["tasks"]["T"]["note"] = f"note-{SENTINEL}"
    led["tasks"]["T"]["fail_reason"] = f"fail_reason-{SENTINEL}"
    led_path.write_text(json.dumps(led, ensure_ascii=False, indent=2), encoding="utf-8")
    run_dir = root / "run-s463"
    (run_dir / "candidates.jsonl").write_text(
        json.dumps(
            {
                "case": {
                    "case_id": "QAD1-0001",
                    "question": f"q-{SENTINEL}",
                    "gold_spans": [{"span": f"span-{SENTINEL}"}],
                },
                "trace": {"case_id": "QAD1-0001"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (run_dir / "verification_facts.json").write_text(
        json.dumps({"QAD1-0001": [f"fact-{SENTINEL}"]}, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return root


def test_content_level_validation(tmp_path) -> None:
    """①非法 content_level 在创建任何产物前拒绝。"""
    root = _setup_run(tmp_path)
    for bad in ("Public", "OPEN", "debug", "", "public_audit"):
        with pytest.raises(ValueError, match="content_level 非法"):
            build_handover_package(root, dest_dir=tmp_path / "out", content_level=bad)
    zips = list((tmp_path / "out").glob("*.zip")) if (tmp_path / "out").exists() else []
    assert not zips, "非法级别不得产生 zip"


def test_public_sentinel_all_files(tmp_path) -> None:
    """②③公开包全文件零哨兵；failures/summary 投影无 message/note；路径无绝对目录。"""
    root = _setup_run(tmp_path)
    pub = build_handover_package(root, dest_dir=tmp_path / "pub", name="pub463")

    with zipfile.ZipFile(pub["package"]) as zf:
        names = zf.namelist()
        for n in names:
            text = zf.read(n).decode("utf-8", errors="ignore")
            assert SENTINEL not in text, f"公开包 {n} 泄漏哨兵"
        assert not any("candidates.jsonl" in n for n in names), "candidates 不得入公开包"
        assert not any("verification_facts" in n for n in names), "facts 不得入公开包"
        assert not any("task_ledger" in n for n in names), "task_ledger 不得入公开包"
        pc = [n for n in names if "provider_calls" in n]
        assert pc
        for line in zf.read(pc[0]).decode("utf-8").splitlines():
            if line.strip():
                rec = json.loads(line)
                assert "raw_response" not in rec
                assert "error_message_redacted" not in rec
        fail = [n for n in names if "generation_failures" in n]
        if fail:
            for line in zf.read(fail[0]).decode("utf-8").splitlines():
                if line.strip():
                    rec = json.loads(line)
                    assert "message" not in rec, rec.keys()
        summ = [n for n in names if "generation_summary" in n]
        if summ:
            s = json.loads(zf.read(summ[0]).decode("utf-8"))
            tp = json.dumps(s.get("tasks_projection", {}), ensure_ascii=False)
            assert "note" not in tp and "knowledge_point" not in tp and "angle" not in tp
        idx = json.loads(zf.read("request_archive_index.json"))
        for run_entry in idx["runs"].values():
            for item in run_entry:
                ref = item.get("controlled_archive_ref", "")
                assert "controlled_archive_path" not in item
                assert not ref.startswith("/"), f"绝对路径泄漏：{ref}"
        manifest = json.loads(zf.read("MANIFEST.json"))
        assert manifest["content_level"] == "public"
        assert isinstance(manifest.get("controlled_only_paths"), list)


def test_controlled_retains_all(tmp_path) -> None:
    """controlled 按范围保留全部文件（含候选/facts/task_ledger）。"""
    root = _setup_run(tmp_path)
    ctl = build_handover_package(
        root, dest_dir=tmp_path / "ctl", name="ctl463", content_level="controlled"
    )
    with zipfile.ZipFile(ctl["package"]) as zf:
        names = zf.namelist()
        assert any("candidates.jsonl" in n for n in names)
        assert any("verification_facts" in n for n in names)
        assert any("task_ledger" in n for n in names)
        manifest = json.loads(zf.read("MANIFEST.json"))
        assert manifest["content_level"] == "controlled_audit_package"
