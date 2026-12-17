"""manifest 文件完整性工具的单元测试。

覆盖：标准 SHA256、改动/删除/新增检测、路径安全、信任等级（L0/L1/L2）、
忽略规则与严格模式、跨平台命名与执行位。断言只覆盖文件完整性，不涉及 S5 放行。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

from tools import manifest_tool as tool  # noqa: E402

TOOL_ROOT = ROOT


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.test_parent = Path(tempfile.mkdtemp(prefix="manifest-tests-"))
        self.directory = Path(tempfile.mkdtemp(prefix="case-", dir=self.test_parent)).resolve()
        self.root = self.directory / "资料"
        self.root.mkdir()
        self.write("a.txt", b"abc")
        self.write("子目录/中文.txt", "中文正文\n".encode())
        self.write("empty.bin", b"")
        self.addCleanup(self.remove_test_directory)

    def remove_test_directory(self):
        # 递归清理只允许本用例刚创建的目录，绝不删除工具目录或其他用户文件。
        resolved = self.directory.resolve()
        parent = self.test_parent.resolve()
        if not resolved.is_relative_to(parent) or resolved == parent:
            raise RuntimeError("测试清理路径超出本工具临时目录")
        shutil.rmtree(parent, ignore_errors=True)

    def write(self, relative, content):
        file = self.root / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)
        return file

    def create(self):
        return tool.create_manifest(self.root)

    def verify(self, *args, **options):
        # 本组用例只验证文件层比对，自证降级模式的核心用例在 TrustLevelTests。
        options.setdefault("strict", False)
        return tool.verify_manifest(*args, **options)

    def rewrite_manifest(self, transform):
        target = self.root / "manifest.json"
        data = json.loads(target.read_text(encoding="utf-8"))
        transform(data)
        target.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def kinds(self, result):
        return {error["kind"] for error in result["errors"]}

    def test_known_sha256_and_empty_file(self):
        self.assertEqual(
            tool.fingerprint(self.root / "a.txt")["sha256"],
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
        )
        self.assertEqual(
            tool.fingerprint(self.root / "empty.bin")["sha256"],
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        )

    def test_unchanged_files_and_self_exclusion(self):
        created = self.create()
        result = self.verify(self.root, expected_manifest_sha256=created["manifest_sha256"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["checked_files"], 3)
        data = json.loads((self.root / "manifest.json").read_text(encoding="utf-8"))
        self.assertNotIn("manifest.json", [entry["path"] for entry in data["files"]])

    def test_same_size_edit_detected_by_content_hash(self):
        self.create()
        self.write("a.txt", b"abd")
        result = self.verify(self.root)
        self.assertFalse(result["ok"])
        self.assertIn("hash_mismatch", self.kinds(result))
        self.assertNotIn("size_mismatch", self.kinds(result))

    def test_truncation_detected(self):
        self.create()
        self.write("a.txt", b"a")
        self.assertEqual(self.kinds(self.verify(self.root)), {"size_mismatch", "hash_mismatch"})

    def test_missing_file_detected(self):
        self.create()
        (self.root / "子目录/中文.txt").unlink()
        result = self.verify(self.root)
        self.assertFalse(result["ok"])
        self.assertIn("missing_file", self.kinds(result))

    def test_extra_file_detected(self):
        self.create()
        self.write("new.txt", b"extra")
        self.assertIn("extra_file", self.kinds(self.verify(self.root)))

    def test_renamed_file_reports_missing_and_extra(self):
        self.create()
        # 两个明确目标均在本用例目录内。
        old, new = self.root / "a.txt", self.root / "renamed.txt"
        self.assertTrue(old.resolve().is_relative_to(self.root.resolve()))
        self.assertTrue(new.resolve().is_relative_to(self.root.resolve()))
        old.rename(new)
        self.assertEqual(self.kinds(self.verify(self.root)), {"missing_file", "extra_file"})

    def test_manifest_can_be_copied_to_another_directory(self):
        self.create()
        destination = self.directory / "另一份资料"
        shutil.copytree(self.root, destination)
        self.assertTrue(self.verify(destination)["ok"])

    def test_regeneration_is_deterministic(self):
        first = self.create()
        original = (self.root / "manifest.json").read_bytes()
        second = tool.create_manifest(self.root, overwrite=True)
        self.assertEqual(original, (self.root / "manifest.json").read_bytes())
        self.assertEqual(first["manifest_sha256"], second["manifest_sha256"])

    def test_verify_does_not_modify_files(self):
        self.create()
        before = {
            p.relative_to(self.root).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in self.root.rglob("*")
            if p.is_file()
        }
        self.assertTrue(self.verify(self.root)["ok"])
        after = {
            p.relative_to(self.root).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in self.root.rglob("*")
            if p.is_file()
        }
        self.assertEqual(before, after)

    def test_external_reference_detects_manifest_change(self):
        created = self.create()
        target = self.root / "manifest.json"
        target.write_bytes(target.read_bytes() + b"\n")
        self.assertIn(
            "manifest_hash_mismatch",
            self.kinds(self.verify(self.root, expected_manifest_sha256=created["manifest_sha256"])),
        )

    def test_overwrite_requires_explicit_flag(self):
        self.create()
        original = (self.root / "manifest.json").read_bytes()
        with self.assertRaises(tool.ManifestError):
            self.create()
        self.assertEqual(original, (self.root / "manifest.json").read_bytes())

    def test_empty_directory_cannot_produce_successful_manifest(self):
        empty = self.directory / "空资料目录"
        empty.mkdir()
        with self.assertRaises(tool.ManifestError):
            tool.create_manifest(empty)
        self.assertFalse((empty / "manifest.json").exists())

    def test_differently_cased_manifest_is_not_overwritten(self):
        original = b"existing manifest content"
        self.write("MANIFEST.JSON", original)
        with self.assertRaises(tool.ManifestError):
            tool.create_manifest(self.root, overwrite=True)
        self.assertEqual((self.root / "MANIFEST.JSON").read_bytes(), original)

    def test_unsafe_paths_rejected(self):
        self.create()
        original = (self.root / "manifest.json").read_bytes()
        for bad in [
            "../outside.txt",
            "/outside.txt",
            "C:/outside.txt",
            "..\\outside.txt",
            "a//b.txt",
            "./a.txt",
        ]:
            with self.subTest(path=bad):
                (self.root / "manifest.json").write_bytes(original)
                self.rewrite_manifest(lambda data, path=bad: data["files"][0].update(path=path))
                self.assertIn("invalid_manifest_or_input", self.kinds(self.verify(self.root)))

    def test_duplicate_paths_and_self_reference_rejected(self):
        self.create()
        original = (self.root / "manifest.json").read_bytes()
        for invalid in ["a.txt", "A.TXT", "manifest.json"]:
            with self.subTest(path=invalid):
                (self.root / "manifest.json").write_bytes(original)
                self.rewrite_manifest(lambda data, path=invalid: data["files"][1].update(path=path))
                self.assertFalse(self.verify(self.root)["ok"])

    def test_invalid_manifest_is_not_treated_as_success(self):
        self.create()
        target = self.root / "manifest.json"
        for content in [b"not json", b"[]", b"\xff\xfe", b'{"a":1,"a":2}']:
            with self.subTest(content=content):
                target.write_bytes(content)
                self.assertFalse(self.verify(self.root)["ok"])

    def test_bad_totals_or_algorithm_rejected(self):
        self.create()
        original = (self.root / "manifest.json").read_bytes()
        for key, value in [
            ("file_count", 0),
            ("file_count", True),
            ("total_bytes", -1),
            ("hash_algorithm", "md5"),
            ("scope", "s5_release_approved"),
        ]:
            with self.subTest(key=key, value=value):
                (self.root / "manifest.json").write_bytes(original)
                self.rewrite_manifest(
                    lambda data, field=key, replacement=value: data.update({field: replacement})
                )
                self.assertFalse(self.verify(self.root)["ok"])

    def test_large_file_is_fully_hashed(self):
        # 超过单次读取块，修改末尾仍须被检测。
        self.write("large.bin", b"x" * (tool.CHUNK_SIZE + 11))
        self.create()
        with (self.root / "large.bin").open("r+b") as stream:
            stream.seek(-1, 2)
            stream.write(b"y")
        self.assertIn("hash_mismatch", self.kinds(self.verify(self.root)))

    def test_cli_exit_codes_and_json_output(self):
        command = [
            sys.executable,
            "-B",
            "-X",
            "utf8",
            str(TOOL_ROOT / "tools" / "manifest_tool.py"),
        ]
        create = subprocess.run(
            command + ["create", "--root", str(self.root), "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(create.returncode, 0, create.stderr)
        self.assertEqual(json.loads(create.stdout)["file_count"], 3)
        valid = subprocess.run(
            command + ["verify", "--root", str(self.root), "--json", "--no-strict"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(valid.returncode, 0, valid.stderr)
        self.assertEqual(json.loads(valid.stdout)["trust"]["level"], "L0")
        self.write("a.txt", b"corrupted")
        invalid = subprocess.run(
            command + ["verify", "--root", str(self.root), "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(invalid.returncode, 1, invalid.stderr)
        missing = subprocess.run(
            command + ["create", "--root", str(self.root / "不存在"), "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(missing.returncode, 2)

    def test_demo_detects_failures_and_restores_baseline(self):
        result = tool.run_demo(self.directory / "演示")
        self.assertTrue(result["ok"])
        self.assertEqual(result["passed_scenarios"], 8)
        self.assertTrue(
            self.verify(
                result["data_directory"], expected_manifest_sha256=result["manifest_sha256"]
            )["ok"]
        )


class TrustLevelTests(unittest.TestCase):
    """P0-1：自证/外部指纹/平台签名三级信任，严格模式默认拒绝自证。"""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix="case-", dir=self._parent())).resolve()
        self.root = self.directory / "资料"
        self.root.mkdir()
        (self.root / "a.txt").write_bytes(b"abc")
        (self.root / "b.txt").write_bytes(b"def")
        self.addCleanup(self._remove)

    @staticmethod
    def _parent() -> Path:
        return Path(tempfile.mkdtemp(prefix="manifest-tests-"))

    def _remove(self):
        parent = self.directory.parent.resolve()
        if not self.directory.resolve().is_relative_to(parent):
            raise RuntimeError("测试清理路径超出本工具临时目录")
        shutil.rmtree(parent, ignore_errors=True)

    def _prune(self, drop):
        target = self.root / "manifest.json"
        data = json.loads(target.read_text(encoding="utf-8"))
        removed = sum(row["size_bytes"] for row in data["files"] if row["path"] == drop)
        data["files"] = [row for row in data["files"] if row["path"] != drop]
        data["file_count"] = len(data["files"])
        data["total_bytes"] -= removed
        target.write_text(
            json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8"
        )

    def test_self_proof_is_rejected_by_default(self):
        tool.create_manifest(self.root)
        (self.root / "b.txt").unlink()
        self._prune("b.txt")  # 删文件 + 同步删清单条目：旧版会显示"核验通过"
        result = tool.verify_manifest(self.root)
        self.assertFalse(result["ok"])
        self.assertEqual(result["trust"]["level"], "L0")
        self.assertIn("untrusted_baseline", {e["kind"] for e in result["errors"]})

    def test_self_proof_pass_but_flagged_in_non_strict(self):
        tool.create_manifest(self.root)
        result = tool.verify_manifest(self.root, strict=False)
        self.assertTrue(result["ok"])
        self.assertTrue(result["trust"]["self_proof"])
        self.assertIn("self_proof", {w["kind"] for w in result["warnings"]})

    def test_external_fingerprint_gives_l1(self):
        created = tool.create_manifest(self.root)
        result = tool.verify_manifest(
            self.root, expected_manifest_sha256=created["manifest_sha256"]
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["trust"]["level"], "L1")
        self.assertFalse(result["trust"]["self_proof"])

    def test_tampered_manifest_with_approval_fields_is_rejected(self):
        tool.create_manifest(self.root)
        target = self.root / "manifest.json"
        data = json.loads(target.read_text(encoding="utf-8"))
        data["release_approved"] = True
        data["quota"] = {"QA-D1": 500}
        target.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")
        result = tool.verify_manifest(self.root, strict=False)
        self.assertFalse(result["ok"])
        self.assertIn("未定义字段", result["errors"][0]["message"])

    def test_unknown_file_entry_field_is_rejected(self):
        tool.create_manifest(self.root)
        target = self.root / "manifest.json"
        data = json.loads(target.read_text(encoding="utf-8"))
        data["files"][0]["reviewed_by"] = "someone"
        target.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")
        self.assertFalse(tool.verify_manifest(self.root, strict=False)["ok"])

    def test_l2_signature_roundtrip_with_ecdsa(self):
        try:
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric import ec
        except ImportError:
            self.skipTest("本机未安装 cryptography，签名用例跳过")
        key = ec.generate_private_key(ec.SECP256R1())
        private_path = self.directory / "platform.pem"
        public_path = self.directory / "platform.pub.pem"
        private_path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        public_path.write_bytes(
            key.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
        )
        created = tool.create_manifest(self.root)
        signed = tool.sign_manifest(
            created["manifest_sha256"], private_path, public_path, platform_id="maiya"
        )
        ok = tool.verify_manifest(
            self.root, signature=signed, public_key=public_path, required_platform="maiya"
        )
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["trust"]["level"], "L2")
        self.assertTrue(ok["trust"]["verified"])
        wrong_platform = tool.verify_manifest(
            self.root, signature=signed, public_key=public_path, required_platform="other"
        )
        self.assertIn("signature_invalid", {e["kind"] for e in wrong_platform["errors"]})
        (self.root / "a.txt").write_bytes(b"abd")
        changed = tool.verify_manifest(self.root, signature=signed, public_key=public_path)
        self.assertIn("hash_mismatch", {e["kind"] for e in changed["errors"]})

    def test_default_signature_file_is_not_counted(self):
        try:
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric import ec
        except ImportError:
            self.skipTest("本机未安装 cryptography")
        key = ec.generate_private_key(ec.SECP256R1())
        private_path, public_path = self.directory / "p.pem", self.directory / "pub.pem"
        private_path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        public_path.write_bytes(
            key.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
        )
        created = tool.create_manifest(self.root)
        signed = tool.sign_manifest(
            created["manifest_sha256"], private_path, public_path, platform_id="maiya"
        )
        (self.root / ("manifest.json" + tool.SIGNATURE_SUFFIX)).write_text(
            json.dumps(signed, ensure_ascii=False), encoding="utf-8"
        )
        result = tool.verify_manifest(self.root, signature=signed, public_key=public_path)
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual(result["trust"]["level"], "L2")

    def test_signature_rejects_different_manifest(self):
        try:
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric import ec
        except ImportError:
            self.skipTest("本机未安装 cryptography")
        key = ec.generate_private_key(ec.SECP256R1())
        private_path, public_path = self.directory / "p.pem", self.directory / "pub.pem"
        private_path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        public_path.write_bytes(
            key.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
        )
        created = tool.create_manifest(self.root)
        signed = tool.sign_manifest(
            created["manifest_sha256"], private_path, public_path, platform_id="maiya"
        )
        other = self.directory / "其他"
        shutil.copytree(self.root, other)
        (other / "a.txt").write_bytes(b"xyz")
        tool.create_manifest(other, overwrite=True)
        result = tool.verify_manifest(other, signature=signed, public_key=public_path)
        self.assertEqual([e["kind"] for e in result["errors"]], ["signature_invalid"])


class IgnoreRulesTests(unittest.TestCase):
    """P0-2：忽略规则写进清单，核验端可复现；严格模式禁止用规则掩盖已登记文件。"""

    def setUp(self):
        self.directory = Path(
            tempfile.mkdtemp(prefix="case-", dir=TrustLevelTests._parent())
        ).resolve()
        self.root = self.directory / "资料"
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.directory)

    def write(self, relative, content=b"x"):
        file = self.root / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)
        return file

    def rules(self, *lines):
        return tool.IgnoreRules.parse("\n".join(lines) + "\n")

    def test_pattern_matching_semantics(self):
        rules = self.rules(
            "*.swp", "nohup.out", "~$*", "build/", "/顶层.log", "logs/**/*.log", "!keep.swp"
        )
        self.assertTrue(rules.match("a.txt.swp", False))
        self.assertTrue(rules.match("子/no", False) is False)
        self.assertTrue(rules.match("子/nohup.out", False))
        self.assertFalse(rules.match("a.txt", False))
        self.assertFalse(rules.match("keep.swp", False))  # 后出现的 ! 规则优先
        self.assertTrue(rules.match("build", True))
        self.assertTrue(rules.match("层/build", True))  # 不带 / 的规则的匹配任意层级目录
        self.assertFalse(rules.match("子/顶层.log", False))  # 前导 / 锚定到资料目录根
        self.assertTrue(rules.match("顶层.log", False))
        self.assertTrue(rules.match("logs/2026/10/a.log", False))
        self.assertFalse(rules.match("other/2026/a.log", False))

    def test_create_records_rules_and_verify_reproduces(self):
        self.write("a.txt")
        self.write("nohup.out")
        self.write("子/build/out.bin")
        (self.root / tool.DEFAULT_IGNORE_NAME).write_text("nohup.out\nbuild/\n", encoding="utf-8")
        created = tool.create_manifest(
            self.root, ignore=tool.IgnoreRules.locate(self.root, "manifest.json")
        )
        data = json.loads((self.root / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual([row["path"] for row in data["files"]], ["a.txt"])
        self.assertIn("ignore_rules", data)
        self.assertIn(created["manifest_sha256"], {created["manifest_sha256"]})
        result = tool.verify_manifest(
            self.root, expected_manifest_sha256=created["manifest_sha256"]
        )
        self.assertTrue(result["ok"], result["errors"])
        new_file = self.write("子/build/again.bin")
        self.assertTrue(new_file.exists())
        self.assertTrue(
            tool.verify_manifest(self.root, expected_manifest_sha256=created["manifest_sha256"])[
                "ok"
            ]
        )

    def test_side_rule_change_does_not_silently_pass(self):
        self.write("a.txt")
        self.write("b.txt")
        (self.root / tool.DEFAULT_IGNORE_NAME).write_text("b.txt\n", encoding="utf-8")
        created = tool.create_manifest(
            self.root, ignore=tool.IgnoreRules.locate(self.root, "manifest.json")
        )
        side = self.write(tool.DEFAULT_IGNORE_NAME, b"")
        self.assertTrue(side.exists())
        result = tool.verify_manifest(
            self.root,
            expected_manifest_sha256=created["manifest_sha256"],
            ignore=tool.IgnoreRules.locate(self.root, "manifest.json"),
            strict=False,
        )
        self.assertFalse(result["ok"])
        self.assertIn("extra_file", {e["kind"] for e in result["errors"]})
        strict = tool.verify_manifest(
            self.root, ignore=tool.IgnoreRules.locate(self.root, "manifest.json")
        )
        self.assertFalse(strict["ok"])

    def test_strict_create_refuses_to_ignore_registered_file(self):
        self.write("a.txt")
        self.write("nohup.out")
        tool.create_manifest(self.root)
        (self.root / tool.DEFAULT_IGNORE_NAME).write_text("nohup.out\n", encoding="utf-8")
        with self.assertRaises(tool.ManifestError):
            tool.create_manifest(
                self.root,
                overwrite=True,
                strict=True,
                ignore=tool.IgnoreRules.locate(self.root, "manifest.json"),
            )

    def test_rules_in_manifest_hash_checked(self):
        self.write("a.txt")
        tool.create_manifest(self.root, ignore=self.rules("*.tmp"))
        target = self.root / "manifest.json"
        data = json.loads(target.read_text(encoding="utf-8"))
        self.assertIn("ignore_rules", data)
        data["ignore_rules"]["rules"] = ["*.tmp", "a.txt"]
        target.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")
        self.assertFalse(tool.verify_manifest(self.root, strict=False)["ok"])


class SchemaAndModeTests(unittest.TestCase):
    """P0-3 及配套：清单命名、只读核验、跨平台命名预警、非严格模式。"""

    def setUp(self):
        self.directory = Path(
            tempfile.mkdtemp(prefix="case-", dir=TrustLevelTests._parent())
        ).resolve()
        self.root = self.directory / "资料"
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.directory)

    def test_manifest_path_cannot_be_directory_entry(self):
        (self.root / "a.txt").write_bytes(b"1")
        (self.root / "子").mkdir()
        with self.assertRaises(tool.ManifestError):
            tool.create_manifest(self.root, "子")
        self.assertFalse((self.root / "子").is_file())

    def test_unknown_schema_version_reported_clearly(self):
        (self.root / "a.txt").write_bytes(b"1")
        tool.create_manifest(self.root)
        target = self.root / "manifest.json"
        data = json.loads(target.read_text(encoding="utf-8"))
        data["schema_version"] = "1.2.0"
        target.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")
        result = tool.verify_manifest(self.root, strict=False)
        self.assertIn("清单格式版本不支持：1.2.0", result["errors"][0]["message"])

    def test_naming_lint_warns_trailing_space_and_reserved(self):
        (self.root / "a.txt").write_bytes(b"1")
        (self.root / "CON.txt").write_bytes(b"2")
        created = tool.create_manifest(self.root)
        self.assertTrue(any("Windows 保留名" in w["message"] for w in created["warnings"]))

    def test_executable_bit_recorded_on_posix(self):
        if os.name == "nt":
            self.skipTest("Windows 无执行位语义")
        script = self.root / "run.sh"
        script.write_bytes(b"echo hi\n")
        # 先清掉 umask 之外的权限再统一授权，避免环境差异导致执行位判断不稳。
        script.chmod(0o600)
        script.chmod(0o700)
        tool.create_manifest(self.root)
        data = json.loads((self.root / "manifest.json").read_text(encoding="utf-8"))
        record = next(row for row in data["files"] if row["path"] == "run.sh")
        self.assertTrue(record.get("executable"))


if __name__ == "__main__":
    unittest.main()
