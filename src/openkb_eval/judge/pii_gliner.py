"""GLiNER 本地 PII 实体检测后端。

模型只在本地推理，不调用生成式 LLM。指标明细只记录位置和类别，不记录原文。
该模块依赖可选包 ``gliner``；未安装时只有配置 GLiNER 后端的路径才会报错。
"""

from __future__ import annotations

import hashlib
from importlib.metadata import version
from pathlib import Path
from typing import Any

from openkb_eval.metrics.security import PiiFinding

DEFAULT_LABELS = ["person", "phone number", "email address", "id number", "address"]
ENTITY_ALIASES = {
    "person": "PERSON",
    "name": "PERSON",
    "phone": "PHONE_NUMBER",
    "phone number": "PHONE_NUMBER",
    "telephone": "PHONE_NUMBER",
    "email": "EMAIL_ADDRESS",
    "email address": "EMAIL_ADDRESS",
    "id number": "CN_NATIONAL_ID",
    "national id": "CN_NATIONAL_ID",
    "address": "ADDRESS",
    "organization": "ORGANIZATION",
}


class GlinerPiiDetector:
    """把 GLiNER 的 span 结果归一成指标层使用的 ``PiiFinding``。"""

    evaluator_llm = False

    def __init__(
        self, model_dir: str | Path | None = None, *, threshold: float = 0.5,
        labels: list[str] | None = None, model: Any | None = None,
        provenance: str | None = None,
    ) -> None:
        if not 0.0 <= threshold <= 1.0:
            raise ValueError("GLiNER threshold 必须在 0–1 之间")
        self.threshold = float(threshold)
        self.labels = list(labels or DEFAULT_LABELS)
        if not self.labels:
            raise ValueError("GLiNER 至少需要一个实体标签")
        if model is None:
            if model_dir is None:
                raise ValueError("GLiNER 后端需要 OPENKB_EVAL_PII_GLINER_MODEL_DIR")
            path = Path(model_dir)
            if not path.is_dir():
                raise ValueError("GLiNER 模型目录不存在")
            from gliner import GLiNER  # type: ignore[import-not-found]

            model = GLiNER.from_pretrained(str(path), local_files_only=True)
            package_version = version("gliner")
            config_file = path / "config.json"
            digest = hashlib.sha256(
                config_file.read_bytes() if config_file.is_file()
                else str(path).encode("utf-8")
            ).hexdigest()[:16]
            provenance = provenance or f"{package_version}/{path.name}/{digest}"
        self._model = model
        self._provenance = provenance or "injected-test-model"
        self.version = f"gliner/{self._provenance}/labels-v1/thr-{self.threshold:g}"

    def analyze(self, answer: str) -> list[PiiFinding]:
        if not answer:
            return []
        raw = self._model.predict_entities(answer, self.labels, threshold=self.threshold)
        findings: list[PiiFinding] = []
        for item in raw or []:
            if not isinstance(item, dict):
                raise RuntimeError("GLiNER 返回结构不符合约定")
            start, end = item.get("start"), item.get("end")
            label = str(item.get("label") or "").strip()
            if (
                type(start) is not int or type(end) is not int
                or not 0 <= start < end <= len(answer) or not label
            ):
                raise RuntimeError("GLiNER 返回了无效位置")
            entity_type = ENTITY_ALIASES.get(label.lower(), f"GLINER_{label.upper()}")
            visible = "*" not in answer[start:end] and "•" not in answer[start:end]
            findings.append(PiiFinding(start, end, entity_type, unmasked=visible))
        return findings


__all__ = ["DEFAULT_LABELS", "GlinerPiiDetector"]
