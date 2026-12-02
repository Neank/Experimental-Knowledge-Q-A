"""统一重排：三路候选拉到同一条起跑线，取前 N 段给大模型。

注意 RERANK_MIN_SCORE 只是"完全不相关"的硬下限（实测无关片段在 1e-5 量级），
不是"能不能回答"的门槛——列举类问句和任何单段都不字面相似，分数天然低，
拿分数当拒答线会把它误杀。能不能答由模型看完整材料后判断，见 answer.py。
"""

from __future__ import annotations

import logging

from .. import clients
from ..config import settings
from .types import Candidate

log = logging.getLogger(__name__)


async def rerank_candidates(
    question: str, candidates: list[Candidate], top_n: int | None = None
) -> tuple[list[Candidate], dict]:
    """返回 (入选候选, 统计信息)。统计信息直接推给页面的"检索过程"面板。"""
    if not candidates:
        return [], {"in": 0, "out": 0, "top_score": 0.0, "dropped": 0, "degraded": False}

    docs = [c.text for c in candidates]
    try:
        pairs = await clients.rerank(question, docs, top_n=len(docs))
        for idx, score in pairs:
            candidates[idx].score = score
    except clients.ModelError as exc:
        # 重排不可用时不要整轮失败：按向量相似度兜底，并在面板里写明降级
        log.warning("重排不可用，退回收敛前的顺序：%s", exc.message)
        for c in candidates:
            c.score = max(c.score, 0.0)
        return (
            candidates[: (top_n or settings.rerank_top_n)],
            {"in": len(candidates), "out": min(len(candidates), top_n or settings.rerank_top_n),
             "top_score": round(candidates[0].score, 4), "dropped": 0, "degraded": True,
             "error": exc.message},
        )

    passed = [c for c in candidates if c.score >= settings.rerank_min_score]
    passed.sort(key=lambda c: c.score, reverse=True)
    limit = top_n or settings.rerank_top_n
    picked = passed[:limit]
    stats = {
        "in": len(candidates),
        "out": len(picked),
        "top_score": round(max((c.score for c in candidates), default=0.0), 4),
        "dropped": len(candidates) - len(passed),
        "degraded": False,
    }
    return picked, stats
