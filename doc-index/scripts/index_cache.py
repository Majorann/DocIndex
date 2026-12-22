from __future__ import annotations

import contextlib
import hashlib
import io
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

if __package__:
    from .index_config import (
        STATE_DIR_NAME,
        DocIndexError,
        ParserError,
        atomic_write_text,
        load_config,
        path_key,
        redirected_path,
        utc_now,
    )
    from .index_database import connect_db, index_lock
    from .index_parsing import parse_stable_document
    from .index_scanner import is_reparse_or_link
    from .index_sources import checked_source
else:
    from index_config import (
        STATE_DIR_NAME,
        DocIndexError,
        ParserError,
        atomic_write_text,
        load_config,
        path_key,
        redirected_path,
        utc_now,
    )
    from index_database import connect_db, index_lock
    from index_parsing import parse_stable_document
    from index_scanner import is_reparse_or_link
    from index_sources import checked_source


# Older artifacts without a Markdown digest remain eligible for backup and explicit pruning.
CACHE_NAME = r"[0-9]+-[0-9a-f]{16}-[0-9a-f]{12}(?:-[0-9a-f]{64})?\.md"


def safe_cached_path(state_dir: Path, relative: str) -> Path:
    if not re.fullmatch("parsed/" + CACHE_NAME, relative):
        raise DocIndexError("Invalid cached text path", 3)
    path = state_dir.absolute() / relative
    if redirected_path(path):
        raise DocIndexError("Refusing redirected text cache", 3)
    if path.exists() and (not path.is_file() or path.stat().st_nlink > 1):
        raise DocIndexError("Expected a regular, unlinked text cache", 3)
    return path


def cache_prefix(file_id: int, source_hash: str, fingerprint: str) -> str:
    return f"parsed/{file_id}-{source_hash[:16]}-{fingerprint[:12]}-"


def write_cache(state_dir: Path, file_id: int, source_hash: str, fingerprint: str, text: str) -> str:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    relative = cache_prefix(file_id, source_hash, fingerprint) + digest + ".md"
    atomic_write_text(safe_cached_path(state_dir, relative), text)
    return relative


def matching_cache_path(state_dir: Path, row: sqlite3.Row) -> Path | None:
    relative = row["full_text_path"]
    if (
        row["full_text_status"] in {"missing", "valid"}
        and row["full_text_source_hash"] == row["source_hash"]
        and row["full_text_pipeline_fingerprint"] == row["pipeline_fingerprint"]
        and relative and row["source_hash"] and row["pipeline_fingerprint"]
        and relative.startswith(cache_prefix(row["id"], row["source_hash"], row["pipeline_fingerprint"]))
    ):
        return safe_cached_path(state_dir, relative)
    return None


@contextlib.contextmanager
def verified_cache(path: Path):
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != path.stem.rsplit("-", 1)[1]:
            raise DocIndexError("Markdown checksum mismatch. Run CLI text FILE_ID to rebuild the cache.", 3)
        stream.seek(0)
        yield stream


def get_full_text(root: Path, file_id: int) -> dict[str, Any]:
    config = load_config(root)
    state_dir = root / STATE_DIR_NAME
    with index_lock(state_dir), contextlib.closing(connect_db(root)) as connection:
        row = connection.execute(
            "SELECT * FROM files WHERE id=? AND lifecycle_status='active'", (file_id,)
        ).fetchone()
        if row is None:
            raise DocIndexError(f"Active file id {file_id} does not exist", 4)
        source, current_stat = checked_source(root, row, config)
        current_hash = row["source_hash"]
        fingerprint = row["pipeline_fingerprint"]
        cached = matching_cache_path(state_dir, row)
        if cached is not None:
            try:
                with verified_cache(cached) as binary, io.TextIOWrapper(binary, encoding="utf-8") as stream:
                    cached_text = stream.read()
            except (OSError, UnicodeError, DocIndexError):
                pass  # Rebuild a missing or unreadable cache from the verified source.
            else:
                was_valid = row["full_text_status"] == "valid"
                if not was_valid:
                    with connection:
                        connection.execute(
                            "UPDATE files SET full_text_status='valid', updated_at=? WHERE id=?",
                            (utc_now(), file_id),
                        )
                return {
                    "file_id": file_id,
                    "relative_path": row["relative_path"],
                    "cached": was_valid,
                    "text": cached_text,
                }
        try:
            parsed, parsed_hash, _ = parse_stable_document(
                source,
                row["extension"],
                config,
                source_hash=current_hash,
                source_stat=current_stat,
            )
            if parsed_hash != row["source_hash"]:
                raise ParserError("file changed after the index snapshot")
            relative_cache = write_cache(state_dir, file_id, current_hash, fingerprint, parsed.markdown)
            connection.execute(
                """UPDATE files SET full_text_status='valid', full_text_path=?, full_text_source_hash=?,
                   full_text_pipeline_fingerprint=?, error_message=NULL, updated_at=? WHERE id=?""",
                (relative_cache, current_hash, fingerprint, utc_now(), file_id),
            )
            connection.commit()
        except Exception as exc:
            connection.execute(
                "UPDATE files SET full_text_status='failed', error_message=?, updated_at=? WHERE id=?",
                (str(exc)[:4000], utc_now(), file_id),
            )
            connection.commit()
            raise DocIndexError(f"Full-text parsing failed: {exc}") from exc
    return {"file_id": file_id, "relative_path": row["relative_path"], "cached": False, "text": parsed.markdown}


def prune_cache(root: Path, *, apply: bool = False) -> dict[str, Any]:
    """Inventory orphaned generated Markdown; delete only on explicit request."""
    state_dir = root / STATE_DIR_NAME
    result: dict[str, Any] = {
        "dry_run": not apply, "orphaned": 0, "bytes": 0, "deleted": 0,
        "sample_paths": [], "errors": [],
    }
    with index_lock(state_dir), contextlib.closing(connect_db(root)) as connection:
        parsed_dir = state_dir / "parsed"
        if not parsed_dir.exists():
            return result
        if parsed_dir.resolve() != state_dir.resolve() / "parsed":
            raise DocIndexError("Refusing cache maintenance through a redirected parsed directory", 3)
        referenced = {
            path_key(row[0]) for row in connection.execute(
                "SELECT full_text_path FROM files WHERE lifecycle_status='active' AND full_text_path IS NOT NULL"
            )
        }
        with os.scandir(parsed_dir) as entries:
            for entry in entries:
                if (
                    is_reparse_or_link(entry)
                    or not entry.is_file(follow_symlinks=False)
                    or re.fullmatch(CACHE_NAME, entry.name) is None
                ):
                    continue
                relative = f"parsed/{entry.name}"
                if path_key(relative) in referenced:
                    continue
                try:
                    size = entry.stat(follow_symlinks=False).st_size
                    candidate = safe_cached_path(state_dir, relative)
                    if candidate.parent.resolve() != parsed_dir.resolve():
                        raise DocIndexError("Cache artifact is outside the parsed directory", 3)
                    result["orphaned"] += 1
                    result["bytes"] += size
                    if len(result["sample_paths"]) < 20:
                        result["sample_paths"].append(relative)
                    if apply:
                        candidate.unlink()
                        result["deleted"] += 1
                except OSError as exc:
                    result["errors"].append(f"{relative}: {exc}")
    return result
