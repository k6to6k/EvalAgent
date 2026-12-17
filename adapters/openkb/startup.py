"""服务启动时的变更日志事件：`config_snapshot` / `embedding_change` / `dataset_switch`。

只在"和上次不一样"时写，所以反复重启不会刷屏；写入是尽最大努力，失败只记日志。
放独立模块是为了让 `serve.py` 与 `service.app` 的启动钩子共用同一份实现。
"""
from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path

from . import changelog, config, corpuspkg

_log = logging.getLogger("openkb.startup")


def _corpus_digest(kb_dir: Path) -> str:
    """语料内容指纹（doc_id + 正文指纹，与导出包同口径）。"""
    rows = []
    for doc in corpuspkg.read_jsonl(kb_dir / "docs.jsonl"):
        doc_id = str(doc.get("doc_id") or doc.get("id") or "")
        rows.append((doc_id, corpuspkg.sha256_text(str(doc.get("text") or ""))))
    rows.sort()
    sep, nl = chr(9), chr(10)
    return hashlib.sha256("".join(f"{i}{sep}{s}{nl}" for i, s in rows).encode("utf-8")).hexdigest()


def record_startup_events() -> list[dict]:
    """给当前默认知识库记录启动事件；返回本次真正写入的事件（测试/运维可直接断言）。"""
    try:
        cfg = config.load()
        probe_cfg = cfg.get("probe") or {}
        kb_name = str(probe_cfg.get("kb") or "")
        kb_dir = config.KB_DIR / kb_name
        if not kb_name or not (kb_dir / "meta.json").exists():
            return []
        meta = json.loads((kb_dir / "meta.json").read_text(encoding="utf-8"))
        retrieval = cfg.get("retrieval") or {}
        config_summary = {
            "retriever": retrieval.get("retriever"),
            "top_k": retrieval.get("top_k"),
            "chunk_size": meta.get("chunk_size"),
            "answer_mode": (cfg.get("answer") or {}).get("mode"),
            "probe_version": probe_cfg.get("version"),
            "audit_scopes": probe_cfg.get("audit_scopes") or [],
            "inject_enabled": bool((probe_cfg.get("inject") or {}).get("enabled")),
        }
        config_summary["config_hash"] = hashlib.sha256(
            json.dumps(config_summary, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        model = str(meta.get("embed_model_local") or "")
        dim = int(meta.get("embedding_dim") or (meta.get("vectors") or {}).get("dim") or 0)
        embedding = {"model_name": model, "dim": dim,
                     "version_fingerprint": corpuspkg.vector_fingerprint(kb_dir, model, dim)}
        dataset = {"kb": kb_name, "n_docs": meta.get("n_docs"), "n_chunks": meta.get("n_chunks"),
                   "corpus_sha256": _corpus_digest(kb_dir)}
        written = changelog.record_startup(kb_name, config_summary=config_summary,
                                           embedding=embedding, dataset=dataset)
        for event in written:
            _log.info("changelog %s %s %s", event["event_id"], event["op"], event["detail"])
        return written
    except Exception as exc:  # noqa: BLE001 - 启动事件失败不能拦住服务
        _log.warning("启动事件写入跳过：%s", exc)
        return []
