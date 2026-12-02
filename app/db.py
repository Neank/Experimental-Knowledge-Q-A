"""SQLite 元数据层：四张表 + 一张运行参数表。

所有 SQL 都收在这里，路由和流水线不直接写 SQL。
连接是单例（进程内一个 uv 事件循环），读写都用同一把锁，避免
"database is locked" 这类在多线程下才会出现的偶发错误。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Iterable

from .config import settings

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    doc_id          TEXT PRIMARY KEY,
    doc_no          TEXT,
    file_name       TEXT NOT NULL,
    file_path       TEXT NOT NULL,
    file_type       TEXT NOT NULL,
    size_bytes      INTEGER NOT NULL,
    page_count      INTEGER,
    chunk_count     INTEGER,
    parse_mode      TEXT,
    lightrag_doc_ids TEXT,
    graph_status    TEXT,
    status          TEXT NOT NULL,
    error           TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_documents_doc_no ON documents(doc_no);

CREATE TABLE IF NOT EXISTS chunks (
    chunk_id     TEXT PRIMARY KEY,
    doc_id       TEXT NOT NULL,
    seq          INTEGER NOT NULL,
    page_from    INTEGER NOT NULL,
    page_to      INTEGER NOT NULL,
    heading_path TEXT,
    text         TEXT NOT NULL,
    char_count   INTEGER NOT NULL,
    kind         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_id);
CREATE INDEX IF NOT EXISTS idx_chunks_seq ON chunks(doc_id, seq);

CREATE TABLE IF NOT EXISTS tasks (
    task_id          TEXT PRIMARY KEY,
    doc_id           TEXT NOT NULL,
    stage            TEXT NOT NULL,
    progress         INTEGER NOT NULL DEFAULT 0,
    message          TEXT,
    status           TEXT NOT NULL,
    remote_service   TEXT,
    remote_task_id   TEXT,
    error            TEXT,
    started_at       TEXT NOT NULL,
    finished_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_tasks_doc ON tasks(doc_id);

CREATE TABLE IF NOT EXISTS wiki_pages (
    slug            TEXT PRIMARY KEY,
    title           TEXT NOT NULL,
    aliases         TEXT,
    summary         TEXT NOT NULL,
    rel_path        TEXT NOT NULL,
    source_doc_ids  TEXT NOT NULL,
    edited_by_human INTEGER NOT NULL DEFAULT 0,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kb_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def get_conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        settings.ensure_dirs()
        _conn = sqlite3.connect(
            settings.db_path, check_same_thread=False, timeout=30, isolation_level=None
        )
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.execute("PRAGMA synchronous=NORMAL")
        _conn.execute("PRAGMA foreign_keys=ON")
        _conn.executescript(SCHEMA)
    return _conn


def query(sql: str, params: Iterable[Any] = ()) -> list[dict]:
    with _lock:
        cur = get_conn().execute(sql, tuple(params))
        return [dict(r) for r in cur.fetchall()]


def query_one(sql: str, params: Iterable[Any] = ()) -> dict | None:
    rows = query(sql, params)
    return rows[0] if rows else None


def execute(sql: str, params: Iterable[Any] = ()) -> None:
    with _lock:
        get_conn().execute(sql, tuple(params))


def executemany(sql: str, seq: Iterable[Iterable[Any]]) -> None:
    with _lock:
        conn = get_conn()
        conn.execute("BEGIN")
        try:
            conn.executemany(sql, seq)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


# ---------------- documents ----------------

DOC_FIELDS = (
    "doc_id",
    "doc_no",
    "file_name",
    "file_path",
    "file_type",
    "size_bytes",
    "page_count",
    "chunk_count",
    "parse_mode",
    "lightrag_doc_ids",
    "graph_status",
    "status",
    "error",
)


def upsert_document(doc: dict) -> None:
    doc = dict(doc)
    doc.setdefault("updated_at", now_iso())
    doc.setdefault("created_at", doc["updated_at"])
    for k in DOC_FIELDS:
        doc.setdefault(k, None)
    execute(
        f"""INSERT INTO documents ({','.join(DOC_FIELDS)}, created_at, updated_at)
            VALUES ({','.join('?' * len(DOC_FIELDS))}, ?, ?)
            ON CONFLICT(doc_id) DO UPDATE SET
              doc_no=excluded.doc_no, file_name=excluded.file_name, file_path=excluded.file_path,
              file_type=excluded.file_type, size_bytes=excluded.size_bytes,
              page_count=COALESCE(excluded.page_count, documents.page_count),
              chunk_count=COALESCE(excluded.chunk_count, documents.chunk_count),
              parse_mode=COALESCE(excluded.parse_mode, documents.parse_mode),
              lightrag_doc_ids=COALESCE(excluded.lightrag_doc_ids, documents.lightrag_doc_ids),
              graph_status=COALESCE(excluded.graph_status, documents.graph_status),
              status=excluded.status, error=excluded.error, updated_at=excluded.updated_at""",
        [doc[k] for k in DOC_FIELDS] + [doc["created_at"], doc["updated_at"]],
    )


def update_document(doc_id: str, **fields: Any) -> None:
    if not fields:
        return
    fields["updated_at"] = now_iso()
    sets = ", ".join(f"{k}=?" for k in fields)
    execute(f"UPDATE documents SET {sets} WHERE doc_id=?", list(fields.values()) + [doc_id])


def get_document(doc_id: str) -> dict | None:
    return query_one("SELECT * FROM documents WHERE doc_id=?", (doc_id,))


def get_document_by_no(doc_no: str) -> dict | None:
    return query_one("SELECT * FROM documents WHERE UPPER(doc_no)=UPPER(?)", (doc_no,))


def list_documents(status: str | None = None, limit: int = 200, offset: int = 0) -> list[dict]:
    if status:
        return query(
            "SELECT * FROM documents WHERE status=? ORDER BY updated_at DESC LIMIT ? OFFSET ?",
            (status, limit, offset),
        )
    return query(
        "SELECT * FROM documents ORDER BY updated_at DESC LIMIT ? OFFSET ?", (limit, offset)
    )


def all_doc_nos() -> list[dict]:
    return query("SELECT doc_id, doc_no, file_name FROM documents WHERE doc_no IS NOT NULL")


def delete_document_row(doc_id: str) -> None:
    with _lock:
        execute("DELETE FROM chunks WHERE doc_id=?", (doc_id,))
        execute("DELETE FROM documents WHERE doc_id=?", (doc_id,))


def count_documents() -> dict:
    row = query_one(
        """SELECT COUNT(*) AS total,
                  SUM(CASE WHEN status='ready' THEN 1 ELSE 0 END) AS ready,
                  SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed
           FROM documents"""
    ) or {}
    return {k: int(v or 0) for k, v in row.items()}


# ---------------- chunks ----------------

def replace_chunks(doc_id: str, chunks: list[dict]) -> None:
    """覆盖写。重试同一阶段时不会产生重复块。"""
    with _lock:
        execute("DELETE FROM chunks WHERE doc_id=?", (doc_id,))
        executemany(
            """INSERT OR REPLACE INTO chunks
               (chunk_id, doc_id, seq, page_from, page_to, heading_path, text, char_count, kind)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            [
                (
                    c["chunk_id"],
                    doc_id,
                    c["seq"],
                    c["page_from"],
                    c["page_to"],
                    c.get("heading_path") or "",
                    c["text"],
                    len(c["text"]),
                    c["kind"],
                )
                for c in chunks
            ],
        )


