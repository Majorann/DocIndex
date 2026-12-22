"""Read-only integrity diagnostics and explicit DocIndex maintenance."""

from __future__ import annotations

import io
import sqlite3
import uuid
from contextlib import closing, nullcontext
from pathlib import Path
from typing import Any

if __package__:
    from . import doc_index as index
else:
    import doc_index as index


_REQUIRED_COLUMNS = {
    "schema_meta": "key value",
    "folders": "id parent_id name relative_path relative_path_key summary active created_at updated_at",
    "files": (
        "id folder_id filename relative_path relative_path_key extension size modified_ns file_system_id "
        "source_hash pipeline_fingerprint document_type summary metadata_json created_at updated_at indexed_at "
        "last_seen_scan_id parse_status error_message last_attempt_at enrichment_status embedding_status "
        "full_text_status full_text_path full_text_source_hash full_text_pipeline_fingerprint page_count "
        "sheet_count lifecycle_status deleted_at"
    ),
    "chunks": "id file_id chunk_index section_title text token_count source_locator_json summary",
    "scan_runs": "id started_at finished_at mode status counters_json errors_json",
    "embeddings": "chunk_id model_id embedding_fingerprint dimension vector text_hash created_at",
    "chunks_fts": "text filename section_title file_id chunk_id",
}
_V2_COLUMNS = {
    "folders": "local_summary content_hash enrichment_status enrichment_fingerprint enriched_at",
    "files": "enrichment_fingerprint enriched_at",
}


def _validate_state(root: Path) -> None:
    index.validate_state(root / index.STATE_DIR_NAME)


def _read_database(root: Path) -> sqlite3.Connection:
    path = root / index.STATE_DIR_NAME / index.DB_NAME
    db = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=30)
    db.row_factory = sqlite3.Row
    return db


def _cache_issue(state: Path, row: sqlite3.Row) -> str | None:
    status = row["full_text_status"]
    if status == "failed":
        return "Full-text generation failed"
    if status == "stale" or (status == "missing" and not row["full_text_path"]):
        return None
    if status not in {"missing", "valid"}:
        return "Invalid full-text status"
    try:
        path = index.matching_cache_path(state, row)
        if path is None:
            return "Cache lacks a matching revision or Markdown checksum"
        with index.verified_cache(path) as stream:
            with io.TextIOWrapper(stream, encoding="utf-8") as handle:
                while handle.read(64 * 1024):
                    pass
    except (OSError, UnicodeError, index.DocIndexError) as exc:
        return f"Full-text cache cannot be read: {exc}"
    return None


def _fts_rows(db: sqlite3.Connection, file_id: int) -> list[tuple]:
    return [
        tuple(row) for row in db.execute(
            "SELECT text, filename, section_title, file_id, chunk_id FROM chunks_fts "
            "WHERE file_id=? ORDER BY CAST(chunk_id AS INTEGER)",
            (str(file_id),),
        )
    ]


def _expected_fts(db: sqlite3.Connection, row: sqlite3.Row) -> list[tuple]:
    return [
        (chunk["text"], row["filename"], chunk["section_title"], str(row["id"]), str(chunk["id"]))
        for chunk in db.execute(
            "SELECT id, text, section_title FROM chunks WHERE file_id=? ORDER BY id", (row["id"],)
        )
    ]


def _fts_issues(db: sqlite3.Connection) -> list[int | str]:
    return [row[0] for row in db.execute(
        """WITH projection AS (
               SELECT file_id, chunk_id, count(*) AS copies,
                      min(text) AS text, min(filename) AS filename, min(section_title) AS section_title
               FROM chunks_fts GROUP BY file_id, chunk_id
           )
           SELECT f.id FROM files f JOIN chunks c ON c.file_id=f.id
           LEFT JOIN projection p ON p.file_id=CAST(f.id AS TEXT) AND p.chunk_id=CAST(c.id AS TEXT)
           WHERE f.lifecycle_status='active'
             AND (p.copies IS NOT 1 OR p.text IS NOT c.text
                  OR p.filename IS NOT f.filename OR p.section_title IS NOT c.section_title)
           UNION
           SELECT p.file_id FROM projection p
           LEFT JOIN chunks c ON c.id=CAST(p.chunk_id AS INTEGER)
           LEFT JOIN files f ON f.id=c.file_id
           WHERE f.id IS NULL OR CAST(f.id AS TEXT) IS NOT p.file_id OR f.lifecycle_status != 'active'"""
    )]


