"""集中读取 .env，暴露一个单例 settings。

原则：这里只负责"读到值并检查是否齐"，不做任何网络请求。
缺配置时不让整个进程起不来——健康检查会点名，问答按钮会置灰，
上传区会禁用，人还能看见是哪一项没填。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env", override=False)


def _get(key: str, default: str = "") -> str:
    return (os.getenv(key) or default).strip()


def _int(key: str, default: int) -> int:
    raw = _get(key)
    if not raw:
        return default
    try:
        return int(float(raw))
    except ValueError:
        return default


def _float(key: str, default: float) -> float:
    raw = _get(key)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _bool(key: str, default: bool) -> bool:
    raw = _get(key).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    # ---- 大模型 ----
    llm_base_url: str = field(default_factory=lambda: _get("LLM_BASE_URL"))
    llm_api_key: str = field(default_factory=lambda: _get("LLM_API_KEY"))
    llm_model: str = field(default_factory=lambda: _get("LLM_MODEL", "deepseek-chat"))
    llm_timeout: int = field(default_factory=lambda: _int("LLM_TIMEOUT", 120))
    llm_max_concurrency: int = field(default_factory=lambda: _int("LLM_MAX_CONCURRENCY", 4))

    # ---- 嵌入 ----
    emb_base_url: str = field(default_factory=lambda: _get("EMB_BASE_URL"))
    emb_api_key: str = field(default_factory=lambda: _get("EMB_API_KEY"))
    emb_model: str = field(default_factory=lambda: _get("EMB_MODEL", "BAAI/bge-m3"))
    emb_dim: int = field(default_factory=lambda: _int("EMB_DIM", 1024))
    emb_batch: int = field(default_factory=lambda: _int("EMB_BATCH", 16))

    # ---- 重排 ----
    rerank_base_url: str = field(default_factory=lambda: _get("RERANK_BASE_URL"))
    rerank_api_key: str = field(default_factory=lambda: _get("RERANK_API_KEY"))
    rerank_model: str = field(default_factory=lambda: _get("RERANK_MODEL", "BAAI/bge-reranker-v2-m3"))

    # ---- 检索参数 ----
    vector_top_k: int = field(default_factory=lambda: _int("VECTOR_TOP_K", 12))
    graph_top_k: int = field(default_factory=lambda: _int("GRAPH_TOP_K", 30))
    wiki_top_pages: int = field(default_factory=lambda: _int("WIKI_TOP_PAGES", 3))
    rerank_top_n: int = field(default_factory=lambda: _int("RERANK_TOP_N", 6))
    # 只是"完全不相关"的硬下限，不是"能不能回答"的门槛，详见方案 4.6
    rerank_min_score: float = field(default_factory=lambda: _float("RERANK_MIN_SCORE", 0.05))

    # ---- MinerU 解析服务 ----
    mineru_api_url: str = field(default_factory=lambda: _get("MINERU_API_URL", "http://127.0.0.1:8001"))
    mineru_api_key: str = field(default_factory=lambda: _get("MINERU_API_KEY"))
    mineru_timeout: int = field(default_factory=lambda: _int("MINERU_TIMEOUT", 3600))
    mineru_poll_sec: float = field(default_factory=lambda: _float("MINERU_POLL_SEC", 3))
    mineru_max_pages: int = field(default_factory=lambda: _int("MINERU_MAX_PAGES", 200))
    mineru_sec_per_page: float = field(default_factory=lambda: _float("MINERU_SEC_PER_PAGE", 2))

    # ---- LightRAG 图谱服务 ----
    graph_backend: str = field(default_factory=lambda: _get("GRAPH_BACKEND", "http"))
    lightrag_api_url: str = field(default_factory=lambda: _get("LIGHTRAG_API_URL", "http://127.0.0.1:9621"))
    lightrag_api_key: str = field(default_factory=lambda: _get("LIGHTRAG_API_KEY"))
    lightrag_query_mode: str = field(default_factory=lambda: _get("LIGHTRAG_QUERY_MODE", "mix"))
    lightrag_timeout: int = field(default_factory=lambda: _int("LIGHTRAG_TIMEOUT", 60))
    lightrag_chunk_tokens: int = field(default_factory=lambda: _int("LIGHTRAG_CHUNK_TOKENS", 700))

    # ---- Wiki ----
    wiki_max_pages: int = field(default_factory=lambda: _int("WIKI_MAX_PAGES", 40))

    # ---- 服务 ----
    max_upload_mb: int = field(default_factory=lambda: _int("MAX_UPLOAD_MB", 100))
    app_port: int = field(default_factory=lambda: _int("APP_PORT", 8000))
    data_dir_raw: str = field(default_factory=lambda: _get("DATA_DIR", "./data"))

    # ---- 路径（派生量，统一在此算，别处不要自己拼）----
    root: Path = field(default_factory=lambda: ROOT)

    @property
    def data_dir(self) -> Path:
        p = Path(self.data_dir_raw)
        return p if p.is_absolute() else (ROOT / p)

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def mineru_dir(self) -> Path:
        return self.data_dir / "mineru"

    @property
    def vectors_dir(self) -> Path:
        return self.data_dir / "vectors"

    @property
    def wiki_dir(self) -> Path:
        return self.data_dir / "wiki"

    @property
    def wiki_pages_dir(self) -> Path:
        return self.wiki_dir / "pages"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "kb.sqlite3"

    @property
    def web_dir(self) -> Path:
        return ROOT / "web"

    def ensure_dirs(self) -> None:
        for p in (
            self.data_dir,
            self.uploads_dir,
            self.mineru_dir,
            self.vectors_dir,
            self.wiki_dir,
            self.wiki_pages_dir,
        ):
            p.mkdir(parents=True, exist_ok=True)

    # ---- 自检 ----
    def missing_required(self) -> list[str]:
        """返回缺失的必填项（环境变量名），空列表表示齐了。"""
        checks = {
            "LLM_BASE_URL": self.llm_base_url,
            "LLM_API_KEY": self.llm_api_key,
            "EMB_BASE_URL": self.emb_base_url,
            "EMB_API_KEY": self.emb_api_key,
            "RERANK_BASE_URL": self.rerank_base_url,
            "RERANK_API_KEY": self.rerank_api_key,
        }
        return [k for k, v in checks.items() if not v]

    def masked(self, value: str) -> str:
        if not value:
            return ""
        return value[:6] + "****" + value[-4:] if len(value) > 12 else "****"


settings = Settings()
