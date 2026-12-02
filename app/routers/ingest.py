"""入库接口：上传、任务进度、文档列表、删除与单路重建。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile

from .. import db
from ..config import settings
from ..ingest.pipeline import reindex, run_ingest
from ..store.graph import GraphUnavailable, get_graph_store
from ..store.vector import chunk_store, wiki_store

router = APIRouter(prefix="/api", tags=["ingest"])
log = logging.getLogger(__name__)

# 后台任务要留引用，否则可能被 GC 掉
_bg: set[asyncio.Task] = set()

ALLOWED = {
    "pdf": "pdf",
    "doc": "doc",
    "docx": "docx",
    "xls": "xls",
    "xlsx": "xlsx",
    "ppt": "ppt",
    "pptx": "pptx",
    "ofd": "ofd",
    "html": "html",
    "htm": "html",
    "csv": "csv",
    "rtf": "rtf",
    "epub": "epub",
    "png": "img",
    "jpg": "img",
    "jpeg": "img",
    "webp": "img",
    "bmp": "img",
    "tiff": "img",
}


def _spawn(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _bg.add(task)
    task.add_done_callback(_bg.discard)
    return task


@router.post("/ingest/upload")
async def upload(files: list[UploadFile] = File(...), build_graph: bool = Form(True)) -> dict:
    if not files:
        raise HTTPException(status_code=400, detail="没有收到文件")

    # 图谱服务不在就当没这项能力：为一个可选服务把整份入库判失败最没道理
    graph_skipped = None
    if build_graph:
        try:
            ok = (await get_graph_store().health()).get("ok")
        except GraphUnavailable:
            ok = False
        if not ok:
            build_graph = False
            graph_skipped = "lightrag_unavailable"

    results: list[dict] = []
    limit = settings.max_upload_mb * 1024 * 1024

    for upload_file in files:
        name = upload_file.filename or "unnamed"
        ext = Path(name).suffix.lower().lstrip(".")
        if ext not in ALLOWED:
            raise HTTPException(
                status_code=415,
                detail=f"不支持 .{ext or '?'} 格式，支持：PDF / Word / Excel / PPT / OFD / HTML / CSV / 图片",
            )
        raw = await upload_file.read()
        if len(raw) > limit:
            raise HTTPException(status_code=413, detail=f"{name} 超过 {settings.max_upload_mb} MB 上限")
        if not raw:
            raise HTTPException(status_code=400, detail=f"{name} 是空文件")

        doc_id = hashlib.sha1(raw).hexdigest()[:10]
        existing = db.get_document(doc_id)
        if existing:
            results.append(
                {
                    "file_name": name,
                    "doc_id": doc_id,
                    "doc_no": existing.get("doc_no"),
                    "task_id": None,
                    "status": "duplicated",
                    "message": f"该文档已入库（{existing.get('doc_no') or doc_id}），如需更新请先删除再传",
                }
            )
            continue

        settings.uploads_dir.mkdir(parents=True, exist_ok=True)
        rel = f"{doc_id}.{ext}"
        (settings.uploads_dir / rel).write_bytes(raw)

        db.upsert_document(
            {
                "doc_id": doc_id,
                "doc_no": None,
                "file_name": name,
                "file_path": rel,
                "file_type": ALLOWED[ext],
                "size_bytes": len(raw),
                "page_count": None,
                "chunk_count": None,
                "parse_mode": None,
                "lightrag_doc_ids": None,
                "graph_status": None,
                "status": "uploaded",
                "error": None,
            }
        )
        task_id = "t-" + uuid.uuid4().hex[:8]
        db.create_task(
            {
                "task_id": task_id,
                "doc_id": doc_id,
                "stage": "parse",
                "progress": 0,
                "message": "排队中",
                "status": "running",
                "remote_service": "mineru",
            }
        )
        _spawn(run_ingest(task_id, doc_id, build_graph=build_graph))
        item = {
            "file_name": name,
            "doc_id": doc_id,
            "task_id": task_id,
            "status": "parsing" if build_graph else "parsing_without_graph",
        }
        if graph_skipped:
            item["graph_skipped"] = graph_skipped
        results.append(item)

    return {"results": results, "graph_skipped": graph_skipped}


@router.get("/ingest/tasks/{task_id}")
async def task_detail(task_id: str) -> dict:
    task = db.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    data = {
        "task_id": task["task_id"],
        "doc_id": task["doc_id"],
        "stage": task["stage"],
        "progress": task["progress"],
        "message": task["message"],
        "status": task["status"],
        "started_at": task["started_at"],
        "finished_at": task["finished_at"],
    }
    if task["status"] == "failed":
        data["error"] = task["error"]
    if task.get("remote_service"):
        data["remote_service"] = task["remote_service"]
    return data


@router.get("/documents")
async def documents(
    status: str | None = Query(None), page: int = Query(1, ge=1), size: int = Query(20, ge=1, le=100)
) -> dict:
    rows = db.list_documents(status=status, limit=size, offset=(page - 1) * size)
    total = db.count_documents()["total"]
    out = []
    for row in rows:
        task = db.latest_task(row["doc_id"])
        item = dict(row)
        item["lightrag_doc_ids"] = json.loads(row["lightrag_doc_ids"]) if row["lightrag_doc_ids"] else []
        item["progress"] = task["progress"] if task and task["status"] == "running" else (100 if row["status"] == "ready" else 0)
        item["message"] = task["message"] if task and task["status"] == "running" else None
        out.append(item)
    return {"total": total, "page": page, "size": size, "items": out}


@router.get("/documents/{doc_id}")
async def document_detail(doc_id: str) -> dict:
    row = db.get_document(doc_id)
    if not row:
        raise HTTPException(status_code=404, detail="文档不存在")
    task = db.latest_task(doc_id)
    return {"document": row, "task": task}


@router.delete("/documents/{doc_id}")
async def delete_document(doc_id: str) -> dict:
    row = db.get_document(doc_id)
    if not row:
        raise HTTPException(status_code=404, detail="文档不存在")

    result = {"doc_id": doc_id}

    removed = chunk_store.delete_doc(doc_id)
    result["vector"] = f"deleted {removed}"

    graph_msg = "skipped"
    ids = []
    if row.get("lightrag_doc_ids"):
        try:
            ids = json.loads(row["lightrag_doc_ids"])
        except json.JSONDecodeError:
            ids = []
    if ids:
        try:
            await get_graph_store().delete(ids)
            graph_msg = "deleted"
        except GraphUnavailable as exc:
            graph_msg = f"failed: {exc}"
    result["graph"] = graph_msg

    wiki_deleted, wiki_updated = _detach_wiki(doc_id)
    result["wiki"] = f"deleted {wiki_deleted}, updated {wiki_updated}"

    stored = Path(row["file_path"])
    path = stored if stored.is_absolute() else settings.uploads_dir / stored
    for p in (path, settings.mineru_dir / doc_id):
        try:
            if p.is_dir():
                import shutil

                shutil.rmtree(p, ignore_errors=True)
            elif p.exists():
                p.unlink()
        except OSError:
            log.warning("删除文件失败：%s", p)

    db.delete_document_row(doc_id)
    return result


def _detach_wiki(doc_id: str) -> tuple[int, int]:
    """只删"只引用这一份"的页面；多来源的页面只摘掉这条来源。"""
    deleted = updated = 0
    for page in db.list_wiki_pages():
        try:
            sources = json.loads(page["source_doc_ids"] or "[]")
        except json.JSONDecodeError:
            sources = []
        if doc_id not in sources:
            continue
        rest = [s for s in sources if s != doc_id]
        if not rest:
            path = settings.wiki_pages_dir / page["rel_path"]
            path.unlink(missing_ok=True)
            db.delete_wiki_page(page["slug"])
            wiki_store.delete_ids([page["slug"]])
            deleted += 1
        else:
            db.execute(
                "UPDATE wiki_pages SET source_doc_ids=? WHERE slug=?",
                (json.dumps(rest, ensure_ascii=False), page["slug"]),
            )
            updated += 1
    return deleted, updated


@router.post("/documents/{doc_id}/reindex")
async def rebuild(doc_id: str, steps: str = Query("vector,graph,wiki")) -> dict:
    wanted = [s.strip() for s in steps.split(",") if s.strip()]
    unknown = [s for s in wanted if s not in {"vector", "graph", "wiki"}]
    if unknown:
        raise HTTPException(status_code=400, detail=f"不认识的步骤：{','.join(unknown)}")
    try:
        result = await reindex(doc_id, wanted)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"doc_id": doc_id, "steps": result}


@router.post("/documents/{doc_id}/retry")
async def retry_ingest(doc_id: str, build_graph: bool = Query(True)) -> dict:
    row = db.get_document(doc_id)
    if not row:
        raise HTTPException(status_code=404, detail="文档不存在")
    task_id = "t-" + uuid.uuid4().hex[:8]
    db.create_task(
        {
            "task_id": task_id,
            "doc_id": doc_id,
            "stage": row.get("status") or "parse",
            "progress": 0,
            "message": "重试中",
            "status": "running",
            "remote_service": "mineru",
        }
    )
    db.update_document(doc_id, status="parsing", error=None)
    _spawn(run_ingest(task_id, doc_id, build_graph=build_graph))
    return {"doc_id": doc_id, "task_id": task_id}
