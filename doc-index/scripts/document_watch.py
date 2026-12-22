"""Poll a document tree and reconcile its existing DocIndex."""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable

if __package__:
    from . import doc_index as core
else:
    import doc_index as core


MIN_RECONCILE_SECONDS = 300.0


def snapshot(root: Path) -> tuple[dict[str, Any], set[str], dict[str, tuple[int, int, str]], list[str]]:
    config = core.load_config(root)
    folders, candidates, errors = core.scan_tree(root, config)
    files = {
        candidate.relative_path: (candidate.size, candidate.modified_ns, candidate.file_system_id)
        for candidate in candidates
    }
    return config, set(folders), files, errors


def watch(
    root: Path,
    *,
    interval: float = 10.0,
    settle: float = 2.0,
    once: bool = False,
    strict: bool = False,
    embed_limit: int = 0,
    emit: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    if not 0 < interval <= 86400:
        raise core.DocIndexError("watch interval must be positive and at most 86400 seconds", 2)
    if not 0 <= settle <= 86400:
        raise core.DocIndexError("watch settle must be between 0 and 86400 seconds", 2)
    if embed_limit < 0:
        raise core.DocIndexError("watch embed limit must be nonnegative", 2)

    root = Path(root)
    result: dict[str, Any] = {
        "root": str(root), "status": "success", "updates": 0, "update": None, "embedding": None,
    }
    observed = None
    applied = None
    stable_since = 0.0
    reconcile_at = 0.0

    try:
        while True:
            current = snapshot(root)
            now = time.monotonic()
            if current != observed:
                observed = current
                stable_since = now

            refresh = current != applied or now >= reconcile_at
            if refresh:
                remaining = settle - (now - stable_since)
                if remaining > 0:
                    time.sleep(min(interval, remaining))
                    continue
                update = core.update_index(root)
                applied = current
                result.update(status=update["status"], updates=result["updates"] + 1, update=update)
                if emit is not None:
                    emit({"event": "update", **update})
                result["embedding"] = None
                if strict and update["status"] != "success":
                    return result
                reconcile_at = time.monotonic() + max(interval, MIN_RECONCILE_SECONDS)
            pending = result["embedding"] and result["embedding"]["remaining"]
            if embed_limit and current[0]["embeddings"]["enabled"] and (refresh or pending):
                embedding = core.embed_index(root, limit=embed_limit)
                result["embedding"] = embedding
                if emit is not None:
                    emit({"event": "embedding", **embedding})
            if once:
                return result
            time.sleep(interval)
    except KeyboardInterrupt:
        result["status"] = "interrupted"
        if emit is not None:
            emit({"event": "stopped", "status": result["status"], "updates": result["updates"]})
        return result
