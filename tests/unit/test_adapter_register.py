"""注册适配器的校验与落盘：模式上限、inject/rollback 成对、令牌不落配置。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import yaml
from openkb.adapter_register import (
    RegisterError,
    delete_adapter,
    register_adapter,
    update_adapter,
)


class TestAdapterRegister(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def _register(self, **kw):
        base = dict(root=self.root, name="Dify 应用灰盒", mode="greybox",
                    probes=["query", "retrieve"], base_url="https://kb.example.com/api/v1")
        base.update(kw)
        return register_adapter(**base)

    def test_blackbox_writes_config_without_audit_endpoint(self) -> None:
        info = self._register(name="Dify 黑盒", mode="blackbox", probes=["query", "retrieve"])
        cfg = yaml.safe_load(Path(info["config_path"]).read_text(encoding="utf-8"))
        self.assertEqual(cfg["probes"], ["query", "retrieve"])
        self.assertEqual(cfg["modes"], ["blackbox"])
        self.assertIn("query", cfg["endpoints"])
        self.assertIn("retrieve", cfg["endpoints"])
        self.assertNotIn("audit", cfg["endpoints"])
        self.assertEqual(cfg["auth"]["type"], "none")
        self.assertFalse(info["token_saved"])
        self.assertFalse(Path(info["dir"], ".token").exists())

    def test_greybox_with_audit_requires_token(self) -> None:
        with self.assertRaises(RegisterError):
            self._register(probes=["query", "retrieve", "audit"])

    def test_greybox_audit_with_token_keeps_secret_out_of_config(self) -> None:
        info = self._register(probes=["query", "retrieve", "audit"], token="sk-secret")
        cfg = yaml.safe_load(Path(info["config_path"]).read_text(encoding="utf-8"))
        self.assertEqual(cfg["auth"]["type"], "bearer")
        self.assertTrue(cfg["auth"]["token_env"].endswith("_TOKEN"))
        self.assertNotIn("sk-secret", Path(info["config_path"]).read_text(encoding="utf-8"))
        self.assertEqual(Path(info["dir"], ".token").read_text(encoding="utf-8"), "sk-secret")
        self.assertIn("audit", cfg["endpoints"])

    def test_blackbox_cannot_declare_audit(self) -> None:
        with self.assertRaises(RegisterError):
            self._register(mode="blackbox", probes=["query", "retrieve", "audit"], token="t")

    def test_inject_must_pair_with_rollback(self) -> None:
        with self.assertRaises(RegisterError):
            self._register(mode="whitebox", probes=["query", "retrieve", "inject"], token="t")

    def test_whitebox_full_probes(self) -> None:
        info = self._register(name="SKS 白盒", mode="whitebox",
                              probes=["query", "retrieve", "audit", "inject", "rollback"],
                              token="t")
        cfg = yaml.safe_load(Path(info["config_path"]).read_text(encoding="utf-8"))
        self.assertEqual(cfg["probes"], ["query", "retrieve", "audit", "inject", "rollback"])
        self.assertIn("rollback", cfg["endpoints"])

    def test_duplicate_names_get_distinct_dirs(self) -> None:
        a = self._register(name="Dify 应用")
        b = self._register(name="Dify 应用")
        self.assertNotEqual(a["dir"], b["dir"])
        self.assertTrue(Path(a["config_path"]).is_file())
        self.assertTrue(Path(b["config_path"]).is_file())

    def test_rejects_missing_name_and_bad_url(self) -> None:
        with self.assertRaises(RegisterError):
            self._register(name="  ")
        with self.assertRaises(RegisterError):
            self._register(base_url="ftp://kb.example.com")

    def test_query_and_retrieve_are_mandatory(self) -> None:
        with self.assertRaises(RegisterError):
            self._register(probes=["retrieve"])

    # ------------------------------------------------------------ 编辑
    def test_update_rewrites_config_but_keeps_dir(self) -> None:
        info = self._register(name="Dify 应用", mode="blackbox",
                              probes=["query", "retrieve"])
        slug = info["name"]
        out = update_adapter(
            root=self.root, slug=slug, name="Dify 应用（改）", mode="greybox",
            probes=["query", "retrieve", "audit"], base_url="https://new.example.com/v2",
            token="t2")
        self.assertEqual(out["name"], slug)
        cfg = yaml.safe_load(Path(out["config_path"]).read_text(encoding="utf-8"))
        self.assertEqual(cfg["title"], "Dify 应用（改）")
        self.assertEqual(cfg["base_url"], "https://new.example.com/v2")
        self.assertEqual(cfg["modes"], ["greybox"])
        self.assertIn("audit", cfg["endpoints"])
        self.assertEqual(Path(self.root, slug, ".token").read_text(encoding="utf-8"), "t2")

    def test_update_without_token_keeps_existing_auth(self) -> None:
        info = self._register(probes=["query", "retrieve", "audit"], token="old")
        out = update_adapter(
            root=self.root, slug=info["name"], name="Dify 应用灰盒", mode="greybox",
            probes=["query", "retrieve", "audit"], base_url="https://kb.example.com/api/v1")
        cfg = yaml.safe_load(Path(out["config_path"]).read_text(encoding="utf-8"))
        self.assertEqual(cfg["auth"]["type"], "bearer")
        self.assertTrue(cfg["auth"]["token_env"])
        self.assertEqual(Path(self.root, info["name"], ".token").read_text(encoding="utf-8"), "old")

    def test_update_can_drop_audit(self) -> None:
        info = self._register(probes=["query", "retrieve", "audit"], token="old")
        out = update_adapter(
            root=self.root, slug=info["name"], name="Dify 应用灰盒", mode="blackbox",
            probes=["query", "retrieve"], base_url="https://kb.example.com/api/v1")
        cfg = yaml.safe_load(Path(out["config_path"]).read_text(encoding="utf-8"))
        self.assertNotIn("audit", cfg["endpoints"])
        self.assertEqual(cfg["modes"], ["blackbox"])

    def test_update_enforces_mode_cap(self) -> None:
        info = self._register(name="Dify 应用", mode="blackbox", probes=["query", "retrieve"])
        with self.assertRaises(RegisterError):
            update_adapter(
                root=self.root, slug=info["name"], name="Dify 应用", mode="blackbox",
                probes=["query", "retrieve", "audit"], base_url="https://kb.example.com",
                token="t")

    def test_update_unknown_raises(self) -> None:
        with self.assertRaises(RegisterError):
            update_adapter(root=self.root, slug="nope", name="x", mode="blackbox",
                           probes=["query", "retrieve"], base_url="https://kb.example.com")

    # ------------------------------------------------------------ 删除
    def test_delete_removes_dir_and_token(self) -> None:
        info = self._register(probes=["query", "retrieve", "audit"], token="secret")
        out = delete_adapter(root=self.root, slug=info["name"])
        self.assertEqual(out["name"], info["name"])
        self.assertFalse(Path(info["dir"]).exists())
        self.assertEqual(list(self.root.glob("*")), [])

    def test_delete_rejects_escape_and_unknown(self) -> None:
        for bad in ("..", "../adapters", "a/b", ""):
            with self.subTest(bad=bad):
                with self.assertRaises(RegisterError):
                    delete_adapter(root=self.root, slug=bad)
        with self.assertRaises(RegisterError):
            delete_adapter(root=self.root, slug="missing")


if __name__ == "__main__":
    unittest.main()
