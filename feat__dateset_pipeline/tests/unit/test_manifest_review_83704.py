"""83704 复核回归用例：逐条对应评审提出的四个反例与三项说明问题。"""

from __future__ import annotations

import base64
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from tools import manifest_tool as tool


def _crypto():
    """签名相关用例统一入口：缺 cryptography 时整类跳过。"""
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        return serialization, ec
    except ImportError:
        raise unittest.SkipTest("本机未安装 cryptography") from None


class _RepoCase(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix="manifest-regression-")).resolve()
        self.root = self.directory / "资料"
        self.root.mkdir()
        (self.root / "a.txt").write_bytes(b"abc")
        self.addCleanup(shutil.rmtree, self.directory, True)

    def keys(self, *, name: str = "p"):
        serialization, ec = _crypto()
        key = ec.generate_private_key(ec.SECP256R1())
        private = self.directory / f"{name}.pem"
        public = self.directory / f"{name}.pub.pem"
        private.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        public.write_bytes(
            key.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
        )
        return private, public


class SignatureBindingTests(_RepoCase):
    """反例①：签名必须绑定 platform_id / issuer / signed_at，改写后不得继续通过。"""

    def setUp(self):
        super().setUp()
        self.private, self.public = self.keys()
        created = tool.create_manifest(self.root)
        self.signed = tool.sign_manifest(
            created["manifest_sha256"], self.private, self.public, platform_id="platform_A"
        )

    def test_platform_id_rewrite_is_rejected(self):
        tampered = {**self.signed, "platform_id": "platform_B"}
        result = tool.verify_manifest(
            self.root, signature=tampered, public_key=self.public, required_platform="platform_B"
        )
        self.assertFalse(result["ok"])
        self.assertEqual([e["kind"] for e in result["errors"]], ["signature_invalid"])
        self.assertFalse(result["trust"]["verified"])

    def test_issuer_and_signed_at_rewrite_are_rejected(self):
        for field, value in [("issuer", "冒充甲方"), ("signed_at", "2020-01-01T00:00:00Z")]:
            with self.subTest(field=field):
                tampered = {**self.signed, field: value}
                result = tool.verify_manifest(self.root, signature=tampered, public_key=self.public)
                self.assertFalse(result["ok"])

    def test_extra_fields_must_go_to_extras(self):
        tampered = {**self.signed, "approved": True}
        result = tool.verify_manifest(self.root, signature=tampered, public_key=self.public)
        self.assertFalse(result["ok"])
        self.assertIn("未定义字段", result["errors"][0]["message"])

    def test_unsigned_version_one_signature_is_rejected(self):
        legacy = {**self.signed, "signature_version": "1.0"}
        result = tool.verify_manifest(self.root, signature=legacy, public_key=self.public)
        self.assertFalse(result["ok"])
        self.assertIn("签名文件版本不支持", result["errors"][0]["message"])


class SignatureFailureHandlingTests(_RepoCase):
    """反例②：损坏签名要返回 signature_invalid，不能把 cryptography 异常抛给调用方。"""

    def setUp(self):
        super().setUp()
        self.private, self.public = self.keys()
        created = tool.create_manifest(self.root)
        self.signed = tool.sign_manifest(
            created["manifest_sha256"], self.private, self.public, platform_id="maiya"
        )

    def _flip_byte(self) -> dict[str, object]:
        raw = bytearray(base64.b64decode(self.signed["signature"]))
        raw[0] ^= 0x01
        return {**self.signed, "signature": base64.b64encode(bytes(raw)).decode("ascii")}

    def test_corrupted_signature_returns_failure_not_exception(self):
        result = tool.verify_manifest(
            self.root, signature=self._flip_byte(), public_key=self.public
        )
        self.assertFalse(result["ok"])
        self.assertEqual([e["kind"] for e in result["errors"]], ["signature_invalid"])
        self.assertIn("签名校验失败", result["errors"][0]["message"])

    def test_cli_reports_failure_with_exit_code_one(self):
        signature_file = self.directory / "bad.sig.json"
        signature_file.write_text(json.dumps(self._flip_byte()), encoding="utf-8")
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = tool.main(
                [
                    "verify",
                    "--root",
                    str(self.root),
                    "--signature",
                    str(signature_file),
                    "--public-key",
                    str(self.public),
                ]
            )
        self.assertEqual(code, 1)
        self.assertIn("签名校验失败", buffer.getvalue())
        self.assertNotIn("比对通过", buffer.getvalue())
        self.assertNotIn("Traceback", buffer.getvalue())

    def test_non_base64_signature_returns_failure(self):
        tampered = {**self.signed, "signature": "***not base64***"}
        result = tool.verify_manifest(self.root, signature=tampered, public_key=self.public)
        self.assertFalse(result["ok"])
        self.assertEqual(result["errors"][0]["kind"], "signature_invalid")

    def test_broken_public_key_returns_failure(self):
        public = self.directory / "broken.pem"
        public.write_text("-----BEGIN PUBLIC KEY-----\nnope\n-----END PUBLIC KEY-----\n")
        result = tool.verify_manifest(self.root, signature=self.signed, public_key=public)
        self.assertFalse(result["ok"])
        self.assertEqual(result["errors"][0]["kind"], "signature_invalid")

    def test_broken_private_key_is_signature_error(self):
        private = self.directory / "broken.key"
        private.write_text("not a key")
        with self.assertRaises(tool.SignatureError):
            tool.sign_manifest("0" * 64, private, self.public, platform_id="maiya")


