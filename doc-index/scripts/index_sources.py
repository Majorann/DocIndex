from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from pathlib import Path, PurePosixPath
from typing import Any

if __package__:
    from .index_config import DocIndexError, ParserError, compatible_legacy, pipeline_fingerprint
    from .index_parsers import check_source_size
    from .index_scanner import hash_stable_file
else:
    from index_config import DocIndexError, ParserError, compatible_legacy, pipeline_fingerprint
    from index_parsers import check_source_size
    from index_scanner import hash_stable_file


def checked_source(root: Path, row: sqlite3.Row, config: dict[str, Any]) -> tuple[Path, os.stat_result]:
    """Check the indexed revision even if the caller skipped update."""
    relative = PurePosixPath(row["relative_path"])
    root = root.resolve()
    source = root / relative
    try:
        if not source.is_relative_to(root) or ".." in relative.parts or source.resolve() != source:
            raise DocIndexError("Invalid or redirected source path", 3)
        check_source_size(source, config)
        digest, stat = hash_stable_file(source)
    except (OSError, ParserError) as exc:
        raise DocIndexError(f"Cannot read source file: {exc}", 3) from exc
    ext = relative.suffix.casefold()
    if digest != row["source_hash"] or (
        row["pipeline_fingerprint"] != pipeline_fingerprint(config, ext)
        and not compatible_legacy(config, ext, row["pipeline_fingerprint"])
    ):
        raise DocIndexError("Index is stale for this file; run verify before retrying", 3)
    return source, stat


def chunk_revision(db: sqlite3.Connection, file_id: int, chunk_id: int, expected: str | None = None) -> str:
    """Bind the citation to the exact indexed chunk in the caller's read snapshot."""
    row = db.execute(
        """SELECT f.source_hash, f.pipeline_fingerprint, c.chunk_index, c.section_title,
                  c.source_locator_json, c.text
           FROM chunks c JOIN files f ON f.id=c.file_id WHERE c.file_id=? AND c.id=?""",
        (file_id, chunk_id),
    ).fetchone()
    if row is None:
        raise DocIndexError("Chunk does not belong to this file. Search again.", 4)
    content = json.dumps(tuple(row), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    revision = hashlib.sha256(content).hexdigest()
    if expected is not None and revision != expected:
        raise DocIndexError("The indexed chunk changed. Search again.", 3)
    return revision
