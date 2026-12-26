from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

if __package__:
    from .index_config import ENTITY_FIELDS, STATE_DIR_NAME, DocIndexError, json_dump, load_config, utc_now
    from .index_database import connect_db, index_lock
    from .index_folders import refresh_folder_branch
    from .index_search import effective_metadata
    from .index_sources import checked_source
    from .index_writer import structured_api
else:
    from index_config import ENTITY_FIELDS, STATE_DIR_NAME, DocIndexError, json_dump, load_config, utc_now
    from index_database import connect_db, index_lock
    from index_folders import refresh_folder_branch
    from index_search import effective_metadata
    from index_sources import checked_source
    from index_writer import structured_api


def get_file(root: Path, file_id: int) -> dict[str, Any]:
    with contextlib.closing(connect_db(root)) as connection:
        row = connection.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
        if row is None:
            raise DocIndexError(f"File id {file_id} does not exist", 4)
        result = dict(row)
        result["metadata"] = json.loads(result.pop("metadata_json"))
        result["effective"] = effective_metadata(result["metadata"], row["source_hash"], row["relative_path"])
        chunks = connection.execute(
            "SELECT id, chunk_index, section_title, token_count, source_locator_json FROM chunks WHERE file_id=? ORDER BY chunk_index",
            (file_id,),
        ).fetchall()
        result["chunks"] = [
            {
                **{key: item[key] for key in ("id", "chunk_index", "section_title", "token_count")},
                "source_locator": json.loads(item["source_locator_json"]),
            }
            for item in chunks
        ]
    return result


def enrichment_pending(root: Path, limit: int) -> dict[str, Any]:
    if limit < 1:
        raise DocIndexError("enrichment limit must be positive", 2)
    with contextlib.closing(connect_db(root)) as connection:
        rows = connection.execute(
            """SELECT id AS file_id, relative_path, summary, enrichment_status
               FROM files WHERE lifecycle_status='active' AND parse_status='success'
                 AND enrichment_status!='success' ORDER BY id LIMIT ?""",
            (limit,),
        ).fetchall()
    return {"files": [dict(row) for row in rows]}


def metadata_version(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "schema": 1,
        "file_id": row["id"],
        "source_hash": row["source_hash"],
        "pipeline_fingerprint": row["pipeline_fingerprint"],
    }


def enrichment_payload(
    root: Path, file_id: int, max_tokens: int, offset_chunk: int = 0
) -> dict[str, Any]:
    if max_tokens < 1:
        raise DocIndexError("max_tokens must be positive", 2)
    if offset_chunk < 0:
        raise DocIndexError("offset_chunk must not be negative", 2)
    with contextlib.closing(connect_db(root)) as connection:
        connection.execute("BEGIN")
        file_row = connection.execute(
            """SELECT id, relative_path, filename, document_type, source_hash, pipeline_fingerprint
               FROM files WHERE id=? AND lifecycle_status='active' AND parse_status='success'""",
            (file_id,),
        ).fetchone()
        if file_row is None:
            raise DocIndexError(f"Searchable active file id {file_id} does not exist", 4)
        total_chunks = int(connection.execute(
            "SELECT COUNT(*) FROM chunks WHERE file_id=?", (file_id,)
        ).fetchone()[0])
        selected: list[dict[str, Any]] = []
        used_tokens = 0
        # Inspect only small metadata rows until the budget is exhausted. Fetch
        # text only for accepted chunks; never silently omit part of a chunk.
        with contextlib.closing(connection.execute(
            """SELECT id, chunk_index, token_count FROM chunks
               WHERE file_id=? ORDER BY chunk_index LIMIT -1 OFFSET ?""",
            (file_id, offset_chunk),
        )) as chunk_rows:
            for metadata in chunk_rows:
                tokens = int(metadata["token_count"])
                if used_tokens + tokens > max_tokens:
                    if not selected:
                        raise DocIndexError(
                            f"Chunk {metadata['chunk_index']} requires --max-tokens at least {tokens}; "
                            "increase the budget to preserve the complete chunk", 2
                        )
                    break
                row = connection.execute(
                    "SELECT * FROM chunks WHERE id=?", (metadata["id"],)
                ).fetchone()
                selected.append({
                    "chunk_id": row["id"],
                    "chunk_index": row["chunk_index"],
                    "section_title": row["section_title"],
                    "text": row["text"],
                    "token_count": tokens,
                    "source_locator": json.loads(row["source_locator_json"]),
                })
                used_tokens += tokens
    next_offset = offset_chunk + len(selected)
    config = load_config(root)
    extra = {}
    if config.get("extraction"):
        schema, _, fingerprint = structured_api().prepare(config)
        if schema:
            extra = {"custom_schema": {name: {"type": field.type, "multiple": field.multiple}
                                       for name, field in schema.items()}, "schema_fingerprint": fingerprint}
    return {
        **extra,
        "file": dict(file_row),
        "version": metadata_version(file_row),
        "chunks": selected,
        "selected_tokens": used_tokens,
        "offset_chunk": offset_chunk,
        "next_offset_chunk": next_offset if next_offset < total_chunks else None,
        "truncated": next_offset < total_chunks,
        "total_chunks": total_chunks,
    }


