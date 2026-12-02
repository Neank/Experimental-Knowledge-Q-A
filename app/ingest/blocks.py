"""MinerU 的 structured_content.json → 内部块结构。

只在这里做一次 page_idx → 对外页码的换算（+1）。别处再加一次就会出
"引用第 15 页、实际第 14 页"这种最难查的错。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from ..config import settings

HEADING_TYPES = {"title", "doc_title", "paragraph_title", "section_title"}
TABLE_TYPES = {"table"}
FIGURE_TYPES = {"image", "figure", "figure_caption", "image_caption"}
SKIP_TYPES = {"header", "footer", "page_number", "page_footnote", "aside_text"}

_WS = re.compile(r"[ \t\u3000]+")


@dataclass
class Block:
    page: int            # 对外页码，从 1 开始
    kind: str            # heading / text / table / figure
    text: str
    level: int = 0       # 仅 heading 有效
    heading_path: str = ""

    @property
    def is_heading(self) -> bool:
        return self.kind == "heading"


def load_blocks(doc_id: str) -> tuple[list[Block], dict]:
    path: Path = settings.mineru_dir / doc_id / "structured_content.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    blocks: list[Block] = []
    stack: list[tuple[int, str]] = []

    for page in data.get("pages") or []:
        page_no = int(page.get("page_idx", 0)) + 1  # 唯一的换算点
        for raw in page.get("blocks") or []:
            btype = (raw.get("type") or "text").lower()
            content = (raw.get("content") or "").strip()
            if btype in SKIP_TYPES:
                continue
            if btype in HEADING_TYPES:
                level = int(raw.get("level") or (1 if btype == "doc_title" else 2))
                text = _WS.sub(" ", content)
                if not text:
                    continue
                while stack and stack[-1][0] >= level:
                    stack.pop()
                stack.append((level, text))
                blocks.append(
                    Block(page=page_no, kind="heading", text=text, level=level,
                          heading_path=" > ".join(t for _, t in stack))
                )
                continue
            if not content:
                continue  # flash 档下行间公式的 content 是空的，位置与截图留在 images/
            if btype in TABLE_TYPES:
                body = raw.get("table_body") or content
                blocks.append(
                    Block(page=page_no, kind="table", text=body,
                          heading_path=" > ".join(t for _, t in stack))
                )
                continue
            if btype in FIGURE_TYPES:
                blocks.append(
                    Block(page=page_no, kind="figure", text=_WS.sub(" ", content),
                          heading_path=" > ".join(t for _, t in stack))
                )
                continue
            blocks.append(
                Block(page=page_no, kind="text", text=content,
                      heading_path=" > ".join(t for _, t in stack))
            )

    meta_raw = data.get("metadata") or {}
    doc = meta_raw.get("document") or {}
    ext = (data.get("extensions") or {}).get("mineru") or {}
    meta = {
        "page_count": int(doc.get("page_count") or len(data.get("pages") or []) or 0),
        "parse_mode": ext.get("parse_mode") or "txt",
        "tier": ext.get("tier") or "flash",
        "title": doc.get("title") or "",
    }
    return blocks, meta
