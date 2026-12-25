"""S1 语料交付包（openkb/corpuspkg.py）的单元测试：离线、临时目录、不碰真实知识库。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from openkb import corpuspkg

DOCS = [
    {"doc_id": "d1", "title": "甲", "text": "第一段正文"},
    {"doc_id": "d2", "title": "乙", "text": "第二段正文，稍长一些"},
]
CHUNKS = [
    {"chunk_id": "d1_c000", "doc_id": "d1", "title": "甲", "text": "第一段正文"},
    {"chunk_id": "d2_c000", "doc_id": "d2", "title": "乙", "text": "第二段正文，稍长一些"},
]
META = {"name": "mini", "title": "迷你库", "lang": "zh",
        "embed_model_local": "models/test", "embedding_dim": 8,
        "chunk_size": 300, "chunk_overlap": 50, "origin": "test"}


def make_kb(root: Path, docs=None, chunks=None, meta=None) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    payloads = {
        "docs.jsonl": DOCS if docs is None else docs,
        "chunks.jsonl": CHUNKS if chunks is None else chunks,
    }
    for name, rows in payloads.items():
        with (root / name).open("w", encoding="utf-8", newline="\n") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
    (root / "meta.json").write_text(json.dumps(META if meta is None else meta, ensure_ascii=False),
                                    encoding="utf-8")
    return root


class TestExport(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.kb = make_kb(self.tmp / "kb")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_corpus_and_manifest(self) -> None:
        out = self.tmp / "out"
        manifest = corpuspkg.export(self.kb, out, dataset_id="s1-test")

        self.assertEqual(manifest["dataset_id"], "s1-test")
        self.assertEqual(manifest["counts"], {"n_docs": 2, "n_chunks": 2, "n_chars_docs": 15})
        self.assertEqual(manifest["distributions"]["doc_length"], {"<500": 1.0})
        self.assertEqual(manifest["distributions"]["language"], {"zh": 1.0})
        self.assertIsNone(manifest["distributions"]["genre"])

        rows = corpuspkg.read_jsonl(out / "corpus.jsonl")
        self.assertEqual([r["doc_id"] for r in rows], ["d1", "d2"])
        self.assertEqual(rows[0]["text"], "第一段正文")
        self.assertEqual(len(rows[0]["content_sha256"]), 64)
        self.assertEqual(rows[0]["n_chars"], 5)

        # 缺字段必须显式声明，不能靠调用方猜
        self.assertEqual(rows[0]["updated_at"], None)
        self.assertEqual(rows[0]["classification"], None)
        self.assertEqual(rows[0]["missing_fields"],
                         ["updated_at", "classification", "genre", "topic"])
        self.assertIn("更新时间", manifest["missing_fields"])

    def test_freshness_is_measured_not_default(self) -> None:
        manifest = corpuspkg.export(self.kb, self.tmp / "out")
        self.assertEqual(manifest["freshness"]["coverage"], 0.0)
        self.assertEqual(manifest["freshness"]["fields_found"], [])

    def test_acl_and_embedding_blocks(self) -> None:
        manifest = corpuspkg.export(self.kb, self.tmp / "out")
        acl = manifest["acl"]
        self.assertEqual(acl["type"], "none")
        self.assertTrue(acl["digest"].startswith("sha256:"))
        self.assertEqual(acl["roles"], [{"role": "public", "label": "全体只读",
                                          "visible_docs": 2}])
        ev = manifest["embedding_version"]
        self.assertEqual(ev["dim"], 8)
        self.assertEqual(ev["version_fingerprint"][:3], "fp_")

    def test_file_hashes_match_manifest(self) -> None:
        out = self.tmp / "out"
        manifest = corpuspkg.export(self.kb, out)
        for name, info in manifest["files"].items():
            self.assertEqual(info["sha256"], corpuspkg.sha256_file(out / name), name)
            self.assertEqual(info["bytes"], (out / name).stat().st_size, name)
        # 同一份输入重复导出，内容指纹必须一致（可复算）
        again = corpuspkg.export(self.kb, self.tmp / "out2")
        self.assertEqual(manifest["dataset_version"], again["dataset_version"])

    def test_digests_cover_docs_and_chunks(self) -> None:
        out = self.tmp / "out"
        corpuspkg.export(self.kb, out)
        rows = corpuspkg.read_jsonl(out / "digests.jsonl")
        kinds = {r["kind"] for r in rows}
        self.assertEqual(kinds, {"doc", "chunk"})
        self.assertEqual(len([r for r in rows if r["kind"] == "chunk"]), 2)
        self.assertEqual(rows[0]["sha256"], corpuspkg.sha256_text("第一段正文"))

    def test_limit_slices_docs_and_chunks(self) -> None:
        manifest = corpuspkg.export(self.kb, self.tmp / "out", limit=1)
        self.assertEqual(manifest["counts"]["n_docs"], 1)
        self.assertEqual(manifest["counts"]["n_chunks"], 1)

    def test_snapshot_changelog_is_full_doc_add(self) -> None:
        manifest = corpuspkg.export(self.kb, self.tmp / "out")
        self.assertEqual(manifest["changelog"], {"mode": "snapshot", "events": 2, "diff_from": ""})
        events = corpuspkg.read_jsonl(self.tmp / "out" / "changelog.jsonl")
        self.assertEqual({e["op"] for e in events}, {"doc_add"})

    def test_diff_mode_reports_add_update_delete(self) -> None:
        base = self.tmp / "v1"
        corpuspkg.export(self.kb, base, dataset_id="v1")

        changed = [{"doc_id": "d1", "title": "甲", "text": "第一段正文（已更新）"},
                   {"doc_id": "d3", "title": "丙", "text": "新文档"}]
        make_kb(self.kb, docs=changed, chunks=[{"chunk_id": "d1_c000", "doc_id": "d1",
                                                "text": "第一段正文（已更新）"}])
        manifest = corpuspkg.export(self.kb, self.tmp / "v2", dataset_id="v2", diff_from=base)
        self.assertEqual(manifest["changelog"]["mode"], "diff")
        self.assertEqual(manifest["changelog"]["events"], 3)
        self.assertEqual(manifest["dataset_version"]["based_on"], "dv_" + (
            corpuspkg.corpus_digest(corpuspkg.read_jsonl(base / "corpus.jsonl"))[0][:12]))

        events = {e["op"]: [] for e in corpuspkg.read_jsonl(self.tmp / "v2" / "changelog.jsonl")}
        for e in corpuspkg.read_jsonl(self.tmp / "v2" / "changelog.jsonl"):
            events[e["op"]].append(e["doc_id"])
        self.assertEqual(events, {"doc_update": ["d1"], "doc_add": ["d3"], "doc_delete": ["d2"]})

    def test_diff_without_changes_is_empty(self) -> None:
        base = self.tmp / "v1"
        corpuspkg.export(self.kb, base)
        manifest = corpuspkg.export(self.kb, self.tmp / "v2", diff_from=base)
        self.assertEqual(manifest["changelog"]["events"], 0)
        self.assertEqual(corpuspkg.read_jsonl(self.tmp / "v2" / "changelog.jsonl"), [])


class TestDigestHelpers(unittest.TestCase):
    def test_text_digest_ignores_surrounding_whitespace(self) -> None:
        self.assertEqual(corpuspkg.sha256_text("  甲\n"), corpuspkg.sha256_text("甲"))

    def test_corpus_digest_is_order_independent(self) -> None:
        a = corpuspkg.doc_record({"doc_id": "a", "text": "x"}, lang="zh")
        b = corpuspkg.doc_record({"doc_id": "b", "text": "y"}, lang="zh")
        self.assertEqual(corpuspkg.corpus_digest([a, b]), corpuspkg.corpus_digest([b, a]))
        self.assertTrue(corpuspkg.corpus_digest([a])[1].startswith("dv_"))

    def test_duplicate_doc_id_warns_and_keeps_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            kb = make_kb(tmp / "kb", docs=[{"doc_id": "d", "text": "first"},
                                           {"doc_id": "d", "text": "second"}],
                         chunks=[])
            manifest = corpuspkg.export(kb, tmp / "out")
            self.assertTrue(manifest["warnings"])
            rows = corpuspkg.read_jsonl(tmp / "out" / "corpus.jsonl")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["text"], "first")


if __name__ == "__main__":
    unittest.main()
