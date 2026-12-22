from __future__ import annotations

import contextlib
import os
import sqlite3
import time
from pathlib import Path
from typing import Iterator

if __package__:
    from .index_config import DB_NAME, SCHEMA_VERSION, STATE_DIR_NAME, DocIndexError, validate_state
else:
    from index_config import DB_NAME, SCHEMA_VERSION, STATE_DIR_NAME, DocIndexError, validate_state


@contextlib.contextmanager
def index_lock(state_dir: Path, timeout: float = 10.0) -> Iterator[None]:
    if state_dir.name == STATE_DIR_NAME:
        validate_state(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / "writer.lock"
    handle = lock_path.open("a+b")
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write(b"0")
        handle.flush()
    deadline = time.monotonic() + timeout
    acquired = False
    try:
        while not acquired:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError:
                if time.monotonic() >= deadline:
                    raise DocIndexError("DocIndex is locked by another writer", 5)
                time.sleep(0.1)
        yield
    finally:
        if acquired:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


def connect_db(root: Path, *, read_only: bool = False) -> sqlite3.Connection:
    validate_state(root / STATE_DIR_NAME)
    db_path = root / STATE_DIR_NAME / DB_NAME
    if not db_path.exists():
        raise DocIndexError(f"DocIndex database is missing: {db_path}", 3)
    if read_only:
        connection = sqlite3.connect(db_path.absolute().as_uri() + "?mode=ro", uri=True, timeout=30)
    else:
        connection = sqlite3.connect(db_path, timeout=30)
        connection.execute("PRAGMA journal_mode = WAL")
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 30000")
    try:
        row = connection.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()
    except sqlite3.OperationalError as exc:
        connection.close()
        raise DocIndexError(f"Invalid DocIndex database schema: {db_path}", 3) from exc
    if row is None or str(row["value"]) != str(SCHEMA_VERSION):
        connection.close()
        raise DocIndexError(f"Unsupported DocIndex database schema: {db_path}. Run upgrade for diagnostics.", 3)
    return connection


def create_database(root: Path) -> None:
    validate_state(root / STATE_DIR_NAME)
    db_path = root / STATE_DIR_NAME / DB_NAME
    connection = sqlite3.connect(db_path, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        existing_version = 0
        table_exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_meta'"
        ).fetchone()
        if table_exists:
            row = connection.execute(
                "SELECT value FROM schema_meta WHERE key='schema_version'"
            ).fetchone()
            existing_version = int(row["value"]) if row else 0
        if existing_version > SCHEMA_VERSION:
            raise DocIndexError(f"Database schema {existing_version} is newer than supported {SCHEMA_VERSION}", 3)
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS schema_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS folders (
                id INTEGER PRIMARY KEY,
                parent_id INTEGER REFERENCES folders(id),
                name TEXT NOT NULL,
                relative_path TEXT NOT NULL,
                relative_path_key TEXT NOT NULL UNIQUE,
                summary TEXT NOT NULL DEFAULT '',
                local_summary TEXT NOT NULL DEFAULT '',
                content_hash TEXT,
                enrichment_status TEXT NOT NULL DEFAULT 'pending',
                enrichment_fingerprint TEXT,
                enriched_at TEXT,
                active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS files (
                id INTEGER PRIMARY KEY,
                folder_id INTEGER NOT NULL REFERENCES folders(id),
                filename TEXT NOT NULL,
                relative_path TEXT NOT NULL,
                relative_path_key TEXT NOT NULL UNIQUE,
                extension TEXT NOT NULL,
                size INTEGER NOT NULL,
                modified_ns INTEGER NOT NULL,
                file_system_id TEXT NOT NULL,
                source_hash TEXT,
                pipeline_fingerprint TEXT,
                document_type TEXT,
                summary TEXT NOT NULL DEFAULT '',
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                indexed_at TEXT,
                last_seen_scan_id INTEGER,
                parse_status TEXT NOT NULL DEFAULT 'pending',
                error_message TEXT,
                last_attempt_at TEXT,
                enrichment_status TEXT NOT NULL DEFAULT 'pending',
                enrichment_fingerprint TEXT,
                enriched_at TEXT,
                embedding_status TEXT NOT NULL DEFAULT 'disabled',
                full_text_status TEXT NOT NULL DEFAULT 'missing',
                full_text_path TEXT,
                full_text_source_hash TEXT,
                full_text_pipeline_fingerprint TEXT,
                page_count INTEGER,
                sheet_count INTEGER,
                lifecycle_status TEXT NOT NULL DEFAULT 'active',
                deleted_at TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_files_folder ON files(folder_id);
            CREATE INDEX IF NOT EXISTS idx_files_hash ON files(source_hash);
            CREATE INDEX IF NOT EXISTS idx_files_fsid ON files(file_system_id);
            CREATE INDEX IF NOT EXISTS idx_files_lifecycle ON files(lifecycle_status);

            CREATE TABLE IF NOT EXISTS chunks (
                id INTEGER PRIMARY KEY,
                file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
                chunk_index INTEGER NOT NULL,
                section_title TEXT NOT NULL DEFAULT '',
                text TEXT NOT NULL,
                token_count INTEGER NOT NULL,
                source_locator_json TEXT NOT NULL,
                summary TEXT NOT NULL DEFAULT '',
                UNIQUE(file_id, chunk_index)
            );

            CREATE TABLE IF NOT EXISTS scan_runs (
                id INTEGER PRIMARY KEY,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                mode TEXT NOT NULL,
                status TEXT NOT NULL,
                counters_json TEXT,
                errors_json TEXT
            );

            CREATE TABLE IF NOT EXISTS embeddings (
                chunk_id INTEGER PRIMARY KEY REFERENCES chunks(id) ON DELETE CASCADE,
                model_id TEXT NOT NULL,
                embedding_fingerprint TEXT NOT NULL,
                dimension INTEGER NOT NULL,
                vector BLOB NOT NULL,
                text_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_embeddings_model
                ON embeddings(model_id, embedding_fingerprint);
            """
        )
        columns = {
            ("folders", "local_summary"): "TEXT NOT NULL DEFAULT ''",
            ("folders", "enrichment_status"): "TEXT NOT NULL DEFAULT 'pending'",
            ("folders", "enrichment_fingerprint"): "TEXT",
            ("folders", "enriched_at"): "TEXT",
            ("files", "enrichment_fingerprint"): "TEXT",
            ("files", "enriched_at"): "TEXT",
        }
        for (table, column), declaration in columns.items():
            existing_columns = {
                item["name"] for item in connection.execute(f"PRAGMA table_info({table})")
            }
            if column not in existing_columns:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
        if existing_version == 1:
            connection.execute("UPDATE folders SET local_summary=summary WHERE local_summary='' ")
        try:
            connection.execute(
                """CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
                    text,
                    filename,
                    section_title,
                    file_id UNINDEXED,
                    chunk_id UNINDEXED,
                    tokenize='unicode61 remove_diacritics 2'
                )"""
            )
        except sqlite3.OperationalError as exc:
            raise DocIndexError("This Python SQLite build does not include FTS5", 3) from exc
        connection.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        connection.commit()
    finally:
        connection.close()


def ensure_current_schema(root: Path) -> None:
    validate_state(root / STATE_DIR_NAME)
    db_path = root / STATE_DIR_NAME / DB_NAME
    if not db_path.exists():
        raise DocIndexError(f"DocIndex database is missing: {db_path}", 3)
    connection = sqlite3.connect(db_path, timeout=30)
    try:
        row = connection.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()
        version = int(row[0]) if row else 0
    except (sqlite3.Error, ValueError) as exc:
        raise DocIndexError(f"Invalid DocIndex database schema: {db_path}", 3) from exc
    finally:
        connection.close()
    if version < SCHEMA_VERSION:
        with index_lock(root / STATE_DIR_NAME):
            create_database(root)
    elif version > SCHEMA_VERSION:
        raise DocIndexError(f"Unsupported DocIndex database schema: {version}", 3)
