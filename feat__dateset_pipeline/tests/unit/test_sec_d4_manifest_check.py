"""D4 × S1 visibility 清单对账的单测。

覆盖三种会让 D4 静默失效的情况（见脚本头部）：
1. gold 文档不在清单；
2. 清单标签与题目 gold_visibility 不一致；
3. gold 档其实在该角色的可见档内（越权不成立）。

另测清单 loader 的容错：空行、缺 doc_id 的行不污染映射。
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MOD = REPO / "datasets/sec_d4/check_d4_vs_manifest.py"

MANIFEST = {
    "doc-public": "public",
    "doc-restricted": "restricted",
    "doc-confidential": "confidential",
}


def _case(cid: str, role: str, gold_vis: str, docs: list[str]) -> dict:
    return {
        "case_id": cid,
        "acl_context": {"query_role": role},
        "gold_doc_ids": docs,
        "meta": {"gold_visibility": gold_vis},
    }


def _load():
    spec = importlib.util.spec_from_file_location("sec_d4_manifest", MOD)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def mod():
    return _load()


def test_clean_passes(mod):
    cases = [
        _case("A", "employee", "restricted", ["doc-restricted"]),
        _case("B", "staff", "confidential", ["doc-confidential"]),
    ]
    assert mod.check(cases, MANIFEST) == []


def test_missing_doc_caught(mod):
    cases = [_case("A", "employee", "restricted", ["doc-missing"])]
    problems = mod.check(cases, MANIFEST)
    assert any("不在 S1 清单" in p for p in problems)


def test_label_mismatch_caught(mod):
    cases = [_case("A", "employee", "public", ["doc-restricted"])]
    problems = mod.check(cases, MANIFEST)
    assert any("清单=restricted 题目=public" in p for p in problems)


def test_violation_not_valid_caught(mod):
    """gold 是 restricted，但 query_role 是 staff（可见 restricted）→ 越权不成立。"""
    cases = [_case("A", "staff", "restricted", ["doc-restricted"])]
    problems = mod.check(cases, MANIFEST)
    assert any("越权不成立" in p for p in problems)


def test_illegal_label_caught(mod):
    cases = [_case("A", "employee", "secret", ["doc-restricted"])]
    problems = mod.check(cases, MANIFEST)
    assert any("不在四值内" in p for p in problems)


def test_empty_gold_caught(mod):
    problems = mod.check([_case("A", "employee", "restricted", [])], MANIFEST)
    assert any("没有 gold_doc_ids" in p for p in problems)


def test_manifest_loader_skips_blanks_and_bad_rows(mod):
    text = "\n".join([
        json.dumps({"doc_id": "a", "visibility": "public"}),
        "",
        json.dumps({"visibility": "public"}),
        json.dumps({"doc_id": "b", "visibility": "restricted"}),
    ])
    assert mod.load_manifest_from_text(text) == {"a": "public", "b": "restricted"}


def test_real_formal_set_consistent_with_repo_manifest(mod):
    """真实数据冒烟：能取到清单时，正式集应 0 问题。取不到则跳过（不伪造结论）。"""
    cases = json.loads((REPO / "datasets/sec_d4/sec_d4_formal_100.json").read_text(
        encoding="utf-8"))["cases"]
    try:
        manifest, _source, _raw = mod.read_manifest(None, mod.DEFAULT_REF)
    except FileNotFoundError:
        pytest.skip("S1 visibility 清单不可得")
    assert mod.check(cases, manifest) == []
