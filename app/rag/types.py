"""三路检索共用的候选结构。

三种检索器的输出必须长得一样，后面才能走同一次重排、同一套提示词、
同一份引用格式——这是"换模式只换检索器"的前提。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Candidate:
    chunk_id: str
    text: str
    doc_id: str
    doc_no: str
    page_from: int
    page_to: int
    heading_path: str = ""
    source: str = "vector"      # vector / graph / wiki
    score: float = 0.0          # 重排后才有意义
    page_url: str | None = None
    note: str = ""              # 给"检索过程"面板看的补充说明

    @property
    def page_label(self) -> str:
        if self.page_to and self.page_to != self.page_from:
            return f"p{self.page_from}-{self.page_to}"
        return f"p{self.page_from}"

    @property
    def citation_label(self) -> str:
        if self.page_url:
            return f"{self.doc_no or self.doc_id} {self.page_label}（Wiki：{self.page_url}）"
        return f"{self.doc_no or self.doc_id} 第 {self.page_from} 页"

    def to_dict(self) -> dict:
        return {
            "chunk_id": self.chunk_id,
            "doc_id": self.doc_id,
            "doc_no": self.doc_no,
            "page": self.page_from,
            "page_to": self.page_to,
            "heading_path": self.heading_path,
            "text": self.text,
            "source": self.source,
            "score": round(self.score, 4),
            "page_url": self.page_url,
        }

    def preview(self) -> dict:
        head = (self.heading_path.split(" > ")[-1] if self.heading_path else "") or self.text[:24]
        return {
            "doc_no": self.doc_no or self.doc_id,
            "page": self.page_from,
            "title": head[:40],
            "score": round(self.score, 4),
            "source": self.source,
        }


@dataclass
class Triple:
    head: str
    relation: str
    tail: str
    sources: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"head": self.head, "relation": self.relation, "tail": self.tail, "sources": self.sources}
