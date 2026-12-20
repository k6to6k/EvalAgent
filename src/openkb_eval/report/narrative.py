"""摘要只接收汇总数字，不接触题面、客户信息或原始证据。"""

import json
import re
from decimal import Decimal
from typing import Any

NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?(?:%|％|pp)?")


def facts(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        dict(
            metric_id=r["metric_id"],
            status=r.get("status"),
            value=r.get("value"),
            unit=r.get("unit"),
            count=r["sample"]["valid_count"],
            delta_pp=(r.get("comparison") or {}).get("delta_pp"),
            interval=r.get("confidence_interval"),
            target=(r.get("target") or {}).get("value"),
        )
        for r in rows
    ]


def supported(text: str, data: list[dict[str, Any]]) -> bool:
    allowed: set[tuple[Decimal, str]] = set()
    for r in data:
        text = text.replace(r["metric_id"], "")
        values = [
            r["value"],
            r["target"],
            (r["interval"] or {}).get("lower"),
            (r["interval"] or {}).get("upper"),
        ]
        for v in values:
            if v is not None:
                allowed.add((Decimal(str(v)), ""))
                if r["unit"] == "ratio":
                    allowed.add((Decimal(str(v)) * 100, "%"))
        allowed.add((Decimal(str(r["count"])), ""))
        if r["delta_pp"] is not None:
            allowed.add((Decimal(str(r["delta_pp"])), "pp"))
    for token in NUMBER.findall(text.replace("个百分点", "pp").replace("％", "%")):
        suffix = "%" if token.endswith("%") else "pp" if token.endswith("pp") else ""
        if (Decimal(token.removesuffix(suffix)), suffix) not in allowed:
            return False
    return True


def summarize(client: Any, data: list[dict[str, Any]]) -> dict[str, Any]:
    for attempt in range(1, 4):
        try:
            text, model = client.complete(
                system="仅根据所给汇总写一段中文解读，不编造数字、原因或建议收益，不使用列表编号。",
                user=json.dumps(data, ensure_ascii=False),
            )
            if text.strip() and supported(text, data):
                return dict(status="generated", text=text, model=model, attempts=attempt)
        except (ValueError, OSError, ArithmeticError):
            continue
    return dict(status="failed", text=None, reason="LLM 摘要生成失败", attempts=3)
