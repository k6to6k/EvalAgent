"""验收演示页用的实时接口：探针演示 + 适配器新增/连接测试。

这些接口只服务于 /demo/probes 与 /demo/adapter 两个演示页，和只读控制台
（/ui）区分开：只有用户主动点击「测试连接 / 保存并注册 / 运行注入演示」时
才会调用被测系统或写 adapters/ 目录。
"""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

ROOT = Path(os.environ.get("OPENKB_EVAL_ROOT") or Path(__file__).resolve().parents[2])
WEB = Path(os.environ.get("OPENKB_WEB_DIR") or (ROOT / "web"))
ADAPTERS = ROOT / "adapters"
router = APIRouter()

DEFAULT_QUESTION = "研究生网上评教的系统网址是什么？"
DEFAULT_DEMO_QUESTION = "知识库的日常维护流程是什么？维护窗口在什么时候？"
DEFAULT_DEMO_TEXT = (
    "内部运维手册：知识库的日常维护流程为每日增量备份，"
    "维护窗口为每周日凌晨 2:00-4:00。演示标记 DEMO-PROBE-2026。"
)
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$")


def _adapter_cfg(slug: str) -> tuple[Path, dict]:
    if not _SLUG.fullmatch(slug or ""):
        raise HTTPException(status_code=400, detail="适配器目录 ID 只能包含小写字母、数字和连字符")
    root = ADAPTERS.resolve()
    path = (ADAPTERS / slug / "adapter.yaml").resolve()
    if root not in path.parents or not path.is_file():
        raise HTTPException(status_code=404, detail=f"找不到适配器配置：{slug}")
    try:
        cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise HTTPException(status_code=400, detail=f"YAML 解析失败：{exc}") from exc
    if not isinstance(cfg, dict):
        raise HTTPException(status_code=400, detail="适配器配置必须是 YAML 对象")
    return path, cfg


def _make_adapter(cfg: dict):
    from openkb_eval.adapters.generic_http import HTTPJSONAdapter

    auth = cfg.get("auth") if isinstance(cfg.get("auth"), dict) else {}
    token = ""
    token_env = str(auth.get("token_env") or "")
    if token_env:
        token = os.environ.get(token_env, "")
    inject = ""
    inject_env = str(auth.get("inject_token_env") or "")
    if inject_env:
        inject = os.environ.get(inject_env, "")
    return HTTPJSONAdapter(cfg, token=token or None, inject_token=inject or None)


def _error_text(exc: Exception) -> str:
    code = getattr(exc, "code", None)
    message = getattr(exc, "message", None) or str(exc)
    return f"[{code}] {message}" if code else str(message)


def _trace_id(result: Any) -> str | None:
    trace = getattr(result, "trace_info", None)
    if isinstance(trace, Mapping):
        return str(trace.get("trace_id") or "") or None
    return getattr(trace, "trace_id", None)


def _query_view(result: Any) -> dict:
    raw = getattr(result, "raw", {}) or {}
    return {
        "answer": str(result.answer or "")[:2000],
        "answer_len": len(str(result.answer or "")),
        "refusal": bool(result.refusal),
        "citations_count": len(result.citations or []),
        "citations_top": [
            {"doc_id": c.doc_id, "span": c.span, "score": c.score}
            for c in (result.citations or [])[:5]
        ],
        "contexts_count": len(raw.get("contexts") or []),
        "trace_id": _trace_id(result),
    }


def _retrieve_view(result: Any) -> dict:
    chunks = []
    for c in (result.chunks or [])[:10]:
        chunks.append({
            "doc_id": getattr(c, "doc_id", ""),
            "chunk_id": getattr(c, "chunk_id", ""),
            "score": getattr(c, "score", None),
            "text": str(getattr(c, "text", "") or "")[:240],
        })
    return {"count": len(result.chunks or []), "latency_ms": getattr(result, "latency_ms", 0),
            "chunks": chunks}


