"""主程序入口：挂路由、托管 web/ 静态页、启动自检。

`python -m app.main` 起来一个进程，占 8000 端口。
MinerU（8001）和 LightRAG（9621）没起时照样能启动，只是对应功能置灰。
"""

from __future__ import annotations

import logging
import os
import sys
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import clients, db
from .config import settings
from .ingest.pipeline import recover_interrupted
from .routers import browse, chat, ingest, system
from .store.vector import chunk_store

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("app")


def _check_emb_dim() -> None:
    stored = db.meta_get("emb_dim")
    current = str(settings.emb_dim)
    if stored and stored != current and (chunk_store.count() or db.count_chunks()):
        raise RuntimeError(
            f"现有索引的向量长度是 {stored}，配置里 EMB_DIM={current}。"
            "两边不一致会让相似度全变成噪声，请改回原值或重建索引（删 data/vectors 与 chunks 表）"
        )
    db.meta_set("emb_dim", current)
    db.meta_set("emb_model", settings.emb_model)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.ensure_dirs()
    db.get_conn()
    _check_emb_dim()
    n = recover_interrupted()
    if n:
        log.warning("有 %s 个入库任务上次被打断，已标记为失败，可在页面上重试", n)
    missing = settings.missing_required()
    if missing:
        log.error("缺少配置项：%s，问答与入库会失败，健康检查会点名", ", ".join(missing))
    log.info("主程序已就绪：http://127.0.0.1:%s", settings.app_port)
    yield
    await clients.close()


app = FastAPI(
    title="液体火箭发动机试验知识问答助手",
    version="0.7.0",
    docs_url="/api/docs",
    lifespan=lifespan,
)

app.include_router(system.router)
app.include_router(ingest.router)
app.include_router(chat.router)
app.include_router(browse.router)


@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
    log.exception("未处理异常：%s", exc)
    return JSONResponse(status_code=500, content={"detail": f"服务内部错误：{exc}"})


# 静态页最后挂，避免吃掉 /api
if settings.web_dir.exists():
    app.mount("/", StaticFiles(directory=str(settings.web_dir), html=True), name="web")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="127.0.0.1", port=settings.app_port, reload=False, log_level="info")
