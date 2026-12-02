"""系统状态：页面顶部五个灯与问答按钮的可用性全靠它。

模型探测要花钱（真的会调一次），所以缓存 60 秒；两个服务只是 HTTP ping，
每次都可以实查。任何一个服务不通都不改变整体 status——已有知识库还能用，
不该因为一个可选服务没起就把整页标红。
"""

from __future__ import annotations

import asyncio
import time

from fastapi import APIRouter

from .. import clients, db
from ..config import settings
from ..ingest import mineru_client
from ..store.graph import get_graph_store
from ..store.vector import chunk_store

router = APIRouter(prefix="/api/system", tags=["system"])

_model_cache: dict = {"at": 0.0, "data": None}
MODEL_TTL = 60.0


async def _models(force: bool = False) -> dict:
    now = time.time()
    if not force and _model_cache["data"] and now - _model_cache["at"] < MODEL_TTL:
        return _model_cache["data"]
    missing = settings.missing_required()
    if missing:
        data = {m: {"ok": False, "error": f"缺少配置：{m}"} for m in missing}
        _model_cache.update(at=now, data=data)
        return data
    llm, emb, rr = await asyncio.gather(
        clients.probe_llm(), clients.probe_embedding(), clients.probe_rerank()
    )
    data = {"llm": llm, "embedding": emb, "rerank": rr}
    _model_cache.update(at=now, data=data)
    return data


async def snapshot(force_models: bool = False) -> dict:
    docs = db.count_documents()
    models = await _models(force_models)
    mineru = await mineru_client.health()
    try:
        lightrag = await get_graph_store().health()
    except Exception as exc:  # noqa: BLE001
        lightrag = {"ok": False, "url": settings.lightrag_api_url, "error": str(exc)}

    degraded = any(not m.get("ok") for m in models.values())
    return {
        "status": "degraded" if degraded else "ok",
        "docs": docs,
        "chunks": chunk_store.count(),
        "chunks_db": db.count_chunks(),
        "wiki_pages": db.count_wiki_pages(),
        "services": {"mineru": mineru, "lightrag": lightrag},
        "models": models,
        "config": {
            "vector_top_k": settings.vector_top_k,
            "graph_top_k": settings.graph_top_k,
            "wiki_top_pages": settings.wiki_top_pages,
            "rerank_top_n": settings.rerank_top_n,
            "rerank_min_score": settings.rerank_min_score,
            "emb_dim": settings.emb_dim,
            "graph_backend": settings.graph_backend,
        },
    }


@router.get("/health")
async def health() -> dict:
    return await snapshot()


@router.get("/health/deep")
async def health_deep() -> dict:
    """排查用：不吃缓存，现调一次三个模型。"""
    return await snapshot(force_models=True)
