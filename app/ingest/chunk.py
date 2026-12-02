"""切块：按标题分段，段内按字数切，块首带页码标记。

块是三种检索的共同单位：向量库存它、Wiki 用它写页面、图谱路把它拼成
一整篇交给 LightRAG（每块前插 [[p14]]，它怎么重切都能找回页码）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .blocks import Block

TARGET = 500
OVERLAP = 80
TABLE_MAX_ROWS = 15

_SENT = re.compile(r"(?<=[。！？；!?;])|(?<=\n)")
_TR = re.compile(r"<tr[^>]*>.*?</tr>", re.S | re.I)


@dataclass
class Chunk:
    chunk_id: str
    seq: int
    page_from: int
    page_to: int
    heading_path: str
    text: str
    kind: str

    @property
    def marker(self) -> str:
        if self.page_to > self.page_from:
            return f"[[p{self.page_from}-{self.page_to}]]"
        return f"[[p{self.page_from}]]"

    @property
    def page_label(self) -> str:
        return f"p{self.page_from}" if self.page_to == self.page_from else f"p{self.page_from}-{self.page_to}"


def _split_sentences(text: str) -> list[str]:
    parts = [p for p in _SENT.split(text) if p and p.strip()]
    return parts or [text]


def split_text(text: str, target: int = TARGET, overlap: int = OVERLAP) -> list[str]:
    """按句子累积到 target 字，块间保留 overlap 字的尾部上下文。"""
    sents = _split_sentences(text)
    chunks: list[str] = []
    buf: list[str] = []
    size = 0

    for sent in sents:
        if size + len(sent) > target and buf:
            chunks.append("".join(buf).strip())
            # 用尾部若干句作为下一块的开头，但不让重叠吃掉半块
            tail: list[str] = []
            tail_len = 0
            for s in reversed(buf):
                if tail_len + len(s) > overlap:
                    break
                tail.insert(0, s)
                tail_len += len(s)
            buf = tail
            size = tail_len
        buf.append(sent)
        size += len(sent)

    if buf:
        rest = "".join(buf).strip()
        if rest:
            chunks.append(rest)

    # 极端情况：单个句子就超长，硬切
    out: list[str] = []
    for c in chunks:
        if len(c) <= target * 2:
            out.append(c)
            continue
        for i in range(0, len(c), target):
            piece = c[i : i + target].strip()
            if piece:
                out.append(piece)
    return out


def _split_table(body: str) -> list[str]:
    """超长表按行拆，每块重复表头。

    MinerU 的表格有两种输出：HTML `<tr>` 和 Markdown 管道表（CSV、Word 常见），
    两种都要能拆，否则一张 60 行的数据表会整块超过嵌入模型的最佳长度。
    """
    rows = _TR.findall(body)
    if rows:
        if len(rows) <= TABLE_MAX_ROWS:
            return [body]
        head, rest = rows[0], rows[1:]
        return [
            "<table>" + head + "".join(rest[i : i + TABLE_MAX_ROWS - 1]) + "</table>"
            for i in range(0, len(rest), TABLE_MAX_ROWS - 1)
        ]

    lines = [ln for ln in body.splitlines() if ln.strip()]
    pipes = [ln for ln in lines if ln.strip().startswith("|")]
    if len(pipes) <= TABLE_MAX_ROWS:
        return [body]
    head = pipes[:2] if len(pipes) > 1 and set(pipes[1].replace("|", "").replace(" ", "")) <= {"-", ":"} else pipes[:1]
    rest = pipes[len(head) :]
    parts: list[str] = []
    for i in range(0, len(rest), TABLE_MAX_ROWS - 1):
        parts.append("\n".join(head + rest[i : i + TABLE_MAX_ROWS - 1]))
    return parts


def build_chunks(doc_id: str, blocks: list[Block]) -> list[Chunk]:
    sections: list[tuple[str, list[Block]]] = []
    current_path = ""
    current: list[Block] = []

    for b in blocks:
        if b.is_heading:
            if current:
                sections.append((current_path, current))
            current_path = b.heading_path or b.text
            current = []
            continue
        current.append(b)
    if current:
        sections.append((current_path, current))

    # 没有标题的文档（比如纯表格页）也要能切
    if not sections and blocks:
        sections = [("", [b for b in blocks if not b.is_heading])]

    chunks: list[Chunk] = []
    page_counter: dict[int, int] = {}

    def new_id(page: int) -> tuple[str, int]:
        page_counter[page] = page_counter.get(page, 0) + 1
        return f"{doc_id}#p{page}-{page_counter[page]:02d}", page_counter[page]

    for heading_path, items in sections:
        prefix = f"{heading_path}\n" if heading_path else ""

        # 表格与图注单独成块，不和正文混
        pending: list[tuple[str, int]] = []
        for b in items:
            if b.kind in {"table", "figure"}:
                if pending:
                    chunks.extend(_emit_text(doc_id, heading_path, prefix, pending, new_id))
                    pending = []
                for part in (_split_table(b.text) if b.kind == "table" else [b.text]):
                    body = part if b.kind == "table" else f"图注：{part}"
                    if len(body.strip()) < 6 and b.kind == "figure":
                        continue
                    cid, seq = new_id(b.page)
                    chunks.append(
                        Chunk(
                            chunk_id=cid,
                            seq=seq,
                            page_from=b.page,
                            page_to=b.page,
                            heading_path=heading_path,
                            text=prefix + body,
                            kind=b.kind,
                        )
                    )
            else:
                pending.append((b.text, b.page))
        if pending:
            chunks.extend(_emit_text(doc_id, heading_path, prefix, pending, new_id))

    for i, c in enumerate(chunks, start=1):
        c.seq = i
    return chunks


def _emit_text(doc_id, heading_path, prefix, units, new_id) -> list[Chunk]:
    text = "\n".join(t for t, _ in units)
    pages = [p for _, p in units]
    result: list[Chunk] = []
    # 单页内切块时页码就是那一页；跨页时按整体区间记，宁可多算一页
    page_from, page_to = min(pages), max(pages)
    for piece in split_text(text):
        cid, seq = new_id(page_from)
        result.append(
            Chunk(
                chunk_id=cid,
                seq=seq,
                page_from=page_from,
                page_to=page_to,
                heading_path=heading_path,
                text=(prefix + piece) if prefix else piece,
                kind="text",
            )
        )
    return result


def graph_document(chunks: list[Chunk]) -> str:
    """拼给 LightRAG 的整篇正文：每块前插页码标记，块间空行。"""
    return "\n\n".join(f"{c.marker}\n{c.text}" for c in chunks)


MARKER_RE = re.compile(r"\[\[p(\d+)(?:-(\d+))?\]\]")


def parse_markers(text: str) -> tuple[int, int] | None:
    """从一段文本里取页码区间：取所有标记的最小到最大。"""
    found = [(int(m.group(1)), int(m.group(2) or m.group(1))) for m in MARKER_RE.finditer(text or "")]
    if not found:
        return None
    return min(a for a, _ in found), max(b for _, b in found)


def strip_markers(text: str) -> str:
    return MARKER_RE.sub("", text or "").strip()