def get_chunks_by_ids(chunk_ids: list[str]) -> dict[str, dict]:
    if not chunk_ids:
        return {}
    marks = ",".join("?" * len(chunk_ids))
    rows = query(f"SELECT * FROM chunks WHERE chunk_id IN ({marks})", chunk_ids)
    return {r["chunk_id"]: r for r in rows}


def get_doc_chunks(doc_id: str) -> list[dict]:
    return query("SELECT * FROM chunks WHERE doc_id=? ORDER BY seq", (doc_id,))


def count_chunks() -> int:
    row = query_one("SELECT COUNT(*) AS n FROM chunks")
    return int(row["n"]) if row else 0


def search_chunks_by_text(keyword: str, limit: int = 20) -> list[dict]:
    return query(
        "SELECT * FROM chunks WHERE text LIKE ? ORDER BY doc_id, seq LIMIT ?",
        (f"%{keyword}%", limit),
    )


# ---------------- tasks ----------------

def create_task(task: dict) -> None:
    task = dict(task)
    task.setdefault("started_at", now_iso())
    execute(
        """INSERT INTO tasks (task_id, doc_id, stage, progress, message, status,
                              remote_service, remote_task_id, error, started_at, finished_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        [
            task["task_id"],
            task["doc_id"],
            task["stage"],
            task.get("progress", 0),
            task.get("message"),
            task.get("status", "running"),
            task.get("remote_service"),
            task.get("remote_task_id"),
            task.get("error"),
            task["started_at"],
            task.get("finished_at"),
        ],
    )


def update_task(task_id: str, **fields: Any) -> None:
    if not fields:
        return
    if fields.get("status") in {"succeeded", "failed"} and not fields.get("finished_at"):
        fields["finished_at"] = now_iso()
    sets = ", ".join(f"{k}=?" for k in fields)
    execute(f"UPDATE tasks SET {sets} WHERE task_id=?", list(fields.values()) + [task_id])


def get_task(task_id: str) -> dict | None:
    return query_one("SELECT * FROM tasks WHERE task_id=?", (task_id,))


def latest_task(doc_id: str) -> dict | None:
    return query_one(
        "SELECT * FROM tasks WHERE doc_id=? ORDER BY started_at DESC LIMIT 1", (doc_id,)
    )


def running_tasks() -> list[dict]:
    return query("SELECT * FROM tasks WHERE status='running'")


# ---------------- wiki_pages ----------------

def upsert_wiki_page(page: dict) -> None:
    execute(
        """INSERT INTO wiki_pages (slug, title, aliases, summary, rel_path,
                                   source_doc_ids, edited_by_human, updated_at)
           VALUES (?,?,?,?,?,?,?,?)
           ON CONFLICT(slug) DO UPDATE SET
             title=excluded.title, aliases=excluded.aliases, summary=excluded.summary,
             rel_path=excluded.rel_path, source_doc_ids=excluded.source_doc_ids,
             updated_at=excluded.updated_at""",
        [
            page["slug"],
            page["title"],
            json.dumps(page.get("aliases") or [], ensure_ascii=False),
            page["summary"],
            page["rel_path"],
            json.dumps(page.get("source_doc_ids") or [], ensure_ascii=False),
            int(page.get("edited_by_human", 0)),
            page.get("updated_at") or now_iso(),
        ],
    )


def get_wiki_page(slug: str) -> dict | None:
    return query_one("SELECT * FROM wiki_pages WHERE slug=?", (slug,))


def list_wiki_pages() -> list[dict]:
    return query("SELECT * FROM wiki_pages ORDER BY title")


def delete_wiki_page(slug: str) -> None:
    execute("DELETE FROM wiki_pages WHERE slug=?", (slug,))


def count_wiki_pages() -> int:
    row = query_one("SELECT COUNT(*) AS n FROM wiki_pages")
    return int(row["n"]) if row else 0


# ---------------- kb_meta ----------------

def meta_get(key: str) -> str | None:
    row = query_one("SELECT value FROM kb_meta WHERE key=?", (key,))
    return row["value"] if row else None


def meta_set(key: str, value: str) -> None:
    execute(
        "INSERT INTO kb_meta (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
