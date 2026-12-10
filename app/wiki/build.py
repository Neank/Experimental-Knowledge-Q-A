"""Wiki 页面生成：把切块按实体分组，每组调一次大模型写成百科页面。

页面不是手写的，也不由用户先写：入库最后一步离线生成，编辑只作为修正。
三条硬规则写进提示词：只用给定切块里的事实、每节标出处、宁少写不编。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path

from .. import clients, db
from ..config import settings
from ..ingest.chunk import Chunk

log = logging.getLogger(__name__)

SYSTEM = (
    "你是火箭发动机试验领域的资料整理员。你只做归纳，不做发明："
    "只能用给你的原文片段写出百科条目，片段里没有的数字、结论、因果一律不写。"
)

PROMPT = """请根据下面这些来自本单位试验文档的片段，写一条百科条目。

要求：
1. 只用片段中的事实。片段里没有的数字、结论、因果关系一律不写。
2. 正文分 2～4 个小节，每节末尾用 [] 标出依据的片段编号，如 [3][5]。
3. 正文总长不超过 700 字，宁可少写，不要凑字数。
4. summary 是 100～150 字摘要，用于检索匹配。
5. slug 用英文小写短横线（如 turbopump-cavitation），aliases 放同义词、简称、俗称。
6. 只输出 JSON，不要代码围栏，不要解释。格式：
{{"title":"页面标题","slug":"english-slug","aliases":["别名1"],"summary":"摘要","markdown":"## 小节\\n正文[1]"}}

