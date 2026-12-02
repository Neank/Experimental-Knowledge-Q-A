"""图谱检索：调 LightRAG 的 /query/data，把实体关系与原文片段变成统一候选。

页码靠入库时插在块首的 [[p14]] 标记还原：LightRAG 自己怎么重切都无所谓，
标记跟着文本走。还原不到时退到"文档 + 页码"，绝不拿顺序号猜块号。
"""

from __future__ import annotations

import logging
import os

from .. import db
from ..config import settings
from ..ingest.chunk import parse_markers, strip_markers
from ..store.graph import GraphUnavailable, get_graph_store
from .types import Candidate, Triple

log = logging.getLogger(__name__)

MAX_CANDIDATES = 24


def _doc_index() -> dict[str, dict]:
    out: dict[str, dict] = {}
    for row in db.all_doc_nos():
        if row.get("doc_no"):
            out[row["doc_no"].upper()] = row
    for doc in db.list_documents(limit=500):
        out.setdefault(os.path.splitext(doc["file_name"])[0].upper(), {"doc_id": doc["doc_id"], "doc_no": doc["doc_no"]})
    return out


def _match_our_chunk(doc_id: str, page_from: int, page_to: int, content: str) -> dict | None:
    """在自家 chunks 表里找出这段原文对应的块，拿到我们的 chunk_id。"""
    if not doc_id:
        return None
    rows = db.get_doc_chunks(doc_id)
    head = strip_markers(content)[:24]
    best: tuple[int, dict] | None = None
    for row in rows:
        if row["page_from"] > page_to or row["page_to"] < page_from:
            continue
        overlap = 0
        for n in (24, 16, 10):
            if head[:n] and head[:n] in row["text"]:
                overlap = n
                break
        if overlap and (best is None or overlap > best[0]):
            best = (overlap, row)
    return best[1] if best else None


async def retrieve(question: str, top_k: int | None = None) -> tuple[list[Candidate], list[Triple]]:
    store = get_graph_store()
    data = await store.query(question, settings.lightrag_query_mode, top_k or settings.graph_top_k)

    index = _doc_index()
    candidates: list[Candidate] = []
    triples: list[Triple] = []
    seen: set[str] = set()

    for chunk in (data.get("chunks") or [])[:MAX_CANDIDATES]:
        content = chunk.get("content") or ""
        rng = parse_markers(content)
        source = os.path.basename(str(chunk.get("file_path") or ""))
        doc_no = os.path.splitext(source)[0]
        row = index.get(doc_no.upper())
        doc_id = (row or {}).get("doc_id", "")
        page_from, page_to = rng if rng else (0, 0)
        ours = _match_our_chunk(doc_id, page_from, page_to, content) if rng else None

        if ours:
            cid = ours["chunk_id"]
            text = ours["text"]
            page_from, page_to = ours["page_from"], ours["page_to"]
        else:
            cid = str(chunk.get("chunk_id") or f"{doc_id}#graph-{len(candidates)}")
            text = strip_markers(content)
        if cid in seen or not text:
            continue
        seen.add(cid)
        candidates.append(
            Candidate(
                chunk_id=cid,
                text=text,
                doc_id=doc_id,
                doc_no=(row or {}).get("doc_no") or doc_no,
                page_from=page_from,
                page_to=page_to,
                heading_path="",
                source="graph",
            )
        )

    # 实体与关系拼成"结构化描述"候选：让大模型看见图里连了什么，而不只是原文
    for ent in (data.get("entities") or [])[:8]:
        name = ent.get("entity_name") or ""
        desc = strip_markers(ent.get("description") or "")
        if not name or not desc:
            continue
        rng = parse_markers(ent.get("description") or "")
        doc_no = os.path.splitext(os.path.basename(str(ent.get("file_path") or "")))[0]
        row = index.get(doc_no.upper())
        candidates.append(
            Candidate(
                chunk_id=f"entity:{name}",
                text=f"【实体】{name}（{ent.get('entity_type') or '概念'}）：{desc}",
                doc_id=(row or {}).get("doc_id", ""),
                doc_no=(row or {}).get("doc_no") or doc_no,
                page_from=rng[0] if rng else 0,
                page_to=rng[1] if rng else 0,
                source="graph",
                note="实体描述",
            )
        )

    for rel in (data.get("relationships") or data.get("relations") or [])[:12]:
        head = rel.get("src_id") or ""
        tail = rel.get("tgt_id") or ""
        desc = strip_markers(rel.get("description") or "")
        if not head or not tail:
            continue
        rng = parse_markers(rel.get("description") or "")
        doc_no = os.path.splitext(os.path.basename(str(rel.get("file_path") or "")))[0]
        row = index.get(doc_no.upper())
        triples.append(
            Triple(
                head=head,
                relation=(rel.get("keywords") or "相关").split(",")[0].strip() or "相关",
                tail=tail,
                sources=[f"{row['doc_no'] if row and row.get('doc_no') else doc_no} {f'p{rng[0]}' if rng else ''}".strip()],
            )
        )
        candidates.append(
            Candidate(
                chunk_id=f"rel:{head}->{tail}",
                text=f"【关系】{head} —{rel.get('keywords') or '相关'}→ {tail}：{desc}",
                doc_id=(row or {}).get("doc_id", ""),
                doc_no=(row or {}).get("doc_no") or doc_no,
                page_from=rng[0] if rng else 0,
                page_to=rng[1] if rng else 0,
                source="graph",
                note="关系描述",
            )
        )

    return candidates, triples


async def subgraph(entity: str, limit: int = 20) -> dict:
    store = get_graph_store()
    data = await store.subgraph(entity, limit)
    nodes = []
    triples: list[Triple] = []
    for edge in (data.get("edges") or [])[:limit]:
        props = edge.get("properties") or {}
        triple = Triple(
            head=edge.get("source") or "",
            relation=(props.get("keywords") or "相关").split(",")[0].strip() if props else "相关",
            tail=edge.get("target") or "",
            sources=[],
        )
        triples.append(triple)
        if triple.head:
            nodes.append(triple.head)
        if triple.tail:
            nodes.append(triple.tail)
    return {
        "nodes": sorted(set(nodes)),
        "triples": [t.to_dict() for t in triples],
        "raw_nodes": len(data.get("nodes") or []),
    }


__all__ = ["retrieve", "subgraph", "GraphUnavailable"]
