from __future__ import annotations

import os
import sqlite3
from pathlib import Path, PurePosixPath
from typing import Any

if __package__:
    from .index_config import DocIndexError, ParserError, pipeline_fingerprint
    from .index_parsers import check_source_size
    from .index_scanner import hash_stable_file
else:
    from index_config import DocIndexError, ParserError, pipeline_fingerprint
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
    if digest != row["source_hash"] or row["pipeline_fingerprint"] != pipeline_fingerprint(config, relative.suffix.casefold()):
        raise DocIndexError("Index is stale for this file; run verify before retrying", 3)
    return source, stat
