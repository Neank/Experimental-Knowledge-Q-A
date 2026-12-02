"""清洗：只做兜底。

MinerU 已经处理了阅读顺序和大部分页眉页脚，这里补三件事——
① 重复页眉页脚；② 被拆断的中文句子合并；③ 全角半角与连续空白归一。
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter

from .blocks import Block

_END_PUNCT = "。！？；：.!?;:"
_CN_CHAR = re.compile(r"[\u4e00-\u9fff]")
_SEQ_START = re.compile(r"^\s*(?:[（(]?\d+[）)、.]|[一二三四五六七八九十]+[、.]|[-•·*]|[a-zA-Z][.)])")


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = text.replace("\u00a0", " ").replace("\u200b", "")
    text = re.sub(r"[ \t\u3000]{2,}", " ", text)
    return text.strip()


def drop_repeated_headers(blocks: list[Block]) -> list[Block]:
    """同一行文字出现在超过 60% 的页面里，判为页眉页脚。"""
    pages = {b.page for b in blocks}
    if len(pages) < 3:
        return blocks
    counter: Counter[str] = Counter()
    for b in blocks:
        if b.kind == "text" and len(b.text) <= 60:
            counter[normalize(b.text)] += 1
    threshold = max(3, int(len(pages) * 0.6))
    repeated = {t for t, n in counter.items() if n >= threshold}
    if not repeated:
        return blocks
    return [b for b in blocks if not (b.kind == "text" and normalize(b.text) in repeated)]


def merge_lines(text: str) -> str:
    """把被排版拆断的中文句子接回去。"""
    lines = [ln.strip() for ln in text.splitlines()]
    out: list[str] = []
    for ln in lines:
        if not ln:
            if out and out[-1]:
                out.append("")
            continue
        if not out or not out[-1]:
            out.append(ln)
            continue
        prev = out[-1]
        if (
            prev
            and prev[-1] not in _END_PUNCT
            and not _SEQ_START.match(ln)
            and _CN_CHAR.search(prev[-2:])
            and _CN_CHAR.search(ln[:2])
        ):
            out[-1] = prev + ln
        else:
            out.append(ln)
    return "\n".join(out).strip()


def clean_blocks(blocks: list[Block]) -> list[Block]:
    kept = drop_repeated_headers(blocks)
    cleaned: list[Block] = []
    for b in kept:
        text = normalize(b.text)
        if b.kind == "text":
            text = merge_lines(text)
        if not text:
            continue
        b.text = text
        cleaned.append(b)
    return cleaned
