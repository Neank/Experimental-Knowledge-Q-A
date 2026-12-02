"""向量检索：问题向量化，在切块库里找最像的 K 段。"""

from __future__ import annotations

import logging

from .. import clients, db
from ..config import settings
from ..store.vector import chunk_store
from .types import Candidate

log = logging.getLogger(__name__)


async def retrieve(question: str, top_k: int | None = None, doc_ids: list[str] | None = None) -> list[Candidate]:
    k = top_k or settings.vector_top_k
    vec = await clients.embed([question])
    hits = chunk_store.query(vec[0], top_k=k, doc_ids=doc_ids or None)

    # 元数据自带 doc_no 与页码，正常情况下不用回表；缺失时用数据库补
    missing = [h.id for h in hits if not h.meta.get("doc_no")]
    extra = db.get_chunks_by_ids(missing) if missing else {}

    out: list[Candidate] = []
    for h in hits:
        meta = h.meta or {}
        row = extra.get(h.id) if h.id in extra else None
        doc_no = meta.get("doc_no") or ""
        if not doc_no and row:
            doc = db.get_document(row["doc_id"])
            doc_no = (doc or {}).get("doc_no") or ""
        out.append(
            Candidate(
                chunk_id=h.id,
                text=h.text,
                doc_id=meta.get("doc_id") or (row or {}).get("doc_id", ""),
                doc_no=doc_no,
                page_from=int(meta.get("page_from") or (row or {}).get("page_from") or 0),
                page_to=int(meta.get("page_to") or (row or {}).get("page_to") or 0),
                heading_path=meta.get("heading_path") or (row or {}).get("heading_path") or "",
                source="vector",
                score=float(h.score),
            )
        )
    return out
