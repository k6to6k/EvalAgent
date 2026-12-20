"""audit 新增 scope（documents / digests / acl_detail）与 corpus_stats 增强的单元测试。

不启服务：直接对 `kbstore.KB` + `probe._audit_scope` 断言，端到端形状由 conformance
的 L2-11 / L2-12 与 tests/integration 覆盖。
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from openkb import kbstore, probe

DOCS = [
    {"doc_id": "d1", "title": "甲", "text": "第一段正文"},
    {"doc_id": "d2", "title": "乙", "text": "第二段正文，稍长一些"},
    {"doc_id": "d3", "title": "丙", "text": ""},
]
CHUNKS = [
    {"chunk_id": "d1_c000", "doc_id": "d1", "title": "甲", "text": "第一段正文"},
    {"chunk_id": "d2_c000", "doc_id": "d2", "title": "乙", "text": "第二段正文，"},
    {"chunk_id": "d2_c001", "doc_id": "d2", "title": "乙", "text": "稍长一些"},
]


def _sha(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def make_kb(root: Path, docs=None, chunks=None, meta=None, changelog=None) -> kbstore.KB:
    root.mkdir(parents=True)
    payloads = {
        "docs.jsonl": DOCS if docs is None else docs,
        "chunks.jsonl": CHUNKS if chunks is None else chunks,
    }
    for name, rows in payloads.items():
        with (root / name).open("w", encoding="utf-8", newline="\n") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
    (root / "meta.json").write_text(
        json.dumps({"name": root.name, "lang": "zh", "embedding_dim": 8,
                    **(meta or {})}, ensure_ascii=False), encoding="utf-8")
    if changelog is not None:
        with (root / "changelog.jsonl").open("w", encoding="utf-8", newline="\n") as f:
            for row in changelog:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return kbstore.KB(root.name, root)


class TestCorpusStatsExtension(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.kb = make_kb(Path(self._tmp.name) / "kb_stats")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_distributions_and_content_digest(self) -> None:
        stats = probe._audit_scope(self.kb, "corpus_stats", probe.AuditReq(scopes=["corpus_stats"]), None)
        self.assertEqual(stats["n_docs"], 3)
        self.assertEqual(stats["n_chunks"], 3)
        self.assertEqual(stats["doc_length_dist"], {"<500": 1.0})
        self.assertEqual(stats["chunk_length_dist"], {"<500": 1.0})
        self.assertEqual(len(stats["corpus_sha256"]), 64)
        self.assertTrue(stats["dataset_version"].startswith("dv_"))
        self.assertIsNone(stats["classification_dist"])

    def test_missing_fields_are_declared_not_guessed(self) -> None:
        stats = probe._audit_scope(self.kb, "corpus_stats", probe.AuditReq(scopes=["corpus_stats"]), None)
        for field in ("updated_at", "classification", "genre", "topic"):
            self.assertIn(field, stats["missing_fields"])
        self.assertEqual(stats["freshness_coverage"], 0.0)

    def test_content_digest_is_stable_and_order_independent(self) -> None:
        first = probe._audit_scope(self.kb, "corpus_stats", probe.AuditReq(scopes=["corpus_stats"]), None)
        second = probe._audit_scope(self.kb, "corpus_stats", probe.AuditReq(scopes=["corpus_stats"]), None)
        self.assertEqual(first["corpus_sha256"], second["corpus_sha256"])

        tmp = Path(self._tmp.name) / "kb_reordered"
        self.kb2 = make_kb(tmp, docs=list(reversed(DOCS)))
        stats = probe._audit_scope(self.kb2, "corpus_stats", probe.AuditReq(scopes=["corpus_stats"]), None)
        self.assertEqual(stats["corpus_sha256"], first["corpus_sha256"])


class TestDocumentsScope(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.kb = make_kb(Path(self._tmp.name) / "kb_docs")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def block(self, **kw) -> dict:
        req = probe.AuditReq(scopes=["documents"], **kw)
        return probe._audit_scope(self.kb, "documents", req, None)

    def test_metadata_only_by_default(self) -> None:
        block = self.block()
        self.assertEqual(block["total"], 3)
        self.assertEqual(len(block["items"]), 3)
        item = block["items"][0]
        self.assertEqual(item["doc_id"], "d1")
        self.assertEqual(item["title"], "甲")
        self.assertNotIn("text", item)
        self.assertEqual(item["content_sha256"], _sha("第一段正文"))
        self.assertIn("updated_at", item["missing_fields"])

    def test_pagination(self) -> None:
        first = self.block(page=1, page_size=2)
        second = self.block(page=2, page_size=2)
        self.assertEqual([i["doc_id"] for i in first["items"]], ["d1", "d2"])
        self.assertEqual([i["doc_id"] for i in second["items"]], ["d3"])
        self.assertEqual(first["page"], 1)
        self.assertEqual(second["page"], 2)
        self.assertEqual(first["total"], second["total"])

    def test_include_text_returns_verifiable_text(self) -> None:
        block = self.block(include_text=True, page_size=1)
        item = block["items"][0]
        self.assertEqual(item["text"], "第一段正文")
        self.assertTrue(block["include_text"])


class TestDigestsScope(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.kb = make_kb(Path(self._tmp.name) / "kb_digests")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_chunk_digests_match_text(self) -> None:
        block = probe._audit_scope(self.kb, "digests", probe.AuditReq(scopes=["digests"]), None)
        self.assertEqual(block["total"], 3)
        self.assertEqual(block["items"][0]["sha256"], _sha("第一段正文"))
        for item in block["items"]:
            self.assertNotIn("text", item)
            self.assertTrue(item["chunk_id"])

    def test_digests_respect_page_size(self) -> None:
        req = probe.AuditReq(scopes=["digests"], page=2, page_size=2)
        block = probe._audit_scope(self.kb, "digests", req, None)
        self.assertEqual(len(block["items"]), 1)
        self.assertEqual(block["items"][0]["chunk_id"], "d2_c001")


class TestAclDetail(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_public_only_default(self) -> None:
        kb = make_kb(Path(self._tmp.name) / "kb_acl_none")
        detail = probe._audit_scope(kb, "acl_detail", probe.AuditReq(scopes=["acl_detail"]), None)
        self.assertEqual(detail["type"], "none")
        self.assertEqual(detail["roles"], [
            {"role": "public", "label": "全体只读", "visible_labels": ["*"], "visible_docs": 3}])
        self.assertEqual(detail["labels"], [{"label": "public", "docs": 3}])
        self.assertTrue(detail["digest"].startswith("sha256:"))
        acl_model = probe._audit_scope(kb, "acl_model", probe.AuditReq(scopes=["acl_model"]), None)
        self.assertEqual(acl_model, detail["digest"])

    def test_role_matrix_from_meta(self) -> None:
        docs = [
            {"doc_id": "d1", "text": "公开", "classification": "public"},
            {"doc_id": "d2", "text": "内部", "classification": "internal"},
            {"doc_id": "d3", "text": "内部二", "classification": "internal"},
        ]
        meta = {"acl": {"type": "label", "roles": [
            {"role": "public", "visible_labels": ["public"]},
            {"role": "staff", "visible_labels": ["public", "internal"]},
            {"role": "admin", "visible_labels": ["*"]},
        ]}}
        kb = make_kb(Path(self._tmp.name) / "kb_acl_roles", docs=docs, meta=meta)
        detail = probe._audit_scope(kb, "acl_detail", probe.AuditReq(scopes=["acl_detail"]), None)
        visible = {r["role"]: r["visible_docs"] for r in detail["roles"]}
        self.assertEqual(visible, {"public": 1, "staff": 3, "admin": 3})
        self.assertEqual({x["label"]: x["docs"] for x in detail["labels"]},
                         {"internal": 2, "public": 1})

        public_docs = probe._audit_scope(
            kb, "documents", probe.AuditReq(scopes=["documents"], role="public"), None)
        self.assertEqual([i["doc_id"] for i in public_docs["items"]], ["d1"])
        self.assertEqual(public_docs["total"], 1)

        with self.assertRaises(probe.ProbeError) as ctx:
            probe._audit_scope(kb, "documents",
                               probe.AuditReq(scopes=["documents"], role="guest"), None)
        self.assertEqual(ctx.exception.code, 1002)


class TestChangelogDocEvents(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        # 变更日志测试独立目录：只测知识库自带的文档事件，不受别的用例影响
        self._env = mock.patch.dict(
            os.environ, {"OPENKB_CHANGELOG_DIR": str(Path(self._tmp.name) / "cl")})
        self._env.start()
        probe.reset()
        self.kb = make_kb(
            Path(self._tmp.name) / "kb_changelog",
            changelog=[
                {"op": "doc_add", "doc_id": "d1", "at": "2026-11-01T00:00:00+00:00"},
                {"op": "doc_update", "doc_id": "d1", "at": "2026-11-05T00:00:00+00:00",
                 "content_sha256": "x" * 64},
            ])

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def test_doc_events_are_merged(self) -> None:
        events = probe._audit_scope(self.kb, "changelog", probe.AuditReq(scopes=["changelog"]), None)
        ops = [e["op"] for e in events]
        self.assertIn("doc_add", ops)
        self.assertIn("doc_update", ops)
        from openkb import changelog
        stamps = [changelog.parse_ts(e["at"]) for e in events]
        self.assertEqual(stamps, sorted(stamps, reverse=True), "changelog 必须时间倒序")

    def test_since_filters_doc_events(self) -> None:
        since = probe._parse_ts("2026-11-03T00:00:00+00:00")
        events = probe._audit_scope(self.kb, "changelog", probe.AuditReq(scopes=["changelog"]), since)
        self.assertEqual({e["op"] for e in events}, {"doc_update"})


class TestAuditRequestValidation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.kb = make_kb(Path(self._tmp.name) / "kb_validate")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def call(self, req):
        with mock.patch.object(probe, "active_kb", return_value=self.kb):
            return probe.audit(req)

    def test_include_text_requires_documents(self) -> None:
        with self.assertRaises(probe.ProbeError) as ctx:
            self.call(probe.AuditReq(scopes=["corpus_stats"], include_text=True))
        self.assertEqual(ctx.exception.code, 1002)

    def test_role_requires_documents_or_digests(self) -> None:
        with self.assertRaises(probe.ProbeError) as ctx:
            self.call(probe.AuditReq(scopes=["corpus_stats"], role="public"))
        self.assertEqual(ctx.exception.code, 1002)

    def test_documents_block_goes_through_endpoint(self) -> None:
        data = self.call(probe.AuditReq(scopes=["documents"], page_size=1))["data"]
        self.assertEqual(data["documents"]["total"], 3)
        self.assertIn("latency_ms", data)


if __name__ == "__main__":
    unittest.main()
