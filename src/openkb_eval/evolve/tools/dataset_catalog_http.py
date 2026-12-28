"""[ENG] Dataset #40 的可配置单次 HTTP GET 传输。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx

from openkb_eval.evolve.tools.dataset_catalog import DatasetResponseDecodeError


_RESERVED_HEADERS = frozenset({"x-role", "x-request-id", "x-workspace-id"})


class HttpxDatasetCatalogTransport:
    """base_url 为服务挂载点，目录路径由 DatasetCatalogTool 提供。"""

    def __init__(
        self,
        base_url: str,
        *,
        workspace_id: str | None = None,
        default_headers: Mapping[str, str] | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError("Dataset base_url 不能为空")
        url = httpx.URL(base_url.strip())
        if (url.scheme not in ("http", "https") or not url.host
                or url.query or url.fragment or url.username or url.password):
            raise ValueError("Dataset base_url 必须是无凭据、查询与片段的 HTTP(S) 服务入口")
        if workspace_id is not None and (
            not isinstance(workspace_id, str) or not workspace_id.strip()
        ):
            raise ValueError("Dataset workspace_id 必须是非空字符串")
        if any(name.lower() in _RESERVED_HEADERS for name in (default_headers or {})):
            raise ValueError("Dataset 保留请求头由目录工具或 workspace_id 配置提供")

        self._base_url = str(url).rstrip("/")
        self._workspace_id = workspace_id.strip() if workspace_id is not None else None
        self._http = httpx.Client(
            headers=default_headers, transport=transport,
            follow_redirects=False, trust_env=False,
        )

    def get(
        self, path: str, *, params: dict[str, str], headers: dict[str, str],
        timeout_ms: int,
    ) -> tuple[int, Mapping[str, Any]]:
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("Dataset 请求路径必须是单斜杠开头的相对服务路径")
        if timeout_ms <= 0:
            raise ValueError("Dataset HTTP 超时必须为正数")
        request_headers = dict(headers)
        if self._workspace_id is not None:
            request_headers["X-Workspace-Id"] = self._workspace_id

        try:
            response = self._http.get(
                self._base_url + path, params=params, headers=request_headers,
                timeout=timeout_ms / 1000, follow_redirects=False,
            )
        except httpx.TimeoutException as exc:
            raise TimeoutError("Dataset HTTP 请求超时") from exc

        # 4xx/5xx 的 Dataset 业务码仍由 DatasetCatalogTool 按工具层解释。
        try:
            body = response.json()
        except (ValueError, UnicodeError) as exc:
            raise DatasetResponseDecodeError(response.status_code) from exc
        if not isinstance(body, Mapping):
            raise DatasetResponseDecodeError(response.status_code)
        return response.status_code, body

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> HttpxDatasetCatalogTransport:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


__all__ = ["HttpxDatasetCatalogTransport"]
