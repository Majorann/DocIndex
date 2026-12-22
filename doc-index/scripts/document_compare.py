"""Compare two verified index revisions without modifying the index."""
from __future__ import annotations

import contextlib
from array import array
from dataclasses import dataclass
from itertools import chain, groupby
import json
from pathlib import Path
import re
import sqlite3
from typing import Callable, Iterator

if __package__:
    from . import doc_index as core
else:
    import doc_index as core


MAX_BYTES = 4 * 1024 * 1024
MAX_LINES = 20_000
MAX_CHUNKS = 20_000
MAX_CELLS = 2_000_000
MAX_LIMIT = 50
MAX_OFFSET = 2**31 - 1
PREVIEW_CHARS = 360
TITLE_CHARS = 120
PAGE_CHARS = 44_000
LOCATOR_CHARS = 512
LIST_ITEM = re.compile(r"[ \t]*(?:[-+*]|\d+[.)])[ \t]+")


@dataclass(frozen=True)
class Unit:
    text: str
    start: int
    end: int
    first_chunk: sqlite3.Row | None = None
    last_chunk: sqlite3.Row | None = None


def _revision(db, root: Path, config: dict, file_id: int, expected_hash: str | None):
    row = db.execute(
        "SELECT * FROM files WHERE id=? AND lifecycle_status='active'", (file_id,)
    ).fetchone()
    if row is None:
        raise core.DocIndexError(f"Active file id {file_id} does not exist.", 4)
    if expected_hash is not None and row["source_hash"] != expected_hash:
        raise core.DocIndexError(f"The indexed revision changed for file id {file_id}.", 3)
    if row["parse_status"] not in {"success", "empty"}:
        raise core.DocIndexError(f"No readable indexed content for file id {file_id}.", 4)
    core.checked_source(root, row, config)
    return row


def _cache_text(root: Path, row: sqlite3.Row) -> str:
    path = core.matching_cache_path(root / core.STATE_DIR_NAME, row)
    if path is None:
        raise core.DocIndexError(f"No matching parsed cache for file id {row['id']}.", 4)
    try:
        with core.verified_cache(path) as handle:
            data = handle.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise core.DocIndexError(f"Parsed cache exceeds {MAX_BYTES} bytes for file id {row['id']}.", 2)
        return data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except (OSError, UnicodeError) as exc:
        raise core.DocIndexError(f"Cannot read parsed cache for file id {row['id']}: {exc}", 4) from exc


def _lines(text: str) -> list[Unit]:
    if not text:
        return []
    count = text.count("\n") + int(not text.endswith("\n"))
    if count > MAX_LINES:
        raise core.DocIndexError(f"A document exceeds the limit of {MAX_LINES} lines.", 2)
    lines = text.split("\n")
    if text.endswith("\n"):
        lines.pop()
    result = []
    start = 0
    while start < len(lines):
        end = start + 1
        if LIST_ITEM.match(lines[start]):
            while end < len(lines) and lines[end].startswith((" ", "\t")) and lines[end].strip():
                if LIST_ITEM.match(lines[end]):
                    break
                end += 1
        result.append(Unit("\n".join(lines[start:end]), start + 1, end))
        start = end
    return result


def _sections(db, file_id: int) -> list[Unit]:
    rows = db.execute(
        """SELECT id, section_title, source_locator_json, length(CAST(text AS BLOB)) AS byte_count,
                  CASE WHEN length(CAST(text AS BLOB)) <= ? THEN text END AS text
           FROM chunks WHERE file_id=? ORDER BY chunk_index LIMIT ?""",
        (MAX_BYTES, file_id, MAX_CHUNKS + 1),
    )
    result = []
    file_bytes = chunk_count = 0
    for index, (_, group) in enumerate(groupby(rows, key=lambda row: row["section_title"]), 1):
        parts = []
        first = next(group)
        for last in chain((first,), group):
            file_bytes += last["byte_count"]
            chunk_count += 1
            if file_bytes > MAX_BYTES or chunk_count > MAX_CHUNKS:
                raise core.DocIndexError(
                    f"Indexed chunks exceed {MAX_BYTES} bytes or {MAX_CHUNKS} chunks for file id {file_id}.", 2
                )
            parts.append(last["text"])
        result.append(Unit("\n\n".join(parts), index, index, first, last))
    return result


def _hunks(left: list[int], right: list[int]) -> Iterator[tuple[int, int, int, int]]:
    # Equal edges have no effect on the diff and need no alignment matrix.
    start = 0
    left_end, right_end = len(left), len(right)
    while start < min(left_end, right_end) and left[start] == right[start]:
        start += 1
    while min(left_end, right_end) > start and left[left_end - 1] == right[right_end - 1]:
        left_end -= 1
        right_end -= 1
    height, width = left_end - start, right_end - start
    if not height and not width:
        return
    if set(left[start:left_end]).isdisjoint(right[start:right_end]):
        yield start, left_end, start, right_end
        return
    stride = width + 1
    cells = (height + 1) * stride
    if cells > MAX_CELLS:
        raise core.DocIndexError(f"Unmatched regions exceed the alignment limit of {MAX_CELLS} cells.", 2)

    # Longest common subsequence lengths for each pair of remaining suffixes.
    lengths = array("H", [0]) * cells
    for i in range(height - 1, -1, -1):
        key = left[start + i]
        for j in range(width - 1, -1, -1):
            pos = i * stride + j
            if key == right[start + j]:
                lengths[pos] = 1 + lengths[pos + stride + 1]
            else:
                lengths[pos] = max(lengths[pos + stride], lengths[pos + 1])

    i = j = first_i = first_j = start
    while i < left_end and j < right_end:
        pos = (i - start) * stride + j - start
        if left[i] == right[j]:
            if i != first_i or j != first_j:
                yield first_i, i, first_j, j
            i += 1
            j += 1
            first_i, first_j = i, j
        elif lengths[pos + stride] >= lengths[pos + 1]:
            i += 1
        else:
            j += 1
    if first_i != left_end or first_j != right_end:
        yield first_i, left_end, first_j, right_end


