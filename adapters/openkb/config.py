"""配置与路径。所有相对路径都以 OpenKB 根目录（本包的上一级）为基准。"""
from __future__ import annotations

import copy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KB_DIR = ROOT / "kb"
MODEL_DIR = ROOT / "models"

_DEFAULTS: dict = {
    "server": {"host": "127.0.0.1", "port": 8100},
    "embedding": {
        "device": "auto",
        "batch_size": 32,
        # 随包的本地模型；建新库时按语种选。留空则用 models/bge-base-<lang>-v1.5
        "model_zh": "models/bge-base-zh-v1.5",
        "model_en": "models/bge-base-en-v1.5",
    },
    "retrieval": {"retriever": "dense", "top_k": 4},
    "answer": {"mode": "extract", "max_sentences": 3, "abstain_threshold": 0.12},
    "llm": {
        "base_url": "",
        "model": "",
        "api_key": "",
        "temperature": 0.0,
        "max_tokens": 300,
        "seed": 42,
        "timeout_s": 120,
    },
    "probe": {
        "enabled": True,
        "kb": "wiki_zh",
        "token": "",
        "version": "1.0.0",
        "top_k": 4,
        "retriever": "dense",
        "audit_scopes": ["corpus_stats", "embedding_version", "changelog", "capability",
                         "acl_detail", "documents", "digests"],
        # 写操作默认关闭：显式启用 + X-Inject-Env: test + 专用令牌三条同时满足才允许注入。
        "inject": {"enabled": False, "token": ""},
    },
}

_cache: dict | None = None


def _deep_update(base: dict, over: dict) -> dict:
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_update(base[k], v)
        else:
            base[k] = v
    return base


def load(reload: bool = False) -> dict:
    """读 config.yaml；缺字段用默认值补齐。"""
    global _cache
    if _cache is not None and not reload:
        return _cache
    cfg = copy.deepcopy(_DEFAULTS)
    p = ROOT / "config.yaml"
    if p.exists():
        import yaml

        with p.open("r", encoding="utf-8") as f:
            _deep_update(cfg, yaml.safe_load(f) or {})
    _cache = cfg
    return cfg


def model_path(rel: str | Path) -> Path:
    p = Path(rel)
    return p if p.is_absolute() else ROOT / p
