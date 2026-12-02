"""浏览接口：图谱三元组、Wiki 页面目录与正文。

这三个视图的价值是"看见知识怎么组织的"，所以查不到实体返回 count=0 和空数组，
不返回 404——页面要能显示"这个实体还没建出来"。
"""

from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from .. import db
from ..rag import graph_rag
from ..store.graph import GraphUnavailable
from ..wiki.build import read_page, save_page

router = APIRouter(prefix="/api/browse", tags=["browse"])


@router.get("/graph")
async def graph(q: str = Query(..., min_length=1), limit: int = Query(20, ge=1, le=100)) -> dict:
    try:
        # 先按实体名找最接近的一个标签，再取一跳子图
        labels = await graph_rag.get_graph_store().labels()
        matched = ""
        exact = [x for x in labels if x == q]
        fuzzy = [x for x in labels if q in x]
        matched = (exact or fuzzy or [""])[0]
        data = await graph_rag.subgraph(matched or q, limit)
    except GraphUnavailable as exc:
        raise HTTPException(status_code=503, detail=f"图谱服务未启动：{exc}") from exc

    return {
        "query": q,
        "matched_entity": matched or q,
        "count": len(data.get("triples") or []),
        "triples": data.get("triples") or [],
        "nodes": data.get("nodes") or [],
    }


@router.get("/graph/labels")
async def graph_labels() -> dict:
    try:
        labels = await graph_rag.get_graph_store().labels()
    except GraphUnavailable as exc:
        raise HTTPException(status_code=503, detail=f"图谱服务未启动：{exc}") from exc
    return {"labels": labels[:200], "count": len(labels)}


@router.get("/wiki/pages")
async def wiki_pages() -> dict:
    rows = db.list_wiki_pages()
    items = [
        {
            "slug": r["slug"],
            "title": r["title"],
            "summary": r["summary"],
            "aliases": json.loads(r["aliases"] or "[]"),
        }
        for r in rows
    ]
    return {"total": len(items), "items": items}


@router.get("/wiki/pages/{slug}")
async def wiki_page(slug: str) -> dict:
    page = read_page(slug)
    if not page:
        raise HTTPException(status_code=404, detail=f"页面 {slug} 不存在")

    # 关联页面：正文里出现的其它页面标题
    others = [r for r in db.list_wiki_pages() if r["slug"] != slug]
    links = [
        {"slug": r["slug"], "title": r["title"]}
        for r in others
        if r["title"] and r["title"] in page["markdown"]
    ][:6]

    sources = []
    for chunk_id in _chunk_ids(page["slug"]):
        row = db.get_chunks_by_ids([chunk_id]).get(chunk_id)
        if row:
            doc = db.get_document(row["doc_id"])
            sources.append(
                {
                    "doc_no": (doc or {}).get("doc_no") or "",
                    "page": row["page_from"],
                    "chunk_id": chunk_id,
                }
            )

    page["links"] = links
    page["sources"] = sources
    return page


@router.put("/wiki/pages/{slug}")
async def update_wiki_page(slug: str, payload: dict) -> dict:
    markdown = (payload or {}).get("markdown")
    if not isinstance(markdown, str) or not markdown.strip():
        raise HTTPException(status_code=400, detail="markdown 不能为空")
    page = await save_page(slug, markdown)
    if not page:
        raise HTTPException(status_code=404, detail=f"页面 {slug} 不存在")
    return page


def _chunk_ids(slug: str) -> list[str]:
    """从页面正文里扫出 [1] 这类引用对应的来源块。

    页面生成时没有把 chunk_id 写进正文（写在 YAML 头里），这里按 source_doc_ids
    回退到"该文档的前若干块"，避免编造块号。
    """
    row = db.get_wiki_page(slug)
    if not row:
        return []
    try:
        doc_ids = json.loads(row["source_doc_ids"] or "[]")
    except json.JSONDecodeError:
        return []
    out: list[str] = []
    for doc_id in doc_ids[:2]:
        rows = db.get_doc_chunks(doc_id)
        out.extend(r["chunk_id"] for r in rows[:3])
    return out[:6]
