"""图谱后端：走 LightRAG 服务（127.0.0.1:9621）。

为什么是服务而不是 import SDK：抽取 pipeline 是单实例串行的，塞进主进程
会让"建图 30 分钟"期间问答全部排队；另外两个进程各自的 venv 不会抢依赖。
换回 SDK 时只改这个文件（实现 GraphStore 那六个方法即可）。
"""

from __future__ import annotations

import logging
from typing import Any, Protocol

import httpx

from ..config import settings
from ..db import now_iso

log = logging.getLogger(__name__)


class GraphUnavailable(RuntimeError):
    """服务没起或连不上，调用方据此把图谱模式置灰，而不是报内部错误。"""


class GraphStore(Protocol):
    async def health(self) -> dict: ...
    async def insert(self, doc_no: str, text_with_markers: str) -> str: ...
    async def status(self, track_id: str) -> dict: ...
    async def query(self, question: str, mode: str, top_k: int) -> dict: ...
    async def subgraph(self, entity: str, limit: int) -> dict: ...
    async def delete(self, doc_ids: list[str]) -> None: ...
    async def labels(self) -> list[str]: ...


class HttpGraphStore:
    def __init__(self) -> None:
        self.base = settings.lightrag_api_url.rstrip("/")
        self.timeout = settings.lightrag_timeout

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if settings.lightrag_api_key:
            headers["X-API-Key"] = settings.lightrag_api_key
        return headers

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        url = f"{self.base}{path}"
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout, connect=5.0)) as cli:
                resp = await cli.request(method, url, headers=self._headers(), **kwargs)
        except httpx.HTTPError as exc:
            raise GraphUnavailable(f"连接不上 {self.base}：{exc}") from exc
        if resp.status_code >= 400:
            raise GraphUnavailable(f"{path} 返回 {resp.status_code}：{resp.text[:200]}")
        if not resp.content:
            return {}
        try:
            return resp.json()
        except ValueError:
            return {"raw": resp.text}

    # ---------------- 六个方法 ----------------

    async def health(self) -> dict:
        try:
            data = await self._request("GET", "/health")
        except GraphUnavailable as exc:
            return {"ok": False, "url": self.base, "error": str(exc)}
        core = (data.get("core") or {}) if isinstance(data, dict) else {}
        return {
            "ok": bool(data.get("status") in {"ok", "healthy", "ready"}) if isinstance(data, dict) else False,
            "url": self.base,
            "version": core.get("version") or core.get("lightrag_version"),
            "workspace": core.get("workspace"),
        }

    async def insert(self, doc_no: str, text_with_markers: str) -> str:
        payload = {
            "text": text_with_markers,
            "file_source": doc_no,
            "chunking": {
                "strategy": "fixed_token",
                "params": {
                    "chunk_token_size": settings.lightrag_chunk_tokens,
                    "chunk_overlap_token_size": max(50, settings.lightrag_chunk_tokens // 10),
                },
            },
        }
        data = await self._request("POST", "/documents/text", json=payload)
        track = data.get("track_id") or data.get("task_id")
        if not track:
            raise GraphUnavailable(f"入库请求没有返回 track_id：{str(data)[:200]}")
        return str(track)

    async def status(self, track_id: str) -> dict:
        data = await self._request("GET", f"/documents/track_status/{track_id}")
        docs = data.get("documents") or []
        states = [(d.get("status") or "").lower() for d in docs]
        errors = [d.get("error_msg") for d in docs if d.get("error_msg")]
        if any(s == "failed" for s in states):
            state = "failed"
        elif states and all(s == "processed" for s in states):
            state = "done"
        elif any(s in {"processing", "pending"} for s in states) or not states:
            state = "processing"
        else:
            state = "processing"
        return {
            "state": state,
            "doc_ids": [d.get("id") for d in docs if d.get("id")],
            "chunks": sum(int(d.get("chunks_count") or 0) for d in docs),
            "error": "；".join(str(e) for e in errors[:2]),
        }

    async def query(self, question: str, mode: str, top_k: int) -> dict:
        payload = {
            "query": question,
            "mode": mode,
            "top_k": top_k,
            # 服务端不要自己再排一遍：三路的打分口径必须一致，重排统一由我们做
            "enable_rerank": False,
        }
        data = await self._request("POST", "/query/data", json=payload)
        return data.get("data") or {}

    async def subgraph(self, entity: str, limit: int = 20) -> dict:
        data = await self._request(
            "GET", "/graphs", params={"label": entity, "max_depth": 2, "max_nodes": max(limit, 50)}
        )
        return data or {}

    async def delete(self, doc_ids: list[str]) -> None:
        if not doc_ids:
            return
        await self._request(
            "DELETE",
            "/documents/delete_document",
            json={"doc_ids": doc_ids, "delete_file": True, "delete_llm_cache": True},
        )

    async def labels(self) -> list[str]:
        data = await self._request("GET", "/graph/label/list")
        if isinstance(data, list):
            return [str(x) for x in data]
        return [str(x) for x in (data.get("labels") or [])] if isinstance(data, dict) else []

    async def pipeline_status(self) -> dict:
        try:
            return await self._request("GET", "/documents/pipeline_status")
        except GraphUnavailable:
            return {}


def get_graph_store() -> GraphStore:
    backend = (settings.graph_backend or "http").lower()
    if backend != "http":
        # 方案 3.4 留的后路：sdk 实现要另装 lightrag-hku，当前不提供
        raise GraphUnavailable(f"GRAPH_BACKEND={backend} 暂未实现，请改成 http")
    return HttpGraphStore()


graph_store: GraphStore = get_graph_store()