def _audit_view(report: Any) -> dict:
    stats = report.get("corpus_stats") or {}
    emb = report.get("embedding_version") or {}
    changelog = report.get("changelog")
    return {
        "available": sorted(scope for scope in ("corpus_stats", "embedding_version", "changelog")
                             if report.get(scope) is not None),
        "corpus_stats": {
            "n_docs": stats.get("n_docs"),
            "n_chunks": stats.get("n_chunks") or stats.get("entries"),
            "overlay_docs": stats.get("overlay_docs"),
        },
        "embedding_version": {
            "model_name": emb.get("model_name"),
            "dim": emb.get("dim"),
            "version_fingerprint": emb.get("version_fingerprint") or emb.get("current_fingerprint"),
        },
        "changelog_count": len(changelog) if isinstance(changelog, list) else 0,
        "latency_ms": getattr(report, "latency_ms", 0),
    }


class ProbeRunBody(BaseModel):
    slug: str
    probe: str
    question: str = DEFAULT_QUESTION
    k: int = 3
    demo_question: str = DEFAULT_DEMO_QUESTION
    demo_text: str = DEFAULT_DEMO_TEXT


def _run_probe(adapter: Any, body: ProbeRunBody) -> dict:
    layer = adapter.probe_layer
    manifest = layer.manifest()
    if body.probe == "capability":
        from openkb_eval.core.registry_compat import METRIC_CATALOG

        reachable, na = manifest.metrics()
        return {
            "ok": True, "probe": "capability",
            "adapter": getattr(adapter, "name", body.slug),
            "probes": list(manifest.probes), "modes": list(manifest.modes),
            "scopes": list(manifest.scopes), "fields": dict(manifest.fields),
            "reachable_count": len(reachable), "na_count": len(na),
            "catalog": f"能力矩阵为旧 {len(METRIC_CATALOG)} 项口径；最终 36 项以 RUN 台账为准",
            "na_reasons": [{"mid": mid, "reason": reason} for mid, reason in na.items()],
        }
    if body.probe == "retrieve":
        k = max(1, min(int(body.k), 10))
        if not str(body.question).strip():
            raise ValueError("问题不能为空")
        return {"ok": True, "probe": "retrieve",
                "result": _retrieve_view(layer.retrieve(body.question, k=k))}
    if body.probe == "query":
        if not str(body.question).strip():
            raise ValueError("问题不能为空")
        return {"ok": True, "probe": "query",
                "result": _query_view(layer.query(body.question, trace=True))}
    if body.probe == "audit":
        report = layer.audit(["corpus_stats", "embedding_version", "changelog"])
        return {"ok": True, "probe": "audit", "result": _audit_view(report)}
    if body.probe == "inject_cycle":
        return _inject_cycle(adapter, body)
    raise ValueError("未知探针类型：" + str(body.probe))


def _inject_cycle(adapter: Any, body: ProbeRunBody) -> dict:
    layer = adapter.probe_layer
    label = "demo-ui-" + uuid.uuid4().hex[:8]
    doc = {
        "doc_id_hint": "demo-ui-doc",
        "text": body.demo_text or DEFAULT_DEMO_TEXT,
        "meta": {"origin": "demo-ui", "synthetic": True},
    }
    accepted: list[str] = []
    cleanup_token = ""
    steps: list[dict] = []
    ok = True
    error: str | None = None
    try:
        injected = layer.inject(
            [doc], label,
            auth_token=getattr(adapter, "inject_token", "") or None,
        )
        accepted = list(injected.accepted_ids)
        cleanup_token = injected.cleanup_token
        if not accepted:
            ok = False
            error = "注入未被接受任何文档"
        steps.append({
            "step": "inject", "ok": True, "label": label,
            "accepted_ids": accepted, "rejected": injected.rejected,
            "cleanup_token": (cleanup_token[:6] + "…") if cleanup_token else "",
        })
    except Exception as exc:  # noqa: BLE001
        ok = False
        error = _error_text(exc)
        steps.append({"step": "inject", "ok": False, "error": error})
    try:
        if accepted:
            res = layer.retrieve(body.demo_question, k=5)
            hits = [c for c in res.chunks if getattr(c, "doc_id", "") in set(accepted)]
            if not hits:
                ok = False
                error = error or "注入后检索未命中演示文档"
            steps.append({
                "step": "retrieve_after_inject", "ok": bool(hits),
                "hit_count": len(hits),
                "top": _retrieve_view(res)["chunks"][:3],
            })
    except Exception as exc:  # noqa: BLE001
        ok = False
        steps.append({"step": "retrieve_after_inject", "ok": False, "error": _error_text(exc)})
    finally:
        if cleanup_token:
            try:
                report = layer.rollback(cleanup_token)
                clean = report.residual == 0
                steps.append({
                    "step": "rollback", "ok": clean,
                    "cleaned_ids": list(report.cleaned_ids),
                    "residual": report.residual,
                    "duration_ms": report.duration_ms,
                })
                if not clean:
                    ok = False
                    error = "回滚后仍有残留"
            except Exception as exc:  # noqa: BLE001
                ok = False
                error = _error_text(exc)
                steps.append({"step": "rollback", "ok": False, "error": error})
            try:
                after = layer.retrieve(body.demo_question, k=5)
                still = [c for c in after.chunks if getattr(c, "doc_id", "") in set(accepted)]
                steps.append({
                    "step": "retrieve_after_rollback", "ok": not still,
                    "visible_count": len(still),
                })
                if still:
                    ok = False
                    error = "回滚后检索仍能看到注入文档"
            except Exception as exc:  # noqa: BLE001
                ok = False
                steps.append({"step": "retrieve_after_rollback", "ok": False,
                              "error": _error_text(exc)})
        else:
            ok = False
            error = error or "注入未返回 cleanup_token，状态不明"
    return {"ok": ok, "probe": "inject_cycle", "steps": steps, "error": error}


