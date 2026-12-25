"""Dataset #40 目录适配器：物理 version 转 Agent 的 dataset_version。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NoReturn, Protocol
from uuid import uuid4

from pydantic import ValidationError

from openkb_eval.agent_core.errors import ToolCallFailed, ToolCallRejected
from openkb_eval.agent_core.models import ToolLayer, ToolSideEffect, ToolSpec
from openkb_eval.agent_core.registry import validate_params
from openkb_eval.agent_core.tool_result import ToolOutput
from openkb_eval.evolve.context import utcnow
from openkb_eval.evolve.dataset_catalog import DatasetCatalogItem, DatasetCatalogSnapshot


CATALOG_PATH = "/api/v1/datasets/catalog"
_ITEM_FIELDS = (
    "dataset_id", "name", "track", "group", "version_locked",
    "case_schema_ref", "case_schema_provisioned", "case_schema_fields",
    "sampling_constraints", "access_boundary", "case_count",
)
_ERROR_MESSAGES = {
    1002: "Dataset 目录请求参数非法",
    1004: "Dataset 目录访问被拒绝",
    2001: "Dataset 资源不存在，需刷新目录后重新核对引用",
    5000: "Dataset 服务内部错误",
}


class DatasetResponseDecodeError(ValueError):
    """[ENG] HTTP 返回无法解码为 Dataset JSON 对象。"""

    def __init__(self, http_status: int) -> None:
        super().__init__("Dataset 响应不是 JSON 对象")
        self.http_status = http_status


class DatasetCatalogTransport(Protocol):
    """[ENG] 单次 GET 传输契约；实际 HTTP/SDK 和认证由提供方注入。"""

    def get(
        self, path: str, *, params: dict[str, str], headers: dict[str, str],
        timeout_ms: int,
    ) -> tuple[int, Mapping[str, Any]]:
        ...


class DatasetCatalogTool:
    """正式逻辑名 dataset.list；只读取目录，不暴露题目和金标。"""

    def __init__(
        self, transport: DatasetCatalogTransport, *, timeout_ms: int,
        is_mock: bool = False,
    ) -> None:
        if timeout_ms <= 0:
            raise ValueError("Dataset 目录传输时限必须为正数")
        self.transport = transport
        self.is_mock = is_mock
        self.spec = ToolSpec(
            name="dataset.list", layer=ToolLayer.DATASET,
            params_schema={
                "type": "object", "additionalProperties": False,
                "properties": {
                    "group": {"type": "string", "enum": ["retrieval_qa", "security", "quality"]},
                    "track": {"type": "string", "enum": ["PUBLIC", "PRIVATE"]},
                },
            },
            returns_schema={"type": "object"},
            side_effects=ToolSideEffect.READ_ONLY, idempotent=True,
            timeout_ms=timeout_ms,
            error_semantics=["1002", "1004", "2001", "5000"],
        )

    def invoke(self, params: dict[str, Any]) -> ToolOutput:
        validation = validate_params(self.spec, params)
        if not validation.ok:
            raise ToolCallRejected(
                "Dataset 目录参数不符合契约", error_code="INVALID_PARAMS",
                detail={"tool": self.spec.name, "errors": validation.errors},
            )
        request_id = str(uuid4())
        try:
            status, body = self.transport.get(
                CATALOG_PATH, params=dict(params),
                headers={"X-Role": "agent", "X-Request-Id": request_id},
                timeout_ms=self.spec.timeout_ms,
            )
        except DatasetResponseDecodeError as exc:
            raise ToolCallFailed(
                "Dataset 目录响应不是有效 JSON 对象",
                error_code="DATASET_RESPONSE_INVALID",
                detail={"request_id": request_id, "http_status": exc.http_status,
                        "retryable": False, "is_mock": self.is_mock},
            ) from exc
        except TimeoutError as exc:
            raise ToolCallFailed(
                "Dataset 目录调用超时", error_code="DATASET_TIMEOUT",
                detail={"request_id": request_id, "retryable": False,
                        "is_mock": self.is_mock},
            ) from exc
        except Exception as exc:
            raise ToolCallFailed(
                "Dataset 目录传输失败", error_code="DATASET_TRANSPORT_FAILED",
                detail={"request_id": request_id, "source_error_type": type(exc).__name__,
                        "retryable": False, "is_mock": self.is_mock},
            ) from exc

        if not isinstance(body, Mapping) or type(body.get("code")) is not int:
            self._invalid_response(request_id, status)
        code = body["code"]
        response_id = body.get("request_id")
        if not isinstance(response_id, str) or not response_id.strip():
            self._invalid_response(request_id, status)
        if code != 0:
            raise ToolCallFailed(
                _ERROR_MESSAGES.get(code, "Dataset 目录调用失败"),
                error_code=str(code),
                detail={"request_id": response_id, "http_status": status,
                        "retryable": False, "is_mock": self.is_mock},
            )
        if status != 200:
            self._invalid_response(request_id, status)
        data = body.get("data")
        if not isinstance(data, Mapping) or not isinstance(data.get("items"), list):
            self._invalid_response(request_id, status)
        try:
            items = tuple(self._parse_item(raw) for raw in data["items"])
            snapshot = DatasetCatalogSnapshot(
                request_id=response_id, fetched_at=utcnow(), items=items,
            )
        except (ValidationError, ValueError, TypeError) as exc:
            raise ToolCallFailed(
                "Dataset 目录响应不符合已确认字段契约",
                error_code="DATASET_RESPONSE_INVALID",
                detail={"request_id": response_id, "http_status": status, "retryable": False,
                        "is_mock": self.is_mock},
            ) from exc
        return ToolOutput(
            ok=True, payload=snapshot.model_dump(mode="json"),
            summary=f"Dataset 目录返回 {len(items)} 个当前版本",
            is_mock=self.is_mock,
        )

    @staticmethod
    def _parse_item(raw: Any) -> DatasetCatalogItem:
        if not isinstance(raw, Mapping):
            raise ValueError("目录项不是对象")
        # [ENG] 白名单提取；未来新增物理字段不会自动进入 Planner 或日志。
        fields = {name: raw.get(name) for name in _ITEM_FIELDS}
        fields["dataset_version"] = raw.get("version")
        return DatasetCatalogItem.model_validate(fields)

    def _invalid_response(self, request_id: str, http_status: int) -> NoReturn:
        raise ToolCallFailed(
            "Dataset 目录响应包络不符合契约",
            error_code="DATASET_RESPONSE_INVALID",
            detail={"request_id": request_id, "http_status": http_status, "retryable": False,
                    "is_mock": self.is_mock},
        )


__all__ = [
    "CATALOG_PATH", "DatasetCatalogTool", "DatasetCatalogTransport",
    "DatasetResponseDecodeError",
]
