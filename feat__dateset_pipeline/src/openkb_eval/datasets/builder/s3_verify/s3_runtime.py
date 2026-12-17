"""Read an explicitly selected S2 model profile without credential fallback."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping

from .s3_models import S3Config


def model_runtime(
    config: S3Config, env: Mapping[str, str] | None = None
) -> tuple[S3Config, str, str, float]:
    """Return runtime secrets separately; never serialize the environment."""
    values = os.environ if env is None else env
    profile = values.get("OPENKB_S2_LLM_PROFILE")
    if profile is None:
        return config, values["S3_BASE_URL"], values["S3_API_KEY"], 60.0
    if not re.fullmatch(r"[A-Za-z0-9_]+", profile):
        raise ValueError("MODEL_PROFILE_INVALID")
    prefix = f"OPENKB_S2_LLM__{profile}__"

    def required(name: str) -> str:
        value = values.get(prefix + name, "").strip()
        if not value or "<" in value or ">" in value:
            raise ValueError("MODEL_PROFILE_INCOMPLETE")
        return value

    base_url, key = required("BASE_URL"), required("API_KEY")
    model = required("MODEL")
    timeout = float(values.get(prefix + "TIMEOUT_SECONDS", "120"))
    if not 0 < timeout <= 3600:
        raise ValueError("MODEL_TIMEOUT_INVALID")
    changes: dict[str, object] = {
        "verification_model": model,
        "verification_revision": values.get(prefix + "MODEL_VERSION") or None,
    }
    output = values.get(prefix + "REQUEST_MAX_TOKENS")
    if output is not None:
        limit = int(output)
        maximum = int(required("MAX_OUTPUT_TOKENS"))
        if not 0 < limit <= maximum:
            raise ValueError("MODEL_OUTPUT_LIMIT_INVALID")
        changes.update(request_max_tokens=limit, output_limit_param=required("OUTPUT_LIMIT_PARAM"))
    # Character ratios and margins are estimates, never certified token ceilings.
    updated = S3Config.model_validate({**config.model_dump(), **changes})
    return updated, base_url, key, timeout
