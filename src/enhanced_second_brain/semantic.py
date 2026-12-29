"""Optional local multilingual embedding sidecar (strictly off default startup).

Uses ONNX Runtime via fastembed when explicitly installed (`pip install .[semantic]`)
and enabled. Computes vectors only for changed section content hashes, stores them
in a disposable SQLite file under `_meta/cache/esb-vectors.sqlite3`, and degrades
cleanly to pure lexical retrieval whenever absent, disabled, or unavailable.
"""

from __future__ import annotations

import array
import math
import sqlite3
import time
from pathlib import Path
from typing import Any

from .config import Settings

DEFAULT_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
_EMBEDDER_CACHE: dict[str, Any] = {}


def vector_db_path(vault: Path) -> Path:
    return vault / "_meta" / "cache" / "esb-vectors.sqlite3"


def is_available() -> bool:
    try:
        import importlib.util

        return importlib.util.find_spec("fastembed") is not None
    except Exception:
        return False


def _connect_vectors(vault: Path) -> sqlite3.Connection:
    path = vector_db_path(vault)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=2)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=2000")
    conn.execute("PRAGMA secure_delete=ON")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS section_vectors (
          section_id TEXT PRIMARY KEY,
          path TEXT NOT NULL,
          content_hash TEXT NOT NULL,
          model TEXT NOT NULL,
          dim INTEGER NOT NULL,
          vector BLOB NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_section_vectors_path ON section_vectors(path);
        """
    )
    return conn


def _get_embedder(model_name: str, *, local_files_only: bool = False) -> Any:
    if model_name in _EMBEDDER_CACHE:
        return _EMBEDDER_CACHE[model_name]
    from fastembed import TextEmbedding

    embedder = TextEmbedding(model_name=model_name, local_files_only=local_files_only)
    _EMBEDDER_CACHE[model_name] = embedder
    return embedder


def _pack(vec: Any) -> tuple[int, bytes]:
    arr = array.array("f", (float(x) for x in vec))
    # L2 normalize on write so cosine similarity is a single dot product.
    norm = math.sqrt(sum(v * v for v in arr)) or 1.0
    if abs(norm - 1.0) > 1e-5:
        arr = array.array("f", (v / norm for v in arr))
    return len(arr), arr.tobytes()


def _dot_blob(query_arr: array.array, blob: bytes) -> float:
    vec = array.array("f")
    vec.frombytes(blob)
    if len(vec) != len(query_arr):
        return 0.0
    return float(sum(a * b for a, b in zip(query_arr, vec)))


def sync_vectors(
    settings: Settings,
    *,
    model_name: str = DEFAULT_MODEL,
    local_files_only: bool = False,
) -> dict[str, Any]:
    """Incrementally embed only new or changed sections from the main SQLite index."""
    if not is_available():
        return {
            "available": False,
            "synced": False,
            "reason": "fastembed not installed; lexical fallback active",
        }
    from .index import connect

    t0 = time.perf_counter()
    main_conn = connect(settings.vault)
    try:
        rows = main_conn.execute(
            """
            SELECT s.section_id, s.path, s.content_hash, d.title, s.heading_path, s.body
            FROM sections s
            JOIN documents d ON d.path = s.path
            """
        ).fetchall()
    finally:
        main_conn.close()

    vec_conn = _connect_vectors(settings.vault)
    try:
        existing = {
            r["section_id"]: (r["content_hash"], r["model"])
            for r in vec_conn.execute("SELECT section_id, content_hash, model FROM section_vectors")
        }
        current_ids = {r["section_id"] for r in rows}
        removed = 0
        for stale_id in sorted(existing.keys() - current_ids):
            vec_conn.execute("DELETE FROM section_vectors WHERE section_id = ?", (stale_id,))
            removed += 1

        to_embed = []
        for r in rows:
            prev = existing.get(r["section_id"])
            if prev and prev[0] == r["content_hash"] and prev[1] == model_name:
                continue
            to_embed.append(r)

        embedded = 0
        cold_start_ms = 0.0
        if to_embed:
            t_load = time.perf_counter()
            embedder = _get_embedder(model_name, local_files_only=local_files_only)
            cold_start_ms = (time.perf_counter() - t_load) * 1000.0
            prefix = "passage: " if "e5" in model_name.lower() else ""
            texts = [
                f"{prefix}{r['title']} | {r['heading_path']}\n{r['body'][:1200]}"
                for r in to_embed
            ]
            vectors = list(embedder.embed(texts))
            for r, vec in zip(to_embed, vectors):
                dim, blob = _pack(vec)
                vec_conn.execute(
                    """
                    INSERT OR REPLACE INTO section_vectors(section_id, path, content_hash, model, dim, vector)
                    VALUES(?, ?, ?, ?, ?, ?)
                    """,
                    (r["section_id"], r["path"], r["content_hash"], model_name, dim, blob),
                )
                embedded += 1
        vec_conn.commit()
    finally:
        vec_conn.close()

    return {
        "available": True,
        "synced": True,
        "model": model_name,
        "embedded": embedded,
        "removed": removed,
        "unchanged": len(rows) - embedded,
        "cold_start_ms": round(cold_start_ms, 2),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "db_bytes": vector_db_path(settings.vault).stat().st_size if vector_db_path(settings.vault).exists() else 0,
    }


def vector_search(
    settings: Settings,
    query_text: str,
    *,
    limit: int = 20,
    model_name: str = DEFAULT_MODEL,
    local_files_only: bool = True,
    candidate_paths: set[str] | None = None,
) -> list[tuple[str, str, float]]:
    """Return [(section_id, path, cosine_score)] or [] on lexical fallback."""
    db_path = vector_db_path(settings.vault)
    if not db_path.exists() or not is_available():
        return []
    try:
        embedder = _get_embedder(model_name, local_files_only=local_files_only)
        prefix = "query: " if "e5" in model_name.lower() else ""
        q_vec = next(iter(embedder.embed([prefix + query_text])))
        dim, q_blob = _pack(q_vec)
        q_arr = array.array("f")
        q_arr.frombytes(q_blob)
    except Exception:
        return []

    conn = _connect_vectors(settings.vault)
    try:
        rows = conn.execute(
            "SELECT section_id, path, vector FROM section_vectors WHERE model = ? AND dim = ?",
            (model_name, dim),
        ).fetchall()
    finally:
        conn.close()

    scored: list[tuple[str, str, float]] = []
    try:
        import numpy as np

        filtered = [r for r in rows if candidate_paths is None or r["path"] in candidate_paths]
        if not filtered:
            return []
        q_np = np.frombuffer(q_blob, dtype=np.float32)
        mat = np.vstack([np.frombuffer(r["vector"], dtype=np.float32) for r in filtered])
        sims = mat @ q_np
        top_idx = np.argsort(-sims)[:limit]
        for idx in top_idx:
            score = float(sims[int(idx)])
            if score > 0.25:
                r = filtered[int(idx)]
                scored.append((str(r["section_id"]), str(r["path"]), score))
        return scored
    except Exception:
        for r in rows:
            if candidate_paths is not None and r["path"] not in candidate_paths:
                continue
            score = _dot_blob(q_arr, r["vector"])
            if score > 0.25:
                scored.append((str(r["section_id"]), str(r["path"]), score))
        scored.sort(key=lambda item: -item[2])
        return scored[:limit]


def semantic_status(settings: Settings) -> dict[str, Any]:
    db_path = vector_db_path(settings.vault)
    count = 0
    models: list[str] = []
    if db_path.exists():
        conn = _connect_vectors(settings.vault)
        try:
            count = int(conn.execute("SELECT COUNT(*) FROM section_vectors").fetchone()[0])
            models = [str(r[0]) for r in conn.execute("SELECT DISTINCT model FROM section_vectors")]
        finally:
            conn.close()
    return {
        "available": is_available(),
        "index_exists": db_path.exists(),
        "indexed_sections": count,
        "models": models,
        "bytes": db_path.stat().st_size if db_path.exists() else 0,
    }
