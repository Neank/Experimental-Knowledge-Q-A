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

    citation_ids = page.get("citation_sources") or page.get("sources") or []
    source_rows = db.get_chunks_by_ids(citation_ids)
    citations = []
    for n, chunk_id in enumerate(citation_ids, 1):
        row = source_rows.get(chunk_id)
        if row:
            doc = db.get_document(row["doc_id"])
            citations.append(
                {
                    "n": n,
                    "doc_no": (doc or {}).get("doc_no") or "",
                    "page": row["page_from"],
                    "chunk_id": chunk_id,
                    "heading_path": row["heading_path"] or "",
                    "snippet": (row["text"] or "")[:800],
                }
            )

    page["links"] = links
    page["citations"] = citations
    page["sources"] = citations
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
