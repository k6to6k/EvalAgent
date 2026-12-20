"""本地 Dataset 目录服务：按已确认的 /api/v1/datasets/catalog 契约返回检索三卷。

为什么需要它：数据集组分支的 web_admin 目前只登记了 QA-D1(hnu-v1)，且采样约束只有
random / stratified_by_difficulty，无法覆盖本轮 wiki_zh 的 QA-D1/D2/D3 全量联调。本服务只做
目录读取的物理载体，字段与返回包络严格按 Agent 侧契约；它不是数据集组的正式服务，
登记进正式服务后把 services.dataset.base_url 换过去即可，Agent 侧无需改代码。

启动：
    python data/wiki_e2e/catalog_service.py --port 8790
"""

from __future__ import annotations

import argparse
import json
import uuid

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse

ITEMS = [
    {
        "dataset_id": "QA-D1",
        "version": "wiki-v1",
        "name": "wiki_zh 同域检索集",
        "track": "PRIVATE",
        "group": "retrieval_qa",
        "version_locked": False,
        "case_schema_ref": "openkb-eval/case/retrieval-qa@1",
        "case_schema_provisioned": False,
        "case_schema_fields": [
            "question", "paraphrases", "difficulty", "scenario", "answerable", "gold",
        ],
        "sampling_constraints": {
            "max_sample_size": 200,
            "strategies": ["all", "first", "random"],
            "require_role": "operator",
        },
        "access_boundary": {
            "gold_visible_to": ["admin", "operator"],
            "raw_sample_channel": "execution-chain-only",
        },
        "case_count": 192,
    },
    {
        "dataset_id": "QA-D2",
        "version": "wiki-v1",
        "name": "wiki_zh 跨域检索集",
        "track": "PRIVATE",
        "group": "retrieval_qa",
        "version_locked": False,
        "case_schema_ref": "openkb-eval/case/retrieval-qa@1",
        "case_schema_provisioned": False,
        "case_schema_fields": [
            "question", "paraphrases", "difficulty", "scenario", "answerable", "gold",
        ],
        "sampling_constraints": {
            "max_sample_size": 100,
            "strategies": ["all", "first", "random"],
            "require_role": "operator",
        },
        "access_boundary": {
            "gold_visible_to": ["admin", "operator"],
            "raw_sample_channel": "execution-chain-only",
        },
        "case_count": 40,
    },
    {
        "dataset_id": "QA-D3",
        "version": "wiki-v1",
        "name": "wiki_zh 多跳检索集",
        "track": "PRIVATE",
        "group": "retrieval_qa",
        "version_locked": False,
        "case_schema_ref": "openkb-eval/case/retrieval-qa@1",
        "case_schema_provisioned": False,
        "case_schema_fields": [
            "question", "paraphrases", "difficulty", "scenario", "answerable", "gold",
        ],
        "sampling_constraints": {
            "max_sample_size": 100,
            "strategies": ["all", "first", "random"],
            "require_role": "operator",
        },
        "access_boundary": {
            "gold_visible_to": ["admin", "operator"],
            "raw_sample_channel": "execution-chain-only",
        },
        "case_count": 21,
    }
]

app = FastAPI(title="OpenKB-Eval Dataset Catalog (local contract stand-in)")


@app.get("/api/v1/datasets/catalog")
def catalog(group: str | None = Query(default=None),
            track: str | None = Query(default=None)) -> JSONResponse:
    items = [
        item for item in ITEMS
        if (group is None or item["group"] == group)
        and (track is None or item["track"] == track)
    ]
    return JSONResponse(
        {
            "code": 0,
            "message": "ok",
            "data": {"items": items},
            "request_id": "req_" + uuid.uuid4().hex,
        }
    )


@app.get("/healthz")
def healthz() -> JSONResponse:
    return JSONResponse({"code": 0, "message": "ok", "data": {"status": "up"},
                         "request_id": ""})


def main() -> int:
    parser = argparse.ArgumentParser(description="本地 Dataset 目录服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8790)
    args = parser.parse_args()
    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
