"""文件清单与 SHA256 工具（1.2.1），Python 3.9+。

依赖边界：create / verify 的 L0、L1 与 demo 只用标准库；只有 sign 与 L2 签名核验
需要 cryptography，未安装时这两条路径返回明确错误并建议改用 L1。
此模块只核验文件完整性，不判定题目质量、配额、S3/S4 结论或 S5 放行。
清单不记录自身 SHA256；生成命令会将清单指纹输出，供外部登记。
每次核验都会标明信任等级（L0 自证 / L1 外部指纹 / L2 平台签名），
verify 默认严格模式：没有达到 L1 及以上一律不通过。
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import os
import platform
import re
import stat
import sys
import tempfile
import uuid
from collections.abc import Iterable
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Any

TOOL_VERSION = "1.2.1"
SCHEMA_VERSION = "1.1.0"
SUPPORTED_SCHEMA_VERSIONS = (SCHEMA_VERSION,)
CHUNK_SIZE = 1024 * 1024
SHA256_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
CHARACTER_RULE = re.compile(r"[^0-9A-Za-z_\-\u4e00-\u9fff.]\Z")
WINDOWS_RESERVED = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}
ALLOWED_MANIFEST_KEYS = {
    "schema_version",
    "scope",
    "hash_algorithm",
    "manifest_path",
    "file_count",
    "total_bytes",
    "files",
    "ignore_rules",
    "generator",
}
ALLOWED_ENTRY_KEYS = {"path", "size_bytes", "sha256", "executable"}
EXECUTABLE = "executable"
SCOPE = "file_integrity"
DEFAULT_IGNORE_NAME = ".manifestignore"
SIGNATURE_SUFFIX = ".sig.json"
SIGNATURE_MAX_FILES = 4
SIGNATURE_EXTRA_KEYS = (
    "format",
    "signature_version",
    "platform_key_fingerprint",
    "signature",
    "extras",
)
NAME_LIMIT_BYTES = 255
NAME_LIMIT_CHARS = 120

# 信任等级：L0 拿目录里的清单当基准，等于用被告的证词给被告作证；L1/L2 才需要清单之外的东西。
TRUST_LEVELS = {
    "L1": "外部登记指纹",
    "L2": "平台私钥签名",
}


class ManifestError(Exception):
    """输入、文件读取或清单格式错误。"""


class SignatureError(ManifestError):
    """签名文件或平台公钥不可用。"""


def _relative_path(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise ManifestError("文件路径必须是非空字符串")
    if "\\" in value or ":" in value or any(ord(c) < 32 for c in value):
        raise ManifestError(f"路径不符合跨平台相对路径规则：{value!r}")
    pure = PurePosixPath(value)
    if pure.is_absolute() or ".." in pure.parts or pure.as_posix() != value or value == ".":
        raise ManifestError(f"禁止绝对路径、上级目录或非规范路径：{value!r}")
    return value


def _root_directory(root: str | Path) -> Path:
    result = Path(root).expanduser().resolve()
    if not result.is_dir():
        raise ManifestError(f"资料目录不存在：{result}")
    return result


def _is_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    # 兼容未提供 Path.is_junction 的 Python 版本，避免递归到所选目录外。
    info = path.lstat()
    flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return path.is_dir() and bool(getattr(info, "st_file_attributes", 0) & flag)


def ignore_dir_patterns(text: str, anchored: bool) -> set[str]:
    """把一条目录规则文本展开成可判定的路径模式。

    `build`     -> {"build", "*/build"}
    `logs/build`-> {"logs/build", "**/logs/build"}
    anchored=True（前导 /）只保留完全相等的那一条。
    """
    if anchored:
        return {text}
    if "/" in text:
        return {text, "**/" + text}
    return {text, "*/" + text}


def _matches_path(path: str, pattern: str) -> bool:
    """相对路径与 fnmatch 模式匹配；`**/` 表示任意层级（含零层），`*` 本身不跨 /。"""
    regex = ""
    index = 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            regex += "(?:.*/)?"
            index += 3
        elif pattern.startswith("**", index):
            regex += ".*"
            index += 2
        elif pattern[index] == "*":
            regex += "[^/]*"
            index += 1
        elif pattern[index] == "?":
            regex += "[^/]"
            index += 1
        else:
            regex += re.escape(pattern[index])
            index += 1
    return re.fullmatch(regex, path) is not None


def _inside(root: Path, relative: str) -> Path:
    relative = _relative_path(relative)
    candidate = root.joinpath(*PurePosixPath(relative).parts)
    if not candidate.resolve().is_relative_to(root):
        raise ManifestError(f"路径超出资料目录：{relative}")
    current = root
    for part in PurePosixPath(relative).parts:
        current = current / part
        if (current.exists() or current.is_symlink()) and _is_link(current):
            raise ManifestError(f"不支持符号链接或目录联接：{relative}")
    return candidate


class IgnoreRules:
    """`.manifestignore` 的确定性实现（gitignore 子集），不做任何猜测。

    规则写进清单的 `ignore_rules`，核验端重新解析得到同一组规则，
    因此"哪些文件被排除"本身就是清单内容的一部分。
    """

    def __init__(self, source: str, lines: list[str]):
        self.source = source
        self.lines = list(lines)
        self.raw = "".join(f"{line}\n" for line in self.lines)
        self.digest = hashlib.sha256(self.raw.encode("utf-8")).hexdigest()
        self._rules = [
            self._parse(line)
            for line in self.lines
            if line.strip() and not line.lstrip().startswith("#")
        ]

    @classmethod
    def empty(cls) -> IgnoreRules:
        return cls("none", [])

    @classmethod
    def parse(cls, text: str, source: str = DEFAULT_IGNORE_NAME) -> IgnoreRules:
        if not isinstance(text, str):
            raise ManifestError("忽略规则必须是文本")
        return cls(source, text.splitlines())

    @classmethod
    def from_lines(cls, lines: Any, source: str = DEFAULT_IGNORE_NAME) -> IgnoreRules:
        if lines is None:
            return cls.empty()
        if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
            raise ManifestError("清单中的忽略规则必须是字符串列表")
        return cls(source, lines)

    @classmethod
    def locate(
        cls, root: Path, manifest_name: str, explicit: str | Path | None = None
    ) -> IgnoreRules:
        """规则文件优先取 --ignore-file；否则用资料目录下的 .manifestignore。"""
        if explicit is not None:
            path = Path(explicit)
            if not path.is_absolute():
                path = Path.cwd() / path
        else:
            path = root / DEFAULT_IGNORE_NAME
            if path.exists():
                _inside(root, DEFAULT_IGNORE_NAME)
        if not path.is_file():
            return cls.empty()
        return cls.parse(path.read_bytes().decode("utf-8-sig"), path.name)

    def _parse(self, line: str) -> dict[str, Any]:
        if "\n" in line or "\r" in line:
            raise ManifestError("忽略规则不允许换行")
        text = line.strip()
        rule: dict[str, Any] = {"negate": False, "dir_only": False, "anchored": False}
        if text.startswith("!"):
            rule["negate"] = True
            text = text[1:].strip()
        if text.endswith("/"):
            rule["dir_only"] = True
            text = text[:-1]
        if text.startswith("/"):
            rule["anchored"] = True
            text = text[1:]
        if not text:
            raise ManifestError(f"忽略规则缺少匹配内容：{line!r}")
        if ".." in PurePosixPath(text).parts:
            raise ManifestError(f"忽略规则不允许 .. 片段：{line!r}")
        rule["text"] = text
        # 含 / 的规则（如 logs/build/、/logs/build/）按相对路径整体匹配，而不是逐段匹配。
        rule["whole_path"] = "/" in text
        return rule

    def match(self, relative: str, is_dir: bool) -> bool:
        """判断路径是否被排除，语义对齐 gitignore。

        - `build/`：只排除名为 build 的**目录**及其下全部内容；同名的普通文件不受影响。
        - `logs/build/`、`/logs/build/`：按相对路径整体匹配，同样只作用于目录。
        - 未加前导 `/` 的规则匹配任意层级，前导 `/` 只锚定资料目录根。
        """
        parts = relative.split("/")
        depth = len(parts) if is_dir else len(parts) - 1
        ancestors = ["/".join(parts[:index]) for index in range(1, depth + 1)]
        ignored = False
        for rule in self._rules:
            text = rule["text"]
            if rule["dir_only"]:
                # 目录规则只看“目录候选”：目录自身 + 各级父目录；文件不含自身，所以同名普通文件不会被误伤。
                patterns = ignore_dir_patterns(text, bool(rule["anchored"]))
                hit = any(
                    _matches_path(ancestor, item) for ancestor in ancestors for item in patterns
                )
            elif rule["anchored"] or rule["whole_path"]:
                # 含 / 的规则按相对路径整体匹配，支持 ** 跨层级；不锚定时前面可接任意层级。
                pattern = text if rule["anchored"] else "**/" + text
                hit = _matches_path(relative, pattern)
            else:
                hit = any(fnmatchcase(part, text) for part in parts)
            if hit:
                ignored = not rule["negate"]
        return ignored

    def describe(self) -> list[str]:
        return [line for line in self.lines if line.strip() and not line.lstrip().startswith("#")]


def _scan_files(
    root: Path,
    manifest_path: str,
    ignore: IgnoreRules | None = None,
    strict: bool = False,
    external_files: Iterable[str] = (),
) -> tuple[dict[str, Path], list[dict[str, str]]]:
    found: dict[str, Path] = {}
    folded: set[str] = set()
    # 外层容器文件（如批次清单）由另一份清单负责：这里只跳过、不检查，且不受忽略规则影响。
    external = frozenset(external_files)
    warnings: list[dict[str, str]] = []
    rules = ignore or IgnoreRules.empty()
    side_name = rules.source if rules.source not in ("none", None) else DEFAULT_IGNORE_NAME
    # 签名文件常与清单放在一起，属于"证明"而非"资料"，按约定不入清单：
    # 只认默认命名 <清单名>.sig.json，以及 <清单名>.sig-<2..4>.json 这类多签槽位。
    signature_names = {
        manifest_path + SIGNATURE_SUFFIX,
        *(
            f"{manifest_path.removesuffix('.json')}.sig-{index}.json"
            for index in range(2, SIGNATURE_MAX_FILES + 1)
        ),
    }

    def on_error(error: OSError) -> None:
        raise ManifestError(f"读取资料目录失败：{error}")

    for directory, dirs, names in os.walk(root, followlinks=False, onerror=on_error):
        parent = Path(directory)
        kept = []
        for name in sorted(dirs):
            child = parent / name
            relative = child.relative_to(root).as_posix()
            if _is_link(child):
                raise ManifestError(f"不支持符号链接或目录联接：{relative}")
            if rules.match(relative, True):
                if strict:
                    raise ManifestError(f"严格模式：目录被忽略规则排除：{relative}/")
                warnings.append(
                    {"kind": "ignored", "path": relative + "/", "message": "已被忽略规则排除"}
                )
                continue
            kept.append(name)
        # 原地裁剪，避免继续递归进被忽略的目录。
        dirs[:] = kept
        for name in sorted(names):
            child = parent / name
            relative = child.relative_to(root).as_posix()
            _relative_path(relative)
            if relative in external:
                continue
            if relative in (side_name, *signature_names):
                if _is_link(child) or not child.is_file():
                    raise ManifestError(f"规则或签名文件不是普通文件：{relative}")
                continue
            if _is_link(child):
                raise ManifestError(f"不支持符号链接：{relative}")
            if not child.is_file():
                raise ManifestError(f"不支持非普通文件：{relative}")
            if relative.casefold() == manifest_path.casefold() and relative != manifest_path:
                raise ManifestError(f"清单路径同时是资料目录内的条目，请改用其他清单名：{relative}")
            if relative == manifest_path:
                continue
            if rules.match(relative, False):
                if strict:
                    raise ManifestError(f"严格模式：文件被忽略规则排除：{relative}")
                warnings.append(
                    {"kind": "ignored", "path": relative, "message": "已被忽略规则排除"}
                )
                continue
            if relative.casefold() in folded:
                raise ManifestError(f"文件路径存在大小写冲突：{relative}")
            folded.add(relative.casefold())
            found[relative] = child
    return dict(sorted(found.items())), warnings


def _name_warnings(paths: list[str], ignore: IgnoreRules) -> list[dict[str, str]]:
    """跨平台命名预警（Lint 信号）：命中记为警告，便于对方电脑解压失败时快速定位。"""
    warnings: list[dict[str, str]] = []
    for relative in paths:
        for segment in PurePosixPath(relative).parts:
            issues = []
            if len(segment.encode("utf-8")) > NAME_LIMIT_BYTES or len(segment) > NAME_LIMIT_CHARS:
                issues.append("名前过长")
            if segment.endswith((" ", ".")):
                issues.append("末尾空格或点")
            if any(ord(ch) < 32 for ch in segment):
                issues.append("控制字符")
            if segment.split(".")[0].casefold() in WINDOWS_RESERVED:
                issues.append("Windows 保留名")
            if issues and len(warnings) < 50:
                warnings.append(
                    {
                        "kind": "naming_lint",
                        "path": relative,
                        "message": f"跨平台风险：{'、'.join(issues)}（{segment}）",
                    }
                )
    return warnings


def fingerprint(path: str | Path) -> dict[str, Any]:
    """流式读取一个文件，返回字节大小与 SHA256；不修改文件。"""
    source = Path(path)
    if _is_link(source) or not source.is_file():
        raise ManifestError(f"需要普通文件：{source}")
    digest = hashlib.sha256()
    total = 0
    with source.open("rb") as stream:
        before = os.fstat(stream.fileno())
        while block := stream.read(CHUNK_SIZE):
            digest.update(block)
            total += len(block)
        after = os.fstat(stream.fileno())

    def signature(info: os.stat_result) -> tuple[int, int, int]:
        return (info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    if signature(before) != signature(after) or total != after.st_size:
        raise ManifestError(f"文件在计算过程中发生变化，请停止写入后重试：{source}")
    return {"size_bytes": total, "sha256": digest.hexdigest()}


def _has_exec_bit(path: Path) -> bool:
    """POSIX 上是否带任一执行位；Windows 没有执行位语义，恒为 False。"""
    return os.name != "nt" and bool(
        path.stat().st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    )


def _record_for(path: Path, relative: str) -> dict[str, Any]:
    """指纹之外记录执行位：Linux 上脚本丢了执行位 sha256 不变，但线上会直接跑不起来。"""
    record: dict[str, Any] = {"path": relative, **fingerprint(path)}
    mode = path.stat().st_mode
    if os.name != "nt" and mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH):
        record[EXECUTABLE] = True
    return record


def _ignore_payload(ignore: IgnoreRules) -> dict[str, Any] | None:
    if ignore.source == "none":
        return None
    return {"source": ignore.source, "sha256": ignore.digest, "rules": ignore.lines}


def _rules_from_manifest(data: dict[str, Any]) -> IgnoreRules:
    section = data.get("ignore_rules")
    if section is None:
        return IgnoreRules.empty()
    if not isinstance(section, dict):
        raise ManifestError("ignore_rules 必须是JSON对象")
    ignore = IgnoreRules.from_lines(
        section.get("rules"), str(section.get("source") or DEFAULT_IGNORE_NAME)
    )
    if section.get("sha256") != ignore.digest:
        raise ManifestError("清单中的忽略规则与自身摘要不一致")
    return ignore


def _generator() -> dict[str, str]:
    return {"name": "manifest_tool", "version": TOOL_VERSION, "python": platform.python_version()}


def build_manifest(
    root: str | Path,
    manifest_name: str = "manifest.json",
    *,
    ignore: IgnoreRules | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    """构建清单数据，不写文件；清单本身与规则文件不计入。"""
    directory = _root_directory(root)
    manifest_name = _relative_path(manifest_name)
    _inside(directory, manifest_name)
    # 本函数只构建、不执行严格判定：strict 交给 create_manifest 统一处理，避免扫描两遍结果不一致。
    rules = ignore or IgnoreRules.empty()
    paths, _ = _scan_files(directory, manifest_name, rules, False)
    if not paths:
        raise ManifestError("资料目录中没有可登记文件，不生成空清单")
    records = [_record_for(file, relative) for relative, file in paths.items()]
    data: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "scope": SCOPE,
        "hash_algorithm": "sha256",
        "manifest_path": manifest_name,
        "file_count": len(records),
        "total_bytes": sum(row["size_bytes"] for row in records),
        "files": records,
        "generator": _generator(),
    }
    payload = _ignore_payload(rules)
    if payload is not None:
        data["ignore_rules"] = payload
    return data


def _encode_manifest(data: dict[str, Any]) -> bytes:
    # 不加入当前时间或绝对目录；相同文件内容生成相同清单字节。
    return (json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def create_manifest(
    root: str | Path,
    manifest_name: str = "manifest.json",
    *,
    overwrite: bool = False,
    ignore: IgnoreRules | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    """生成清单，返回输出位置、文件数、总字节数和供外部登记的清单 SHA256。"""
    directory = _root_directory(root)
    target = _inside(directory, manifest_name)
    rules = ignore or IgnoreRules.empty()
    paths, warnings = _scan_files(directory, manifest_name, rules, False)
    warnings.extend(_name_warnings(list(paths), rules))
    # 被忽略的文件若早已在旧清单里，说明"排除"是在骗过基线比对，严格模式直接拒绝。
    if strict and target.is_file():
        try:
            previous = json.loads(
                target.read_bytes().decode("utf-8"), object_pairs_hook=_unique_object
            )
            registered = {
                str(row.get("path")) for row in previous.get("files") or [] if isinstance(row, dict)
            }
        except (ManifestError, OSError, UnicodeError, ValueError):
            registered = set()
        # 原来的比对只拿"文件路径"去对"目录告警路径"，build/ 被忽略时漏掉 build/registered.txt。
        # 这里对每条原登记路径直接套用规则（目录规则会命中其下所有文件），再兜底比对忽略告警。
        hidden = {path for path in registered if path and rules.match(path, False)}
        hidden |= registered & {w["path"] for w in warnings if w["kind"] == "ignored"}
        resurrected = sorted(hidden)
        if resurrected:
            raise ManifestError(
                f"严格模式：已有清单中的文件被忽略规则排除：{', '.join(resurrected[:5])}"
            )
    if not paths:
        raise ManifestError("资料目录中没有可登记文件，不生成空清单")
    if target.exists() and not overwrite:
        raise ManifestError("清单已存在；确认需要重新建立基线后，再使用 --overwrite")
    data: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "scope": SCOPE,
        "hash_algorithm": "sha256",
        "manifest_path": manifest_name,
        "file_count": len(paths),
        "total_bytes": 0,
        "files": [_record_for(file, relative) for relative, file in paths.items()],
        "generator": _generator(),
    }
    data["total_bytes"] = sum(row["size_bytes"] for row in data["files"])
    payload = _ignore_payload(rules)
    if payload is not None:
        data["ignore_rules"] = payload
    content = _encode_manifest(data)
    target.parent.mkdir(parents=True, exist_ok=True)
    # 临时文件与最终文件均限定在所选资料目录内，完成后原子替换。
    if not target.resolve().is_relative_to(directory):
        raise ManifestError("清单输出路径超出资料目录")
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".manifest-", suffix=".tmp", dir=target.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if not temporary.resolve().is_relative_to(directory):
            raise ManifestError("临时文件超出资料目录")
        if overwrite:
            os.replace(temporary, target)
        else:
            # 创建同卷硬链接是原子且不覆盖的；若其他进程抢先写入则明确失败。
            os.link(temporary, target)
    finally:
        if temporary.exists():
            temporary.unlink()
    return {
        "manifest": str(target),
        "file_count": data["file_count"],
        "total_bytes": data["total_bytes"],
        "manifest_sha256": hashlib.sha256(content).hexdigest(),
        "schema_version": SCHEMA_VERSION,
        "ignored": [w["path"] for w in warnings if w["kind"] == "ignored"],
        "warnings": warnings,
    }


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ManifestError(f"清单包含重复JSON键：{key}")
        result[key] = value
    return result


def _reject_unknown(data: dict[str, Any], allowed: set[str], label: str) -> None:
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ManifestError(f"{label}包含未定义字段：{', '.join(unknown)}")


def _validate_manifest(data: Any, manifest_name: str) -> list[dict[str, Any]]:
    if not isinstance(data, dict):
        raise ManifestError("清单顶层必须是JSON对象")
    # 字段白名单：审批结论、配额之类字段不允许借清单携带，避免"清单自称已放行"。
    _reject_unknown(data, ALLOWED_MANIFEST_KEYS, "清单顶层")
    version = data.get("schema_version")
    if not isinstance(version, str) or re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) is None:
        raise ManifestError("清单格式版本号不符合 x.y.z 规范")
    if version not in SUPPORTED_SCHEMA_VERSIONS:
        raise ManifestError(
            f"清单格式版本不支持：{version}；本工具支持 {', '.join(SUPPORTED_SCHEMA_VERSIONS)}"
        )
    if data.get("scope") != SCOPE or data.get("hash_algorithm") != "sha256":
        raise ManifestError("清单范围或哈希算法不支持")
    if data.get("manifest_path") != manifest_name:
        raise ManifestError("清单记载的自身位置与指定路径不一致")
    _rules_from_manifest(data)
    records = data.get("files")
    if not isinstance(records, list) or not records:
        raise ManifestError("files必须是非空文件列表")
    if type(data.get("file_count")) is not int or data["file_count"] != len(records):
        raise ManifestError("file_count与文件列表不一致")
    seen: set[str] = set()
    total = 0
    for record in records:
        if not isinstance(record, dict):
            raise ManifestError("文件条目必须是JSON对象")
        _reject_unknown(record, ALLOWED_ENTRY_KEYS, "文件条目")
        relative = _relative_path(record.get("path"))
        for segment in PurePosixPath(relative).parts:
            if CHARACTER_RULE.search(segment):
                raise ManifestError(f"文件名含跨平台不安全字符：{relative}")
        if relative.casefold() == manifest_name.casefold():
            raise ManifestError("清单不能包含自身的文件指纹")
        if relative.casefold() in seen:
            raise ManifestError(f"文件路径重复：{relative}")
        seen.add(relative.casefold())
        size = record.get("size_bytes")
        if type(size) is not int or size < 0:
            raise ManifestError(f"文件大小必须是非负整数：{relative}")
        if not isinstance(record.get("sha256"), str) or not SHA256_PATTERN.fullmatch(
            record["sha256"]
        ):
            raise ManifestError(f"文件SHA256格式不正确：{relative}")
        total += size
    if type(data.get("total_bytes")) is not int or data["total_bytes"] != total:
        raise ManifestError("total_bytes与文件大小合计不一致")
    return records


# 受签名保护的元数据：只列可信字段；额外信息放 extras，不参与签名，仅作提示。
SIGNED_METADATA_KEYS = ("platform_id", "issuer", "signed_at", "algorithm", "manifest_sha256")
SIGNATURE_VERSION = "2.0"


def signature_payload(manifest_sha256: str, fingerprint: str, metadata: dict[str, Any]) -> bytes:
    """签名载荷 = 受保护元数据 + 清单指纹 + 平台公钥指纹，按固定字段顺序规范化拼接。

    platform_id 必须入签：否则改一下签名对象里的平台标签就能绕过 --require-platform。
    issuer / signed_at 一并入签，说明"谁在什么时候签的"不可事后替换。
    """
    lines = [f"manifest-sha256:{manifest_sha256}", f"platform-key-fingerprint:{fingerprint}"]
    for key in SIGNED_METADATA_KEYS:
        value = metadata.get(key)
        if not isinstance(value, str):
            raise SignatureError(f"签名元数据字段必须是字符串：{key}")
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            # 换行/控制字符会让字段边界可被伪造（把 issuer 写成 "甲方\nsigned_at:..."），直接拒绝。
            raise SignatureError(f"签名元数据字段不能包含换行或控制字符：{key}")
        lines.append(f"{key}:{value}")
    return ("\n".join(lines) + "\n").encode()


def check_signature_metadata(metadata: dict[str, Any]) -> None:
    """签名文件字段白名单：受保护字段之外只允许 extras。"""
    for key in metadata:
        if key in SIGNED_METADATA_KEYS or key in SIGNATURE_EXTRA_KEYS:
            continue
        if key == "extras":
            if not isinstance(metadata[key], dict):
                raise SignatureError("extras 必须是JSON对象")
            continue
        raise SignatureError(f"签名文件包含未定义字段：{key}（扩展信息请放 extras）")


def _public_key_fingerprint(public_key: Path) -> str:
    raw = public_key.read_bytes()
    header = b"-----BEGIN PUBLIC KEY-----"
    if not raw.startswith(header):
        raise SignatureError(f"平台公钥不是 PEM 格式：{public_key}")
    body = b"".join(
        line.strip() for line in raw.splitlines() if not line.startswith(b"-----") and line.strip()
    )
    try:
        der = base64.b64decode(body, validate=True)
    except (binascii.Error, ValueError) as error:
        raise SignatureError(f"平台公钥无法解析：{error}") from None
    return hashlib.sha256(der).hexdigest()


def sign_manifest(
    manifest_sha256: str,
    private_key: Path,
    public_key: Path,
    *,
    platform_id: str,
    issuer: str = "",
    signed_at: str | None = None,
) -> dict[str, Any]:
    """用平台私钥对清单指纹签名，返回 JSON 签名文件内容；私钥不出本机。"""
    fingerprint_value = _public_key_fingerprint(public_key)
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
    except ImportError:
        raise SignatureError(
            "本机未安装 cryptography，无法执行 sign；签名端与核验端都需要它，"
            "或改用 --expected-manifest-sha256（L1，不需要额外依赖）"
        ) from None
    try:
        key = serialization.load_pem_private_key(private_key.read_bytes(), password=None)
    except (ValueError, TypeError) as error:
        raise SignatureError(f"平台私钥无法加载：{error}") from None
    if isinstance(key, ec.EllipticCurvePrivateKey):
        algorithm = "ecdsa-p256-sha256"
    elif isinstance(key, rsa.RSAPrivateKey):
        size = key.key_size
        if size not in (2048, 3072, 4096):
            raise SignatureError("仅支持 2048/3072/4096 位 RSA 私钥")
        algorithm = f"rsa-pss-sha256-{size}"
    else:
        raise SignatureError("仅支持 ECDSA P-256 或 RSA 私钥（PEM）")
    metadata = {
        "platform_id": platform_id,
        "issuer": issuer,
        "signed_at": signed_at
        or datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "algorithm": algorithm,
        "manifest_sha256": manifest_sha256,
    }
    message = signature_payload(manifest_sha256, fingerprint_value, metadata)
    if isinstance(key, ec.EllipticCurvePrivateKey):
        value = key.sign(message, ec.ECDSA(hashes.SHA256()))
    else:
        value = key.sign(
            message,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256(),
        )
    return {
        "format": "manifest-signature",
        "signature_version": SIGNATURE_VERSION,
        "algorithm": algorithm,
        "platform_id": platform_id,
        "platform_key_fingerprint": fingerprint_value,
        "issuer": issuer,
        "signed_at": metadata["signed_at"],
        "manifest_sha256": manifest_sha256,
        "signature": base64.b64encode(value).decode("ascii"),
        "extras": {},
    }


def verify_signature(
    signature: Any,
    public_key: Path,
    *,
    manifest_sha256: str,
    require_platform: str | None = None,
) -> dict[str, Any]:
    """用平台公钥校验签名文件。核验端只需要公钥，不需要安装 cryptography。"""
    if not isinstance(signature, dict):
        raise SignatureError("签名文件必须是JSON对象")
    if signature.get("format") != "manifest-signature":
        raise SignatureError("签名文件格式不支持")
    if signature.get("signature_version") != SIGNATURE_VERSION:
        raise SignatureError(
            f"签名文件版本不支持：{signature.get('signature_version')!r}；"
            f"请用当前工具重新 sign（{SIGNATURE_VERSION}）"
        )
    check_signature_metadata(signature)
    if signature.get("manifest_sha256") != manifest_sha256:
        raise SignatureError("签名对应的清单指纹与当前清单不一致")
    if require_platform is not None and signature.get("platform_id") != require_platform:
        raise SignatureError(f"签名平台不是 {require_platform}：{signature.get('platform_id')!r}")
    fingerprint_value = _public_key_fingerprint(public_key)
    if signature.get("platform_key_fingerprint") != fingerprint_value:
        raise SignatureError("签名使用的平台公钥与本地公钥不一致")
    try:
        from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
    except ImportError:
        raise SignatureError(
            "核验端未安装 cryptography，无法校验签名；可先改用 --expected-manifest-sha256"
        ) from None
    algorithm = signature.get("algorithm")
    try:
        value = base64.b64decode(signature.get("signature") or "", validate=True)
    except (binascii.Error, ValueError):
        raise SignatureError("签名值不是合法的Base64") from None
    try:
        key = serialization.load_pem_public_key(public_key.read_bytes())
    except (ValueError, TypeError, UnsupportedAlgorithm) as error:
        raise SignatureError(f"平台公钥无法加载：{error}") from None
    message = signature_payload(manifest_sha256, fingerprint_value, signature)
    try:
        if algorithm == "ecdsa-p256-sha256" and isinstance(key, ec.EllipticCurvePublicKey):
            key.verify(value, message, ec.ECDSA(hashes.SHA256()))
        elif (
            isinstance(algorithm, str)
            and algorithm.startswith("rsa-pss-sha256-")
            and isinstance(key, rsa.RSAPublicKey)
        ):
            required_size = int(algorithm.rsplit("-", 1)[-1])
            if key.key_size != required_size:
                raise SignatureError("签名算法与公钥长度不一致")
            key.verify(
                value,
                message,
                padding.PSS(
                    mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH
                ),
                hashes.SHA256(),
            )
        else:
            raise SignatureError(f"签名算法不支持：{algorithm}")
    except InvalidSignature:
        # 签名不匹配是"核验不通过"，不是程序异常：统一转为签名无效错误。
        raise SignatureError(
            "签名校验失败：签名被篡改，或 platform_id / issuer / signed_at 被修改"
        ) from None
    return {
        "platform_id": signature.get("platform_id"),
        "platform_key_fingerprint": fingerprint_value,
        "issuer": signature.get("issuer", ""),
        "signed_at": signature.get("signed_at", ""),
        "algorithm": algorithm,
    }


def trust_for(strategy: str) -> dict[str, Any]:
    if strategy in TRUST_LEVELS:
        return {
            "level": strategy,
            "label": TRUST_LEVELS[strategy],
            "verified": False,
            "self_proof": False,
        }
    return {
        "level": "L0",
        "label": "自证（内部比对）",
        "verified": False,
        "self_proof": True,
        "warning": "以文件包内的清单为基准，只能说明与这份清单一致；清单可与文件一同被改，不构成交付凭证。",
    }


def _merge_ignore(
    manifest_rules: IgnoreRules, side_rules: IgnoreRules | None, strict: bool
) -> tuple[IgnoreRules, list[dict[str, str]]]:
    """核验端规则来源：包内规则文件 + 清单记载规则 + 外部规则，三方必须一致。"""
    warnings: list[dict[str, str]] = []
    recorded = _ignore_payload(manifest_rules)
    if side_rules is not None and side_rules.source != "none":
        if recorded is None:
            warnings.append(
                {
                    "kind": "ignore_changed",
                    "path": side_rules.source,
                    "message": "资料目录里有忽略规则，但清单生成时未使用忽略规则",
                }
            )
            use = side_rules
        elif side_rules.digest != manifest_rules.digest:
            warnings.append(
                {
                    "kind": "ignore_changed",
                    "path": side_rules.source,
                    "message": "包内忽略规则与清单记载不一致，改文件的人可以先删掉排除项再重算",
                }
            )
            use = side_rules
        else:
            use = side_rules
    else:
        use = manifest_rules
    if strict:
        for item in warnings:
            if item["kind"] in {"ignored", "ignore_changed"}:
                raise ManifestError(f"严格模式：{item['message']}（{item['path']}）")
    return use, warnings


def verify_manifest(
    root: str | Path,
    manifest_name: str = "manifest.json",
    *,
    expected_manifest_sha256: str | None = None,
    signature: dict[str, Any] | None = None,
    public_key: str | Path | None = None,
    required_platform: str | None = None,
    ignore: IgnoreRules | None = None,
    strict: bool = True,
    external_files: Iterable[str] = (),
) -> dict[str, Any]:
    """只读核验。清单是比较基准；外部登记指纹或平台签名决定本次的信任等级。

    默认 strict=True：自证模式（L0）判为不通过。需要看"文件与清单是否一致"
    这一层信息时，显式传 strict=False，属于降级参考而非验收结论。
    """
    strategy = (
        "L2" if signature is not None else ("L1" if expected_manifest_sha256 is not None else "L0")
    )
    signed: dict[str, Any] = signature or {}
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, str]] = []
    report: dict[str, Any] = {
        "ok": False,
        "scope": SCOPE,
        "strict": strict,
        "trust": trust_for(strategy),
        "checked_files": 0,
        "manifest_reference_checked": expected_manifest_sha256 is not None,
        "warnings": warnings,
        "errors": errors,
    }
    directory = _root_directory(root)
    target = _inside(directory, manifest_name)
    if expected_manifest_sha256 is not None and not SHA256_PATTERN.fullmatch(
        expected_manifest_sha256
    ):
        raise ManifestError("外部清单指纹必须是64位小写十六进制SHA256")
    key_path = Path(public_key) if public_key is not None else None
    if strategy == "L2":
        if key_path is None:
            raise ManifestError("使用 --signature 时必须同时提供 --public-key")
        if required_platform is not None and signed.get("platform_id") != required_platform:
            errors.append(
                {
                    "kind": "signature_invalid",
                    "path": manifest_name,
                    "message": f"签名平台不是 {required_platform}：{signed.get('platform_id')!r}",
                }
            )
            return report
    try:
        if not target.is_file():
            raise ManifestError(
                f"未找到清单文件：{manifest_name}；请先在资料目录运行 create 生成清单"
            )
        raw = target.read_bytes()
        report["manifest_sha256"] = hashlib.sha256(raw).hexdigest()
        if (
            expected_manifest_sha256 is not None
            and report["manifest_sha256"] != expected_manifest_sha256
        ):
            errors.append(
                {
                    "kind": "manifest_hash_mismatch",
                    "path": manifest_name,
                    "message": "清单自身指纹与外部登记值不一致",
                }
            )
            return report
        if key_path is not None and strategy == "L2":
            try:
                report["trust"] = {
                    **report["trust"],
                    "verified": True,
                    **verify_signature(signed, key_path, manifest_sha256=report["manifest_sha256"]),
                }
            except SignatureError as error:
                errors.append(
                    {"kind": "signature_invalid", "path": manifest_name, "message": str(error)}
                )
                return report
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
        records = _validate_manifest(data, manifest_name)
        recorded_rules = _rules_from_manifest(data)
        rules, warnings[:] = _merge_ignore(recorded_rules, ignore, strict)
        # 先校验全部路径，再读取任何清单列出的资料文件。
        for row in records:
            _inside(directory, row["path"])
        # 忽略规则在 _merge_ignore 里已按严格模式校验过，扫描阶段不再重复抛错。
        actual, scan_warnings = _scan_files(
            directory, manifest_name, rules, False, external_files=external_files
        )
        warnings.extend(w for w in scan_warnings if w not in warnings)
    except (ManifestError, OSError, UnicodeError, ValueError) as error:
        errors.append({"kind": "invalid_manifest_or_input", "message": str(error)})
        return report
    if any(w["kind"] in {"ignore_changed", "ignore_override"} for w in warnings):
        # 规则被换过，排除集合就变了；此时"通过"只代表按新规则对了一遍，不再算可信等级。
        report["trust"] = {
            **report["trust"],
            "verified": False,
            "downgraded": "忽略规则与清单记载不一致",
        }
    expected_paths = {row["path"] for row in records}
    actual_paths = set(actual)
    for relative in sorted(expected_paths - actual_paths):
        errors.append({"kind": "missing_file", "path": relative, "message": "清单中的文件缺失"})
    for relative in sorted(actual_paths - expected_paths):
        errors.append({"kind": "extra_file", "path": relative, "message": "目录中出现未登记文件"})
    for record in records:
        relative = record["path"]
        if relative not in actual:
            continue
        try:
            observed = fingerprint(actual[relative])
            report["checked_files"] += 1
        except (ManifestError, OSError) as error:
            errors.append({"kind": "read_error", "path": relative, "message": str(error)})
            continue
        if observed["size_bytes"] != record["size_bytes"]:
            errors.append(
                {"kind": "size_mismatch", "path": relative, "message": "文件字节大小不一致"}
            )
        if observed["sha256"] != record["sha256"]:
            errors.append(
                {"kind": "hash_mismatch", "path": relative, "message": "文件内容指纹不一致"}
            )
        # 执行位不参与 sha256：脚本丢了 x 权限，内容指纹一模一样，但线上会直接跑不起来。
        if os.name != "nt" and bool(record.get(EXECUTABLE)) != _has_exec_bit(actual[relative]):
            errors.append(
                {
                    "kind": "mode_mismatch",
                    "path": relative,
                    "message": "文件执行位与清单不一致（清单登记可执行：%s）"
                    % ("是" if record.get(EXECUTABLE) else "否"),
                }
            )
    report["file_count"] = data["file_count"]
    report["schema_version"] = data["schema_version"]
    if (
        ignore is not None
        and ignore.source != "none"
        and _ignore_payload(recorded_rules) is not None
        and ignore.digest != recorded_rules.digest
    ):
        warnings.append(
            {
                "kind": "ignore_override",
                "path": ignore.source,
                "message": "已优先使用外部指定的忽略规则，与清单记载不一致",
            }
        )
    trust_ok = not report["trust"]["self_proof"]
    if report["trust"]["self_proof"]:
        if strict:
            errors.append(
                {
                    "kind": "untrusted_baseline",
                    "path": manifest_name,
                    "message": "严格模式下自证模式不通过；请提供 --expected-manifest-sha256 或 --signature 与 --public-key",
                }
            )
        else:
            warnings.append(
                {
                    "kind": "self_proof",
                    "path": manifest_name,
                    "message": "当前以文件包内的清单为基准（L0），不是可信基线",
                }
            )
    report["ok"] = not errors and (trust_ok or not strict)
    return report


def run_demo(destination: str | Path | None = None) -> dict[str, Any]:
    """创建全新的演示资料，不读取或改动用户现有资料。保留演示结果。"""
    if destination is None:
        name = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        destination = Path(__file__).resolve().parent / "演示记录" / name
    destination = Path(destination).resolve()
    if destination.exists():
        raise ManifestError("演示输出目录已存在，请指定全新目录")
    data_root = destination / "资料"
    data_root.mkdir(parents=True)
    originals = {
        "说明.txt": "本地文件清单演示。\n".encode(),
        "子目录/数据.csv": "编号,内容\n1,示例甲\n2,示例乙\n".encode(),
        "空文件.txt": b"",
    }
    for name, content in originals.items():
        file = _inside(data_root, name)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)
    created = create_manifest(data_root)
    manifest = data_root / "manifest.json"
    manifest_bytes = manifest.read_bytes()
    reference = created["manifest_sha256"]
    checks: list[dict[str, Any]] = []

    def observe(
        label: str, expected_ok: bool, expected_kind: str | None = None, **options: Any
    ) -> None:
        result = verify_manifest(data_root, **options)
        met = result["ok"] is expected_ok and (
            expected_kind is None or any(e["kind"] == expected_kind for e in result["errors"])
        )
        checks.append(
            {
                "scenario": label,
                "expected_ok": expected_ok,
                "matched_expectation": met,
                "result": result,
            }
        )

    trusted = {"expected_manifest_sha256": reference}
    observe("原文件未变，外部指纹核验通过", True, **trusted)
    observe("严格模式未提供外部指纹，判为不可信", False, "untrusted_baseline", strict=True)
    observe("非严格模式自证通过但标记 L0", True, strict=False)
    changed = data_root / "说明.txt"
    changed.write_bytes(originals["说明.txt"] + "新增一个字：改\n".encode())
    observe("修改原文件，检测到变化", False, "hash_mismatch", **trusted)
    changed.write_bytes(originals["说明.txt"])
    missing = data_root / "子目录/数据.csv"
    missing.unlink()
    observe("删除文件，检测到缺失", False, "missing_file", **trusted)
    missing.write_bytes(originals["子目录/数据.csv"])
    extra = data_root / "多出的文件.txt"
    extra.write_text("未登记", encoding="utf-8")
    observe("新增文件，检测到清单不符", False, "extra_file", **trusted)
    extra.unlink()
    manifest.write_bytes(manifest_bytes + b"\n")
    observe("修改清单，按外部指纹检测到变化", False, "manifest_hash_mismatch", **trusted)
    manifest.write_bytes(manifest_bytes)
    observe("恢复原样后再次通过", True, **trusted)
    summary = {
        "ok": all(c["matched_expectation"] for c in checks),
        "passed_scenarios": sum(c["matched_expectation"] for c in checks),
        "scenario_count": len(checks),
        "scope": "file_integrity_demo",
        "directory": str(destination),
        "data_directory": str(data_root),
        "manifest_sha256": reference,
        "checks": checks,
    }
    (destination / "演示结果.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    lines = [
        "文件清单工具演示结果",
        "资料为程序新建的测试文本，不是正式题库。",
        *[
            f"{i}. {c['scenario']}：{'符合预期' if c['matched_expectation'] else '未达到预期'}"
            for i, c in enumerate(checks, 1)
        ],
        "",
        "结束时资料文件和清单已恢复原样。",
        f"资料目录：{data_root}",
        f"清单SHA256（独立登记）：{reference}",
    ]
    (destination / "演示结果.txt").write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
    return summary


def _print_trust(output: dict[str, Any]) -> None:
    trust = output["trust"]
    line = f"信任等级：{trust['level']} {trust['label']}"
    if trust.get("self_proof"):
        line += "（非交付凭证，仅证明与包内清单一致）"
    elif trust.get("verified"):
        line += f"；平台 {trust.get('platform_id')}"
    elif trust.get("downgraded"):
        line += f"（未确认：{trust['downgraded']}）"
    elif not output.get("ok"):
        # 外部指纹不匹配、签名无效等情况下，"未通过"才是事实，不能写成比对通过。
        line += "（未通过，未建立可信基准）"
    elif trust["level"] == "L1":
        line += "（外部指纹比对通过）"
    print(line)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="生成文件清单与SHA256，并核验文件是否变化；不涉及题目生成或S5放行。"
    )
    subs = parser.add_subparsers(dest="command", required=True)
    for command, help_text in [("create", "生成文件清单"), ("verify", "只读核验文件清单")]:
        sub = subs.add_parser(command, help=help_text)
        sub.add_argument("--root", required=True, help="待登记或核验的资料目录")
        sub.add_argument(
            "--manifest",
            default="manifest.json",
            help="清单在资料目录内的相对路径，默认manifest.json",
        )
        sub.add_argument(
            "--ignore-file", help=f"忽略规则文件路径；默认使用资料目录下的 {DEFAULT_IGNORE_NAME}"
        )
        sub.add_argument("--json", action="store_true", help="输出JSON结果，方便后续管线接入")
        if command == "create":
            sub.add_argument(
                "--overwrite",
                action="store_true",
                help="显式同意重新建立清单基线；不会修改资料文件",
            )
            sub.add_argument(
                "--strict",
                action="store_true",
                help="严格模式：列出被忽略的文件；若这些文件本来就在旧清单里，或因规则导致无法核验，直接失败",
            )
        else:
            sub.add_argument(
                "--strict",
                dest="strict",
                action="store_true",
                default=True,
                help="严格模式（默认）：没有外部指纹/签名即不通过；忽略规则与清单不一致也直接失败",
            )
            sub.add_argument(
                "--no-strict",
                dest="strict",
                action="store_false",
                help="降级模式：自证结果仅作参考，不构成交付凭证",
            )
            sub.add_argument(
                "--expected-manifest-sha256", help="外部已登记的清单自身SHA256，提供后信任等级为L1"
            )
            sub.add_argument(
                "--signature",
                help="平台签发的签名文件（JSON），提供后信任等级为L2（需安装 cryptography）",
            )
            sub.add_argument(
                "--public-key", help="平台公钥（PEM），校验签名时必填；L2 核验需安装 cryptography"
            )
            sub.add_argument("--require-platform", help="严格模式要求签名平台标识必须等于该值")
    sign_parser = subs.add_parser(
        "sign",
        description=(
            "给清单指纹签名（L2）。需安装 cryptography（pip install cryptography）；"
            "不想装依赖时用 verify --expected-manifest-sha256 走 L1。私钥不出本机。"
        ),
        help="用平台私钥对清单指纹签名（L2，需安装 cryptography）",
    )
    sign_parser.add_argument("--manifest", required=True, help="待签名的清单文件路径")
    sign_parser.add_argument(
        "--private-key", required=True, help="平台私钥（PEM，RSA-PSS 或 ECDSA P-256）"
    )
    sign_parser.add_argument(
        "--public-key", required=True, help="平台公钥（PEM），写入签名供核验端比对"
    )
    sign_parser.add_argument("--platform-id", required=True, help="平台标识，例如 maiya")
    sign_parser.add_argument("--issuer", default="", help="签发人/用途说明，例如 S5 交付验收")
    sign_parser.add_argument(
        "--output", help="签名文件输出路径，默认清单同目录的 <清单名>.sig.json"
    )
    sign_parser.add_argument("--json", action="store_true", help="输出JSON结果")
    demo_parser = subs.add_parser("demo", help="新建本地演示资料并验证8个场景")
    demo_parser.add_argument("--output", help="全新演示目录；默认位于工具旁的“演示记录”")
    args = parser.parse_args(argv)
    try:
        if args.command == "demo":
            result = run_demo(args.output)
            for index, check in enumerate(result["checks"], 1):
                print(
                    f"[{index}] {check['scenario']}：{'符合预期' if check['matched_expectation'] else '未达到预期'}"
                )
            print(f"演示完成：{result['passed_scenarios']}/{result['scenario_count']}项符合预期。")
            print(f"演示记录：{result['directory']}")
            print("结束时资料和清单已恢复，可打开目录查看。")
            return 0 if result["ok"] else 1
        if args.command == "sign":
            target = Path(args.manifest).expanduser().resolve()
            if not target.is_file():
                raise ManifestError(f"清单文件不存在：{target}")
            payload = sign_manifest(
                hashlib.sha256(target.read_bytes()).hexdigest(),
                Path(args.private_key).expanduser(),
                Path(args.public_key).expanduser(),
                platform_id=args.platform_id,
                issuer=args.issuer,
            )
            output = (
                Path(args.output).expanduser()
                if args.output
                else target.with_name(target.name + SIGNATURE_SUFFIX)
            )
            output.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            if args.json:
                print(json.dumps({"signature": str(output), **payload}, ensure_ascii=False))
            else:
                print(f"已签名：{output}")
                print(f"清单SHA256：{payload['manifest_sha256']}")
                print(f"平台公钥指纹：{payload['platform_key_fingerprint']}")
            return 0
        if args.command == "create":
            ignore = IgnoreRules.locate(_root_directory(args.root), args.manifest, args.ignore_file)
            result = create_manifest(
                args.root,
                args.manifest,
                overwrite=args.overwrite,
                ignore=ignore,
                strict=args.strict,
            )
            if args.json:
                print(json.dumps(result, ensure_ascii=False))
            else:
                print(f"已生成清单：{result['manifest']}")
                print(
                    f"登记{result['file_count']}个文件，共{result['total_bytes']}字节；清单自身不计入。"
                )
                if ignore.source != "none":
                    print(f"忽略规则：{ignore.source}（{len(ignore.describe())}条，已写入清单）")
                for item in result["warnings"]:
                    print(f"  · 提醒：{item['path']}：{item['message']}")
                print(
                    f"清单SHA256（请在外部登记，核验时用 --expected-manifest-sha256 传入）：{result['manifest_sha256']}"
                )
            return 0
        signature = None
        if args.signature:
            signature_path = Path(args.signature).expanduser()
            if not signature_path.is_file():
                raise ManifestError(f"签名文件不存在：{signature_path}")
            signature = json.loads(signature_path.read_text(encoding="utf-8"))
        root = _root_directory(args.root)
        side_rules = IgnoreRules.locate(root, args.manifest, args.ignore_file)
        result = verify_manifest(
            args.root,
            args.manifest,
            expected_manifest_sha256=args.expected_manifest_sha256,
            signature=signature,
            public_key=args.public_key,
            required_platform=args.require_platform,
            ignore=side_rules,
            strict=args.strict,
        )
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            _print_trust(result)
            for item in result["warnings"]:
                print(f"  · 提醒：{item['path']}：{item['message']}")
            if result["ok"]:
                print(f"文件完整性核验通过：{result['checked_files']}个文件与清单一致。")
            else:
                print("文件完整性核验未通过：")
                for error in result["errors"]:
                    print(f"  - {error.get('path', '清单或目录')}：{error['message']}")
        return 0 if result["ok"] else 1
    except (ManifestError, OSError) as error:
        if getattr(args, "json", False):
            print(
                json.dumps({"ok": False, "scope": SCOPE, "error": str(error)}, ensure_ascii=False)
            )
        else:
            print(f"无法执行：{error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
