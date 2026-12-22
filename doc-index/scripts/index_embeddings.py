from __future__ import annotations

import contextlib
import hashlib
import math
import os
import sqlite3
import sys
from array import array
from pathlib import Path
from typing import Any, Iterator, Sequence

if __package__:
    from .index_config import (
        STATE_DIR_NAME,
        DocIndexError,
        Progress,
        embedding_fingerprint,
        json_dump,
        load_config,
        utc_now,
    )
    from .index_database import connect_db, index_lock
else:
    from index_config import (
        STATE_DIR_NAME,
        DocIndexError,
        Progress,
        embedding_fingerprint,
        json_dump,
        load_config,
        utc_now,
    )
    from index_database import connect_db, index_lock


_EMBEDDING_MODELS: dict[str, Any] = {}


def embedding_cache_folder(config: dict[str, Any]) -> Path | None:
    configured = config["embeddings"].get("cache_folder")
    raw = configured or os.environ.get("DOC_INDEX_MODEL_CACHE")
    if raw:
        return Path(raw).expanduser().resolve()
    runtime_models = Path(sys.prefix) / "models" / "embeddings"
    if (Path(sys.prefix) / "models").exists():
        return runtime_models
    return None


def load_embedding_model(config: dict[str, Any]) -> Any:
    settings = config["embeddings"]
    model_id = str(settings["model"])
    cache_folder = embedding_cache_folder(config)
    key = json_dump(
        {
            "model": model_id,
            "device": settings["device"],
            "cache": str(cache_folder) if cache_folder else None,
        }
    )
    if key in _EMBEDDING_MODELS:
        return _EMBEDDING_MODELS[key]
    try:
        from sentence_transformers import SentenceTransformer
    except ImportError as exc:
        raise DocIndexError("sentence-transformers is unavailable; cannot compute embeddings", 3) from exc
    try:
        model = SentenceTransformer(
            model_id,
            device=str(settings["device"]),
            cache_folder=str(cache_folder) if cache_folder else None,
            trust_remote_code=False,
            local_files_only=True,
        )
    except Exception as exc:
        raise DocIndexError(f"Cannot load embedding model {model_id}: {exc}", 3) from exc
    _EMBEDDING_MODELS[key] = model
    return model