def _inspect(root: Path, *, check_cache: bool) -> dict[str, Any]:
    _validate_state(root)
    state = root / index.STATE_DIR_NAME
    result: dict[str, Any] = {
        "ok": False, "schema_version": None, "expected_schema_version": index.SCHEMA_VERSION,
        "issues": [],
    }
    issues = result["issues"]

    def report(code: str, detail: str, **fields: Any) -> None:
        issues.append({"code": code, "detail": detail, **fields})

    if not (state / index.DB_NAME).is_file():
        report("database_missing", "DocIndex database is missing")
        return result
    try:
        index.load_config(root)
    except index.DocIndexError as exc:
        report("configuration", str(exc))

    try:
        with closing(_read_database(root)) as db:
            db.execute("BEGIN")
            for row in db.execute("PRAGMA integrity_check"):
                if row[0] != "ok":
                    report("sqlite_integrity", row[0])
            for row in db.execute("PRAGMA foreign_key_check"):
                report("foreign_key", f"{row[0]} row {row[1]} references missing {row[2]}")

            tables = {
                row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if "schema_meta" in tables:
                row = db.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
                if row is not None:
                    try:
                        result["schema_version"] = int(row[0])
                    except (TypeError, ValueError):
                        pass
            version = result["schema_version"]
            if version != index.SCHEMA_VERSION:
                report("schema_version", f"Found {version}, expected {index.SCHEMA_VERSION}")
            if version not in {1, index.SCHEMA_VERSION}:
                return result

            for table, names in _REQUIRED_COLUMNS.items():
                if table not in tables:
                    report("schema_table", f"Missing table {table}")
                    continue
                required = set(names.split())
                if version == index.SCHEMA_VERSION:
                    required.update(_V2_COLUMNS.get(table, "").split())
                columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
                for column in sorted(required - columns):
                    report("schema_column", f"Missing column {table}.{column}")

            if check_cache and not any(issue["code"] != "schema_version" for issue in issues):
                for file_id in _fts_issues(db):
                    report("fts_projection", "Search index differs from the active chunks", file_id=file_id)
                for row in db.execute("SELECT * FROM files WHERE lifecycle_status='active' ORDER BY id"):
                    detail = _cache_issue(state, row)
                    if detail:
                        report("cache", detail, file_id=row["id"])
    except sqlite3.Error as exc:
        report("sqlite_error", str(exc))

    result["ok"] = not issues
    return result


def check(root: Path) -> dict[str, Any]:
    return _inspect(root, check_cache=True)


def upgrade(root: Path, *, apply: bool = False) -> dict[str, Any]:
    _validate_state(root)
    root = root.resolve()
    state = root / index.STATE_DIR_NAME
    if not (state / index.DB_NAME).is_file():
        raise index.DocIndexError("DocIndex database is missing", 3)

    with index.index_lock(state) if apply else nullcontext():
        inspection = _inspect(root, check_cache=False)
        version = inspection["schema_version"]
        result = {
            "dry_run": not apply, "status": "blocked", "schema_version": version,
            "target_schema_version": index.SCHEMA_VERSION, "backup": None,
            "issues": inspection["issues"],
        }
        if inspection["ok"]:
            result["status"] = "current"
        elif version == 1 and all(issue["code"] == "schema_version" for issue in inspection["issues"]):
            if not apply:
                result["status"] = "ready"
                return result
            if __package__:
                from .index_backup import backup
            else:
                from index_backup import backup

            destination = root.parent / f"{root.name}-doc-index-backup-{uuid.uuid4().hex}"
            backup(root, destination, already_locked=True)
            try:
                index.create_database(root)
            except (OSError, sqlite3.Error, index.DocIndexError) as exc:
                raise index.DocIndexError(
                    f"Schema upgrade failed: {exc}. Backup: {destination}", 3
                ) from exc
            final = _inspect(root, check_cache=False)
            result.update(
                status="upgraded" if final["ok"] else "blocked",
                schema_version=final["schema_version"], backup=str(destination), issues=final["issues"],
            )
        return result


def repair(root: Path, file_id: int, *, apply: bool = False) -> dict[str, Any]:
    if not 1 <= file_id < 2**63:
        raise index.DocIndexError("Expected a positive SQLite file ID", 2)
    _validate_state(root)
    state = root / index.STATE_DIR_NAME
    if not (state / index.DB_NAME).is_file():
        raise index.DocIndexError("DocIndex database is missing", 3)
    with index.index_lock(state) if apply else nullcontext():
        with closing(index.connect_db(root, read_only=not apply)) as db, db:
            db.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
            row = db.execute(
                "SELECT * FROM files WHERE id=? AND lifecycle_status='active'", (file_id,)
            ).fetchone()
            if row is None:
                raise index.DocIndexError(f"Active file id {file_id} does not exist", 4)
            expected = _expected_fts(db, row)
            repair_fts = _fts_rows(db, file_id) != expected
            cache_issue = _cache_issue(state, row)
            actions = []
            if repair_fts:
                actions.append("rebuild_fts")
            if cache_issue:
                actions.append("rebuild_cache")

            result = {
                "dry_run": not apply, "status": "ready" if actions else "healthy",
                "file_id": file_id, "relative_path": row["relative_path"],
                "actions": actions, "cache_issue": cache_issue,
            }
            if not apply or not actions:
                return result

            if cache_issue:
                config = index.load_config(root)
                source, stat = index.checked_source(root, row, config)
                try:
                    parsed, digest, _ = index.parse_stable_document(
                        source, row["extension"], config, source_hash=row["source_hash"], source_stat=stat
                    )
                    if digest != row["source_hash"]:
                        raise index.DocIndexError("Source changed during repair", 3)
                    relative = index.write_cache(state, file_id, digest, row["pipeline_fingerprint"], parsed.markdown)
                except (OSError, index.ParserError) as exc:
                    raise index.DocIndexError(f"Cannot rebuild full-text cache: {exc}", 3) from exc
                db.execute(
                    "UPDATE files SET full_text_status='valid', full_text_path=?, "
                    "full_text_source_hash=source_hash, full_text_pipeline_fingerprint=pipeline_fingerprint, "
                    "updated_at=? WHERE id=?",
                    (relative, index.utc_now(), file_id),
                )
            if repair_fts:
                db.execute("DELETE FROM chunks_fts WHERE file_id=?", (str(file_id),))
                db.executemany(
                    "INSERT INTO chunks_fts(text, filename, section_title, file_id, chunk_id) "
                    "VALUES(?, ?, ?, ?, ?)",
                    expected,
                )
            result["status"] = "repaired"
            return result
