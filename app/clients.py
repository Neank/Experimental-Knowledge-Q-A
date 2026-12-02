"""三个外部模型的调用（DeepSeek 作答 / bge-m3 嵌入 / bge-reranker 重排）。

都是 OpenAI 兼容的 HTTP 接口，所以共用一个 httpx.AsyncClient。
本机服务（127.0.0.1）走 NO_PROXY，不会误经系统代理。
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import AsyncIterator

import httpx
import numpy as np

from .config import settings

log = logging.getLogger(__name__)

_client: httpx.AsyncClient | None = None
_llm_gate: asyncio.Semaphore | None = None


def client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(settings.llm_timeout, connect=10.0))
    return _client


def llm_gate() -> asyncio.Semaphore:
    global _llm_gate
    if _llm_gate is None:
        _llm_gate = asyncio.Semaphore(max(1, settings.llm_max_concurrency))
    return _llm_gate


async def close() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


class ModelError(RuntimeError):
    """把 HTTP 层的错误翻成一句人能看懂的话，交给上层写进 error 事件。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


async def _post_json(url: str, key: str, payload: dict, timeout: float) -> dict:
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    last: Exception | None = None
    for attempt in range(3):
        try:
            resp = await client().post(url, json=payload, headers=headers, timeout=timeout)
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                await asyncio.sleep(1.5 * (attempt + 1))
                last = ModelError("UPSTREAM_BUSY", f"上游返回 {resp.status_code}")
                continue
            detail = resp.text[:300]
            raise ModelError("UPSTREAM_ERROR", f"{resp.status_code} {detail}")
        except httpx.TimeoutException as exc:
            last = exc
            if attempt < 2:
                await asyncio.sleep(1.0 * (attempt + 1))
                continue
            raise ModelError("LLM_TIMEOUT", f"调用超时（{int(timeout)} s）") from exc
        except httpx.HTTPError as exc:
            raise ModelError("NETWORK_ERROR", f"连接失败：{exc}") from exc
    raise ModelError("UPSTREAM_ERROR", str(last or "未知错误"))


# ---------------------------------------------------------------- 大模型