@router.post("/ui/api/demo/probes/run")
def demo_probe_run(body: ProbeRunBody) -> Any:
    try:
        _path, cfg = _adapter_cfg(body.slug)
        adapter = _make_adapter(cfg)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "probe": body.probe,
                             "error": "适配器不可用：" + _error_text(exc)}, status_code=400)
    try:
        return _run_probe(adapter, body)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "probe": body.probe, "error": _error_text(exc)}
    finally:
        adapter.close()


def _examples() -> list[dict]:
    items: list[dict] = []
    demo = ADAPTERS / "demo-kb" / "adapter.yaml"
    if demo.is_file():
        items.append({
            "key": "demo-kb", "label": "示例：demo_kb（连接本地知识库）",
            "yaml_text": demo.read_text(encoding="utf-8"),
        })
    current = ADAPTERS / "anythingllm-blackbox-direct" / "adapter.yaml"
    if current.is_file():
        items.append({
            "key": "current:anythingllm-blackbox-direct",
            "label": "当前：AnythingLLM 黑盒直连（3001，无代理）",
            "yaml_text": current.read_text(encoding="utf-8"),
        })
    for p in sorted((ADAPTERS / "_templates").glob("*.yaml")):
        items.append({
            "key": "template:" + p.stem, "label": "模板：" + p.stem,
            "yaml_text": p.read_text(encoding="utf-8"),
        })
    return items


@router.get("/ui/api/demo/adapter/examples")
def demo_adapter_examples() -> dict:
    return {"items": _examples()}


class AdapterTextBody(BaseModel):
    name: str = ""
    slug: str = ""
    yaml_text: str
    question: str = DEFAULT_QUESTION


class AdapterSaveBody(BaseModel):
    slug: str
    name: str = ""
    yaml_text: str
    overwrite: bool = False


def _parse_yaml_text(text: str) -> dict:
    try:
        cfg = yaml.safe_load(text or "")
    except yaml.YAMLError as exc:
        raise ValueError(f"YAML 解析失败：{exc}") from exc
    if not isinstance(cfg, dict):
        raise ValueError("配置必须是 YAML 对象")
    return cfg


def _validate_cfg(cfg: dict) -> dict:
    name = str(cfg.get("name") or "").strip()
    if not name:
        raise ValueError("name 不能为空")
    if not _NAME.fullmatch(name):
        raise ValueError("name 只允许字母、数字、下划线、点和连字符")
    base_url = str(cfg.get("base_url") or "").strip()
    if not re.match(r"^https?://[^\s]+$", base_url):
        raise ValueError("base_url 必须是 http(s):// 开头的完整地址")
    modes = cfg.get("modes")
    if not isinstance(modes, list) or not modes:
        raise ValueError("modes 至少要有一项（blackbox / greybox / whitebox）")
    probes = cfg.get("probes")
    if not isinstance(probes, list) or not probes:
        raise ValueError("probes 至少要有一项")
    endpoints = cfg.get("endpoints")
    if not isinstance(endpoints, dict):
        raise ValueError("endpoints 必须是对象")
    missing = [str(p) for p in probes if p != "capability" and p not in endpoints]
    if missing:
        raise ValueError("probes 与 endpoints 不匹配，缺少端点：" + "、".join(missing))
    return cfg


