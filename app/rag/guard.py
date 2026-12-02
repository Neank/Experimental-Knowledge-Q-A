"""检索前的规则校验：问句里的文档编号在不在库里。

为什么要这一步：实测 bge-reranker 会给"编号相近的另一份报告"打 0.838 的
高分（问 0518、库里只有 0517），靠分数拦不住；而这个判断根本不需要模型。
查不到就直接拒答，检索都不发，也就没有编造的机会。
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field

from .. import db

# 形如 TS-2024-0517 / GZ-2023-014 / CZ-2022-003；允许小写输入
DOC_NO_RE = re.compile(r"\b([A-Za-z]{2,4})[-—–](\d{4})[-—–](\d{3,4})\b")


@dataclass
class GuardResult:
    doc_nos: list[str] = field(default_factory=list)
    in_kb: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    nearest: list[dict] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.missing

    def message(self) -> str:
        if not self.missing:
            return ""
        miss = "、".join(self.missing)
        if self.nearest:
            n = self.nearest[0]
            extra = f"，最接近的是 {n['doc_no']}（{n['file_name']}）"
            if len(self.nearest) > 1:
                extra += " 等"
            return f"知识库里没有 {miss}{extra}。是否改查这一份？"
        return f"知识库里没有 {miss}。请确认文档编号，或先把这份文档入库。"


def extract_doc_nos(text: str) -> list[str]:
    out: list[str] = []
    for m in DOC_NO_RE.finditer(text or ""):
        no = f"{m.group(1).upper()}-{m.group(2)}-{m.group(3)}"
        if no not in out:
            out.append(no)
    return out


def check(question: str) -> GuardResult:
    result = GuardResult(doc_nos=extract_doc_nos(question))
    if not result.doc_nos:
        return result

    known = db.all_doc_nos()
    known_map = {(r["doc_no"] or "").upper(): r for r in known if r["doc_no"]}

    for no in result.doc_nos:
        if no.upper() in known_map:
            result.in_kb.append(no)
            continue
        result.missing.append(no)
        close = difflib.get_close_matches(no.upper(), list(known_map), n=3, cutoff=0.5)
        for c in close:
            row = known_map[c]
            result.nearest.append(
                {
                    "doc_no": row["doc_no"],
                    "doc_id": row["doc_id"],
                    "file_name": row["file_name"],
                }
            )
    return result