def normalized_evidence_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip().casefold()


def validate_metadata_payload(
    connection: sqlite3.Connection, file_id: int, payload: Any, *, schema=None
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise DocIndexError("Metadata payload must be a JSON object", 2)
    allowed = {"version", "summary", "document_type", *ENTITY_FIELDS}
    custom = {}
    if schema:
        allowed.update({"custom_fields", "schema_fingerprint"})
        custom = payload.get("custom_fields", {})
        if not isinstance(custom, dict) or custom.keys() - schema.keys():
            raise DocIndexError("custom_fields must contain only configured field names", 2)
    unknown = set(payload) - allowed
    if unknown:
        raise DocIndexError(f"Unknown metadata fields: {', '.join(sorted(unknown))}", 2)
    summary = payload.get("summary")
    document_kind = payload.get("document_type")
    if not isinstance(summary, str) or not summary.strip() or len(summary) > 2000:
        raise DocIndexError("summary must be a non-empty string up to 2000 characters", 2)
    if not isinstance(document_kind, str) or not document_kind.strip() or len(document_kind) > 100:
        raise DocIndexError("document_type must be a non-empty string up to 100 characters", 2)
    chunk_rows = connection.execute("SELECT id, text FROM chunks WHERE file_id=?", (file_id,)).fetchall()
    chunks = {int(row["id"]): normalized_evidence_text(row["text"]) for row in chunk_rows}
    normalized: dict[str, Any] = {
        "summary": summary.strip(),
        "document_type": document_kind.strip(),
    }
    for field in (*ENTITY_FIELDS, *custom):
        items = custom[field] if field in custom else payload.get(field, [])
        if not isinstance(items, list) or len(items) > 200:
            raise DocIndexError(f"{field} must be an array with at most 200 items", 2)
        if field in custom and not schema[field].multiple and len(items) > 1:
            raise DocIndexError(f"{field} accepts only one value", 2)
        normalized_items: list[dict[str, Any]] = []
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                raise DocIndexError(f"{field}[{index}] must be an object", 2)
            value = item.get("value")
            confidence = item.get("confidence")
            chunk_id = item.get("chunk_id")
            quote = item.get("quote")
            if not isinstance(value, (str, int, float)) or isinstance(value, bool):
                raise DocIndexError(f"{field}[{index}].value has an invalid type", 2)
            if isinstance(value, str) and (not value.strip() or len(value) > 500):
                raise DocIndexError(f"{field}[{index}].value is empty or too long", 2)
            if not isinstance(confidence, (int, float)) or isinstance(confidence, bool) or not 0 <= confidence <= 1:
                raise DocIndexError(f"{field}[{index}].confidence must be between 0 and 1", 2)
            if type(chunk_id) is not int or chunk_id not in chunks:
                raise DocIndexError(f"{field}[{index}].chunk_id is not a chunk of this file", 2)
            if not isinstance(quote, str) or not quote.strip() or len(quote) > 500:
                raise DocIndexError(f"{field}[{index}].quote is empty or too long", 2)
            if normalized_evidence_text(quote) not in chunks[chunk_id]:
                raise DocIndexError(f"{field}[{index}].quote is not present in chunk {chunk_id}", 2)
            normalized_item = {
                "value": value.strip() if isinstance(value, str) else value,
                "confidence": float(confidence),
                "chunk_id": chunk_id,
                "quote": quote.strip(),
            }
            if field in custom:
                try:
                    normalized_item["value"] = structured_api().custom_fields.normalize(field, value, schema)
                except ValueError as exc:
                    raise DocIndexError(str(exc), 2) from exc
                normalized_item["source"] = "agent"
                if "raw" in item:
                    raw = item["raw"]
                    if not isinstance(raw, str) or not raw.strip() or raw not in quote:
                        raise DocIndexError(f"{field}[{index}].raw must occur in the quote", 2)
                    normalized_item["raw"] = raw
            if field == "amounts" and "currency" in item:
                currency = item["currency"]
                if not isinstance(currency, str) or len(currency) > 20:
                    raise DocIndexError(f"{field}[{index}].currency is invalid", 2)
                normalized_item["currency"] = currency.strip()
            if field == "amounts" and "role" in item:
                role = item["role"]
                if not isinstance(role, str) or not role.strip() or len(role) > 64:
                    raise DocIndexError(f"{field}[{index}].role is invalid", 2)
                normalized_item["role"] = role.strip().casefold()
            normalized_items.append(normalized_item)
        if field in custom:
            normalized.setdefault("custom_fields", {})[field] = normalized_items
        else:
            normalized[field] = normalized_items
    return normalized


def read_json_input(path: str) -> Any:
    try:
        text = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
        return json.loads(text)
    except (OSError, json.JSONDecodeError) as exc:
        raise DocIndexError(f"Cannot read JSON input {path}: {exc}", 2) from exc


def apply_metadata(root: Path, file_id: int, input_path: str, fingerprint: str) -> dict[str, Any]:
    payload = read_json_input(input_path)
    state_dir = root / STATE_DIR_NAME
    with index_lock(state_dir), contextlib.closing(connect_db(root)) as connection:
        file_row = connection.execute(
            """SELECT id, folder_id, relative_path, source_hash, pipeline_fingerprint, metadata_json FROM files
               WHERE id=? AND lifecycle_status='active' AND parse_status='success'""",
            (file_id,),
        ).fetchone()
        if file_row is None:
            raise DocIndexError(f"Searchable active file id {file_id} does not exist", 4)
        if not isinstance(payload, dict) or "version" not in payload:
            raise DocIndexError("Missing version from enrichment-payload", 2)
        if payload["version"] != metadata_version(file_row):
            raise DocIndexError("Stale metadata version; fetch a new enrichment-payload", 3)
        config = load_config(root)
        schema = None
        if "custom_fields" in payload:
            schema, _, key = structured_api().prepare(config)
            if not schema or key != payload.get("schema_fingerprint"):
                raise DocIndexError("Missing or stale schema_fingerprint. Fetch a new enrichment-payload.", 3)
        normalized = validate_metadata_payload(connection, file_id, payload, schema=schema)
        old = json.loads(file_row["metadata_json"])
        for key in ("manual", "extracted"):
            if key in old:
                normalized[key] = old[key]
        checked_source(root, file_row, config)
        with connection:
            connection.execute(
                """UPDATE files SET summary=?, document_type=?, metadata_json=?,
                   enrichment_status='success', enrichment_fingerprint=?, enriched_at=?, updated_at=?
                   WHERE id=?""",
                (
                    normalized["summary"],
                    normalized["document_type"],
                    json_dump(normalized),
                    fingerprint,
                    utc_now(),
                    utc_now(),
                    file_id,
                ),
            )
            refresh_folder_branch(connection, int(file_row["folder_id"]))
            if __package__:
                from . import relation_index
            else:
                import relation_index
            relation_index.refresh(connection, file_id)
    return {"file_id": file_id, "enrichment_status": "success", "fingerprint": fingerprint}


def folder_pending(root: Path, limit: int) -> dict[str, Any]:
    if limit < 1:
        raise DocIndexError("folder limit must be positive", 2)
    with contextlib.closing(connect_db(root)) as connection:
        rows = connection.execute(
            """SELECT f.id AS folder_id, f.relative_path, f.local_summary, f.content_hash
               FROM folders f WHERE f.active=1 AND f.enrichment_status!='success'
                 AND NOT EXISTS (
                    SELECT 1 FROM folders child
                    WHERE child.parent_id=f.id AND child.active=1 AND child.enrichment_status!='success'
                 )
               ORDER BY LENGTH(f.relative_path) DESC, f.relative_path LIMIT ?""",
            (limit,),
        ).fetchall()
    return {"folders": [dict(row) for row in rows]}


def folder_payload(root: Path, folder_id: int, max_items: int, offset: int = 0) -> dict[str, Any]:
    if max_items < 1:
        raise DocIndexError("max_items must be positive", 2)
    if offset < 0:
        raise DocIndexError("offset must not be negative", 2)
    with contextlib.closing(connect_db(root)) as connection:
        folder = connection.execute(
            "SELECT id, name, relative_path, local_summary, content_hash FROM folders WHERE id=? AND active=1",
            (folder_id,),
        ).fetchone()
        if folder is None:
            raise DocIndexError(f"Active folder id {folder_id} does not exist", 4)
        total_items = connection.execute(
            """SELECT
                 (SELECT COUNT(*) FROM files WHERE folder_id=? AND lifecycle_status='active') +
                 (SELECT COUNT(*) FROM folders WHERE parent_id=? AND active=1)""",
            (folder_id, folder_id),
        ).fetchone()[0]
        items = connection.execute(
            """SELECT item_type, item_id, name, summary FROM (
                   SELECT 'file' AS item_type, id AS item_id, filename AS name, summary
                   FROM files WHERE folder_id=? AND lifecycle_status='active'
                   UNION ALL
                   SELECT 'folder' AS item_type, id AS item_id, name, summary
                   FROM folders WHERE parent_id=? AND active=1
               ) ORDER BY item_type, name LIMIT ? OFFSET ?""",
            (folder_id, folder_id, max_items, offset),
        ).fetchall()
    selected_files = [
        {"file_id": row["item_id"], "filename": row["name"], "summary": row["summary"]}
        for row in items
        if row["item_type"] == "file"
    ]
    selected_children = [
        {"folder_id": row["item_id"], "name": row["name"], "summary": row["summary"]}
        for row in items
        if row["item_type"] == "folder"
    ]
    next_offset = offset + len(items)
    return {
        "folder": dict(folder),
        "direct_files": selected_files,
        "child_folders": selected_children,
        "offset": offset,
        "next_offset": next_offset if next_offset < total_items else None,
        "total_items": total_items,
        "truncated": next_offset < total_items,
    }


def apply_folder_summary(
    root: Path, folder_id: int, input_path: str, fingerprint: str
) -> dict[str, Any]:
    payload = read_json_input(input_path)
    if not isinstance(payload, dict) or set(payload) != {"content_hash", "summary"}:
        raise DocIndexError("Folder payload must contain exactly content_hash and summary", 2)
    summary = payload["summary"]
    if not isinstance(summary, str) or not summary.strip() or len(summary) > 2000:
        raise DocIndexError("Folder summary must be a non-empty string up to 2000 characters", 2)
    state_dir = root / STATE_DIR_NAME
    with index_lock(state_dir), contextlib.closing(connect_db(root)) as connection:
        row = connection.execute(
            "SELECT parent_id, content_hash FROM folders WHERE id=? AND active=1", (folder_id,)
        ).fetchone()
        if row is None:
            raise DocIndexError(f"Active folder id {folder_id} does not exist", 4)
        if payload["content_hash"] != row["content_hash"]:
            raise DocIndexError("Folder content changed; request a fresh folder payload", 3)
        with connection:
            connection.execute(
                """UPDATE folders SET summary=?, enrichment_status='success', enrichment_fingerprint=?,
                   enriched_at=?, updated_at=? WHERE id=?""",
                (summary.strip(), fingerprint, utc_now(), utc_now(), folder_id),
            )
            if row["parent_id"] is not None:
                refresh_folder_branch(connection, int(row["parent_id"]))
    return {"folder_id": folder_id, "enrichment_status": "success", "fingerprint": fingerprint}