def embedding_windows(model: Any, text: str, prompt: str) -> Iterator[tuple[str, int]]:
    """Cover the entire input without relying on the model's silent truncation."""
    tokenizer = getattr(model, "tokenizer", None)
    max_length = getattr(model, "max_seq_length", None)
    if tokenizer is None or max_length is None:
        # Lightweight providers used by integrations may not expose a tokenizer.
        yield text, 1
        return
    max_length = int(max_length)
    if len(tokenizer(prompt + text, truncation=False, verbose=False)["input_ids"]) <= max_length:
        yield text, 1
        return
    tokens = tokenizer(text, add_special_tokens=False, truncation=False, verbose=False)["input_ids"]
    budget = max_length - len(tokenizer(prompt, truncation=False, verbose=False)["input_ids"]) - 8
    if budget < 1:
        raise DocIndexError("Embedding model input limit is too small for its prompt", 3)
    start = 0
    previous_end = 0
    while start < len(tokens):
        end = min(start + budget, len(tokens))
        while True:
            window = tokenizer.decode(tokens[start:end], clean_up_tokenization_spaces=False)
            actual = len(tokenizer(prompt + window, truncation=False, verbose=False)["input_ids"])
            if actual <= max_length:
                break
            end -= max(1, actual - max_length)
            if end <= start:
                raise DocIndexError("Cannot fit a token into the embedding model input limit", 3)
        yield window, max(1, end - previous_end)
        previous_end = end
        if end == len(tokens):
            break
        start = max(start + 1, end - min(32, (end - start) // 4))


def encode_vectors(model: Any, texts: Sequence[str], config: dict[str, Any], *, query: bool) -> list[list[float]]:
    prompt = "query: " if query else "passage: "
    batch_size = int(config["embeddings"]["batch_size"])
    totals: list[list[float] | None] = [None] * len(texts)
    batch: list[str] = []
    owners: list[tuple[int, int]] = []

    def flush() -> None:
        encoded = model.encode(
            batch, prompt=prompt, batch_size=batch_size, show_progress_bar=False,
            normalize_embeddings=True, convert_to_numpy=True,
        )
        if getattr(encoded, "ndim", None) == 1:
            encoded = [encoded]
        if len(encoded) != len(owners):
            raise DocIndexError("Embedding provider returned an unexpected vector count", 3)
        for raw_vector, (owner, weight) in zip(encoded, owners, strict=True):
            vector = [float(value) for value in raw_vector]
            if not vector or not all(math.isfinite(value) for value in vector):
                raise DocIndexError("Embedding provider returned an invalid vector", 3)
            total = totals[owner]
            if total is None:
                totals[owner] = [value * weight for value in vector]
            elif len(total) != len(vector):
                raise DocIndexError("Embedding provider changed vector dimension", 3)
            else:
                for index, value in enumerate(vector):
                    total[index] += value * weight
        batch.clear()
        owners.clear()

    try:
        for owner, text in enumerate(texts):
            for window, weight in embedding_windows(model, text, prompt):
                batch.append(window)
                owners.append((owner, weight))
                if len(batch) >= batch_size:
                    flush()
        if batch:
            flush()
    except DocIndexError:
        raise
    except Exception as exc:
        raise DocIndexError(f"Embedding inference failed: {exc}", 3) from exc
    result: list[list[float]] = []
    for total in totals:
        norm = math.sqrt(sum(value * value for value in total)) if total else 0.0
        if not math.isfinite(norm) or norm == 0:
            raise DocIndexError("Embedding provider returned a zero or invalid vector", 3)
        result.append([value / norm for value in total])
    return result


EMBEDDING_SCOPE = """
    FROM chunks c
    JOIN files f ON f.id=c.file_id
    LEFT JOIN embeddings e ON e.chunk_id=c.id
    WHERE f.lifecycle_status='active' AND f.parse_status='success'
      AND (? IS NULL OR c.file_id=?)
"""


CURRENT_EMBEDDING = "e.model_id=? AND e.embedding_fingerprint=?"


def embedding_coverage(
    connection: sqlite3.Connection, model_id: str, fingerprint: str, file_id: int | None,
) -> dict[str, int]:
    if file_id is not None and not connection.execute(
        "SELECT 1 FROM files WHERE id=? AND lifecycle_status='active' AND parse_status='success'",
        (file_id,),
    ).fetchone():
        raise DocIndexError(f"No active successfully parsed file with ID {file_id}", 2)
    row = connection.execute(
        f"""SELECT COUNT(*) AS total,
                   COUNT(CASE WHEN {CURRENT_EMBEDDING} THEN 1 END) AS current,
                   COUNT(CASE WHEN e.chunk_id IS NULL THEN 1 END) AS missing
            {EMBEDDING_SCOPE}""",
        (model_id, fingerprint, file_id, file_id),
    ).fetchone()
    coverage = dict(row)
    coverage["remaining"] = coverage["total"] - coverage["current"]
    coverage["stale"] = coverage["remaining"] - coverage["missing"]
    return coverage


def embedding_status(root: Path, *, file_id: int | None = None) -> dict[str, Any]:
    config = load_config(root)
    model_id = str(config["embeddings"]["model"])
    fingerprint = embedding_fingerprint(config)
    with contextlib.closing(connect_db(root, read_only=True)) as connection, connection:
        connection.execute("BEGIN")
        coverage = embedding_coverage(connection, model_id, fingerprint, file_id)
    return {
        "enabled": config["embeddings"]["enabled"],
        "model": model_id,
        "embedding_fingerprint": fingerprint,
        "file_id": file_id,
        **coverage,
    }


def embed_index(
    root: Path, limit: int | None = None, *, progress: bool = False,
    file_id: int | None = None, force: bool = False,
) -> dict[str, Any]:
    if limit is not None and limit < 1:
        raise DocIndexError("embed limit must be positive", 2)
    if force and file_id is None:
        raise DocIndexError("embed force requires a file ID", 2)
    config = load_config(root)
    if not config["embeddings"]["enabled"]:
        return {"enabled": False, "embedded": 0, "remaining": 0}
    model_id = str(config["embeddings"]["model"])
    fingerprint = embedding_fingerprint(config)
    state_dir = root / STATE_DIR_NAME
    with index_lock(state_dir), contextlib.closing(connect_db(root)) as connection, connection:
        coverage = embedding_coverage(connection, model_id, fingerprint, file_id)
        pending = coverage["total"] if force else coverage["remaining"]
        if force and limit is not None and limit < pending:
            raise DocIndexError(f"Forced embedding requires a limit of at least {pending} chunks", 2)
        sql = f"""
            SELECT c.id, c.file_id, c.text, f.relative_path
            {EMBEDDING_SCOPE}
              AND c.id > ?
              AND (? OR e.chunk_id IS NULL OR NOT ({CURRENT_EMBEDDING}))
            ORDER BY c.id
            LIMIT ?
        """
        total = min(limit, pending) if limit is not None else pending
        meter = Progress("embed", total) if progress else None
        embedded = 0
        model = None
        last_id = 0
        while embedded < total:
            batch_limit = min(128, int(config["embeddings"]["batch_size"]))
            if limit is not None:
                batch_limit = min(batch_limit, limit - embedded)
            rows = connection.execute(
                sql, (file_id, file_id, last_id, force, model_id, fingerprint, batch_limit),
            ).fetchall()
            if not rows:
                break
            if meter:
                meter.show(embedded, rows[0]["relative_path"])
            if model is None:
                model = load_embedding_model(config)
            texts = list(dict.fromkeys(row["text"] for row in rows))
            vectors = encode_vectors(model, texts, config, query=False)
            if len(vectors) != len(texts):
                raise DocIndexError("Embedding provider returned an unexpected vector count", 3)
            by_text = dict(zip(texts, vectors, strict=True))
            # Keep all batches in a single transaction for a forced file refresh.
            with contextlib.nullcontext() if force else connection:
                for row in rows:
                    vector = by_text[row["text"]]
                    blob = array("f", vector).tobytes()
                    connection.execute(
                        """INSERT INTO embeddings(
                               chunk_id, model_id, embedding_fingerprint, dimension, vector, text_hash, created_at
                           ) VALUES(?, ?, ?, ?, ?, ?, ?)
                           ON CONFLICT(chunk_id) DO UPDATE SET
                               model_id=excluded.model_id,
                               embedding_fingerprint=excluded.embedding_fingerprint,
                               dimension=excluded.dimension,
                               vector=excluded.vector,
                               text_hash=excluded.text_hash,
                               created_at=excluded.created_at""",
                        (
                            row["id"],
                            model_id,
                            fingerprint,
                            len(vector),
                            blob,
                            hashlib.sha256(row["text"].encode("utf-8")).hexdigest(),
                            utc_now(),
                        ),
                    )
                file_ids = sorted({row["file_id"] for row in rows})
                placeholders = ",".join("?" for _ in file_ids)
                connection.execute(
                    f"""UPDATE files SET embedding_status='success'
                       WHERE id IN ({placeholders}) AND lifecycle_status='active' AND parse_status='success'
                         AND NOT EXISTS (
                           SELECT 1 FROM chunks c LEFT JOIN embeddings e ON e.chunk_id=c.id
                           WHERE c.file_id=files.id
                             AND (e.chunk_id IS NULL OR e.model_id != ? OR e.embedding_fingerprint != ?)
                         )""",
                    (*file_ids, model_id, fingerprint),
                )
            last_id = rows[-1]["id"]
            embedded += len(rows)
        remaining = pending - embedded
        if meter:
            meter.show(embedded, finished=True)
    return {
        "enabled": True,
        "model": model_id,
        "embedding_fingerprint": fingerprint,
        "embedded": embedded,
        "remaining": remaining,
    }