class StrictRebuildTests(_RepoCase):
    """反例③：严格重建不得让原已登记文件因为新增目录规则而消失。"""

    def setUp(self):
        super().setUp()
        (self.root / "build").mkdir()
        (self.root / "build" / "registered.txt").write_bytes(b"b")
        tool.create_manifest(self.root)

    def _side_rules(self, text: str) -> tool.IgnoreRules:
        (self.root / tool.DEFAULT_IGNORE_NAME).write_text(text, encoding="utf-8")
        return tool.IgnoreRules.locate(self.root, "manifest.json")

    def test_ignoring_directory_with_registered_file_is_refused(self):
        rules = self._side_rules("build/\n")
        with self.assertRaises(tool.ManifestError) as caught:
            tool.create_manifest(self.root, overwrite=True, strict=True, ignore=rules)
        self.assertIn("build/registered.txt", str(caught.exception))

    def test_ignoring_registered_file_directly_is_refused(self):
        rules = self._side_rules("build/registered.txt\n")
        with self.assertRaises(tool.ManifestError):
            tool.create_manifest(self.root, overwrite=True, strict=True, ignore=rules)

    def test_ignoring_unregistered_directory_is_allowed(self):
        (self.root / "scratch").mkdir()
        (self.root / "scratch" / "tmp.txt").write_bytes(b"t")
        rules = self._side_rules("scratch/\n")
        result = tool.create_manifest(self.root, overwrite=True, strict=True, ignore=rules)
        # a.txt、build/registered.txt 仍在清单里，只有未登记的 scratch/ 被排除。
        self.assertEqual(result["file_count"], 2)


class TrustMessageTests(_RepoCase):
    """反例④：外部指纹不匹配时，终端不得显示"比对通过"。"""

    def test_l1_mismatch_does_not_print_pass(self):
        tool.create_manifest(self.root)
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = tool.main(
                ["verify", "--root", str(self.root), "--expected-manifest-sha256", "0" * 64]
            )
        output = buffer.getvalue()
        self.assertEqual(code, 1)
        self.assertNotIn("比对通过", output)
        self.assertIn("未建立可信基准", output)

    def test_l1_match_still_prints_pass(self):
        created = tool.create_manifest(self.root)
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = tool.main(
                [
                    "verify",
                    "--root",
                    str(self.root),
                    "--expected-manifest-sha256",
                    created["manifest_sha256"],
                ]
            )
        self.assertEqual(code, 0)
        self.assertIn("外部指纹比对通过", buffer.getvalue())

    def test_ignore_override_downgrades_l1(self):
        (self.root / "b.txt").write_bytes(b"b")
        recorded = tool.IgnoreRules.parse("b.txt\n")
        created = tool.create_manifest(self.root, ignore=recorded)
        side = self.root / "other.ignore"
        side.write_text("", encoding="utf-8")
        result = tool.verify_manifest(
            self.root,
            expected_manifest_sha256=created["manifest_sha256"],
            ignore=tool.IgnoreRules.locate(self.root, "manifest.json", side),
            strict=False,
        )
        self.assertFalse(result["trust"]["verified"])
        self.assertIn("downgraded", result["trust"])


