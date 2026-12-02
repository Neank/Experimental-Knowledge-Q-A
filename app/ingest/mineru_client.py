"""调 MinerU 解析服务（8001）：提交 → 上传 → 轮询 → 取 zip → 解到 data/mineru/{doc_id}/。

三条来自实际的约定：
1. 服务端的上传/任务索引都是进程内状态，重启即失效，所以一拿到产物就立刻落盘；
2. 轮询拿到 404 且本地没有产物时，按 sha256 重新提交（同 sha256 会秒传），不判永久失败；
3. 页级进度拿不到，只给"已用 X 分，预计还需 Y 分"，不假造页码。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import time
import zipfile
from pathlib import Path
from typing import Callable

import httpx

from ..config import settings

log = logging.getLogger(__name__)


class ParseError(RuntimeError):
    def __init__(self, message: str, stage: str = "parse"):
        super().__init__(message)
        self.message = message
        self.stage = stage


def _headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if settings.mineru_api_key:
        headers["Authorization"] = f"Bearer {settings.mineru_api_key}"
    return headers


def artifacts_dir(doc_id: str) -> Path:
    return settings.mineru_dir / doc_id


def has_artifacts(doc_id: str) -> bool:
    d = artifacts_dir(doc_id)
    return (d / "structured_content.json").exists()


async def health() -> dict:
    url = f"{settings.mineru_api_url.rstrip('/')}/v1/health"
    try:
        async with httpx.AsyncClient(timeout=5.0) as cli:
            resp = await cli.get(url)
        if resp.status_code == 200:
            data = resp.json()
            tiers = await _tiers()
            return {
                "ok": True,
                "url": settings.mineru_api_url,
                "version": data.get("version"),
                "tier": tiers.get("default_tier"),
                "tiers": tiers.get("tiers"),
            }
        return {"ok": False, "url": settings.mineru_api_url, "error": f"HTTP {resp.status_code}"}
    except httpx.HTTPError as exc:
        return {"ok": False, "url": settings.mineru_api_url, "error": f"连接被拒绝，服务未启动（{exc}）"}


async def _tiers() -> dict:
    """服务端只暴露当前实际可用的档位：启动参数是 --tier flash 时这里就只有 flash。

    这也是"档位守规"最直接的现场证据——配置里写什么都没用，以它回填的为准。
    """
    try:
        async with httpx.AsyncClient(timeout=5.0) as cli:
            resp = await cli.get(f"{settings.mineru_api_url.rstrip('/')}/v1/tiers")
        if resp.status_code != 200:
            return {}
        data = resp.json()
        items = data.get("data") or data.get("tiers") or []
        names = [
            (t.get("id") or t.get("name") or t.get("tier"))
            for t in items
            if isinstance(t, dict)
        ]
        names = [n for n in names if n]
        return {"tiers": names or None, "default_tier": names[0] if names else None}
    except httpx.HTTPError:
        return {}


async def parse_file(
    doc_id: str,
    file_path: Path,
    file_name: str,
    *,
    on_progress: Callable[[str], None] | None = None,
    pages_hint: int | None = None,
) -> dict:
    """解析一份文档，返回 {"page_count","parse_mode","tier","dir"}。失败抛 ParseError。"""
    out_dir = artifacts_dir(doc_id)
    out_dir.mkdir(parents=True, exist_ok=True)

    raw = file_path.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    started = time.monotonic()
    deadline = started + settings.mineru_timeout

    def tick(msg: str) -> None:
        if on_progress:
            on_progress(msg)

    base = settings.mineru_api_url.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=10.0)) as cli:
            # 1. 建任务。档位由服务端启动参数定死，这里不传 tier，避免"某处漏传就默认跑 VLM"
            body = {
                "ocr_mode": "auto",
                "output_formats": ["default"],
                "files": [{"file_name": file_name, "bytes": len(raw), "sha256sum": sha}],
            }
            resp = await cli.post(f"{base}/v1/tasks", json=body, headers=_headers())
            if resp.status_code >= 400:
                raise ParseError(f"提交解析任务失败：{resp.status_code} {resp.text[:200]}")
            created = resp.json()
            task_id = created["task_id"]
            file_obj = (created.get("files") or [{}])[0]
            file_id = file_obj.get("file_id")
            if not file_id:
                raise ParseError("解析服务没有返回 file_id")

            # 2. 上传原件。地址和请求头都用服务端给的那一份
            upload = file_obj.get("upload") or {}
            up_url = upload.get("url") or f"{base}/v1/tasks/{task_id}/uploads/{file_id}"
            up_headers = upload.get("headers") or {"Content-Type": "application/octet-stream"}
            up = await cli.put(up_url, content=raw, headers=up_headers)
            if up.status_code >= 400:
                raise ParseError(f"上传原件失败：{up.status_code} {up.text[:200]}")

            # 3. 轮询
            tick("已提交，排队中")
            result_url: str | None = None
            last_state = ""
            while True:
                if time.monotonic() > deadline:
                    raise ParseError(
                        f"MinerU 解析超时（{settings.mineru_timeout} s），"
                        "可放宽 MINERU_TIMEOUT 或把这本册子拆成两半再传"
                    )
                try:
                    st = await cli.get(f"{base}/v1/tasks/{task_id}", headers=_headers())
                except httpx.HTTPError as exc:
                    raise ParseError(f"轮询解析任务失败：{exc}") from exc
                if st.status_code == 404:
                    # 服务重启过：本地没有产物就重投一次（同 sha256 秒传）
                    tick("解析服务重启过，正在重新提交")
                    return await _resubmit_once(cli, base, doc_id, file_path, file_name, on_progress, deadline)
                if st.status_code >= 400:
                    raise ParseError(f"查询解析任务失败：{st.status_code} {st.text[:200]}")

                detail = st.json()
                state = detail.get("status")
                files = detail.get("files") or []
                one = files[0] if files else {}
                if state != last_state:
                    last_state = state
                    log.info("mineru task %s -> %s", task_id, state)

                if state in {"completed", "partial"} and one.get("result_url"):
                    result_url = one["result_url"]
                    break
                if state in {"failed", "canceled"}:
                    err = (one.get("error") or {}) if isinstance(one.get("error"), dict) else {}
                    msg = err.get("message") or detail.get("error") or "解析失败"
                    if "model" in str(msg).lower() or "模型" in str(msg):
                        raise ParseError("解析模型未就绪，请在 services/mineru 下执行 mineru-kit models verify")
                    raise ParseError(f"解析服务返回失败：{msg}")

                elapsed = time.monotonic() - started
                tick(_progress_text(elapsed, pages_hint))
                await asyncio.sleep(settings.mineru_poll_sec)

            # 4. 立刻取产物落盘
            if result_url.startswith("/"):
                result_url = base + result_url
            content = await cli.get(result_url, timeout=httpx.Timeout(300.0))
            if content.status_code >= 400:
                raise ParseError(f"下载解析产物失败：{content.status_code}")
            _extract(content.content, out_dir)
    except httpx.ConnectError as exc:
        raise ParseError(
            f"解析服务未启动（{settings.mineru_api_url}），先运行 scripts\\start-all.ps1"
        ) from exc
    except httpx.HTTPError as exc:
        raise ParseError(f"与解析服务通信失败：{exc}") from exc

    meta = read_meta(doc_id)
    meta["dir"] = str(out_dir)
    return meta


async def _resubmit_once(cli, base, doc_id, file_path, file_name, on_progress, deadline) -> dict:
    """服务重启导致 task 失效时的补救：重新提交一次，仍在超时窗口内。"""
    if has_artifacts(doc_id):
        return read_meta(doc_id)
    await asyncio.sleep(1.0)
    return await parse_file(doc_id, file_path, file_name, on_progress=on_progress)


def _progress_text(elapsed: float, pages: int | None) -> str:
    used = f"已用 {int(elapsed // 60)} 分 {int(elapsed % 60)} 秒" if elapsed >= 60 else f"已用 {int(elapsed)} 秒"
    if pages:
        remain = max(0.0, pages * settings.mineru_sec_per_page - elapsed)
        if remain >= 30:
            return f"正在解析（flash 档，{used}，预计还需约 {int(remain // 60) + 1} 分钟）"
    return f"正在解析（flash 档，{used}）"


def _extract(payload: bytes, out_dir: Path) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as zf:
            for member in zf.namelist():
                # 防 zip slip
                target = (out_dir / member).resolve()
                if not str(target).startswith(str(out_dir.resolve())):
                    continue
                if member.endswith("/"):
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member) as src, target.open("wb") as dst:
                    dst.write(src.read())
    except zipfile.BadZipFile as exc:
        raise ParseError("解析产物不是有效的 zip，服务可能返回了错误页") from exc


def read_meta(doc_id: str) -> dict:
    path = artifacts_dir(doc_id) / "structured_content.json"
    if not path.exists():
        raise ParseError("解析产物缺失（structured_content.json 不存在）")
    data = json.loads(path.read_text(encoding="utf-8"))
    meta = data.get("metadata") or {}
    doc = meta.get("document") or {}
    ext = (data.get("extensions") or {}).get("mineru") or {}
    return {
        "page_count": int(doc.get("page_count") or len(data.get("pages") or []) or 0),
        "parse_mode": ext.get("parse_mode") or "txt",
        "tier": ext.get("tier") or "flash",
        "title": doc.get("title") or "",
        "is_full_document": bool(data.get("is_full_document", True)),
    }
