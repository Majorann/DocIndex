"""Read sections from adjacent chunks in a verified index snapshot."""
from __future__ import annotations

import contextlib
import itertools
import json
from pathlib import Path

if __package__:
    from . import doc_index as core
else:
    import doc_index as core


OUTLINE_LIMIT = 50
SECTION_LIMIT = 16000
MAX_OFFSET = 2**31 - 1


def _validate_page(offset: int, limit: int, maximum: int) -> None:
    if type(offset) is not int or type(limit) is not int or not (
        0 <= offset <= MAX_OFFSET and 1 <= limit <= maximum
    ):
        raise core.DocIndexError(f"Expected offset 0..{MAX_OFFSET} and limit 1..{maximum}.", 2)


@contextlib.contextmanager
def _verified_file(root: Path, file_id: int, source_hash: str | None):
    with contextlib.closing(core.connect_db(root, read_only=True)) as db:
        db.execute("BEGIN")
        row = db.execute(
            "SELECT * FROM files WHERE id=? AND lifecycle_status='active'", (file_id,)
        ).fetchone()
        if row is None:
            raise core.DocIndexError("Active file not found. Search again.", 4)
        if source_hash is not None and source_hash != row["source_hash"]:
            raise core.DocIndexError("The indexed revision changed. Search again.", 3)
        if row["parse_status"] not in {"success", "empty"}:
            raise core.DocIndexError("No readable content. Check document_errors.", 4)
        core.checked_source(root, row, core.load_config(root))
        yield db, {"file_id": file_id, "relative_path": row["relative_path"], "source_hash": row["source_hash"]}


def _describe(first, last) -> dict:
    return {
        "chunk_id": first["id"],
        "section_title": first["section_title"],
        "chunk_count": last["chunk_index"] - first["chunk_index"] + 1,
        "source_locator": json.loads(first["source_locator_json"]),
        "end_source_locator": json.loads(last["source_locator_json"]),
    }


def outline(root: Path, file_id: int, *, source_hash: str | None = None, offset: int = 0,
            limit: int = 20) -> dict:
    _validate_page(offset, limit, OUTLINE_LIMIT)
    with _verified_file(root, file_id, source_hash) as (db, result):
        rows = db.execute(
            """SELECT id, chunk_index, section_title, source_locator_json
               FROM chunks WHERE file_id=? ORDER BY chunk_index""",
            (file_id,),
        )
        sections = []
        total = 0
        end = offset + limit
        for _, group in itertools.groupby(rows, key=lambda row: row["section_title"]):
            first = next(group)
            last = first
            for row in group:
                last = row
            if offset <= total < end:
                sections.append(_describe(first, last))
            total += 1
        return {**result, "sections": sections, "offset": offset, "total": total,
                "next_offset": end if end < total else None}


def _boundary(db, file_id: int, anchor, *, before: bool):
    comparison, direction = ("<", "DESC") if before else (">", "ASC")
    stop = db.execute(
        f"""SELECT chunk_index FROM chunks
            WHERE file_id=? AND chunk_index {comparison} ? AND section_title != ?
            ORDER BY chunk_index {direction} LIMIT 1""",
        (file_id, anchor["chunk_index"], anchor["section_title"]),
    ).fetchone()
    if stop is None:
        stop_index = -1 if before else 2**63 - 1
    else:
        stop_index = stop["chunk_index"]
    comparison, direction = (">", "ASC") if before else ("<", "DESC")
    return db.execute(
        f"""SELECT id, chunk_index, section_title, source_locator_json FROM chunks
            WHERE file_id=? AND chunk_index {comparison} ?
            ORDER BY chunk_index {direction} LIMIT 1""",
        (file_id, stop_index),
    ).fetchone()


def section(root: Path, file_id: int, chunk_id: int, *, source_hash: str | None = None,
            chunk_revision: str | None = None,
            offset: int = 0, limit: int = 4000) -> dict:
    _validate_page(offset, limit, SECTION_LIMIT)
    with _verified_file(root, file_id, source_hash) as (db, result):
        result["anchor_chunk_id"] = chunk_id
        result["chunk_revision"] = core.chunk_revision(db, file_id, chunk_id, chunk_revision)
        anchor = db.execute(
            "SELECT chunk_index, section_title FROM chunks WHERE id=? AND file_id=?", (chunk_id, file_id)
        ).fetchone()
        if anchor is None:
            raise core.DocIndexError("Chunk does not belong to this file. Search again.", 4)
        first = _boundary(db, file_id, anchor, before=True)
        last = _boundary(db, file_id, anchor, before=False)
        rows = db.execute(
            """SELECT id, chunk_index, text, source_locator_json FROM chunks
               WHERE file_id=? AND chunk_index BETWEEN ? AND ? ORDER BY chunk_index""",
            (file_id, first["chunk_index"], last["chunk_index"]),
        )
        end = offset + limit
        position = 0
        parts = []
        locators = []
        for row in rows:
            prefix = "" if row["id"] == first["id"] else "\n\n"
            chunk_start = position + len(prefix)
            part = prefix + row["text"]
            part_end = position + len(part)
            if offset < part_end and position < end:
                parts.append(part[max(0, offset - position):end - position])
                if max(offset, chunk_start) < min(end, part_end):
                    locators.append({"chunk_id": row["id"], "source_locator": json.loads(row["source_locator_json"])})
            position = part_end
            if position > end:
                break
        if offset > position:
            raise core.DocIndexError("Offset is beyond the end of the section.", 2)
        return {**result, **_describe(first, last), "text": "".join(parts), "offset": offset,
                "next_offset": end if position > end else None, "locators": locators}
