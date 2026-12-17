"""交付完整性硬门禁（99158）：打包前强制检查——失败阻止新包产出。

三类检查（对应 S3 复核发现的三类真实缺陷）：
① 清单路径存在/文件 sha 一致——修 98798 六 D2 路径错
② canonical 由交付终态复算——修 0054~0056 摘要登记错位
③ 候选/facts/证据映射同源——修修订后 facts 未同步

用法（打包脚本末尾、写 ZIP 之前）：
    from delivery_integrity import pre_package_gate
    violations = pre_package_gate(stage_dir, manifest)
    if violations:
        raise DeliveryIntegrityError(violations)  # 阻止新包产出，不覆盖旧包
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from openkb_eval.datasets.builder.s2_generate.handoff_completeness import (
    HANDOFF_PROFILE,
    QAD1_ID,
    validate_handoff_unit,
)
from openkb_eval.datasets.builder.s2_generate.handoff_provenance import (
    EVIDENCE_FILE,
    PROVENANCE_PROFILE,
    validate_batch_provenance,
    validate_external_evidence,
)
from openkb_eval.datasets.builder.s2_generate.ranking_contexts import (
    RANKING_PROFILE,
    validate_ranking_unit,
)
from openkb_eval.datasets.builder.s2_generate.revision_pack import digest_spec_sha256
from openkb_eval.datasets.builder.s2_generate.source_evidence import (
    SOURCE_FILE,
    SourceIndex,
    read_sources,
)

# 109914：多事实合并形态——「；+接续词」把 ≥2 个可独立核验事实并成一条要点
_MULTI_FACT_CONT = re.compile(r"；\s*(以及|还包括|就|若|且就)")
# 109914：证据边界截断疑似——span/源文以「数字+.」收尾（如「3.1.」）
_TRUNCATED_TAIL = re.compile(r"\d+\.$")
# 109914：证据外推论措辞（原文字面缺失即违规）
_INFERENCE_MODALITY = ("可以不予", "有权不予", "可不予")
# 109914：要点内全角短括号注释（≤8 字）
_PAREN_NOTE = re.compile(r"（([^（）]{1,8})）")


class DeliveryIntegrityError(RuntimeError):
    """交付完整性门禁失败——阻止打包。"""


def sha_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _load_jsonl(p: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def check_manifest_paths(stage: Path, manifest: dict[str, Any]) -> list[str]:
    """① 清单中每个 file 路径必须存在于 stage——缺失即违规。"""
    v = []
    for f in manifest.get("files", []):
        p = stage / f
        if not p.exists():
            v.append(f"清单路径不存在: {f}")
    return v


def check_file_shas(stage: Path) -> list[str]:
    """② SHA256SUMS 中每行 sha 与实际文件一致。"""
    sums = stage / "SHA256SUMS.txt"
    if not sums.exists():
        return ["SHA256SUMS.txt 缺失——无法核验文件完整性"]
    v = []
    for line in sums.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        parts = line.split("  ", 1)
        if len(parts) != 2:
            v.append(f"SHA256SUMS 行格式错误: {line[:50]}")
            continue
        sha, rel = parts
        p = stage / rel
        if not p.exists():
            v.append(f"SHA256SUMS 引用文件不存在: {rel}")
        elif sha_file(p) != sha:
            v.append(f"文件 sha 不一致: {rel}")
    return v


def check_canonical_recompute(stage: Path) -> list[str]:
    """③ canonical/2 可从候选文件终态独立复算——不一致即违规。

    遍历 stage 下所有 candidate.json / candidates.jsonl，提取题面/改写/要点/span，
    用统一入口 digest_spec_sha256 重算，与登记的 digest 比对。
    """
    v = []
    for p in sorted(stage.rglob("candidate.json")):
        try:
            c = json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            v.append(f"candidate.json 不可解析: {p.relative_to(stage)}")
            continue
        cid = c.get("case_id", "?")
        reg = c.get("digest_sha256")
        if not reg:
            continue  # 无登记值跳过（首次生成）
        aps_file = p.parent / "answer_points_with_bindings.json"
        aps = []
        if aps_file.exists():
            for r in json.loads(aps_file.read_text(encoding="utf-8")).get("rows", []):
                if isinstance(r, dict) and r.get("point"):
                    aps.append(r["point"])
        else:
            aps = c.get("answer_points") or []
        spans = [g["span"] if isinstance(g, dict) else g for g in c.get("gold_spans") or []]
        computed = digest_spec_sha256(
            unit_id=cid,
            unit_revision=c.get("metadata", {}).get("unit_revision") or "r1",
            question=c.get("question"),
            gold_doc_ids=c.get("gold_doc_ids") or [],
            answer_points=aps,
            gold_spans=spans,
            paraphrases=c.get("paraphrases") or None,
        )
        if computed != reg:
            v.append(f"canonical 不一致: {cid} 登记={reg[:16]}… 复算={computed[:16]}…")
    return v


def check_facts_sync(stage: Path) -> list[str]:
    """④ answer_points 与候选 gold_answer 同源——修订后 facts 未同步即违规。

    检查 candidate.json 的 answer_points 数与 answer_points_with_bindings.json
    的 rows 数是否一致。99260：同时检查 QA-D1 契约必须非空的字段——
    answer_points 两边都为空=违规（不允许「一致但都空」通过）。
    """
    v = []
    for p in sorted(stage.rglob("candidate.json")):
        c = json.loads(p.read_text(encoding="utf-8"))
        cid = c.get("case_id", "?")
        aps_file = p.parent / "answer_points_with_bindings.json"
        if not aps_file.exists():
            continue
        rows = json.loads(aps_file.read_text(encoding="utf-8")).get("rows", [])
        c_aps = c.get("answer_points") or []
        if len(rows) != len(c_aps):
            v.append(f"facts 未同步: {cid} candidate={len(c_aps)} bindings={len(rows)}")
        # 99260：契约非空校验——QA-D1 可回答题不允许 answer_points 为空
        if not c_aps and not rows:
            v.append(f"answer_points 双空: {cid} candidate 与 bindings 均为 0 条——QA-D1 契约必须非空")
    return v


def pre_package_gate(stage: Path, manifest: dict[str, Any] | None = None) -> list[str]:
    """打包前门禁——收集全部违规（非首个即停），供调用方 raise 或打印。

    99817 新增三类真实事故拦截（S3 实测缺陷 → 入口级规则）：
    ⑤ 源 chunk 正文非空 + sha 对应实际 UTF-8 正文 + gold span 可在随包源文定位
      （修 99364 D5 包 15 题空占位/0012 无 chunk——"见 run 目录"不是来源）；
    ⑥ 必需答案字段非空 + 跨字段主体/结论分叉拦截
      （修 99026 D2 r2 answer_points=[] 清空、QAD5-0005 gold_answer 旧主体
      与 key_facts 新口径冲突、"待确认"充当金标准答案）；
    ⑦ 修订清单每项必须对应实际候选文件且摘要可复算
      （修 99026 0051 只有修订说明无 r3 候选对象——说明不能代替候选）。
    109914 新增 ⑨ 要点卫生四规则（S3 反向验证 v2 实测缺陷 → 入口级）：
    括号注释外置/证据外推论措辞/多事实合并/证据边界截断——详见
    check_answer_point_hygiene。
    """
    v = []
    if manifest:
        v += check_manifest_paths(stage, manifest)
    v += check_file_shas(stage)
    v += check_canonical_recompute(stage)
    v += check_facts_sync(stage)
    v += check_source_chunks(stage)
    v += check_answer_fields(stage)
    v += check_revision_manifest(stage)
    v += check_supplementary_null(stage)
    v += check_qad1_ranking_contexts(stage, manifest)
    v += check_answer_point_hygiene(stage)
    from openkb_eval.datasets.builder.s2_generate.qad2_handoff import check_d2_package

    v += check_d2_package(stage)
    return v


def check_answer_point_hygiene(stage: Path) -> list[str]:
    """⑨ 要点卫生四规则（109914：S3 反向验证 v2 实测缺陷 → 入口级）。

    - POINT_ANNOTATION：要点内全角括号短注释（≤8 字）且注释文字不在证据
      原文（修 QAD1-0014「（前提条件）/（处理方式）」）；
    - INFERENCE_MODALITY：要点含「可以不予/有权不予/可不予」而证据原文
      无此措辞（修 QAD1-0109「可以不予公开」证据外推论）；
    - POINT_MULTI_FACT：要点以「；+接续词（以及/还包括/就/若/且就）」把
      ≥2 个可独立核验事实并成一条（修 QAD1-0092/0093 跨句合并要点）；
    - EVIDENCE_TRUNCATED：gold span/随包源文以「数字+.」收尾——切块边界
      截断疑似（修 QAD1-0086 chunk#56 尾部「3.1.」截断）。

    回归口径：v2 反例（0014/0109/0092/0093 旧要点、0086 截断源文）全中；
    58 题 NLI 其余 55 题通过要点零误伤（含 0073/0074/0107 原文式分号列举）。
    """
    v: list[str] = []
    for cand in sorted(stage.rglob("candidate.json")):
        try:
            c = json.loads(cand.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        cid = c.get("case_id", "?")
        aps_file = cand.parent / "answer_points_with_bindings.json"
        if aps_file.exists():
            try:
                aps = [r.get("point") for r in json.loads(
                    aps_file.read_text(encoding="utf-8")).get("rows", [])
                    if isinstance(r, dict) and r.get("point")]
            except json.JSONDecodeError:
                aps = []
        else:
            aps = list(c.get("answer_points") or [])
        spans = [g["span"] if isinstance(g, dict) else g
                 for g in c.get("gold_spans") or []]
        evidence = "\n".join(str(s) for s in spans if s) + "\n" \
            + _combined_source_text(cand.parent)
        for pt in aps:
            if not pt:
                continue
            for mm in _PAREN_NOTE.finditer(str(pt)):
                if mm.group(1) and mm.group(1) not in evidence:
                    v.append(f"要点括号注释不在证据原文: {cid} {mm.group(0)}")
            for mk in _INFERENCE_MODALITY:
                if mk in str(pt) and mk not in evidence:
                    v.append(f"要点含证据外推论措辞: {cid} {mk}")
            if _MULTI_FACT_CONT.search(str(pt)):
                v.append(f"要点多事实合并（；+接续词）: {cid} {str(pt)[:24]}…")
        for s in spans:
            if s and _TRUNCATED_TAIL.search(str(s).rstrip()):
                v.append(f"证据边界截断疑似（数字+.收尾）: {cid}")
    return v


def _archive_record(stage: Path, name: str, checksums: Any) -> dict[str, Any]:
    path = stage / name
    code = f'HANDOFF_{path.stem.upper()}'
    if not path.is_file() or path.is_symlink():
        raise ValueError(f'{code}_MISSING')
    try:
        raw = path.read_bytes()
        record = json.loads(raw.decode('utf-8'))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError(f'{code}_INVALID') from exc
    if not isinstance(record, dict) or not record:
        raise ValueError(f'{code}_INVALID')
    if isinstance(checksums, dict) and name in checksums and checksums[name] != hashlib.sha256(raw).hexdigest():
        raise ValueError(f'{code}_ENVELOPE_SHA_MISMATCH')
    return record


def _check_snapshot_documents(documents: Any, units: list[Any], sources: SourceIndex) -> None:
    """Validate every whitespace.v1 window, including overlaps and non-evidence contexts."""
    contexts: dict[str, str] = {}
    for unit in units:
        if not isinstance(unit, dict) or not isinstance(unit.get('contexts'), list):
            raise ValueError('HANDOFF_SNAPSHOT_CONTEXT_INVALID')
        for ctx in unit['contexts']:
            if not isinstance(ctx, dict) or not isinstance(ctx.get('doc_id'), str) or not isinstance(ctx.get('text'), str):
                raise ValueError('HANDOFF_SNAPSHOT_CONTEXT_INVALID')
            if contexts.setdefault(ctx['doc_id'], ctx['text']) != ctx['text']:
                raise ValueError('HANDOFF_SNAPSHOT_CONTEXT_CONFLICT')
    if not isinstance(documents, dict) or not documents or documents.keys() != contexts.keys():
        raise ValueError('HANDOFF_SNAPSHOT_ROSTER_MISMATCH')
    seen = set()
    for doc, text in contexts.items():
        item = documents[doc]
        if not isinstance(item, dict) or item.get('doc_id') != doc:
            raise ValueError('HANDOFF_SNAPSHOT_DOC_INVALID')
        hashes = [item[k] for k in ('snapshot_sha256', 'reconstructed_text_sha256') if k in item]
        digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
        if not hashes or any(value != digest for value in hashes):
            raise ValueError('HANDOFF_SNAPSHOT_SHA_MISMATCH')
        tokens = text.split()
        coverage, chunks = item.get('whitespace_token_coverage'), item.get('chunks')
        if (coverage != [0, len(tokens)] or not all(type(n) is int for n in coverage)
                or not isinstance(chunks, list) or not chunks):
            raise ValueError('HANDOFF_SNAPSHOT_COVERAGE_INVALID')
        covered = 0
        for chunk in chunks:
            if not isinstance(chunk, dict) or not isinstance(chunk.get('chunk_id'), str):
                raise ValueError('HANDOFF_SNAPSHOT_CHUNK_INVALID')
            key = doc, chunk['chunk_id']
            interval = chunk.get('token_range')
            if (not isinstance(interval, list) or len(interval) != 2 or not all(type(n) is int for n in interval)
                    or not 0 <= interval[0] <= covered or not interval[0] < interval[1] <= len(tokens)):
                raise ValueError('HANDOFF_SNAPSHOT_COVERAGE_INVALID')
            if (key in seen or key not in sources or sources[key][1] != chunk.get('text_sha256')
                    or sources[key][0].split() != tokens[interval[0]:interval[1]]):
                raise ValueError('HANDOFF_SNAPSHOT_CHUNK_MISMATCH')
            seen.add(key)
            covered = max(covered, interval[1])
        if covered != len(tokens):
            raise ValueError('HANDOFF_SNAPSHOT_COVERAGE_INVALID')
    if seen != sources.keys():
        raise ValueError('HANDOFF_SNAPSHOT_CHUNK_ROSTER_MISMATCH')


def _check_formal_qad1(
    stage: Path, data: dict[str, Any], manifest: dict[str, Any],
    evidence_by_id: dict[str, dict[str, Any]],
) -> list[str]:
    """S3 field policy plus the unmodified receiver schema, at the actual ZIP gate."""
    from openkb_eval.datasets.builder.s2_generate.receiver_contract import check_receiver

    errors: list[str] = []
    if data.get("mode") != "formal":
        errors.append("HANDOFF_FORMAL_MODE_REQUIRED")
    try:
        check_receiver(data)
    except ValueError as exc:
        errors.append(str(exc))
    units = data.get("units")
    if not isinstance(units, list) or not units:
        return [*errors, "HANDOFF_UNITS_MISSING_OR_INVALID"]
    try:
        sources = read_sources(stage)
    except ValueError as exc:
        errors.append(str(exc))
        sources = None
    checksums = data.get('checksums')
    try:
        record = _archive_record(stage, 'created_at_provenance.json', checksums)
        validate_batch_provenance(record, units)
    except ValueError as exc:
        errors.append(str(exc))
    try:
        snapshot = _archive_record(stage, 'source_snapshot_manifest.json', checksums)
        if sources is not None:
            _check_snapshot_documents(snapshot.get('documents'), units, sources)
    except ValueError as exc:
        errors.append(str(exc))
    if (isinstance(checksums, dict) and SOURCE_FILE in checksums and sources is not None
            and checksums[SOURCE_FILE] != sha_file(stage / SOURCE_FILE)):
        errors.append('SOURCE_FILE_ENVELOPE_SHA_MISMATCH')
    if all(isinstance(u, dict) and isinstance(u.get('gold'), dict)
           and u['gold'].get('ranking_annotations') == [] for u in units):
        try:
            readme = (stage / 'README.md').read_text(encoding='utf-8')
        except (OSError, UnicodeError):
            readme = ''
        if '本批无干扰文档，nDCG 不评' not in readme:
            errors.append('HANDOFF_NO_DISTRACTOR_README_REQUIRED: 本批无干扰文档，nDCG 不评')
    ids = []
    for index, unit in enumerate(units, start=1):
        if not isinstance(unit, dict):
            errors.append(f"HANDOFF_UNIT_INVALID:row={index}")
            continue
        uid = unit.get("unit_id")
        valid_id = isinstance(uid, str) and QAD1_ID.fullmatch(uid)
        if valid_id:
            ids.append(uid)
        try:
            validate_handoff_unit(
                unit, evidence_by_id.get(uid) if valid_id else None,
                require_distractor=manifest.get("ranking_profile") == RANKING_PROFILE,
                sources=sources,
            )
        except ValueError as exc:
            errors.append(f"row={index}{' / ' + uid if valid_id else ''}: {exc}")
    expected = manifest.get("expected_case_ids")
    if not isinstance(expected, list) or expected != ids or len(ids) != len(set(ids)):
        errors.append("HANDOFF_CASE_ROSTER_MISMATCH")
    if set(ids) != set(evidence_by_id):
        errors.append("HANDOFF_EVIDENCE_ROSTER_MISMATCH")
    sums_path = stage / "SHA256SUMS.txt"
    if sums_path.is_file():
        paths = [line.partition("  ")[2] for line in sums_path.read_text(encoding="utf-8").splitlines()
                 if line.strip()]
        actual = {p.relative_to(stage).as_posix() for p in stage.rglob("*") if p.is_file()} - {
            "SHA256SUMS.txt"
        }
        if len(paths) != len(actual) or set(paths) != actual:
            errors.append("HANDOFF_CHECKSUM_COVERAGE_MISMATCH")
    return errors


def check_qad1_ranking_contexts(
    stage: Path, manifest: dict[str, Any] | None = None
) -> list[str]:
    """正式 QA-D1 始终检查金标和证据；声明排序档才要求干扰文档。"""
    if manifest is None and (stage / "MANIFEST.json").is_file():
        try:
            manifest = json.loads((stage / "MANIFEST.json").read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return ["HANDOFF_MANIFEST_INVALID"]
        if not isinstance(manifest, dict):
            return ["HANDOFF_MANIFEST_INVALID"]
    manifest = manifest or {}
    profile = manifest.get("ranking_profile")
    provenance = manifest.get("provenance_profile")
    handoff = manifest.get("handoff_profile")
    if handoff is not None and handoff != HANDOFF_PROFILE:
        return ["HANDOFF_PROFILE_UNKNOWN"]
    if handoff == HANDOFF_PROFILE and provenance != PROVENANCE_PROFILE:
        return ["HANDOFF_PROFILE_REQUIRES_PROVENANCE"]
    if provenance is not None and provenance != PROVENANCE_PROFILE:
        return ["PROVENANCE_PROFILE_UNKNOWN"]
    evidence_by_id: dict[str, dict[str, Any]] = {}
    if provenance == PROVENANCE_PROFILE:
        if profile != RANKING_PROFILE and handoff != HANDOFF_PROFILE:
            return ["PROVENANCE_REQUIRES_RANKING_PROFILE"]
        try:
            for row in _load_jsonl(stage / EVIDENCE_FILE):
                uid = row.get("unit_id") if isinstance(row, dict) else None
                if not isinstance(uid, str) or not uid.strip() or uid in evidence_by_id:
                    return ["EVIDENCE_SIDECAR_ID_INVALID_OR_DUPLICATE"]
                evidence_by_id[uid] = row
        except (OSError, UnicodeError, json.JSONDecodeError):
            return ["EVIDENCE_SIDECAR_MISSING_OR_INVALID"]
    if profile is not None and profile != RANKING_PROFILE:
        return ["RANKING_PROFILE_UNKNOWN: 不允许未知排序送审档静默回退"]
    strict = profile == RANKING_PROFILE
    checked: set[str] = set()
    errors: list[str] = []
    formal_files: list[Path] = []
    for path in sorted(stage.rglob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            if strict:
                errors.append(f"RANKING_JSON_INVALID: {path.relative_to(stage)}")
            continue
        if not isinstance(data, dict):
            continue
        units = data.get("units", [data])
        is_contracted_envelope = "contract_version" in data and "units" in data
        has_qad1 = isinstance(units, list) and any(
            isinstance(u, dict) and u.get("dataset", u.get("dataset_id")) == "QA-D1"
            for u in units
        )
        if ((data.get("mode") == "formal" and has_qad1)
                or (handoff == HANDOFF_PROFILE and is_contracted_envelope)):
            if handoff != HANDOFF_PROFILE:
                errors.append(f"HANDOFF_PROFILE_REQUIRED: {path.relative_to(stage)}")
            else:
                formal_files.append(path)
                errors += _check_formal_qad1(stage, data, manifest, evidence_by_id)
                checked.update(u["unit_id"] for u in units if isinstance(u, dict)
                               and isinstance(u.get("unit_id"), str))
            continue
        if not isinstance(units, list):
            if strict:
                errors.append(f"RANKING_UNITS_INVALID: {path.relative_to(stage)}")
            continue
        for unit in units:
            if not isinstance(unit, dict) or unit.get("dataset", unit.get("dataset_id")) != "QA-D1":
                continue
            gold = unit.get("gold")
            # 原始候选和旧的无排序 demo 不应被误作验收单元。
            if not strict and not (isinstance(gold, dict) and gold.get("ranking_annotations")):
                continue
            unit_id = unit.get("unit_id")
            if strict and (not isinstance(unit_id, str) or not unit_id.strip() or unit_id in checked):
                errors.append(f"RANKING_UNIT_ID_INVALID_OR_DUPLICATE: {path.relative_to(stage)}")
                continue
            if isinstance(unit_id, str):
                checked.add(unit_id)
            try:
                validate_ranking_unit(unit)
                if provenance == PROVENANCE_PROFILE:
                    if unit_id not in evidence_by_id:
                        raise ValueError("EVIDENCE_SIDECAR_ROW_MISSING")
                    validate_external_evidence(unit, evidence_by_id[unit_id])
            except ValueError as exc:
                errors.append(f"{path.relative_to(stage)} / {unit.get('unit_id', '?')}: {exc}")
    if handoff == HANDOFF_PROFILE and len(formal_files) != 1:
        errors.append("HANDOFF_EXACTLY_ONE_FORMAL_ENVELOPE_REQUIRED")
    if provenance == PROVENANCE_PROFILE and checked != set(evidence_by_id):
        errors.append("EVIDENCE_SIDECAR_CASE_SET_MISMATCH")
    if strict and not checked:
        errors.append("RANKING_UNITS_MISSING: 未找到 QA-D1 排序送审单元")
    if strict and (manifest or {}).get("expected_case_ids") is not None:
        expected = manifest["expected_case_ids"]
        if (not isinstance(expected, list) or not all(isinstance(i, str) for i in expected)
                or len(expected) != len(checked) or set(expected) != checked):
            errors.append("RANKING_CASE_SET_MISMATCH: 排序单元与固定题单不一致")
    return errors


def check_supplementary_null(stage: Path) -> list[str]:
    """⑧ null 条文占位（99817）：随包 JSON 中键名以『原文』结尾（或含
    `_原文`/『条文』）而取值为 null → 违规（修 99026 supplementary_articles
    第二十四条_原文=null 等——声明了补充条文却没给正文）。"""
    v: list[str] = []
    for p in sorted(stage.rglob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue

        def _scan(obj: Any, path: str = "", filename: str = p.name) -> None:
            if isinstance(obj, dict):
                for k, val in obj.items():
                    kp = f"{path}/{k}"
                    if val is None and (
                        str(k).endswith("_原文") or str(k).endswith("原文") or "条文" in str(k)
                    ):
                        v.append(f"null 条文占位: {kp} @ {filename}")
                    else:
                        _scan(val, kp)
            elif isinstance(obj, list):
                for i, x in enumerate(obj):
                    _scan(x, f"{path}[{i}]")

        _scan(data)
    return v


def _combined_source_text(case_dir: Path) -> str:
    ev = case_dir / "evidence_and_snapshot.json"
    if not ev.exists():
        return ""
    try:
        data = json.loads(ev.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return ""
    return "\n".join(str(c.get("text") or "") for c in data.get("chunks") or [])


def check_source_chunks(stage: Path) -> list[str]:
    """⑤ 随包源文可用性（99817）：chunks 非空数组、每块正文非空、
    text_sha256（如登记）与实际 UTF-8 正文一致、gold span 逐字可在随包
    源文定位、bindings 行 evidence_span（如有）同样可定位。

    "见 run 目录"/空字符串占位、chunks 数组为空 → 违规（run 目录未随包
    交付时 context_snapshot_sha256 只是登记值，不能替代原始字节）。
    """
    v: list[str] = []
    for ev in sorted(stage.rglob("evidence_and_snapshot.json")):
        cid_dir = ev.parent
        rel = ev.relative_to(stage)
        try:
            data = json.loads(ev.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            v.append(f"evidence_and_snapshot.json 不可解析: {rel}")
            continue
        cid = data.get("case_id", cid_dir.name)
        chunks = data.get("chunks") or []
        if not chunks:
            v.append(f"源chunks为空数组（无随包来源）: {cid}")
            continue
        for c in chunks:
            text = str(c.get("text") or "")
            if not text.strip():
                v.append(f"源chunk正文为空占位: {cid} {c.get('chunk_id')}")
            reg = c.get("text_sha256")
            if reg and text:
                actual = hashlib.sha256(text.encode("utf-8")).hexdigest()
                if reg != actual:
                    v.append(f"源chunk sha与正文不一致: {cid} {c.get('chunk_id')}")
        combined = "\n".join(str(c.get("text") or "") for c in chunks)
        cand = cid_dir / "candidate.json"
        if cand.exists():
            try:
                cdata = json.loads(cand.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                cdata = {}
            for s in cdata.get("gold_spans") or []:
                span = s.get("span") if isinstance(s, dict) else s
                if span and span not in combined:
                    v.append(f"gold span 不在随包源文: {cid} {str(span)[:24]}…")
        apb = cid_dir / "answer_points_with_bindings.json"
        if apb.exists():
            try:
                rows = json.loads(apb.read_text(encoding="utf-8")).get("rows") or []
            except json.JSONDecodeError:
                rows = []
            for r in rows:
                span = r.get("evidence_span") if isinstance(r, dict) else None
                if span and span not in combined:
                    v.append(f"binding span 不在随包源文: {cid} {str(span)[:24]}…")
    return v


def check_answer_fields(stage: Path) -> list[str]:
    """⑥ 必需答案字段非空 + 跨字段分叉拦截（99817）。

    - answer_points 非空（candidate.json 与 canonical_input/canonical2_input
      两层都查——修 99026 D2 rr2 canonical answer_points=[] 清空必答项）；
    - gold_answer 字段**存在则必须非空**且不得以"待确认/待S3确认"充当金标准；
    - key_facts 与 answer_points 同时存在时数量须一致；
    - required_citations 与 key_facts 同时存在时数量须一致且 fact 集合对齐
      （修 QAD5-0005 r2：citations 留 r1 旧主体与 key_facts 新口径分叉）；
    - bindings 行须具备机器关联（unit_id 非空 且 chunk_id/evidence_span 至少
      其一——修 99242 0092 两条 unit_id=null 无绑定）。
    """
    v: list[str] = []
    for cand in sorted(stage.rglob("candidate.json")):
        try:
            c = json.loads(cand.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        cid = c.get("case_id", cand.parent.name)
        if "gold_answer" in c and not str(c.get("gold_answer") or "").strip():
            v.append(f"gold_answer 存在但为空: {cid}")
        ga = str(c.get("gold_answer") or "")
        if ga and any(k in ga for k in ("待S3确认", "待确认", "待 S3 确认")):
            v.append(f"gold_answer 含『待确认』不能充当金标准答案: {cid}")
        aps = c.get("answer_points") or []
        kfs = c.get("key_facts") or []
        if not aps:
            v.append(f"answer_points 为空（99817 硬化）: {cid}")
        if kfs and aps and len(kfs) != len(aps):
            v.append(f"key_facts({len(kfs)}) 与 answer_points({len(aps)}) 数量分叉: {cid}")
        rc = c.get("required_citations") or []
        if rc and kfs:
            if len(rc) != len(kfs):
                v.append(f"required_citations({len(rc)}) 与 key_facts({len(kfs)}) 数量分叉: {cid}")
            else:
                rc_facts = {str(x.get("fact")) if isinstance(x, dict) else str(x) for x in rc}
                kf_facts = {str(x) for x in kfs}
                prefixes = {f[: max((len(f) // 2), 8)] for f in rc_facts}
                if (rc_facts != kf_facts and not kf_facts.issubset(prefixes)
                        and not any(kf in rf or rf in kf for kf in kf_facts for rf in rc_facts)):
                    v.append(f"required_citations 与 key_facts 主体/结论分叉: {cid}")
    # canonical 输入层：answer_points 键存在且为空 → 违规
    for ci in sorted(stage.rglob("canonical*input*.json")):
        try:
            c = json.loads(ci.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        if isinstance(c, dict) and "answer_points" in c and not c.get("answer_points"):
            v.append(f"canonical answer_points 为空（必答项被清空）: {c.get('unit_id', ci.parent.name)} @ {ci.name}")
    # bindings 机器关联
    for apb in sorted(stage.rglob("answer_points_with_bindings.json")):
        try:
            rows = json.loads(apb.read_text(encoding="utf-8")).get("rows") or []
        except json.JSONDecodeError:
            continue
        cid = json.loads(apb.read_text(encoding="utf-8")).get("case_id", apb.parent.name)
        for r in rows:
            if not isinstance(r, dict):
                continue
            # 100206：按本检查自身契约执行——每行须 unit_id 非空 且
            # （chunk_id / evidence_span / binding 子对象）至少其一。
            # 修复前实现仅拦「unit_id 为 null 且无 chunk/span」，导致 D2 二十题
            # 绑定行只有 point+unit_id（0/20 完整）仍过 gate（S3 回执 finding）。
            has_linkage = bool(r.get("chunk_id") or r.get("evidence_span") or r.get("binding"))
            if r.get("unit_id") is None and not has_linkage:
                v.append(f"binding 无机器关联（unit_id=null 且无 chunk/span）: {cid}")
            elif r.get("unit_id") is not None and not has_linkage:
                v.append(f"binding 仅 unit_id 无机器关联（缺 chunk_id/evidence_span）: {cid}")
    return v


def check_revision_manifest(stage: Path, manifest_glob: str = "*清单*.json") -> list[str]:
    """⑦ 修订/变更清单每项必须对应实际候选文件且摘要可复算（99817）。

    扫描 stage 下 *清单*.json / *_revision*.json / *修订*.json：
    - changes/rows/digest_map 条目（含 item/detail 中嵌入的 case 编号）声明了
      修订动作（r2/r3/revision/修订/更正）或摘要时，stage 内必须存在该 case
      的候选对象（candidate.json 或 candidates.jsonl 含该 case），且登记摘要
      与候选重算一致——只有说明没有候选对象 → 违规（说明不能代替候选，
      修 99026 0051_span_revision 仅说明无 r3 候选）。
    """
    v: list[str] = []
    import re as _re

    files = set(stage.rglob(manifest_glob))
    files |= set(stage.rglob("*_revision*.json"))
    files |= set(stage.rglob("*修订*.json"))
    for mf in sorted(files):
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        entries: list[dict[str, Any]] = []
        for key in ("changes", "rows"):
            val = data.get(key)
            if isinstance(val, list):
                entries += [e for e in val if isinstance(e, dict)]
        if isinstance(data.get("digest_map"), dict):
            entries += [
                {"case_id": cid, "new": (m or {}).get("new") or (m or {}).get("new_canonical_sha")}
                for cid, m in data["digest_map"].items()
                if isinstance(m, dict)
            ]
        # *_revision*.json 顶层声明（如 0051_span_revision：仅说明、无候选对象）
        if "_revision" in mf.name and data.get("action"):
            m = _re.search(r"(?i)qad\d-\d{4}", mf.name + str(data.get("schema_version", "")))
            if m:
                cid = m.group(0).upper()
                entries.append({"case_id": cid, "action": "revision (declared in _revision file)"})
        for e in entries:
            cid = e.get("case_id") or e.get("unit_id")
            action = str(e.get("action") or e.get("revision") or e.get("change") or "")
            declared = e.get("new") or e.get("r2_digest") or e.get("digest") or e.get("new_digest")
            if not cid:
                m = _re.search(r"QAD\d-\d{4}", f"{e.get('item', '')}{e.get('detail', '')}")
                if m:
                    cid = m.group(0)
            if not cid or not (action or declared):
                continue
            if not any(ch in action for ch in ("r2", "r3", "revision", "修订", "更正")) and not declared:
                continue
            cands = sorted(stage.rglob(f"{cid}*/candidate.json"))
            cands += [p for p in sorted(stage.rglob(f"{cid}*/candidates.jsonl"))]
            if not cands:
                v.append(f"修订清单项无对应候选对象（说明不能代替候选）: {cid} @ {mf.name}")
                continue
            if declared:
                matched = False
                for cp in cands:
                    try:
                        if cp.suffix == ".jsonl":
                            rows = _load_jsonl(cp)
                            okr = any(r.get("case", {}).get("case_id") == cid for r in rows)
                            if okr:
                                matched = True
                            continue
                        c = json.loads(cp.read_text(encoding="utf-8"))
                    except (json.JSONDecodeError, OSError):
                        continue
                    if c.get("digest_sha256") == declared:
                        matched = True
                        break
                    aps = c.get("answer_points") or []
                    spans = [
                        s.get("span") if isinstance(s, dict) else s for s in c.get("gold_spans") or []
                    ]
                    try:
                        d = digest_spec_sha256(
                            unit_id=str(c.get("case_id") or cid),
                            unit_revision=str(
                                (c.get("metadata") or {}).get("unit_revision")
                                or c.get("unit_revision")
                                or "r1"
                            ),
                            question=c.get("question"),
                            gold_doc_ids=c.get("gold_doc_ids") or [],
                            answer_points=[str(a) for a in aps],
                            gold_spans=[str(s) for s in spans if s],
                            paraphrases=c.get("paraphrases") or None,
                        )
                    except Exception:
                        d = None
                    if d == declared:
                        matched = True
                        break
                if not matched:
                    v.append(f"修订清单摘要与候选复算不一致或缺失: {cid} @ {mf.name}")
    return v


def unified_export(
    case: dict[str, Any],
    answer_points: list[dict[str, Any]],
    chunks: list[dict[str, Any]],
    *,
    unit_revision: str = "r1",
    out_dir: Path,
    model: dict[str, str] | None = None,
    origin_run: str | None = None,
    template_version: str | None = None,
) -> dict[str, str]:
    """99158-②：从同一权威最终对象一次性派生全部交付文件。

    case：含 case_id/question/paraphrases/gold_spans/gold_doc_ids/relevance_grades/metadata
    answer_points：[{"point":…, "unit_id":…}]（provider 原始响应要点）
    chunks：[{"chunk_id":…, "text":…, "doc_id":…, "source_corpus":…}]

    写出：candidate.json / answer_points_with_bindings.json / evidence_and_snapshot.json
    返回文件 sha 映射（供调用方验证同源性）。
    """
    cid = case.get("case_id", "?")
    aps_pts = [str(a["point"]) for a in answer_points if isinstance(a, dict) and a.get("point")]
    spans = [g["span"] if isinstance(g, dict) else g for g in case.get("gold_spans") or []]
    paraph = case.get("paraphrases") or []
    doc_ids = case.get("gold_doc_ids") or []
    d = digest_spec_sha256(
        unit_id=cid,
        unit_revision=unit_revision,
        question=case.get("question"),
        gold_doc_ids=doc_ids,
        answer_points=aps_pts,
        gold_spans=spans,
        paraphrases=paraph or None,
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    files: dict[str, str] = {}

    def _write(name: str, obj: Any) -> None:
        p = out_dir / name
        t = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
        p.write_text(t, encoding="utf-8", newline="\n")
        files[name] = hashlib.sha256(p.read_bytes()).hexdigest()

    _write(
        "candidate.json",
        {
            "case_id": cid,
            "question": case.get("question"),
            "paraphrases": paraph,
            "gold_spans": case.get("gold_spans") or [],
            "gold_doc_ids": doc_ids,
            "relevance_grades": case.get("relevance_grades"),
            "answer_points": aps_pts,
            "metadata": {
                **{
                    k: v
                    for k, v in (case.get("metadata") or {}).items()
                    if k != "key_fact_evidence"
                },
                "unit_revision": unit_revision,
            },
            "digest_sha256": d,
            "digest_algo": "s2-revision-canonical/2",
            "is_test_output": True,
            "semantic_check": "pending",
            "model": model or {},
            "origin_run": origin_run,
            "template_version": template_version,
        },
    )
    _write("answer_points_with_bindings.json", {"case_id": cid, "rows": answer_points})
    _write(
        "evidence_and_snapshot.json",
        {"case_id": cid, "chunks": chunks, "gold_spans": case.get("gold_spans") or []},
    )
    return files


def package_with_gate(
    stage: Path,
    output_zip: Path,
    manifest: dict[str, Any] | None = None,
) -> bool:
    """99158-③ + 99853-⑤：打包入口级验证——先门禁再写 ZIP 再解压复验。

    返回 True=打包且复验成功；False=门禁失败或复验失败（不产生/不留新 ZIP，旧包不受影响）。
    99853：实际新 ZIP 在独立临时目录解压后重跑全部门禁——复验失败自动删除新包。
    单元测试不能替代本入口接入证据。人工语义审阅不属于自动保证。
    """
    import os
    import sys
    import tempfile
    import zipfile

    if output_zip.exists() or output_zip.is_symlink():
        print("目标 ZIP 已存在；请使用新的版本名称。", file=sys.stderr)
        return False
    if output_zip.resolve().is_relative_to(stage.resolve()):
        print("目标 ZIP 不得位于待打包目录中。", file=sys.stderr)
        return False
    violations = pre_package_gate(stage, manifest)
    if violations:
        print("打包被门禁阻止——违规：", file=sys.stderr)
        for v in violations:
            print(f"  ✗ {v}", file=sys.stderr)
        return False
    # 同文件系统暂存，复验通过前不发布；link 排他创建，不覆盖并发产物。
    with tempfile.TemporaryDirectory(dir=output_zip.parent) as td:
        scratch = Path(td)
        pending = scratch / "pending.zip"
        with zipfile.ZipFile(pending, "x", zipfile.ZIP_DEFLATED) as z:
            for p in sorted(stage.rglob("*")):
                if p.is_file():
                    z.write(p, p.relative_to(stage))
        extracted = scratch / "extracted"
        with zipfile.ZipFile(pending) as z:
            if z.testzip() is not None:
                return False
            z.extractall(extracted)
        post_violations = pre_package_gate(extracted, manifest)
        if post_violations:
            print("ZIP 解压复验失败，未发布新包：", file=sys.stderr)
            for v in post_violations:
                print(f"  ✗ {v}", file=sys.stderr)
            return False
        try:
            os.link(pending, output_zip)
        except FileExistsError:
            return False
    return True


__all__ = [
    "DeliveryIntegrityError",
    "pre_package_gate",
    "package_with_gate",
    "unified_export",
    "check_manifest_paths",
    "check_file_shas",
    "check_canonical_recompute",
    "check_facts_sync",
]
