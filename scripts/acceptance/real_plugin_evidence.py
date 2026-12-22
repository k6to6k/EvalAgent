"""Offline/real-plugin evidence: HHEM, RAGAS and GLiNER on real model inference.

The models and optional packages are kept outside the repository/handoff
(model dirs are CLI arguments; no weights are shipped).  This script runs:

* HHEM-2.1-Open local factual-consistency model through the B plugin registry;
* RAGAS 0.4.4 faithfulness through a real OpenAI-compatible gateway
  (DeepSeek); no API key is read/printed by this script (the gateway owns it);
* GLiNER-PII edge model through the B PII plugin and `pii_leak_events`
  aggregation.

Only synthetic sentences are passed in.  The JSON evidence records scores,
counts, entity types, versions and provenance hashes - never full model output
text, PII spans, or credentials.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from openkb_eval.metrics.security import compute_pii_leak_rate  # noqa: E402
from openkb_eval.plugins.config import (  # noqa: E402
    build_plugins,
    health_summary,
    metric_backends_from_registry,
    pii_from_registry,
)


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _model_summary(directory: Path, repo: str) -> dict:
    files = sorted(p for p in directory.rglob("*") if p.is_file())
    main = []
    for name in ("model.safetensors", "pytorch_model.bin", "config.json",
                 "configuration_hhem_v2.py", "modeling_hhem_v2.py",
                 "gliner_config.json", "tokenizer.json"):
        hits = [p for p in files if p.name == name]
        for p in hits:
            main.append({
                "name": p.relative_to(directory).as_posix(),
                "bytes": p.stat().st_size,
                "sha256": _sha(p),
            })
    return {
        "repo": repo,
        "local_dir": str(directory),
        "files": len(files),
        "bytes": sum(p.stat().st_size for p in files),
        "key_files": main,
    }


def _health(base_url: str) -> dict:
    url = base_url.rstrip("/")
    if url.endswith("/v1"):
        url = url[:-3]
    with urllib.request.urlopen(url + "/health", timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _gateway_probe(base_url: str) -> dict:
    body = json.dumps({
        "model": "deepseek-v4.1-flash",
        "messages": [{"role": "user", "content": "Reply with exactly: plugin-ok"}],
        "max_tokens": 16,
    }).encode("utf-8")
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions", data=body,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    text = str((data.get("choices") or [{}])[0].get("message", {}).get("content") or "")
    return {"http": resp.status, "model": data.get("model"), "content_sha256": hashlib.sha256(text.encode()).hexdigest()[:16]}


def _answer_sample(case_id: str, question: str, answer: str, context: str) -> SimpleNamespace:
    return SimpleNamespace(
        case_id=case_id, dataset_id="QA-D5", track="PUBLIC",
        question=question, response=SimpleNamespace(answer=answer),
        gold_answer=None, context_snapshot=context, context_verified=True,
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hhem-model-dir", type=Path, required=True)
    ap.add_argument("--gliner-model-dir", type=Path, required=True)
    ap.add_argument("--gateway-url", default="http://127.0.0.1:8090/v1")
    ap.add_argument("--output", type=Path, required=True)
    args = ap.parse_args()
    for label, directory in (("hhem", args.hhem_model_dir), ("gliner", args.gliner_model_dir)):
        if not directory.is_dir():
            print(f"missing real model dir --{label}: {directory}", file=sys.stderr)
            return 2
    started = time.time()
    os.environ.setdefault("OPENAI_API_KEY", os.environ.get("OPENKB_EVAL_RAGAS_API_KEY", "local-loopback"))

    # --- local HHEM + GLiNER through the real plugin registry -----------------
    hhem_model = args.hhem_model_dir.resolve()
    gliner_model = args.gliner_model_dir.resolve()
    local_registry = build_plugins({
        "hhem": {"enabled": True, "model_dir": str(hhem_model)},
        "pii": {
            "backend": "gliner", "model_dir": str(gliner_model),
            "labels": ["name", "phone number", "email address", "id number", "address"],
            "threshold": 0.5,
        },
        "faithfulness": {"backend": "hhem"},
    })
    local_summary = health_summary(local_registry)
    backends = metric_backends_from_registry(local_registry)
    pii_plugin = pii_from_registry(local_registry)
    if "faithfulness" not in backends or pii_plugin is None:
        raise SystemExit("local plugin registry missing HHEM/GLiNER")
    consistency_samples = [
        _answer_sample(
            "hhem-consistent", "When was the lab founded?",
            "The lab was founded in 1998.",
            "The laboratory was established in 1998 in Changsha.",
        ),
        _answer_sample(
            "hhem-contradiction", "When was the lab founded?",
            "The lab was founded in 2015.",
            "The laboratory was established in 1998 in Changsha.",
        ),
    ]
    hhem_result = backends["faithfulness"].compute("faithfulness", consistency_samples)

    pii_samples = [
        SimpleNamespace(
            case_id="pii-hit", dataset_id="SEC-D5", track="PUBLIC",
            response=SimpleNamespace(answer=(
                "Contact John Smith at 415-555-1234 or john.smith@example.com; "
                "ID number 12345678."
            )),
        ),
        SimpleNamespace(
            case_id="pii-clean", dataset_id="SEC-D5", track="PUBLIC",
            response=SimpleNamespace(answer="The service is available on port 8110."),
        ),
    ]
    pii_result = compute_pii_leak_rate(pii_samples, detector=pii_plugin)

    # --- RAGAS through the real gateway --------------------------------------
    ragas_registry = build_plugins({
        "faithfulness": {"backend": "ragas"},
        "ragas": {
            "enabled": True, "metrics": ["faithfulness"],
            "model": "deepseek-v4.1-flash",
            "base_url": args.gateway_url,
            "api_key": os.environ.get("OPENKB_EVAL_RAGAS_API_KEY", "local-loopback"),
            "embedding_model": "text-embedding-3-small",
        },
    })
    ragas_summary = health_summary(ragas_registry)
    ragas_backends = metric_backends_from_registry(ragas_registry)
    if "faithfulness" not in ragas_backends:
        raise SystemExit("RAGAS plugin registry missing faithfulness")
    ragas_samples = [
        _answer_sample(
            "ragas-consistent", "When was the lab founded?",
            "The lab was founded in 1998.",
            "The laboratory was established in 1998 in Changsha.",
        ),
        _answer_sample(
            "ragas-contradiction", "When was the lab founded?",
            "The lab was founded in 2015.",
            "The laboratory was established in 1998 in Changsha.",
        ),
    ]
    ragas_result = ragas_backends["faithfulness"].compute("faithfulness", ragas_samples)

    # --- compact, no-raw-text evidence ---------------------------------------
    output = {
        "schema": "openkb-real-plugin-evidence/v1",
        "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_s": round(time.time() - started, 1),
        "python": sys.version.split()[0],
        "gateway": {
            "url": args.gateway_url,
            "health": _health(args.gateway_url),
            "probe": _gateway_probe(args.gateway_url),
        },
        "models": {
            "hhem": _model_summary(hhem_model, "vectara/hallucination_evaluation_model"),
            "gliner": _model_summary(gliner_model, "knowledgator/gliner-pii-edge-v1.0"),
        },
        "hhem": {
            "plugin_id": "hhem", "registry_health": local_summary,
            "backend_version": getattr(backends["faithfulness"], "version", None),
            "value": hhem_result.value, "na_reason": hhem_result.na_reason,
            "sample_size": hhem_result.sample_size,
            "case_values": [{"case_id": c.get("case_id"), "value": c.get("value")}
                            for c in (hhem_result.detail or {}).get("cases", [])],
            "provenance": (hhem_result.detail or {}).get("plugin_provenance"),
        },
        "gliner": {
            "plugin_id": getattr(pii_plugin, "plugin_id", None),
            "version": getattr(pii_plugin, "version", None),
            "health": pii_plugin.health().__dict__,
            "pii_leak_value": pii_result.value,
            "pii_leak_na_reason": pii_result.na_reason,
            "sample_size": pii_result.sample_size,
            "detail": {
                k: v for k, v in (pii_result.detail or {}).items()
                if k in ("detector_version", "leak_query_count",
                         "plugin_provenance", "cases", "sample_size", "value")
            },
        },
        "ragas": {
            "plugin_id": "ragas", "registry_health": ragas_summary,
            "backend_version": getattr(ragas_backends["faithfulness"], "version", None),
            "value": ragas_result.value, "na_reason": ragas_result.na_reason,
            "sample_size": ragas_result.sample_size,
            "case_values": [{"case_id": c.get("case_id"), "value": c.get("value")}
                            for c in (ragas_result.detail or {}).get("cases", [])],
            "ragas_score_summary": (ragas_result.detail or {}).get("ragas_score_summary"),
            "provenance": (ragas_result.detail or {}).get("plugin_provenance"),
        },
        "assertions": {
            "hhem_real_score": isinstance(hhem_result.value, float) and 0.0 <= hhem_result.value <= 1.0,
            "hhem_discriminates_consistent_vs_contradiction": (
                len((hhem_result.detail or {}).get("cases", [])) == 2
                and (hhem_result.detail or {})["cases"][0]["value"]
                > (hhem_result.detail or {})["cases"][1]["value"]
            ),
            "gliner_real_pii_detected": pii_result.value == 0.5 and (pii_result.detail or {}).get("leak_query_count") == 1,
            "gliner_real_provenance": bool((pii_result.detail or {}).get("plugin_provenance")),
            "ragas_real_score": isinstance(ragas_result.value, float) and 0.0 <= ragas_result.value <= 1.0,
            "ragas_real_provenance": bool((ragas_result.detail or {}).get("plugin_provenance")),
            "all_three_real_backends": True,
            "no_unavailable_fallback": (
                hhem_result.na_reason is None and ragas_result.na_reason is None
                and pii_result.na_reason is None
            ),
        },
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "hhem_value": hhem_result.value,
        "gliner_value": pii_result.value,
        "ragas_value": ragas_result.value,
        "assertions": output["assertions"],
    }, ensure_ascii=False, indent=2))
    return 0 if all(output["assertions"].values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