class ExecutableBitTests(_RepoCase):
    """说明中的执行位问题：记录之外还要核验。"""

    def test_exec_bit_change_is_detected(self):
        if os.name == "nt":
            self.skipTest("Windows 无执行位语义")
        script = self.root / "run.sh"
        script.write_bytes(b"#!/bin/sh\n")
        script.chmod(0o700)
        created = tool.create_manifest(self.root)
        self.assertTrue(
            tool.verify_manifest(self.root, expected_manifest_sha256=created["manifest_sha256"])[
                "ok"
            ]
        )
        script.chmod(0o600)  # 内容一个字节都没变
        self.assertFalse(tool.verify_manifest(self.root, strict=False)["ok"])
        result = tool.verify_manifest(self.root)
        kinds = {e["kind"] for e in result["errors"]}
        self.assertIn("mode_mismatch", kinds)
        self.assertNotIn("hash_mismatch", kinds)

    def test_gained_exec_bit_is_detected(self):
        if os.name == "nt":
            self.skipTest("Windows 无执行位语义")
        script = self.root / "plain.sh"
        script.write_bytes(b"#!/bin/sh\n")
        tool.create_manifest(self.root)
        script.chmod(0o700)
        kinds = {e["kind"] for e in tool.verify_manifest(self.root, strict=False)["errors"]}
        self.assertIn("mode_mismatch", kinds)


class SignatureFileSlotsTests(_RepoCase):
    """签名文件放在资料目录里时不得被当成资料文件。"""

    def test_default_and_numbered_slots_are_excluded(self):
        created = tool.create_manifest(self.root)
        for name in ("manifest.json.sig.json", "manifest.sig-2.json"):
            (self.root / name).write_text("{}", encoding="utf-8")
        result = tool.verify_manifest(
            self.root, expected_manifest_sha256=created["manifest_sha256"], strict=False
        )
        self.assertTrue(result["ok"], result["errors"])

    def test_other_signature_like_names_are_still_counted(self):
        created = tool.create_manifest(self.root)
        (self.root / "manifest.sig-9.json").write_text("{}", encoding="utf-8")
        kinds = {
            e["kind"]
            for e in tool.verify_manifest(
                self.root, expected_manifest_sha256=created["manifest_sha256"], strict=False
            )["errors"]
        }
        self.assertIn("extra_file", kinds)