片段列表：
{chunks}
"""


def _slugify(raw: str, title: str) -> str:
    s = re.sub(r"[^a-z0-9\-]+", "-", (raw or "").lower()).strip("-")
    if len(s) < 3:
        s = "topic-" + hashlib.md5(title.encode("utf-8")).hexdigest()[:8]
    return s[:60]


def _parse_json(text: str) -> dict | None:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text).strip()
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        text = text[start : end + 1]
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


async def _entity_labels() -> list[str]:
    from ..store.graph import GraphUnavailable, get_graph_store

    try:
        labels = await get_graph_store().labels()
    except GraphUnavailable:
        return []
    return [x for x in labels if len(x) >= 2][:400]


def _group_chunks(chunks: list[Chunk], labels: list[str]) -> list[tuple[str, list[Chunk]]]:
    """先按实体名分组，剩下的按标题路径分组。"""
    groups: dict[str, list[Chunk]] = {}
    assigned: set[str] = set()

    for label in labels:
        hits = [c for c in chunks if label.lower() in c.text.lower()]
        if len(hits) >= 2 and sum(len(c.text) for c in hits) >= 400:
            groups[label] = hits[:12]
            assigned.update(c.chunk_id for c in hits[:12])

    rest: dict[str, list[Chunk]] = {}
    for c in chunks:
        if c.chunk_id in assigned:
            continue
        key = c.heading_path.split(" > ")[-1] if c.heading_path else ""
        if not key or len(key) < 4:
            continue
        rest.setdefault(key, []).append(c)

    for key, items in rest.items():
        if sum(len(c.text) for c in items) >= 300:
            groups[key] = items[:10]

    # 实体组优先，标题组补位
    return list(groups.items())


def _front_matter(
    title: str,
    slug: str,
    aliases: list[str],
    sources: list[str],
    citation_sources: list[str] | None = None,
) -> str:
    alias_line = ", ".join(json.dumps(a, ensure_ascii=False) for a in aliases)
    source_line = ", ".join(json.dumps(s, ensure_ascii=False) for s in sources)
    citation_line = ", ".join(
        json.dumps(s, ensure_ascii=False) for s in (citation_sources or sources)
    )
    return (
        "---\n"
        f'title: "{title}"\n'
        f"slug: {slug}\n"
        f"aliases: [{alias_line}]\n"
        f"sources: [{source_line}]\n"
        f"citation_sources: [{citation_line}]\n"
        f"updated_at: {db.now_iso()}\n"
        "---\n\n"
    )


async def build_for_doc(
    doc_id: str, chunks: list[Chunk], doc_no: str, *, max_pages: int = 8
) -> dict:
    if not chunks:
        return {"pages": 0, "skipped": "no_chunks"}

    labels = await _entity_labels()
    groups = _group_chunks(chunks, labels)
    if not groups:
        # 短文档（几块、总字数不到 400）按实体分组必然分不出来，
        # 退成"整份文档一个页面"，总比一篇 Wiki 都没有强
        total = sum(len(c.text) for c in chunks)
        if total >= 200:
            groups = [(doc_no or "文档概览", chunks[:10])]
    if not groups:
        return {"pages": 0, "skipped": "no_group"}

    created = 0
    for title, items in groups[:max_pages]:
        listing = "\n\n".join(f"[{i+1}] ({c.marker} {c.heading_path})\n{c.text[:900]}" for i, c in enumerate(items))
        try:
            raw = await clients.chat(
                [
                    {"role": "system", "content": SYSTEM},
                    {"role": "user", "content": PROMPT.format(chunks=listing)},
                ],
                temperature=0.2,
                max_tokens=1600,
            )
        except clients.ModelError as exc:
            log.warning("wiki 生成失败（%s）：%s", title, exc.message)
            continue
        data = _parse_json(raw)
        if not data or not data.get("markdown"):
            log.warning("wiki 返回不是合法 JSON，跳过：%s", title)
            continue

        page_title = (data.get("title") or title).strip()[:80]
        slug = _slugify(data.get("slug") or "", page_title)
        # 同名冲突时加后缀，不覆盖别人的页面
        base, n = slug, 2
        while db.get_wiki_page(slug) is not None:
            slug = f"{base}-{n}"
            n += 1

        markdown = str(data["markdown"]).strip()
        summary = (data.get("summary") or markdown[:140]).strip()[:300]
        aliases = [str(a) for a in (data.get("aliases") or [])][:6]
        # 提示词里的 [n] 对应 items 的原始顺序，必须按同一顺序持久化。
        citation_sources = [c.chunk_id for c in items]
        sources = sorted(set(citation_sources))
        src_docs = sorted({c.chunk_id.split("#")[0] for c in items})

        rel = f"{slug}.md"
        path: Path = settings.wiki_pages_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            _front_matter(page_title, slug, aliases, sources, citation_sources)
            + markdown
            + "\n",
            encoding="utf-8",
        )

        db.upsert_wiki_page(
            {
                "slug": slug,
                "title": page_title,
                "aliases": aliases,
                "summary": summary,
                "rel_path": rel,
                "source_doc_ids": src_docs,
                "edited_by_human": 0,
                "updated_at": db.now_iso(),
            }
        )
        try:
            vec = await clients.embed([f"{page_title}。{' '.join(aliases)}。{summary}"])
            from ..store.vector import wiki_store

            wiki_store.upsert(
                [slug],
                [f"{page_title}\n{summary}"],
                [{"slug": slug, "title": page_title, "doc_id": src_docs[0] if src_docs else ""}],
                vec,
            )
        except clients.ModelError as exc:
            log.warning("页面摘要向量化失败（%s）：%s", slug, exc.message)
        created += 1

    _write_index()
    return {"pages": created}


def _write_index() -> None:
    rows = db.list_wiki_pages()
    data = [
        {
            "slug": r["slug"],
            "title": r["title"],
            "aliases": json.loads(r["aliases"] or "[]"),
            "summary": r["summary"],
        }
        for r in rows
    ]
    settings.wiki_dir.mkdir(parents=True, exist_ok=True)
    (settings.wiki_dir / "index.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8"
    )


def read_page(slug: str) -> dict | None:
    row = db.get_wiki_page(slug)
    if not row:
        return None
    path = settings.wiki_pages_dir / row["rel_path"]
    if not path.exists():
        return None
    text = path.read_text(encoding="utf-8")
    markdown = text
    sources: list[str] = []
    citation_sources: list[str] = []
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) == 3:
            markdown = parts[2].strip()
            sources = _front_list(parts[1], "sources")
            citation_sources = _front_list(parts[1], "citation_sources")
    return {
        "slug": row["slug"],
        "title": row["title"],
        "aliases": json.loads(row["aliases"] or "[]"),
        "summary": row["summary"],
        "markdown": markdown,
        "sources": sources,
        "citation_sources": citation_sources or sources,
        "source_doc_ids": json.loads(row["source_doc_ids"] or "[]"),
        "edited_by_human": bool(row["edited_by_human"]),
        "updated_at": row["updated_at"],
    }


def _front_list(metadata: str, name: str) -> list[str]:
    prefix = f"{name}:"
    for line in metadata.splitlines():
        if not line.startswith(prefix):
            continue
        raw = line[len(prefix) :].strip()
        if not (raw.startswith("[") and raw.endswith("]")):
            return []
        try:
            values = json.loads(raw)
        except json.JSONDecodeError:
            # 兼容旧页面未加 JSON 引号的 sources: [id1, id2]。
            values = [part.strip().strip("'\"") for part in raw[1:-1].split(",")]
        return [str(value) for value in values if str(value).strip()]
    return []


async def save_page(slug: str, markdown: str) -> dict | None:
    row = db.get_wiki_page(slug)
    if not row:
        return None
    current = read_page(slug)
    aliases = json.loads(row["aliases"] or "[]")
    sources = (current or {}).get("sources") or []
    citation_sources = (current or {}).get("citation_sources") or sources
    path = settings.wiki_pages_dir / row["rel_path"]
    path.write_text(
        _front_matter(row["title"], slug, aliases, sources, citation_sources)
        + markdown.strip()
        + "\n",
        encoding="utf-8",
    )
    summary = markdown.strip().replace("\n", " ")[:160]
    db.execute(
        "UPDATE wiki_pages SET edited_by_human=1, summary=?, updated_at=? WHERE slug=?",
        (summary, db.now_iso(), slug),
    )
    try:
        vec = await clients.embed([f"{row['title']}。{summary}"])
        from ..store.vector import wiki_store

        wiki_store.upsert(
            [slug], [f"{row['title']}\n{summary}"], [{"slug": slug, "title": row["title"]}], vec
        )
    except clients.ModelError:
        pass
    return read_page(slug)
