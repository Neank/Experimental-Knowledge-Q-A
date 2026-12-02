"""问答接口：SSE 流式返回，事件顺序 route → guard → retrieval → rerank → delta* → done。

"查不到"是正常结果，走 reject + done（grounded=false），不报 error；
只有真出故障（服务没起、模型超时）才发 error。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import AsyncIterator

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from .. import clients
from ..config import settings
from ..rag import answer, guard, graph_rag, rerank, rewrite, vector_rag, wiki_rag
from ..store.graph import GraphUnavailable

router = APIRouter(prefix="/api", tags=["chat"])
log = logging.getLogger(__name__)

MODES = {"vector", "graph", "wiki"}


class ChatRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    mode: str = "vector"
    history: list[dict] | None = None
    doc_filter: list[str] | None = None
    top_k: int | None = None


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.post("/chat")
async def chat(req: ChatRequest) -> StreamingResponse:
    mode = (req.mode or "vector").lower()
    if mode not in MODES:
        raise HTTPException(status_code=400, detail=f"不认识的检索方式：{req.mode}，可选 vector / graph / wiki")

    return StreamingResponse(
        _stream(req, mode),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


async def _stream(req: ChatRequest, mode: str) -> AsyncIterator[str]:
    started = time.monotonic()
    question = req.question.strip()
    history = rewrite.normalize_history(req.history)
    search_query = rewrite.expand(question, history)

    yield _sse("route", {"mode": mode, "retriever": mode, "top_k": _top_k(mode, req.top_k),
                         "question": question, "search_query": search_query})

    # 1. 编号校验：不通过就一次检索都不发
    g = guard.check(question)
    if g.doc_nos:
        yield _sse("guard", {"doc_nos": g.doc_nos, "in_kb": g.in_kb,
                             "missing": g.missing, "nearest": [n["doc_no"] for n in g.nearest]})
    if not g.ok:
        yield _sse("reject", {"code": "DOC_NO_NOT_FOUND", "message": g.message(),
                              "nearest": [n["doc_no"] for n in g.nearest]})
        yield _sse("done", {"citations": [], "cost_ms": _ms(started), "grounded": False})
        return

    # 2. 检索
    t0 = time.monotonic()
    triples: list[dict] = []
    try:
        if mode == "vector":
            candidates = await vector_rag.retrieve(search_query, req.top_k, req.doc_filter)
        elif mode == "wiki":
            candidates = await wiki_rag.retrieve(search_query, req.top_k)
        else:
            candidates, trip = await graph_rag.retrieve(search_query, req.top_k)
            triples = [t.to_dict() for t in trip]
    except clients.ModelError as exc:
        yield _sse("error", {"code": exc.code, "message": f"检索阶段失败：{exc.message}"})
        yield _sse("done", {"citations": [], "cost_ms": _ms(started), "grounded": False})
        return
    except GraphUnavailable as exc:
        yield _sse("error", {"code": "GRAPH_UNAVAILABLE",
                             "message": f"图谱服务没起来（{settings.lightrag_api_url}），可以先切到向量或 Wiki 模式：{exc}"})
        yield _sse("done", {"citations": [], "cost_ms": _ms(started), "grounded": False})
        return

    cost = int((time.monotonic() - t0) * 1000)
    yield _sse("retrieval", {
        "retriever": mode,
        "hits": len(candidates),
        "cost_ms": cost,
        "preview": [c.preview() for c in candidates[:3]],
        "triples": triples,
    })

    if not candidates:
        yield _sse("reject", {"code": "NO_CANDIDATE",
                              "message": "没有召回到相关内容。知识库里可能没有这方面的材料，或换个说法试试",
                              "nearest": []})
        yield _sse("done", {"citations": [], "cost_ms": _ms(started), "grounded": False})
        return

    # 3. 统一重排
    picked, stats = await rerank.rerank_candidates(search_query, candidates)
    yield _sse("rerank", stats)

    if not picked:
        yield _sse("reject", {"code": "NO_CANDIDATE",
                              "message": "召回到的片段都和这个问题无关（都被相关性下限滤掉了）",
                              "nearest": []})
        yield _sse("done", {"citations": [], "cost_ms": _ms(started), "grounded": False})
        return

    # 4. 生成
    sent_any = False
    try:
        async for piece in answer.stream_answer(question, picked, history):
            sent_any = True
            yield _sse("delta", {"text": piece})
    except clients.ModelError as exc:
        yield _sse("error", {"code": exc.code,
                             "message": f"生成中断：{exc.message}" + ("（已生成的部分保留在页面上）" if sent_any else "")})
        yield _sse("done", {"citations": answer.citations(picked), "cost_ms": _ms(started),
                            "grounded": sent_any})
        return

    yield _sse("done", {
        "citations": answer.citations(picked),
        "cost_ms": _ms(started),
        "grounded": sent_any,
        "triples": triples[:12],
    })


def _top_k(mode: str, override: int | None) -> int:
    if override:
        return override
    return {"vector": settings.vector_top_k, "graph": settings.graph_top_k, "wiki": settings.wiki_top_pages}[mode]


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)
