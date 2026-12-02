"""作答与引用：把重排后的 6 段交给大模型，按固定格式写答案。

引用编号由程序拼，不让模型生成——模型会编页码，而她只需要在句子里标 [1][2]。
"""

from __future__ import annotations

from typing import AsyncIterator

from .. import clients
from .types import Candidate

SYSTEM = """你是液体火箭发动机试验知识库的问答助手，服务对象是试验台的设计员与试验员。
必须遵守下面六条，任何一条都不能破：

1. 只用给你的片段作答。片段里没有的数字、结论、原因一律不写，也不要凭常识补充。
2. 数值和单位照抄原文（0.42 MPa 不要写成 0.42MPa，不要换算单位）。
3. 每个结论后面标引用编号，如 [1]、[2]，编号对应片段编号。
4. 区分"文档原文的结论"和"你的推断"。推断必须写成"可能……"，并说明依据哪一段。
5. 材料不足以回答时，直接说"知识库中没有找到相关内容"，不要勉强凑；问的是 A 文档而片段只来自 B 文档时，必须点明"以下是 B 的内容"。
6. 输出结构固定：先一段结论，再分条依据，最后一行写"出处："并列出用到的文档编号与页码。

语言用中文，术语与原文一致。不要复述这几条规则，直接给答案。"""


def build_messages(question: str, candidates: list[Candidate], history: list[dict]) -> list[dict]:
    materials = []
    for i, c in enumerate(candidates, start=1):
        src = f"{c.doc_no or c.doc_id} {c.page_label}" if c.doc_no != "Wiki" else f"Wiki《{c.heading_path}》"
        heading = f" | {c.heading_path}" if c.heading_path and c.doc_no != "Wiki" else ""
        materials.append(f"[{i}]（{src}{heading}）\n{c.text}")

    user = (
        f"片段如下：\n\n" + "\n\n".join(materials) + f"\n\n问题：{question}"
    )
    messages = [{"role": "system", "content": SYSTEM}]
    for turn in history:
        messages.append({"role": turn["role"], "content": turn["content"]})
    messages.append({"role": "user", "content": user})
    return messages


async def stream_answer(
    question: str, candidates: list[Candidate], history: list[dict]
) -> AsyncIterator[str]:
    messages = build_messages(question, candidates, history)
    async for piece in clients.chat_stream(messages, temperature=0.1):
        yield piece


def citations(candidates: list[Candidate]) -> list[dict]:
    out: list[dict] = []
    for i, c in enumerate(candidates, start=1):
        if c.doc_no == "Wiki":
            section = f"· {c.note}" if c.note else ""
            label = f"Wiki《{c.heading_path}》{section}"
        elif not c.page_from:
            # 实体/关系描述没有页码，别显示"第 0 页"
            label = f"{c.doc_no or c.doc_id}（{c.note or '图谱'}）"
        else:
            label = f"{c.doc_no or c.doc_id} 第 {c.page_from} 页"
        out.append(
            {
                "n": i,
                "doc_no": c.doc_no,
                "doc_id": c.doc_id,
                "page": c.page_from,
                "page_to": c.page_to,
                "chunk_id": c.chunk_id,
                "page_url": c.page_url,
                "label": label,
                "heading_path": c.heading_path,
                "score": round(c.score, 4),
                "snippet": c.text[:400],
            }
        )
    return out


def reject_text(guard_message: str) -> str:
    return guard_message or "知识库中没有找到能支撑回答的内容。"
