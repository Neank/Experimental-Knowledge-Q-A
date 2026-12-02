"""入库流水线：parse → clean → chunk → vector → graph → wiki。

每一步单独回写进度，失败时保住已完成阶段的结果——重试只重跑失败那一步，
不用从第 1 页重新解析。解析产物留在 data/mineru/{doc_id}/ 就是为了这个。
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from pathlib import Path

from .. import clients, db
from ..config import settings
from ..rag.guard import DOC_NO_RE
from ..store.graph import GraphUnavailable, get_graph_store
from ..store.vector import chunk_store
from ..wiki.build import build_for_doc
from . import mineru_client
from .blocks import load_blocks
from .chunk import build_chunks, graph_document
from .clean import clean_blocks
from .mineru_client import ParseError

log = logging.getLogger(__name__)

# 一次只跑一份。MinerU 那边已经 --concurrency 1，这里再加一道，
# 避免两份同时在建图时把外部模型的并发打满。
_ingest_lock = asyncio.Semaphore(1)

STAGE_RANGES = {
    "parse": (0, 40),
    "clean": (40, 45),
    "chunk": (45, 55),
    "vector": (55, 70),
    "graph": (70, 90),
    "wiki": (90, 100),
}


def _progress(stage: str, ratio: float) -> int:
    lo, hi = STAGE_RANGES.get(stage, (0, 100))
    return max(0, min(100, int(lo + (hi - lo) * max(0.0, min(1.0, ratio)))))


def detect_doc_no(file_name: str, title: str = "", sample_text: str = "") -> str | None:
    for text in (file_name, title, sample_text[:2000]):
        m = DOC_NO_RE.search(text or "")
        if m:
            return f"{m.group(1).upper()}-{m.group(2)}-{m.group(3)}"
    return None


def _task_update(task_id: str, **fields) -> None:
    db.update_task(task_id, **fields)


async def run_ingest(task_id: str, doc_id: str, build_graph: bool = True, force_parse: bool = False) -> None:
    async with _ingest_lock:
        try:
            await _run(task_id, doc_id, build_graph, force_parse)
        except ParseError as exc:
            log.warning("入库失败(%s/%s)：%s", doc_id, exc.stage, exc.message)
            _task_update(task_id, status="failed", stage=exc.stage, error=exc.message)
            db.update_document(doc_id, status="failed", error=f"{exc.stage}: {exc.message}")
        except clients.ModelError as exc:
            stage = db.get_task(task_id)["stage"] if db.get_task(task_id) else "vector"
            log.warning("模型调用失败(%s/%s)：%s", doc_id, stage, exc.message)
            _task_update(task_id, status="failed", error=f"{exc.message}")
            db.update_document(doc_id, status="failed", error=f"{stage}: {exc.message}")
        except Exception as exc:  # noqa: BLE001 - 任何异常都要落到任务状态上
            log.exception("入库异常(%s)", doc_id)
            stage = (db.get_task(task_id) or {}).get("stage", "parse")
            _task_update(task_id, status="failed", error=f"内部错误：{exc}")
            db.update_document(doc_id, status="failed", error=f"{stage}: {exc}")


async def _run(task_id: str, doc_id: str, build_graph: bool, force_parse: bool) -> None:
    doc = db.get_document(doc_id)
    if not doc:
        raise ParseError("文档记录不存在", stage="parse")

    stored = Path(doc["file_path"])
    file_path = stored if stored.is_absolute() else settings.uploads_dir / stored
    if not file_path.exists():
        raise ParseError(f"原始文件不存在：{doc['file_path']}", stage="parse")

    # ---------------- 1. 解析 ----------------
    _task_update(task_id, stage="parse", progress=_progress("parse", 0.05), message="正在提交解析任务",
                 remote_service="mineru")
    db.update_document(doc_id, status="parsing")

    if mineru_client.has_artifacts(doc_id) and not force_parse:
        meta = mineru_client.read_meta(doc_id)
        _task_update(task_id, progress=_progress("parse", 1.0),
                     message=f"已有解析产物（{meta['page_count']} 页），跳过解析")
    else:
        def on_progress(msg: str) -> None:
            _task_update(task_id, stage="parse", progress=_progress("parse", 0.3), message=msg)

        meta = await mineru_client.parse_file(
            doc_id, file_path, doc["file_name"], on_progress=on_progress
        )

    pages = int(meta.get("page_count") or 0)
    if settings.mineru_max_pages and pages > settings.mineru_max_pages:
        raise ParseError(
            f"文档共 {pages} 页，超过上限 {settings.mineru_max_pages} 页。请拆分后再传，或调大 MINERU_MAX_PAGES",
            stage="parse",
        )
    _task_update(task_id, progress=_progress("parse", 1.0),
                 message=f"解析完成（{pages} 页，{meta.get('tier')} 档）")
    db.update_document(doc_id, page_count=pages, parse_mode=meta.get("parse_mode"), status="chunking")

    # ---------------- 2. 清洗 ----------------
    _task_update(task_id, stage="clean", progress=_progress("clean", 0.2), message="正在清洗页眉页脚与断行",
                 remote_service=None)
    blocks, blk_meta = await asyncio.to_thread(load_blocks, doc_id)
    blocks = await asyncio.to_thread(clean_blocks, blocks)
    if not blocks:
        raise ParseError("解析结果里没有任何文字块，可能是纯图片或加密文档", stage="clean")
    _task_update(task_id, stage="clean", progress=_progress("clean", 1.0), message=f"清洗后 {len(blocks)} 个块")

    # ---------------- 3. 切块 ----------------
    _task_update(task_id, stage="chunk", progress=_progress("chunk", 0.2), message="正在按标题切块")
    chunks = await asyncio.to_thread(build_chunks, doc_id, blocks)
    if not chunks:
        raise ParseError("切块结果为空，请检查解析产物", stage="chunk")
    db.replace_chunks(doc_id, [c.__dict__ for c in chunks])
    db.update_document(doc_id, chunk_count=len(chunks), status="indexing")

    sample = "\n".join(c.text for c in chunks[:3])
    doc_no = doc.get("doc_no") or detect_doc_no(doc["file_name"], blk_meta.get("title", ""), sample)
    db.update_document(doc_id, doc_no=doc_no)
    _task_update(task_id, stage="chunk", progress=_progress("chunk", 1.0),
                 message=f"切成 {len(chunks)} 块" + (f"，编号 {doc_no}" if doc_no else ""))

    # ---------------- 4. 向量 ----------------
    _task_update(task_id, stage="vector", progress=_progress("vector", 0.05), message="正在写入向量索引")
    await _index_vector(doc_id, doc_no, chunks, task_id)
    _task_update(task_id, stage="vector", progress=_progress("vector", 1.0), message=f"向量索引已写入 {len(chunks)} 块")

    # ---------------- 5. 图谱 ----------------
    if build_graph:
        await _index_graph(task_id, doc_id, doc_no, chunks)
    else:
        db.update_document(doc_id, graph_status="skipped")
        _task_update(task_id, stage="graph", progress=_progress("graph", 1.0), message="已按请求跳过建图")

    # ---------------- 6. Wiki ----------------
    _task_update(task_id, stage="wiki", progress=_progress("wiki", 0.1), message="正在生成 Wiki 页面")
    try:
        result = await build_for_doc(doc_id, chunks, doc_no or doc_id)
        _task_update(task_id, stage="wiki", progress=_progress("wiki", 1.0),
                     message=f"Wiki 页面已生成 {result.get('pages', 0)} 个")
    except clients.ModelError as exc:
        # Wiki 失败不该让整份文档判失败：向量与图谱已经可用了
        log.warning("Wiki 生成失败(%s)：%s", doc_id, exc.message)
        _task_update(task_id, stage="wiki", progress=_progress("wiki", 1.0),
                     message=f"Wiki 页面生成失败：{exc.message}（不影响向量与图谱检索）")

    db.update_document(doc_id, status="ready", error=None)
    _task_update(task_id, stage="done", progress=100, message="入库完成", status="succeeded")


# ---------------------------------------------------------------- 分步执行

async def _index_vector(doc_id: str, doc_no: str | None, chunks, task_id: str) -> None:
    chunk_store.delete_doc(doc_id)
    batch = max(1, settings.emb_batch)
    total = len(chunks)
    for start in range(0, total, batch):
        part = chunks[start : start + batch]
        vectors = await clients.embed([c.text for c in part])
        chunk_store.upsert(
            [c.chunk_id for c in part],
            [c.text for c in part],
            [
                {
                    "doc_id": doc_id,
                    "doc_no": doc_no or "",
                    "page_from": c.page_from,
                    "page_to": c.page_to,
                    "heading_path": c.heading_path,
                    "kind": c.kind,
                }
                for c in part
            ],
            vectors,
        )
        done = min(total, start + len(part))
        _task_update(
            task_id,
            stage="vector",
            progress=_progress("vector", done / total),
            message=f"正在写入向量索引，已完成 {done}/{total} 块",
        )


async def _index_graph(task_id: str, doc_id: str, doc_no: str | None, chunks) -> None:
    store = get_graph_store()
    health = await store.health()
    if not health.get("ok"):
        db.update_document(doc_id, graph_status="failed")
        _task_update(task_id, stage="graph", progress=_progress("graph", 1.0),
                     message="图谱服务未启动，本次只建向量与 Wiki 索引（可在文档详情里补建）")
        return

    db.update_document(doc_id, graph_status="processing")
    _task_update(task_id, stage="graph", progress=_progress("graph", 0.05),
                 message="正在提交建图任务", remote_service="lightrag")

    # 重建前先删：file_source 重复会被判 409，不是覆盖
    old = db.get_document(doc_id) or {}
    old_ids = []
    if old.get("lightrag_doc_ids"):
        import json

        try:
            old_ids = json.loads(old["lightrag_doc_ids"])
        except json.JSONDecodeError:
            old_ids = []
    if old_ids:
        try:
            await store.delete(old_ids)
        except GraphUnavailable as exc:
            log.warning("删除旧图谱失败：%s", exc)

    try:
        track = await store.insert(doc_no or doc_id, graph_document(chunks))
    except GraphUnavailable as exc:
        db.update_document(doc_id, graph_status="failed")
        _task_update(task_id, stage="graph", progress=_progress("graph", 1.0),
                     message=f"建图提交失败：{exc}（向量与 Wiki 索引不受影响）")
        return

    _task_update(task_id, remote_task_id=track)
    started = asyncio.get_event_loop().time()
    while True:
        await asyncio.sleep(5)
        try:
            st = await store.status(track)
        except GraphUnavailable as exc:
            db.update_document(doc_id, graph_status="failed")
            _task_update(task_id, stage="graph", progress=_progress("graph", 1.0),
                         message=f"建图中途失去连接：{exc}")
            return
        elapsed = int(asyncio.get_event_loop().time() - started)
        _task_update(
            task_id,
            stage="graph",
            progress=_progress("graph", min(0.9, 0.1 + elapsed / 1800)),
            message=f"正在建图（已用 {elapsed // 60} 分 {elapsed % 60} 秒）",
        )
        if st["state"] == "done":
            import json

            db.update_document(
                doc_id,
                graph_status="processed",
                lightrag_doc_ids=json.dumps([d for d in st.get("doc_ids") or []]),
            )
            _task_update(task_id, stage="graph", progress=_progress("graph", 1.0),
                         message=f"图谱已建好（LightRAG 切了 {st.get('chunks', 0)} 块）")
            return
        if st["state"] == "failed":
            db.update_document(doc_id, graph_status="failed")
            _task_update(task_id, stage="graph", progress=_progress("graph", 1.0),
                         message=f"建图失败：{st.get('error') or '服务端返回 failed'}")
            return


async def reindex(doc_id: str, steps: list[str]) -> dict:
    """只重建指定的一路或几路（文档详情页的按钮）。"""
    doc = db.get_document(doc_id)
    if not doc:
        raise ParseError("文档不存在")
    rows = db.get_doc_chunks(doc_id)
    if not rows:
        raise ParseError("这份文档还没有切块，请先完整入库")

    from .chunk import Chunk

    chunks = [
        Chunk(
            chunk_id=r["chunk_id"],
            seq=r["seq"],
            page_from=r["page_from"],
            page_to=r["page_to"],
            heading_path=r["heading_path"] or "",
            text=r["text"],
            kind=r["kind"],
        )
        for r in rows
    ]
    result: dict[str, str] = {}
    if "vector" in steps:
        await _index_vector(doc_id, doc.get("doc_no"), chunks, "")
        result["vector"] = f"已重建 {len(chunks)} 块"
    if "graph" in steps:
        await _index_graph("", doc_id, doc.get("doc_no"), chunks)
        result["graph"] = "已提交建图"
    if "wiki" in steps:
        out = await build_for_doc(doc_id, chunks, doc.get("doc_no") or doc_id)
        result["wiki"] = f"生成 {out.get('pages', 0)} 个页面"
    return result


def recover_interrupted() -> int:
    """主程序启动时收拾残局：卡在 running 的任务标 failed，别让页面永远挂 99%。"""
    n = 0
    for task in db.running_tasks():
        db.update_task(
            task["task_id"],
            status="failed",
            error="上次运行被打断（服务重启），请重试",
        )
        n += 1
    for doc in db.list_documents():
        if doc["status"] in {"parsing", "chunking", "indexing"}:
            db.update_document(doc["doc_id"], status="failed", error="上次入库被打断，请重试")
    return n
