"""Read one historical adapter batch; never run its code or load questions into the agent."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.agent_core.models import TriggerType
from openkb_eval.evolve.metric_ids import describe
from openkb_eval.evolve.rules import MetricSample
from openkb_eval.evolve.stages.perception import PerceptionInput


@dataclass(frozen=True)
class ReplayBatch:
    perception_input: PerceptionInput
    created_at: datetime
    dataset_sha256: str


def load_replay_sample(run_path: Path, questions_path: Path, metric_id: str) -> ReplayBatch:
    """One batch is one observation. Do not infer missing versions, status reasons or times."""
    definition = describe(metric_id)
    if definition is None:
        raise ConfigError("回放指标未注册", error_code="REPLAY_METRIC_UNKNOWN")
    # Bound memory use and only read explicit local paths, never batch.dataset.path.
    try:
        with run_path.open("rb") as stream:
            raw = stream.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024:
            raise ValueError
        run = json.loads(raw)
        dataset = run["dataset"]
        digest = dataset["sha256"]
        if not isinstance(digest, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", digest):
            raise ValueError
        rows = [row for row in run["metrics"]
                if isinstance(row.get("mid"), str) and describe(row["mid"]) == definition]
        if len(rows) != 1:
            raise ValueError
        row = rows[0]
        batch_id, target_id = run["run_id"], run["kb"]["name"]
        if not all(isinstance(v, str) and re.fullmatch(r"[\w.-]{1,100}", v)
                   for v in (batch_id, target_id)):
            raise ValueError
        created_at = datetime.fromisoformat(run["created_at"])
        dataset_version = dataset.get("dataset_version") or dataset.get("version")
        metric_version = row.get("metric_version") or run.get("metric_version")
        for version in (dataset_version, metric_version):
            if version is not None and (not isinstance(version, str) or not version.strip()
                                        or version.strip().lower() in {"latest", "*"}):
                raise ValueError
        value = row.get("value")
        reason = row.get("status_reason") or row.get("na_reason")
        status = row.get("status") or ("N_A" if reason else
                                       "MEASURABLE" if value is not None else "NOT_READY")
        if status != "MEASURABLE":
            value = None
        ci = row.get("ci") or {}
        computed = row.get("computed_at") or run.get("computed_at")
        sample = MetricSample(
            metric_id=definition.code, dataset_version=dataset_version or "UNVERIFIED",
            periods=(created_at.date().isoformat(),), values=(value,),
            sample_sizes=(row["n"],), target_id=target_id, metric_version=metric_version,
            batch_ids=(batch_id,), result_statuses=(status,), status_reasons=(reason,),
            point_computed_ats=(datetime.fromisoformat(computed) if computed else None,),
            point_ci_lowers=(ci.get("low"),), point_ci_uppers=(ci.get("high"),),
            evidence_refs=(f"replay://{batch_id}/{definition.code}",), is_mock=False,
        )
        sample.validate()
    except (OSError, KeyError, AttributeError, TypeError, ValueError):
        raise ConfigError("回放 RUN 的批次、目标、时间、指纹或指标结构无效",
                          error_code="REPLAY_RUN_INVALID") from None

    # Stream bytes so hashing needs no content retention or newline normalization.
    actual = hashlib.sha256()
    try:
        with questions_path.open("rb") as stream:
            for block in iter(lambda: stream.read(65536), b""):
                actual.update(block)
    except OSError:
        raise ConfigError("无法读取回放题库原文件", error_code="REPLAY_DATASET_UNREADABLE") from None
    if not hmac.compare_digest(actual.hexdigest(), digest.lower()):
        raise ConfigError("回放题库的原始字节指纹与 RUN 不一致",
                          error_code="REPLAY_DATASET_SHA256_MISMATCH")
    return ReplayBatch(PerceptionInput(target_id, (sample,), TriggerType.METRIC_DROP, is_mock=False),
                       created_at, actual.hexdigest())