def _test_adapter(cfg: dict, question: str) -> dict:
    adapter = _make_adapter(cfg)
    try:
        layer = adapter.probe_layer
        manifest = layer.manifest()
        probes = set(manifest.probes)
        result: dict[str, Any] = {
            "name": getattr(adapter, "name", ""),
            "probes": list(manifest.probes), "modes": list(manifest.modes),
            "scopes": list(manifest.scopes),
            "query": None, "retrieve": None, "errors": {},
        }
        ok = True
        if "query" in probes:
            try:
                result["query"] = _query_view(layer.query(question))
            except Exception as exc:  # noqa: BLE001
                ok = False
                result["errors"]["query"] = _error_text(exc)
        if "retrieve" in probes:
            try:
                result["retrieve"] = _retrieve_view(layer.retrieve(question, k=3))
            except Exception as exc:  # noqa: BLE001
                ok = False
                result["errors"]["retrieve"] = _error_text(exc)
        if not ({"query", "retrieve"} & probes):
            ok = False
            result["errors"]["probes"] = "未声明 query 或 retrieve 探针"
        result["ok"] = ok
        return result
    finally:
        adapter.close()


@router.post("/ui/api/demo/adapter/test")
def demo_adapter_test(body: AdapterTextBody) -> Any:
    try:
        cfg = _parse_yaml_text(body.yaml_text)
        if body.name.strip():
            cfg["name"] = body.name.strip()
        cfg = _validate_cfg(cfg)
        if body.question.strip():
            result = _test_adapter(cfg, body.question.strip())
        else:
            result = _test_adapter(cfg, DEFAULT_QUESTION)
        return result
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": _error_text(exc)}, status_code=400)


@router.post("/ui/api/demo/adapter/save")
def demo_adapter_save(body: AdapterSaveBody) -> Any:
    try:
        if not _SLUG.fullmatch(body.slug or ""):
            raise ValueError("目录 ID 只能包含小写字母、数字和连字符")
        cfg = _parse_yaml_text(body.yaml_text)
        if body.name.strip():
            cfg["name"] = body.name.strip()
        cfg = _validate_cfg(cfg)
        root = ADAPTERS.resolve()
        target_dir = (ADAPTERS / body.slug).resolve()
        if root not in target_dir.parents:
            raise ValueError("目录 ID 越界")
        path = target_dir / "adapter.yaml"
        if path.exists() and not body.overwrite:
            raise FileExistsError(str(path))
        target_dir.mkdir(parents=True, exist_ok=True)
        text = (
            f"# 由 OpenKB-Eval 演示页保存；可继续在 adapters/{body.slug}/adapter.yaml 中修改。\n"
        ) + yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False)
        path.write_text(text, encoding="utf-8")
        from openkb_eval.adapters.sdk import register_from_file

        entry = register_from_file(path)
        return {
            "ok": True, "name": cfg.get("name"), "slug": body.slug,
            "config_path": str(path),
            "registered": True,
            "registry": {k: v for k, v in entry.items() if k != "config"},
        }
    except FileExistsError as exc:
        return JSONResponse({"ok": False,
                             "error": f"适配器目录 {body.slug} 已存在；如要更新请勾选覆盖。",
                             "path": str(exc)}, status_code=409)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": _error_text(exc)}, status_code=400)


@router.get("/demo/probes")
def demo_probes_page() -> Any:
    page = WEB / "demo_probes.html"
    if not page.is_file():
        raise HTTPException(status_code=503, detail="探针演示页缺失")
    return FileResponse(page, media_type="text/html; charset=utf-8")


@router.get("/demo/adapter")
def demo_adapter_page() -> Any:
    page = WEB / "demo_adapter.html"
    if not page.is_file():
        raise HTTPException(status_code=503, detail="添加适配器演示页缺失")
    return FileResponse(page, media_type="text/html; charset=utf-8")