class DependencyDocTests(unittest.TestCase):
    """说明文档与实现对齐：基础核验只用标准库，L2 单独声明 cryptography。"""

    def test_readme_marks_cryptography_as_l2_only(self):
        readme = (Path(__file__).resolve().parents[2] / "tools" / "README.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("标准库", readme)
        self.assertIn("cryptography", readme)
        self.assertIn("L2", readme)

    def test_sign_help_mentions_l2_requirement(self):
        buffer = io.StringIO()
        with redirect_stdout(buffer), self.assertRaises(SystemExit):
            tool.main(["sign", "--help"])
        self.assertIn("cryptography", buffer.getvalue())


class ExternalFilesTests(_RepoCase):
    """external_files：只豁免清单自己以外的指定文件，其他检查不放宽。"""

    def test_external_file_is_skipped_and_still_exact(self):
        created = tool.create_manifest(self.root)
        (self.root / "batch_manifest.json").write_text("{}", encoding="utf-8")
        self.assertFalse(tool.verify_manifest(self.root, strict=False)["ok"])
        result = tool.verify_manifest(
            self.root,
            expected_manifest_sha256=created["manifest_sha256"],
            strict=False,
            external_files=("batch_manifest.json",),
        )
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual(result["trust"]["level"], "L1")

    def test_external_file_does_not_hide_other_extra_files(self):
        tool.create_manifest(self.root)
        (self.root / "batch_manifest.json").write_text("{}", encoding="utf-8")
        (self.root / "匿名.txt").write_text("x", encoding="utf-8")
        result = tool.verify_manifest(
            self.root, strict=False, external_files=("batch_manifest.json",)
        )
        self.assertFalse(result["ok"])
        self.assertEqual([e["path"] for e in result["errors"]], ["匿名.txt"])


class IgnoreDirSemanticsTests(unittest.TestCase):
    """目录规则语义：只作用于目录；含 / 的规则按相对路径整体匹配（复核 84664）。"""

    @staticmethod
    def rules(*lines):
        return tool.IgnoreRules.parse("\n".join(lines) + "\n")

    def test_dir_rule_covers_descendants_but_not_same_name_file(self):
        rules = self.rules("build/")
        self.assertTrue(rules.match("build", True))
        self.assertTrue(rules.match("build/x.txt", False))
        self.assertTrue(rules.match("子/build/x.txt", False))
        self.assertTrue(rules.match("子/build", True))
        self.assertFalse(rules.match("build", False))  # 同名普通文件
        self.assertFalse(rules.match("x/build", False))  # 同名普通文件（子目录内）
        self.assertFalse(rules.match("build2/x.txt", False))

    def test_anchored_single_segment_dir_rule(self):
        rules = self.rules("/build/")
        self.assertTrue(rules.match("build", True))
        self.assertTrue(rules.match("build/x.txt", False))
        self.assertFalse(rules.match("子/build", True))
        self.assertFalse(rules.match("子/build/x.txt", False))
        self.assertFalse(rules.match("build", False))

    def test_multi_segment_dir_rule_excludes_descendants(self):
        for line in ("logs/build/", "/logs/build/"):
            with self.subTest(rule=line):
                rules = self.rules(line)
                self.assertTrue(rules.match("logs/build", True))
                self.assertTrue(rules.match("logs/build/x.txt", False))
                self.assertTrue(rules.match("logs/build/sub/y.txt", False))
                self.assertFalse(rules.match("logs/build", False))

    def test_unanchored_multi_segment_rule_matches_any_depth(self):
        rules = self.rules("logs/build/")
        self.assertTrue(rules.match("子/logs/build/x.txt", False))
        self.assertFalse(rules.match("logs/build2/x.txt", False))
        self.assertFalse(rules.match("build/x.txt", False))

    def test_anchored_multi_segment_rule_stays_at_root(self):
        rules = self.rules("/logs/build/")
        self.assertFalse(rules.match("子/logs/build/x.txt", False))

    def test_double_star_crosses_levels(self):
        rules = self.rules("logs/**/*.log", "/顶层.log")
        self.assertTrue(rules.match("logs/2026/10/a.log", False))
        self.assertTrue(rules.match("logs/a.log", False))
        self.assertFalse(rules.match("other/2026/a.log", False))
        self.assertTrue(rules.match("顶层.log", False))
        self.assertFalse(rules.match("子/顶层.log", False))


class SignatureMetadataBoundaryTests(_RepoCase):
    """元数据字段值不得含换行/控制字符，否则字段边界可被伪造（复核 84664）。"""

    BASE = {
        "platform_id": "maiya",
        "issuer": "甲方",
        "signed_at": "2026-10-30T00:00:00Z",
        "algorithm": "ecdsa-p256-sha256",
        "manifest_sha256": "a" * 64,
    }

    def test_newline_in_field_is_rejected(self):
        for field, value in (
            ("issuer", "甲方\nsigned_at:2026-10-31T00:00:00Z"),
            ("signed_at", "2026-10-30\nplatform_id:evil"),
            ("platform_id", "maiya\r"),
            ("issuer", "甲方\x00"),
        ):
            with self.subTest(field=field, value=value):
                metadata = dict(self.BASE)
                metadata[field] = value
                with self.assertRaises(tool.SignatureError):
                    tool.signature_payload("a" * 64, "b" * 64, metadata)

    def test_normal_values_still_produce_payload(self):
        payload = tool.signature_payload("a" * 64, "b" * 64, self.BASE)
        self.assertEqual(payload.count(b"\n"), 7)
        self.assertIn(b"issuer:\xe7\x94\xb2\xe6\x96\xb9\n", payload)

    def test_fields_cannot_be_relabelled_via_newline(self):
        # 把 signed_at 的内容塞进 issuer 并伪造一个 signed_at，载荷必须与原载荷不同。
        original = tool.signature_payload("a" * 64, "b" * 64, self.BASE)
        try:
            forged = tool.signature_payload(
                "a" * 64,
                "b" * 64,
                {
                    **self.BASE,
                    "issuer": "甲方\nsigned_at:2026-10-31T00:00:00Z\nsigned_at:2026-10-30T00:00:00Z",
                },
            )
        except tool.SignatureError:
            return
        self.assertNotEqual(original, forged)


if __name__ == "__main__":
    unittest.main()