def _range(units: list[Unit], start: int, end: int, mode: str, extension: str) -> dict | None:
    if start == end:
        return None
    first, last = units[start], units[end - 1]
    parts = []
    remaining = PREVIEW_CHARS + 1
    delimiter = "\n" if mode == "lines" else "\n\n"
    for index in range(start, end):
        if index != start:
            parts.append(delimiter[:remaining])
            remaining -= min(remaining, len(delimiter))
        part = units[index].text[:remaining]
        parts.append(part)
        remaining -= len(part)
        if not remaining:
            break
    text = "".join(parts)
    result = {"text": text[:PREVIEW_CHARS], "text_truncated": len(text) > PREVIEW_CHARS}
    if mode == "lines":
        locator = {"kind": "text_lines", "line_start": first.start, "line_end": last.end}
        result.update(line_start=first.start, line_end=last.end)
        result["source_locator"] = locator if extension in {".txt", ".md"} else None
    else:
        first_chunk, last_chunk = first.first_chunk, last.last_chunk
        result.update(
            index_start=first.start, index_end=last.end,
            chunk_id=first_chunk["id"], end_chunk_id=last_chunk["id"],
            section_title=first_chunk["section_title"][:TITLE_CHARS],
            end_section_title=last_chunk["section_title"][:TITLE_CHARS],
            source_locator=_chunk_locator(first_chunk),
            end_source_locator=_chunk_locator(last_chunk),
        )
    return result


def _chunk_locator(row: sqlite3.Row) -> dict | None:
    value = row["source_locator_json"]
    return json.loads(value) if len(value) <= LOCATOR_CHARS else None


def compare(root: Path, left_id: int, right_id: int, *, mode: str = "lines",
            offset: int = 0, limit: int = 20, left_hash: str | None = None,
            right_hash: str | None = None, enrich: Callable | None = None) -> dict:
    if mode not in ("lines", "sections") and not (mode == "fields" and enrich is not None):
        raise core.DocIndexError("Expected a supported comparison mode.", 2)
    if any(type(file_id) is not int or not 1 <= file_id < 2**63 for file_id in (left_id, right_id)):
        raise core.DocIndexError("Expected positive SQLite file IDs.", 2)
    if type(offset) is not int or type(limit) is not int or not (
        0 <= offset <= MAX_OFFSET and 1 <= limit <= MAX_LIMIT
    ):
        raise core.DocIndexError(f"Expected offset 0..{MAX_OFFSET} and limit 1..{MAX_LIMIT}.", 2)
    config = core.load_config(root)
    with contextlib.closing(core.connect_db(root, read_only=True)) as db:
        db.execute("BEGIN")
        left = _revision(db, root, config, left_id, left_hash)
        right = _revision(db, root, config, right_id, right_hash)
        if mode == "fields":
            return {"mode": mode, "left": _identity(left), "right": _identity(right),
                    **enrich(db, left_id, right_id)}
        if mode == "lines":
            left_units = _lines(_cache_text(root, left))
            right_units = _lines(_cache_text(root, right))
        else:
            left_units, right_units = _sections(db, left_id), _sections(db, right_id)

        # Intern values once so the alignment compares integers even for long sections.
        keys: dict[str, int] = {}
        left_keys = [keys.setdefault(unit.text, len(keys)) for unit in left_units]
        right_keys = [keys.setdefault(unit.text, len(keys)) for unit in right_units]
        changes = []
        end = offset + limit
        total = 0
        remaining = PAGE_CHARS - 2
        for left_start, left_end, right_start, right_end in _hunks(left_keys, right_keys):
            if offset <= total < end:
                left_side = _range(left_units, left_start, left_end, mode, left["extension"])
                right_side = _range(right_units, right_start, right_end, mode, right["extension"])
                kind = "added" if left_side is None else "removed" if right_side is None else "changed"
                change = {"kind": kind, "left": left_side, "right": right_side}
                size = len(json.dumps(change, ensure_ascii=False)) + 2
                if size <= remaining:
                    changes.append(change)
                    remaining -= size
                else:
                    end = total
            total += 1
        result = {
            "mode": mode, "offset": offset, "changes": changes, "total": total,
            "next_offset": end if end < total else None,
            "left": _identity(left), "right": _identity(right),
        }
        if enrich is not None:
            result.update(enrich(db, left_id, right_id))
        return result


def _identity(row: sqlite3.Row) -> dict:
    return {"file_id": row["id"], "relative_path": row["relative_path"], "source_hash": row["source_hash"]}
