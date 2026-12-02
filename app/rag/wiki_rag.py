"""Wiki 检索：先命中页面，再取页内段落。

页面是入库时用大模型按实体/标题归纳出来的，所以答案更像一篇有条理的说明，
而且能点开页面继续看——这是它和向量检索的实质区别，不是同一份段落的另一种排序。
"""

from __future__ import annotations

import logging
import re

import numpy as np

from .. import clients, db
from ..config import settings
from ..store.vector import wiki_store
from ..wiki.build import read_page
from .types import Candidate

log = logging.getLogger(__name__)

_SECTION = re.compile(r"^##\s+(.+)$", re.M)


def _split_sections(markdown: str) -> list[tuple[str, str]]:
    """按二级标题切小节，返回 [(小节名, 正文)]；首个标题前的内容算"概述"。"""
    marks = list(_SECTION.finditer(markdown))
    if not marks:
        return [("概述", markdown.strip())] if markdown.strip() else []
    out: list[tuple[str, str]] = []
    head = markdown[: marks[0].start()].strip()
    if head:
        out.append(("概述", head))
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(markdown)
        body = markdown[m.end() : end].strip()
        if body:
            out.append((m.group(1).strip(), body))
    return out


def _keyword_hits(question: str, text: str) -> int:
    hits = 0
    for token in re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9]+", question):
        if len(token) >= 2 and token.lower() in text.lower():
            hits += 1
    return hits


def _pick_pages(question: str) -> list[str]:
    rows = db.list_wiki_pages()
    if not rows:
        return []
    q = question.lower()
    picked: list[str] = []
    for row in rows:
        title = (row["title"] or "").lower()
        aliases = [a.lower() for a in (row["aliases"] and __import__("json").loads(row["aliases"]) or [])]
        if title and title in q:
            picked.append(row["slug"])
            continue
        if any(a and a in q for a in aliases):
            picked.append(row["slug"])
            continue
        if _keyword_hits(question, row["summary"] or "") >= 2:
            picked.append(row["slug"])
    return picked


async def retrieve(question: str, top_pages: int | None = None) -> list[Candidate]:
    limit = top_pages or settings.wiki_top_pages
    slugs: list[str] = _pick_pages(question)

    try:
        vec = await clients.embed([question])
        for hit in wiki_store.query(vec[0], top_k=limit):
            if hit.id not in slugs:
                slugs.append(hit.id)
    except clients.ModelError as exc:
        log.warning("Wiki 页面向量召回失败：%s", exc.message)

    slugs = slugs[:limit]
    if not slugs:
        return []

    # 一次把所有候选小节一起向量化，比逐段调省很多往返
    sections: list[tuple[str, str, str]] = []  # (slug, 小节名, 正文)
    pages: dict[str, dict] = {}
    for slug in slugs:
        page = read_page(slug)
        if not page:
            continue
        pages[slug] = page
        for name, body in _split_sections(page["markdown"]):
            sections.append((slug, name, body))

    if not sections:
        return []

    scores: dict[int, float] = {}
    try:
        arr = await clients.embed([question] + [f"{name}\n{body}" for _, name, body in sections])
        sims = arr[1:] @ arr[0]
        scores = {i: float(sims[i]) for i in range(len(sections))}
    except clients.ModelError:
        scores = {}

    ranked = sorted(
        range(len(sections)),
        key=lambda i: scores.get(i, 0.0) + 0.05 * _keyword_hits(question, sections[i][2]),
        reverse=True,
    )

    per_page: dict[str, int] = {}
    candidates: list[Candidate] = []
    for idx in ranked:
        slug, name, body = sections[idx]
        if per_page.get(slug, 0) >= 2:
            continue
        page = pages[slug]
        per_page[slug] = per_page.get(slug, 0) + 1
        src_docs = page["source_doc_ids"]
        candidates.append(
            Candidate(
                chunk_id=f"wiki:{slug}#{name}",
                text=f"{name}\n{body}",
                doc_id=src_docs[0] if src_docs else "",
                doc_no="Wiki",
                page_from=0,
                page_to=0,
                heading_path=page["title"],
                source="wiki",
                score=scores.get(idx, 0.0),
                page_url=f"#/wiki/{slug}",
                note=name,
            )
        )
    return candidates
