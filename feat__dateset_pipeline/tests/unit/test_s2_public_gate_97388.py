"""97388：公开包内容级别隔离 + provider_calls 白名单 + 私有内容哨兵回归。

- ①：include_request_bodies（布尔）被 content_level 取代——public≠仅去正文，
  MANIFEST/content_level 明示级别；controlled 模式正文入包。
- ②：公开模式 provider_calls.jsonl 白名单化——保留关联键/状态/用量/长度/sha，
  剥离 raw_response/message_extra_fields/正文预览（哨兵字符串不得出现）。
- ③：哨兵夹具（私有正文标记进 raw_response 与 message_extra_fields）扫描公开包
  全部解压文件——正文零出现；受控审计包（controlled）按配置保留正文。
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

sys_path = str(Path(__file__).resolve().parent)
import sys  # noqa: E402

sys.path.insert(0, sys_path)

from test_s2_insurance_d1_private_e2e_93161 import _make_private_batch, _trial_env  # noqa: E402
from test_s2_pack_runner_94893 import _ok_stub, _StubProvider  # noqa: E402

from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec,
    build_handover_package,
    run_batch,
)

# 私有内容哨兵（出现在 raw_response 与 reasoning_content 中；公开包不得泄漏）
SENTINEL = "私有内容哨兵-97388-OPENKB_SECRET_PAYLOAD"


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
        knowledge_point="kp",
        angle="a",
        est_input_tokens=25,
    )


class _SentinelProvider(_StubProvider):
    """真实 DONE 路径替身：raw_response 与 reasoning_content 均含私有哨兵。"""

    def __init__(self) -> None:
        super().__init__([_ok_stub(1)])
        self.raw_response = json.dumps(
            {"status": "cannot_generate", "reason": SENTINEL}, ensure_ascii=False
        )
        self.last_call_report.update(
            {
                "raw_response": self.raw_response,
                "response_id": "chatcmpl-97388",
                "message_extra_fields": {
                    "reasoning_content": {
                        "present": True,
                        "len": 200,
                        "sha256": "bb" * 32,
                        "preview": f"(预览…{SENTINEL}…)",  # 含哨兵的预览——公开面不得出现
                    }
                },
                "usage": {
                    "prompt_tokens": 3856,
                    "completion_tokens": 4096,
                    "total_tokens": 7952,
                    "completion_tokens_details": {"reasoning_tokens": 4091},
                },
            }
        )


def test_public_package_sentinel_scan_and_levels(tmp_path) -> None:
    batch, keep = _batch(tmp_path)
    root = tmp_path / "root"
    reg = tmp_path / "reg"
    reg.mkdir()
    with _trial_env():
        run_batch(
            [_spec(batch, "run-s", keep)],
            output_root=root,
            id_scan_root=reg,
            declare_new_registry="97388 fixture",
            provider=_SentinelProvider(),
            pre_call_cap=99_999,
            est_verify=False,
        )
    pub = build_handover_package(root, dest_dir=tmp_path, name="pub_pkg")

    # 公开包：哨兵/正文/预览全部不出现
    with zipfile.ZipFile(pub["package"]) as zf:
        names = zf.namelist()
        for n in names:
            text = zf.read(n).decode("utf-8", errors="ignore")
            assert SENTINEL not in text, f"公开包 {n} 泄漏哨兵"
            assert '"raw_response"' not in text or "provider_calls" not in n, n
        # provider_calls 白名单化后：无 raw_response 键
        pc = [n for n in names if "provider_calls" in n]
        assert pc, names
        for n in pc:
            for line in zf.read(n).decode("utf-8").splitlines():
                if not line.strip():
                    continue
                rec = json.loads(line)
                assert "raw_response" not in rec, n
                mef = rec.get("message_extra_fields") or {}
                for k, v in mef.items():
                    assert isinstance(v, dict) and set(v.keys()) <= {"present", "len", "sha256"}, (
                        n,
                        k,
                        v,
                    )
                assert "preview" not in json.dumps(mef, ensure_ascii=False), n
        idx = json.loads(zf.read("request_archive_index.json"))
        assert idx["policy"] == "public"
        manifest = json.loads(zf.read("MANIFEST.json"))
        assert manifest["content_level"] == "public"

    # 受控审计包：正文保留（含哨兵——受控审计需要）+MANIFEST 标明级别
    ctl = build_handover_package(
        root, dest_dir=tmp_path, name="ctl_pkg", content_level="controlled"
    )
    with zipfile.ZipFile(ctl["package"]) as zf:
        assert any(n.endswith("_request_body.txt") for n in zf.namelist())
        manifest = json.loads(zf.read("MANIFEST.json"))
        assert manifest["content_level"] == "controlled_audit_package"
        idx = json.loads(zf.read("request_archive_index.json"))
        body_item = next(
            i for e in idx["runs"].values() for i in e if i["file"].endswith("_request_body.txt")
        )
        assert body_item["included_in_package"] is True
