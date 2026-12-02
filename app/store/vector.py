"""向量索引：numpy 暴力检索 + 两个文件落盘。

为什么不用 ChromaDB：本项目最多几千到几万个 500 字块，归一化后一次
矩阵乘就是几毫秒，性能不是瓶颈；而 chromadb 会连带拉进 onnxruntime、
grpcio、opentelemetry 一堆包（200 MB 以上），在这台装 mineru 都要跑半小时
的机器上不划算。接口按"集合"抽象，将来要换 Chroma 只改这个文件。

落盘结构（每个集合两份文件）：
  data/vectors/{name}.jsonl   每行 {"id","text","meta"}
  data/vectors/{name}.npy     行序与 jsonl 一致的归一化向量
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from ..config import settings

_lock = threading.RLock()


@dataclass
class Hit:
    id: str
    text: str
    meta: dict
    score: float


@dataclass
class _Collection:
    name: str
    ids: list[str] = field(default_factory=list)
    texts: list[str] = field(default_factory=list)
    metas: list[dict] = field(default_factory=list)
    matrix: np.ndarray = field(default_factory=lambda: np.zeros((0, 0), dtype=np.float32))
    loaded: bool = False


class VectorStore:
    def __init__(self, name: str):
        self.name = name
        self._col = _Collection(name=name)
        self._dir = settings.vectors_dir

    # ---------------- 文件 ----------------

    @property
    def _jsonl(self) -> Path:
        return self._dir / f"{self.name}.jsonl"

    @property
    def _npy(self) -> Path:
        return self._dir / f"{self.name}.npy"

    def _load(self) -> None:
        if self._col.loaded:
            return
        self._dir.mkdir(parents=True, exist_ok=True)
        ids: list[str] = []
        texts: list[str] = []
        metas: list[dict] = []
        if self._jsonl.exists():
            with self._jsonl.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    ids.append(row["id"])
                    texts.append(row.get("text", ""))
                    metas.append(row.get("meta") or {})
        matrix = np.zeros((0, settings.emb_dim), dtype=np.float32)
        if self._npy.exists():
            loaded = np.load(self._npy)
            if loaded.shape[0] == len(ids):
                matrix = loaded.astype(np.float32)
            else:
                # 文件对不上（手工删过某一份），以 jsonl 为准，向量作废
                matrix = np.zeros((0, settings.emb_dim), dtype=np.float32)
        self._col = _Collection(self.name, ids, texts, metas, matrix, True)

    def _persist(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        tmp = self._jsonl.with_suffix(".jsonl.tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            for i, _id in enumerate(self._col.ids):
                fh.write(
                    json.dumps(
                        {"id": _id, "text": self._col.texts[i], "meta": self._col.metas[i]},
                        ensure_ascii=False,
                    )
                    + "\n"
                )
        tmp.replace(self._jsonl)
        np.save(self._npy, self._col.matrix)

    # ---------------- 写 ----------------

    def upsert(self, ids: list[str], texts: list[str], metas: list[dict], vectors: np.ndarray) -> None:
        if not ids:
            return
        with _lock:
            self._load()
            existing = {cid: i for i, cid in enumerate(self._col.ids)}
            new_ids: list[str] = []
            new_texts: list[str] = []
            new_metas: list[dict] = []
            new_vecs: list[np.ndarray] = []

            for i, cid in enumerate(ids):
                vec = vectors[i]
                if cid in existing:
                    pos = existing[cid]
                    self._col.texts[pos] = texts[i]
                    self._col.metas[pos] = metas[i]
                    if self._col.matrix.shape[0] > pos:
                        self._col.matrix[pos] = vec
                else:
                    new_ids.append(cid)
                    new_texts.append(texts[i])
                    new_metas.append(metas[i])
                    new_vecs.append(vec)

            if new_ids:
                # 矩阵列数可能与当前集合不一致（换过嵌入模型），以新向量为准重建
                if self._col.matrix.shape[0] and self._col.matrix.shape[1] != new_vecs[0].shape[0]:
                    self._col.matrix = np.zeros((len(self._col.ids), new_vecs[0].shape[0]), dtype=np.float32)
                self._col.ids.extend(new_ids)
                self._col.texts.extend(new_texts)
                self._col.metas.extend(new_metas)
                self._col.matrix = np.vstack([self._col.matrix, np.vstack(new_vecs)])
            self._persist()

    def delete_doc(self, doc_id: str) -> int:
        with _lock:
            self._load()
            keep = [i for i, m in enumerate(self._col.metas) if m.get("doc_id") != doc_id]
            removed = len(self._col.ids) - len(keep)
            if removed:
                self._col.ids = [self._col.ids[i] for i in keep]
                self._col.texts = [self._col.texts[i] for i in keep]
                self._col.metas = [self._col.metas[i] for i in keep]
                self._col.matrix = (
                    self._col.matrix[keep] if keep else np.zeros((0, settings.emb_dim), np.float32)
                )
                self._persist()
            return removed

    def delete_ids(self, ids: list[str]) -> int:
        if not ids:
            return 0
        with _lock:
            self._load()
            drop = set(ids)
            keep = [i for i, cid in enumerate(self._col.ids) if cid not in drop]
            removed = len(self._col.ids) - len(keep)
            if removed:
                self._col.ids = [self._col.ids[i] for i in keep]
                self._col.texts = [self._col.texts[i] for i in keep]
                self._col.metas = [self._col.metas[i] for i in keep]
                self._col.matrix = (
                    self._col.matrix[keep] if keep else np.zeros((0, settings.emb_dim), np.float32)
                )
                self._persist()
            return removed

    # ---------------- 读 ----------------

    def query(
        self,
        vector: np.ndarray,
        top_k: int = 10,
        doc_ids: list[str] | None = None,
        min_score: float = -1.0,
    ) -> list[Hit]:
        with _lock:
            self._load()
            if not self._col.ids or self._col.matrix.shape[0] == 0:
                return []
            scores = self._col.matrix @ vector.reshape(-1)
            idx = np.argsort(-scores)
            hits: list[Hit] = []
            for i in idx:
                if len(hits) >= top_k:
                    break
                meta = self._col.metas[int(i)]
                if doc_ids and meta.get("doc_id") not in doc_ids:
                    continue
                score = float(scores[int(i)])
                if score < min_score:
                    continue
                hits.append(Hit(self._col.ids[int(i)], self._col.texts[int(i)], meta, score))
            return hits

    def count(self) -> int:
        with _lock:
            self._load()
            return len(self._col.ids)

    def dim(self) -> int | None:
        with _lock:
            self._load()
            return int(self._col.matrix.shape[1]) if self._col.matrix.shape[0] else None


chunk_store = VectorStore("chunks")
wiki_store = VectorStore("wiki_pages")
