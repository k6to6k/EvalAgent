"""按受信任资源登记选取单一白盒适配器。仅供行动取证，不进入计分。"""

from __future__ import annotations

from datetime import datetime

from openkb_eval.engine.resources import ResourceCatalog
from openkb_eval.probes.capability import parse_capability
from openkb_eval.probes.sdk_client import AdapterProbeClient
from openkb_eval.probes.types import AuditReport, AuditScope
from openkb_eval.probes.validation import parse_envelope


def changes(
    catalog: ResourceCatalog, system: str, adapter_id: str, since: datetime, until: datetime
) -> list[dict[str, str]]:
    resource = catalog.adapters.get(adapter_id)
    if not resource or resource.tested_system != system:
        raise ValueError("系统与适配器不匹配")
    if not since.tzinfo or not until.tzinfo or since >= until:
        raise ValueError("时间窗无效")
    client = AdapterProbeClient(resource.client_factory())
    cap = parse_capability(client.capability)
    if client.mode != "whitebox" or client.mode not in cap.modes or "audit" not in cap.probes:
        raise ValueError("需要白盒审计能力")
    response = parse_envelope(
        "audit", client.audit_envelope(scopes=[AuditScope.changelog], since=since)
    )
    data = response.result
    if (
        not response.probe_version
        or response.probe_version.split(".")[0] != cap.probe_version.split(".")[0]
        or not isinstance(data, AuditReport)
        or data.changelog is None
    ):
        raise ValueError("变更记录不可用")
    output = []
    for item in data.changelog:
        if not isinstance(item, dict) or any(
            not isinstance(item.get(k), str) or not item[k].strip() for k in ("op", "at", "doc_id")
        ):
            raise ValueError("变更记录缺操作、时间或文档编号")
        when = datetime.fromisoformat(item["at"].replace("Z", "+00:00"))
        if not when.tzinfo:
            raise ValueError("变更时间缺少时区")
        if since < when <= until:
            output.append(dict(op=item["op"], doc_id=item["doc_id"], at=item["at"]))
    return output