async def chat(messages: list[dict], *, temperature: float = 0.1, max_tokens: int = 2048) -> str:
    if not settings.llm_base_url or not settings.llm_api_key:
        raise ModelError("CONFIG_MISSING", "LLM_BASE_URL 或 LLM_API_KEY 未配置")
    payload = {
        "model": settings.llm_model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
    }
    async with llm_gate():
        data = await _post_json(
            f"{settings.llm_base_url.rstrip('/')}/chat/completions",
            settings.llm_api_key,
            payload,
            settings.llm_timeout,
        )
    try:
        return data["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError) as exc:
        raise ModelError("BAD_RESPONSE", "模型返回结构异常") from exc


async def chat_stream(messages: list[dict], *, temperature: float = 0.1) -> AsyncIterator[str]:
    if not settings.llm_base_url or not settings.llm_api_key:
        raise ModelError("CONFIG_MISSING", "LLM_BASE_URL 或 LLM_API_KEY 未配置")
    payload = {
        "model": settings.llm_model,
        "messages": messages,
        "temperature": temperature,
        "stream": True,
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {settings.llm_api_key}",
        "Accept": "text/event-stream",
    }
    url = f"{settings.llm_base_url.rstrip('/')}/chat/completions"
    async with llm_gate():
        try:
            async with client().stream(
                "POST", url, json=payload, headers=headers, timeout=settings.llm_timeout
            ) as resp:
                if resp.status_code != 200:
                    body = (await resp.aread()).decode("utf-8", "ignore")[:300]
                    raise ModelError("UPSTREAM_ERROR", f"{resp.status_code} {body}")
                async for raw in resp.aiter_lines():
                    if not raw or not raw.startswith("data:"):
                        continue
                    data = raw[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        obj = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    choices = obj.get("choices") or []
                    if not choices:
                        continue
                    piece = (choices[0].get("delta") or {}).get("content")
                    if piece:
                        yield piece
        except httpx.TimeoutException as exc:
            raise ModelError("LLM_TIMEOUT", f"生成超时（{settings.llm_timeout} s）") from exc
        except httpx.HTTPError as exc:
            raise ModelError("NETWORK_ERROR", f"连接失败：{exc}") from exc


# ---------------------------------------------------------------- 嵌入

async def embed(texts: list[str]) -> np.ndarray:
    if not texts:
        return np.zeros((0, settings.emb_dim), dtype=np.float32)
    if not settings.emb_base_url or not settings.emb_api_key:
        raise ModelError("CONFIG_MISSING", "EMB_BASE_URL 或 EMB_API_KEY 未配置")

    vectors: list[list[float]] = []
    batch = max(1, settings.emb_batch)
    for start in range(0, len(texts), batch):
        chunk = [t[:6000] if t else " " for t in texts[start : start + batch]]
        data = await _post_json(
            f"{settings.emb_base_url.rstrip('/')}/embeddings",
            settings.emb_api_key,
            {"model": settings.emb_model, "input": chunk, "encoding_format": "float"},
            60.0,
        )
        items = sorted(data.get("data") or [], key=lambda d: d.get("index", 0))
        if len(items) != len(chunk):
            raise ModelError("BAD_RESPONSE", "嵌入返回条数与提交条数不一致")
        vectors.extend(item["embedding"] for item in items)

    arr = np.asarray(vectors, dtype=np.float32)
    if arr.shape[1] != settings.emb_dim:
        raise ModelError(
            "DIM_MISMATCH",
            f"嵌入长度 {arr.shape[1]} 与 EMB_DIM={settings.emb_dim} 不一致，请核对模型或改配置",
        )
    # 向量归一化后，点积即余弦相似度
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return arr / norms


# ---------------------------------------------------------------- 重排

async def rerank(query: str, documents: list[str], top_n: int | None = None) -> list[tuple[int, float]]:
    """返回 [(原始下标, 分数)]，按分数降序。不改动传入列表的顺序。"""
    if not documents:
        return []
    if not settings.rerank_base_url or not settings.rerank_api_key:
        raise ModelError("CONFIG_MISSING", "RERANK_BASE_URL 或 RERANK_API_KEY 未配置")

    pairs: list[tuple[int, float]] = []
    batch = 64
    for start in range(0, len(documents), batch):
        part = documents[start : start + batch]
        data = await _post_json(
            f"{settings.rerank_base_url.rstrip('/')}/rerank",
            settings.rerank_api_key,
            {
                "model": settings.rerank_model,
                "query": query,
                "documents": part,
                "top_n": len(part),
                "return_documents": False,
            },
            60.0,
        )
        for item in data.get("results") or []:
            idx = int(item.get("index", 0)) + start
            pairs.append((idx, float(item.get("relevance_score", 0.0))))
    pairs.sort(key=lambda p: p[1], reverse=True)
    return pairs[:top_n] if top_n else pairs


# ---------------------------------------------------------------- 连通性自检

async def probe_llm() -> dict:
    try:
        text = await chat([{"role": "user", "content": "回复两个字：收到"}], max_tokens=8)
        return {"ok": True, "model": settings.llm_model, "sample": text.strip()[:20]}
    except ModelError as exc:
        return {"ok": False, "model": settings.llm_model, "error": exc.message, "code": exc.code}


async def probe_embedding() -> dict:
    try:
        arr = await embed(["连通性检查"])
        return {"ok": True, "model": settings.emb_model, "dim": int(arr.shape[1])}
    except ModelError as exc:
        return {"ok": False, "model": settings.emb_model, "error": exc.message, "code": exc.code}


async def probe_rerank() -> dict:
    try:
        pairs = await rerank("涡轮泵出口压力脉动", ["涡轮泵出口压力出现 12 Hz 脉动", "与本问题无关的句子"])
        return {"ok": True, "model": settings.rerank_model, "top_score": round(pairs[0][1], 4) if pairs else None}
    except ModelError as exc:
        return {"ok": False, "model": settings.rerank_model, "error": exc.message, "code": exc.code}
