"""多轮对话的问题补全：规则拼接，不调模型。

"它怎么处理的"这类问题单独拿去检索必然召不回东西。上一轮问了 A、答了 B，
就把这轮补成"关于 A，它怎么处理的"。固定开销为零，也不会引入模型改写带来的偏差。
"""

from __future__ import annotations

PRONOUNS = ("它", "他", "这个", "该", "上述", "那", "此", "这种", "其")


def needs_context(question: str) -> bool:
    q = (question or "").strip()
    if len(q) > 24:
        return False
    return any(p in q for p in PRONOUNS)


def expand(question: str, history: list[dict] | None) -> str:
    q = (question or "").strip()
    if not history or not needs_context(q):
        return q

    last_user = ""
    last_assistant = ""
    for turn in reversed(history):
        role = turn.get("role")
        content = (turn.get("content") or "").strip()
        if role == "user" and not last_user:
            last_user = content
        elif role == "assistant" and not last_assistant:
            last_assistant = content
        if last_user and last_assistant:
            break

    anchor = last_user or last_assistant[:80]
    if not anchor:
        return q
    # 锚点太长会稀释检索，截到一句
    if len(anchor) > 60:
        anchor = anchor[:60]
    return f"关于「{anchor}」，{q}"


def normalize_history(history: list[dict] | None, limit: int = 6) -> list[dict]:
    """只留最近 limit 轮，且只保留 role/content 两个字段。"""
    if not history:
        return []
    cleaned = [
        {"role": t.get("role"), "content": t.get("content")}
        for t in history
        if t.get("role") in {"user", "assistant"} and t.get("content")
    ]
    return cleaned[-limit * 2 :]
