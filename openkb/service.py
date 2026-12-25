"""HTTP 接口（FastAPI）。

给外部评测系统调用；所有接口都是无状态的，一次请求一个知识库名。

    GET  /                         服务信息
    GET  /health                   健康检查
    GET  /kb                       知识库列表与规模
    GET  /kb/{name}                单个知识库元信息
    GET  /kb/{name}/chunks         浏览块（分页）
    GET  /kb/{name}/qa             评测题列表（含 gold_chunk_ids）
    POST /search                   只检索
    POST /answer                   检索 + 生成
    GET  /ui                       评测控制台（页面 + 只读产物接口 + 探针代理）
    *    /agent/v1/*               智能体接口（快照 / 感知事件 / 归因证据 / 提案 / 案例）
"""
from __future__ import annotations

import time
from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from . import __version__, agent_api, config, dashboard, generate, kbstore, probe, startup

app = FastAPI(
    title="OpenKB",
    version=__version__,
    description="一个可独立运行的知识库检索 / 问答服务，供知识库评测系统调用。",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

_STARTED = time.time()


@app.on_event("startup")
def _record_changelog_startup() -> None:
    """服务启动时把 config/embedding/dataset 变更事件落盘（只在"变了"时写）。"""
    startup.record_startup_events()

# /probe/v1 契约（OpenKB-Eval 探针协议）
probe.install_error_handlers(app)
app.include_router(probe.router)

# /ui 评测控制台：把已完成的后端能力（检索问答 / 探针 / 一致性 / 指标）显示出来
app.include_router(dashboard.router)

# /agent/v1 智能体接口：快照、感知事件、归因证据、提案与案例（评测侧契约）
app.include_router(agent_api.router)


@app.middleware("http")
async def _utf8_charset(request, call_next):
    """显式声明 charset=utf-8，避免旧客户端按 latin-1 解码中文。"""
    response = await call_next(request)
    ctype = response.headers.get("content-type", "")
    if ctype.startswith("application/json") and "charset" not in ctype:
        response.headers["content-type"] = "application/json; charset=utf-8"
    return response


class SearchRequest(BaseModel):
    kb: str = Field(..., description="知识库名，见 GET /kb")
    query: str = Field(..., min_length=1)
    top_k: int = Field(4, ge=1, le=50)
    retriever: Literal["dense", "bm25"] = "dense"


class AnswerRequest(SearchRequest):
    mode: Literal["extract", "llm"] = "extract"


def _kb(name: str) -> kbstore.KB:
    try:
        return kbstore.get_kb(name)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/")
def root() -> dict:
    return {
        "service": "OpenKB",
        "version": __version__,
        "kbs": kbstore.list_kbs(),
        "endpoints": ["/health", "/kb", "/kb/{name}", "/kb/{name}/chunks", "/kb/{name}/qa",
                      "POST /search", "POST /answer", "/probe/v1/*", "/ui"],
        "docs": "/docs",
        "console": "/ui",
    }


@app.get("/health")
def health() -> dict:
    return {"ok": True, "uptime_s": round(time.time() - _STARTED, 1),
            "loaded_kbs": sorted(kbstore._REGISTRY.keys()), "kbs_on_disk": kbstore.list_kbs()}


@app.get("/kb")
def list_kb() -> dict:
    out = []
    for name in kbstore.list_kbs():
        try:
            out.append(kbstore.get_kb(name).summary())
        except Exception as exc:  # noqa: BLE001
            out.append({"name": name, "error": str(exc)})
    return {"count": len(out), "kbs": out}


@app.get("/kb/{name}")
def kb_meta(name: str) -> dict:
    kb = _kb(name)
    return {"summary": kb.summary(), "meta": kb.meta}


@app.get("/kb/{name}/chunks")
def kb_chunks(name: str, offset: int = 0, limit: int = Query(20, ge=1, le=200)) -> dict:
    kb = _kb(name)
    sub = kb.chunks[offset:offset + limit]
    return {"total": len(kb.chunks), "offset": offset, "limit": limit, "chunks": sub}


@app.get("/kb/{name}/qa")
def kb_qa(name: str, offset: int = 0, limit: int = Query(20, ge=1, le=200)) -> dict:
    kb = _kb(name)
    sub = kb.qa[offset:offset + limit]
    return {"total": len(kb.qa), "offset": offset, "limit": limit, "qa": sub}


def _search(kb: kbstore.KB, req: SearchRequest) -> list[dict]:
    """检索，缺嵌入模型时把 500 换成**能看懂的 503**。

    dense 依赖 391 MB 的 bge 模型；在没有模型的部署环境里，原来会抛
    ``FileNotFoundError`` 变成 500 堆栈，调用方只看到"服务器错误"。
    这里显式告知"模型没部署、可改用 bm25"——能力缺失要说清楚，不能装作服务坏了。
    """
    try:
        return kbstore.search(kb, req.query, retriever=req.retriever, top_k=req.top_k)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"{exc}；本环境可改用 retriever=bm25（词法检索，不依赖嵌入模型）",
        ) from exc


@app.post("/search")
def search(req: SearchRequest) -> dict:
    kb = _kb(req.kb)
    t0 = time.time()
    hits = _search(kb, req)
    return {
        "kb": kb.name,
        "query": req.query,
        "retriever": req.retriever,
        "top_k": req.top_k,
        "n_hits": len(hits),
        "latency_s": round(time.time() - t0, 4),
        "hits": hits,
    }


@app.post("/answer")
def answer(req: AnswerRequest) -> dict:
    kb = _kb(req.kb)
    t0 = time.time()
    hits = _search(kb, req)
    t_retr = time.time() - t0
    acfg = config.load().get("answer") or {}
    try:
        if req.mode == "llm":
            out = generate.llm_answer(kb, req.query, hits)
        else:
            out = generate.extract(
                kb, req.query, hits,
                max_sentences=int(acfg.get("max_sentences", 3)),
                threshold=float(acfg.get("abstain_threshold", 0.0)),
            )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"生成失败：{exc}") from exc
    return {
        "kb": kb.name,
        "query": req.query,
        "retriever": req.retriever,
        "mode": out["method"],
        "answer": out["answer"],
        "abstained": out["abstained"],
        "citations": out.get("citations", []),
        "latency_retrieval_s": round(t_retr, 4),
        "latency_s": round(time.time() - t0, 4),
        "contexts": hits,
    }


def main() -> None:
    import uvicorn

    c = config.load()["server"]
    uvicorn.run(app, host=c["host"], port=int(c["port"]), log_level="info")


if __name__ == "__main__":
    main()
