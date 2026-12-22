#!/usr/bin/env python3
"""Deterministic local document index used by the DocIndex Codex skill."""

from __future__ import annotations

import argparse
import contextlib
import csv
import dataclasses
import datetime as dt
import fnmatch
import hashlib
import heapq
import importlib.metadata
import importlib.util
import io
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
import time
import traceback
import zipfile
from array import array
from collections import OrderedDict
from functools import lru_cache
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath
from typing import Any, Iterator, Sequence
from xml.etree import ElementTree as ET


VERSION = "1.0.0"
CONTRACT_VERSION = 1
SCHEMA_VERSION = 2
PARSER_VERSION = "doc-index-parser-v5"
EMBEDDING_PIPELINE_VERSION = "sentence-transformers-e5-windowed-v2"
STATE_DIR_NAME = ".doc-index"
CONFIG_NAME = "config.json"
DB_NAME = "index.db"
EXTRA_TYPES = {
    ".png": "image", ".jpg": "image", ".jpeg": "image", ".tif": "image", ".tiff": "image",
    ".doc": "legacy_word", ".rtf": "rich_text", ".pptx": "presentation",
    ".odt": "opendocument_text", ".ods": "opendocument_spreadsheet",
    ".eml": "email", ".msg": "outlook_message",
    ".html": "html", ".htm": "html", ".xml": "xml", ".zip": "archive",
}
DEFAULT_CONFIG: dict[str, Any] = {
    "version": 1,
    "root": ".",
    "exclude": [
        ".doc-index",
        ".git",
        "node_modules",
        "~$*",
        "*.tmp",
        "*.part",
        ".DS_Store",
        "Thumbs.db",
    ],
    "supported_extensions": [".pdf", ".docx", ".xlsx", ".xls", ".csv", ".txt", ".md", *EXTRA_TYPES],
    "chunk_tokens": 1200,
    "chunk_strategy": "classic",
    "chunk_overlap_tokens": 120,
    "max_text_bytes": 100_000_000,
    "text_encoding": "auto",
    "max_workbook_cells": 250_000,
    "max_source_bytes": 500_000_000,
    "max_pdf_pages": 2000,
    "update_batch_size": 25,
    "max_scan_entries": 250_000,
    "parser_timeout_seconds": 600,
    "parser_memory_bytes": 8 * 1024**3,
    "pipeline_version": 2,
    "pdf": {
        "parser": "docling",
        "document_timeout_seconds": 600,
        "ocr_enabled": True,
        "ocr_engine": "rapidocr",
        "ocr_languages": ["cyrillic"],
        "artifacts_path": None,
    },
    "embeddings": {
        "enabled": True,
        "model": "intfloat/multilingual-e5-small",
        "batch_size": 32,
        "device": "cpu",
        "cache_folder": None,
    },
}


class DocIndexError(Exception):
    def __init__(self, message: str, exit_code: int = 1):
        super().__init__(message)
        self.exit_code = exit_code


def error_payload(message: str, code: int) -> dict:
    kinds = {1: "failure", 2: "invalid_argument", 3: "index_error", 4: "not_found",
             5: "locked", 130: "interrupted"}
    return {"contract_version": CONTRACT_VERSION, "error": {
        "code": kinds.get(code, "failure"), "exit_code": code, "message": message,
    }}


class CommandParser(argparse.ArgumentParser):
    def error(self, message):
        raise DocIndexError(message, 2)


class ParserError(Exception):
    pass


class UnsupportedParser(ParserError):
    pass


@dataclasses.dataclass(frozen=True)
class Candidate:
    path: Path
    relative_path: str
    relative_path_key: str
    filename: str
    extension: str
    folder_key: str
    size: int
    modified_ns: int
    file_system_id: str


@dataclasses.dataclass(frozen=True)
class ParsedBlock:
    title: str
    text: str
    locator: dict[str, Any]


@dataclasses.dataclass(frozen=True)
class ParsedDocument:
    markdown: str
    blocks: list[ParsedBlock]
    page_count: int | None = None
    sheet_count: int | None = None


@dataclasses.dataclass(frozen=True)
class Chunk:
    index: int
    section_title: str
    text: str
    token_count: int
    locator: dict[str, Any]


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def path_key(relative_path: str) -> str:
    normalized = PurePosixPath(relative_path).as_posix()
    return normalized.lower() if os.name == "nt" else normalized


def storage_keys(paths, previous) -> dict[str, str]:
    """Reuse legacy casefold keys by original spelling, including inactive records."""
    existing = {path_key(row["relative_path"]): row["relative_path_key"] for row in previous}
    occupied = set(existing.values())
    result = {}
    for path in paths:
        key = path_key(path)
        if key in result:
            raise DocIndexError(f"Ambiguous index path: {path!r} (key {key!r})", 3)
        stored = existing.get(key)
        if stored is None:
            stored = key
            # A legacy key for straße may already occupy strasse.
            while stored in occupied:
                stored = ":" + stored
        occupied.add(stored)
        result[key] = stored
    return result


def relative_posix(path: Path, root: Path) -> str:
    rel = path.relative_to(root)
    value = PurePosixPath(*rel.parts).as_posix()
    return value or "."


def redirected_path(path: Path) -> bool:
    if path.is_symlink() or path.is_junction():
        return True
    if path.resolve() == path:
        return False
    if os.name != "nt":
        return True
    # Windows resolves 8.3 aliases in ordinary directories too. Inspect every
    # existing component without following reparse points, even above the root.
    if ".." in path.parts:
        return True
    for component in (*reversed(path.parents), path):
        try:
            attributes = component.lstat().st_file_attributes
        except FileNotFoundError:
            break
        if attributes & 0x400:  # FILE_ATTRIBUTE_REPARSE_POINT
            return True
    return False


def validate_state(state: Path) -> None:
    state = state.absolute()
    names = (CONFIG_NAME, DB_NAME, "writer.lock", "parsed", DB_NAME + "-wal",
             DB_NAME + "-shm", DB_NAME + "-journal")
    try:
        for path in (state, *(state / name for name in names)):
            if redirected_path(path):
                raise DocIndexError(f"Refusing redirected index path: {path}", 3)
            if path.is_file() and path.stat().st_nlink > 1:
                raise DocIndexError(f"Refusing hard-linked index file: {path}", 3)
    except (OSError, RuntimeError) as exc:
        raise DocIndexError(f"Cannot validate index paths: {exc}", 3) from exc


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                         dir=path.parent, delete=False, suffix=".tmp") as handle:
            temp = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def load_config(root: Path) -> dict[str, Any]:
    validate_state(root / STATE_DIR_NAME)
    config_path = root / STATE_DIR_NAME / CONFIG_NAME
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise DocIndexError(f"DocIndex is not initialized at {root}", 3) from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise DocIndexError(f"Invalid DocIndex configuration: {config_path}: {exc}", 3) from exc
    if not isinstance(raw, dict) or raw.get("version") != 1 or raw.get("root") != ".":
        raise DocIndexError(f"Unsupported or unsafe DocIndex configuration: {config_path}", 3)
    merged = dict(DEFAULT_CONFIG)
    merged.update(raw)
    for nested_key in ("pdf", "embeddings"):
        nested = dict(DEFAULT_CONFIG[nested_key])
        supplied = raw.get(nested_key, {})
        if not isinstance(supplied, dict):
            raise DocIndexError(f"Invalid {nested_key} configuration in {config_path}", 3)
        nested.update(supplied)
        merged[nested_key] = nested
    if not isinstance(merged.get("exclude"), list) or not isinstance(merged.get("supported_extensions"), list):
        raise DocIndexError(f"Invalid list fields in {config_path}", 3)
    for key in ("exclude", "supported_extensions"):
        if any(not isinstance(item, str) or not item for item in merged[key]):
            raise DocIndexError(f"{key} must contain non-empty strings", 3)
    if any(not item.startswith(".") for item in merged["supported_extensions"]):
        raise DocIndexError("supported_extensions entries must start with a dot", 3)
    for key in ("chunk_tokens", "max_text_bytes", "max_workbook_cells", "max_source_bytes", "max_pdf_pages", "pipeline_version", "update_batch_size", "max_scan_entries", "parser_memory_bytes"):
        if type(merged[key]) is not int or merged[key] < 1:
            raise DocIndexError(f"{key} must be a positive integer", 3)
    if type(merged["chunk_overlap_tokens"]) is not int or not 0 <= merged["chunk_overlap_tokens"] < merged["chunk_tokens"]:
        raise DocIndexError("chunk_overlap_tokens must be non-negative and less than chunk_tokens", 3)
    if merged["chunk_strategy"] not in ("classic", "structured"):
        raise DocIndexError("chunk_strategy must be classic or structured", 3)
    parser_timeout = merged["parser_timeout_seconds"]
    if type(parser_timeout) not in (int, float) or not math.isfinite(parser_timeout) or parser_timeout <= 0:
        raise DocIndexError("parser_timeout_seconds must be finite and positive", 3)
    if merged["parser_memory_bytes"] > sys.maxsize:
        raise DocIndexError("parser_memory_bytes exceeds the platform address range", 3)
    encoding = merged["text_encoding"]
    if not isinstance(encoding, str) or not encoding:
        raise DocIndexError("text_encoding must be auto or a codec name", 3)
    if encoding != "auto":
        import codecs
        try:
            codecs.lookup(encoding)
        except LookupError as exc:
            raise DocIndexError(f"Unknown text_encoding: {encoding}", 3) from exc
    pdf, embeddings = merged["pdf"], merged["embeddings"]
    if not isinstance(pdf["parser"], str) or pdf["parser"].casefold() not in {"docling", "pypdf"}:
        raise DocIndexError("pdf.parser must be docling or pypdf", 3)
    if pdf["ocr_engine"] != "rapidocr" or type(pdf["ocr_enabled"]) is not bool:
        raise DocIndexError("pdf requires a boolean ocr_enabled and rapidocr ocr_engine", 3)
    if type(pdf.get("selective_ocr", False)) is not bool:
        raise DocIndexError("pdf.selective_ocr must be boolean", 3)
    if pdf.get("selective_ocr") and (pdf["parser"].casefold() != "pypdf" or not pdf["ocr_enabled"]):
        raise DocIndexError("pdf.selective_ocr requires pypdf and ocr_enabled=true", 3)
    timeout = pdf["document_timeout_seconds"]
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise DocIndexError("pdf.document_timeout_seconds must be finite and positive", 3)
    if not isinstance(pdf["ocr_languages"], list) or not pdf["ocr_languages"] or any(not isinstance(item, str) or not item for item in pdf["ocr_languages"]):
        raise DocIndexError("pdf.ocr_languages must be a non-empty list of language names", 3)
    if type(embeddings["enabled"]) is not bool:
        raise DocIndexError("embeddings.enabled must be boolean", 3)
    if type(embeddings["batch_size"]) is not int or embeddings["batch_size"] < 1:
        raise DocIndexError("embeddings.batch_size must be a positive integer", 3)
    for key in ("model", "device"):
        if not isinstance(embeddings[key], str) or not embeddings[key].strip():
            raise DocIndexError(f"embeddings.{key} must be a non-empty string", 3)
    for settings, key in ((pdf, "artifacts_path"), (embeddings, "cache_folder")):
        if settings[key] is not None and (not isinstance(settings[key], str) or not settings[key].strip()):
            raise DocIndexError(f"{key} must be null or a non-empty path", 3)
    return merged


def resolve_root(root_arg: str | None, *, initializing: bool = False) -> Path:
    if root_arg:
        root = Path(root_arg).expanduser().resolve()
        if not root.is_dir():
            raise DocIndexError(f"Root is not a directory: {root}", 2)
        if not initializing and not (root / STATE_DIR_NAME / CONFIG_NAME).is_file():
            raise DocIndexError(f"DocIndex is not initialized at {root}", 3)
        return root

    current = Path.cwd().resolve()
    if initializing:
        return current
    for candidate in (current, *current.parents):
        if (candidate / STATE_DIR_NAME / CONFIG_NAME).is_file():
            return candidate
    raise DocIndexError("No .doc-index/config.json found in the current directory or its ancestors", 3)


def pipeline_fingerprint(config: dict[str, Any], extension: str = "") -> str:
    relevant = {
        "parser": PARSER_VERSION,
        "pipeline_version": config["pipeline_version"],
        "chunk_tokens": config["chunk_tokens"],
        "chunk_overlap_tokens": config["chunk_overlap_tokens"],
        "max_text_bytes": config["max_text_bytes"],
        "text_encoding": config.get("text_encoding", "auto"),
        "max_workbook_cells": config["max_workbook_cells"],
        "max_source_bytes": config["max_source_bytes"],
        "max_pdf_pages": config["max_pdf_pages"],
        "parser_timeout_seconds": config["parser_timeout_seconds"],
        "parser_memory_bytes": config["parser_memory_bytes"],
        "pdf": {k: v for k, v in config["pdf"].items() if k != "selective_ocr"},
        "docling": package_version("docling"),
        "openpyxl": package_version("openpyxl"),
        "pypdf": package_version("pypdf"),
        "xlrd": package_version("xlrd"),
    }
    if config.get("chunk_strategy") == "structured":
        relevant["structured_chunks"] = 1
    if config["pdf"].get("selective_ocr") and extension in ("", ".pdf", ".zip"):
        relevant["selective_ocr"] = 1
    extensions = {ext.casefold() for ext in config["supported_extensions"]}
    if extension in EXTRA_TYPES:
        relevant["extra_formats"] = 1
        relevant["readers"] = {name: package_version(name) for name in ("pillow", "olefile", "python-oxmsg", "striprtf")}
        if extension == ".zip":
            relevant["archive_line_locations"] = 2
            relevant["archive_extensions"] = sorted(extensions)
            relevant["archive_exclude"] = config["exclude"]
            relevant["archive_limit"] = config["max_scan_entries"]
    return hashlib.sha256(json_dump(relevant).encode("utf-8")).hexdigest()


@lru_cache(maxsize=32)
def package_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def embedding_fingerprint(config: dict[str, Any]) -> str:
    relevant = {
        "pipeline": EMBEDDING_PIPELINE_VERSION,
        "model": config["embeddings"]["model"],
        "sentence_transformers": package_version("sentence-transformers"),
        "passage_prompt": "passage: ",
        "query_prompt": "query: ",
        "normalized": True,
    }
    return hashlib.sha256(json_dump(relevant).encode("utf-8")).hexdigest()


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


def file_system_id(stat: os.stat_result) -> str:
    return f"{getattr(stat, 'st_dev', 0)}:{getattr(stat, 'st_ino', 0)}"


def is_reparse_or_link(entry: os.DirEntry[str]) -> bool:
    if entry.is_symlink():
        return True
    try:
        attributes = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
    except OSError:
        return True
    return bool(attributes & 0x400)


def excluded(relative_path: str, patterns: Sequence[str]) -> bool:
    parts = PurePosixPath(relative_path).parts
    for part in parts:
        if any(fnmatch.fnmatchcase(part.casefold(), pattern.casefold()) for pattern in patterns):
            return True
    return False


def scan_tree(root: Path, config: dict[str, Any]) -> tuple[list[str], list[Candidate], list[str]]:
    extensions = {str(item).casefold() for item in config["supported_extensions"]}
    patterns = [str(item) for item in config["exclude"]]
    folders: list[str] = ["."]
    candidates: list[Candidate] = []
    errors: list[str] = []

    # Keep the recursive depth-first order without risking Python's recursion limit
    # on a deeply nested source tree.  Entry tasks are pushed in reverse order so
    # directories are fully processed before their following siblings.
    tasks: list[tuple[str, Any]] = [("directory", root)]
    scanned_entries = 0
    while tasks:
        task_kind, value = tasks.pop()
        if task_kind == "directory":
            directory = value
            try:
                with os.scandir(directory) as iterator:
                    entries = []
                    for entry in iterator:
                        scanned_entries += 1
                        if scanned_entries > config["max_scan_entries"]:
                            raise DocIndexError(
                                f"Scan exceeds max_scan_entries={config['max_scan_entries']}; "
                                "increase the limit or exclude unrelated directories", 1
                            )
                        entries.append(entry)
                    entries.sort(key=lambda item: item.name.casefold())
            except OSError as exc:
                errors.append(f"{relative_posix(directory, root)}: {exc}")
                continue
            tasks.extend(("entry", entry) for entry in reversed(entries))
            continue

        entry = value
        path = Path(entry.path)
        rel = relative_posix(path, root)
        if (entry.name.casefold() == STATE_DIR_NAME
                or (path.parent == root and re.fullmatch(r"\.doc-index-restore-[a-z0-9_]+\.tmp", entry.name, re.I))
                or excluded(rel, patterns) or is_reparse_or_link(entry)):
            continue
        try:
            if entry.is_dir(follow_symlinks=False):
                folders.append(rel)
                tasks.append(("directory", path))
                continue
            if not entry.is_file(follow_symlinks=False):
                continue
            extension = path.suffix.casefold()
            if extension not in extensions:
                continue
            # Windows DirEntry.stat reports zero file IDs, even for hard links.
            stat = (path.stat(follow_symlinks=False) if os.name == "nt"
                    else entry.stat(follow_symlinks=False))
        except OSError as exc:
            errors.append(f"{rel}: {exc}")
            continue
        parent_rel = relative_posix(path.parent, root)
        candidates.append(
            Candidate(
                path=path,
                relative_path=rel,
                relative_path_key=path_key(rel),
                filename=path.name,
                extension=extension,
                folder_key=path_key(parent_rel),
                size=stat.st_size,
                modified_ns=stat.st_mtime_ns,
                file_system_id=file_system_id(stat),
            )
        )

    return folders, candidates, errors


def hash_stable_file(path: Path, attempts: int = 2) -> tuple[str, os.stat_result]:
    for attempt in range(attempts):
        before = path.stat()
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        after = path.stat()
        if (
            before.st_size == after.st_size
            and before.st_mtime_ns == after.st_mtime_ns
            and file_system_id(before) == file_system_id(after)
        ):
            return digest.hexdigest(), after
        if attempt + 1 < attempts:
            continue
    raise ParserError("file changed while it was being hashed")


def decode_text(data: bytes, encoding: str = "auto") -> str:
    """Decode supported text without treating arbitrary single-byte text as UTF-16."""
    if encoding != "auto":
        try:
            return data.decode(encoding)
        except (LookupError, UnicodeDecodeError) as exc:
            raise ParserError(f"text decoding failed with {encoding}: {exc}") from exc

    # BOMs are unambiguous.  Check the longer UTF-32 signatures first because
    # they share prefixes with UTF-16 BOMs.
    for bom, codec in (
        (b"\xff\xfe\x00\x00", "utf-32"),
        (b"\x00\x00\xfe\xff", "utf-32"),
        (b"\xef\xbb\xbf", "utf-8-sig"),
        (b"\xff\xfe", "utf-16"),
        (b"\xfe\xff", "utf-16"),
    ):
        if data.startswith(bom):
            try:
                return data.decode(codec)
            except UnicodeDecodeError as exc:
                raise ParserError(f"text decoding failed with {codec}: {exc}") from exc

    # A no-BOM UTF-16 file normally has NUL bytes in one alternating byte lane.
    # Requiring a substantial, strongly skewed NUL pattern prevents CP1251 (and
    # other legacy single-byte files) from being silently misclassified.
    sample = data[:8192]
    if len(sample) >= 8 and len(sample) % 2 == 0:
        even_nuls = sample[::2].count(0)
        odd_nuls = sample[1::2].count(0)
        lane_size = len(sample) // 2
        if max(even_nuls, odd_nuls) * 100 >= lane_size * 60 and min(even_nuls, odd_nuls) * 100 <= lane_size * 5:
            codec = "utf-16-be" if even_nuls > odd_nuls else "utf-16-le"
            try:
                return data.decode(codec)
            except UnicodeDecodeError:
                pass

    for codec in ("utf-8", "cp1251"):
        try:
            return data.decode(codec)
        except UnicodeDecodeError:
            pass
    return data.decode("utf-8", errors="replace")


def check_source_size(path: Path, config: dict[str, Any]) -> int:
    size = path.stat().st_size
    limit = int(config["max_source_bytes"])
    if size > limit:
        raise ParserError(f"source file exceeds max_source_bytes ({size})")
    return size


def check_text_size(text: str, config: dict[str, Any], *, subject: str = "extracted text") -> None:
    size = len(text.encode("utf-8"))
    if size > int(config["max_text_bytes"]):
        raise ParserError(f"{subject} exceeds max_text_bytes ({size})")


def clean_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    return str(value).replace("\r", " ").replace("\n", " ").replace("|", "\\|")


def parse_plain(path: Path, config: dict[str, Any]) -> ParsedDocument:
    size = check_source_size(path, config)
    source_limit = int(config["max_source_bytes"])
    text_limit = int(config["max_text_bytes"])
    input_limit = min(source_limit, text_limit)
    if size > input_limit:
        limit_name = "max_source_bytes" if source_limit <= text_limit else "max_text_bytes"
        raise ParserError(f"text file exceeds {limit_name} ({size})")
    with path.open("rb") as handle:
        # Avoid allocating the full configured limit for every short input.
        data = handle.read(size + 1)
    if len(data) != size:
        raise ParserError("text file changed size while being read")
    text = decode_text(data, str(config.get("text_encoding", "auto"))).replace("\x00", "")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    check_text_size(text, config, subject="text file")
    return ParsedDocument(text, [ParsedBlock(path.stem, text, {"kind": "text_lines", "line_start": 1})])


def parse_csv(path: Path, config: dict[str, Any]) -> ParsedDocument:
    plain = parse_plain(path, config)
    cell_limit = int(config["max_workbook_cells"])
    text_limit = int(config["max_text_bytes"])
    previous_field_limit = csv.field_size_limit()
    # The source is already bounded, but csv has a separate global field limit;
    # restore it even if dialect detection or iteration fails.
    csv.field_size_limit(text_limit)
    try:
        try:
            dialect = csv.Sniffer().sniff(plain.markdown[:8192], delimiters=",;\t|")
            reader = csv.reader(io.StringIO(plain.markdown), dialect)
        except csv.Error:
            reader = csv.reader(io.StringIO(plain.markdown))
        rows: list[list[str]] = []
        cell_count = 0
        for row in reader:
            # Empty records still allocate a list and must consume the budget.
            cell_count += max(1, len(row))
            if cell_count > cell_limit:
                raise ParserError("CSV exceeds max_workbook_cells")
            rows.append([clean_cell(cell) for cell in row])
        if not rows:
            markdown = ""
        else:
            width = max(len(row) for row in rows)
            padded_cells = len(rows) * width
            if padded_cells > cell_limit:
                raise ParserError("CSV exceeds max_workbook_cells after rectangular padding")

            def row_size(row: list[str]) -> int:
                if width == 0:
                    return 4
                return 4 + sum(len(cell.encode("utf-8")) for cell in row) + 3 * (width - 1)

            divider_size = 4 if width == 0 else 6 * width + 1
            output_bytes = sum(row_size(row) for row in rows) + divider_size + len(rows)
            if output_bytes > text_limit:
                raise ParserError(f"CSV output exceeds max_text_bytes ({output_bytes})")

            def render_row(row: list[str]) -> str:
                if row:
                    return "| " + " | ".join(row) + " | " * (width - len(row)) + " |"
                return "| " + " | " * max(width - 1, 0) + " |"

            markdown_lines = [render_row(rows[0]), "| " + " | ".join("---" for _ in range(width)) + " |"]
            markdown_lines.extend(render_row(row) for row in rows[1:])
            markdown = "\n".join(markdown_lines)
    except csv.Error as exc:
        raise ParserError(f"CSV parsing failed: {exc}") from exc
    finally:
        csv.field_size_limit(previous_field_limit)
    block = ParsedBlock(path.stem, markdown, {"kind": "csv_rows", "row_start": 1, "row_end": len(rows)})
    return ParsedDocument(markdown, [block])


_DOCLING_CONVERTERS: dict[str, Any] = {}


def resolve_model_path(configured: str | None, environment_name: str, child: str) -> Path | None:
    raw = configured or os.environ.get(environment_name)
    if raw:
        return Path(raw).expanduser().resolve()
    runtime_models = Path(sys.prefix) / "models" / child
    if runtime_models.exists():
        return runtime_models
    runtime_root = Path(sys.prefix) / "models"
    return runtime_root if runtime_root.exists() else None


def get_docling_converter(config: dict[str, Any]) -> Any:
    pdf_config = config["pdf"]
    artifacts_path = resolve_model_path(
        pdf_config.get("artifacts_path"), "DOC_INDEX_DOCLING_ARTIFACTS", "docling"
    )
    if artifacts_path is None:
        raise UnsupportedParser(
            "Docling model artifacts are unavailable; run scripts/setup-runtime.ps1"
        )
    key = json_dump(
        {
            "artifacts_path": str(artifacts_path) if artifacts_path else None,
            "ocr_enabled": pdf_config["ocr_enabled"],
            "ocr_engine": pdf_config["ocr_engine"],
            "ocr_languages": pdf_config["ocr_languages"],
            "timeout": pdf_config["document_timeout_seconds"],
        }
    )
    if key in _DOCLING_CONVERTERS:
        return _DOCLING_CONVERTERS[key]
    try:
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import PdfPipelineOptions, RapidOcrOptions
        from docling.document_converter import DocumentConverter, ImageFormatOption, PdfFormatOption
    except ImportError as exc:
        raise UnsupportedParser("Docling PDF parser is unavailable") from exc
    if pdf_config["ocr_engine"] != "rapidocr":
        raise UnsupportedParser(f"unsupported OCR engine: {pdf_config['ocr_engine']}")
    pipeline_options = PdfPipelineOptions(
        document_timeout=float(pdf_config["document_timeout_seconds"]),
        artifacts_path=artifacts_path,
        enable_remote_services=False,
        do_ocr=bool(pdf_config["ocr_enabled"]),
        do_table_structure=True,
        ocr_options=RapidOcrOptions(
            backend="onnxruntime",
            lang=[str(item) for item in pdf_config["ocr_languages"]],
        ),
    )
    converter = DocumentConverter(
        allowed_formats=[InputFormat.PDF, InputFormat.IMAGE],
        format_options={
            InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline_options),
            InputFormat.IMAGE: ImageFormatOption(pipeline_options=pipeline_options),
        },
    )
    _DOCLING_CONVERTERS[key] = converter
    return converter


def parse_pdf_docling(path: Path, config: dict[str, Any]) -> ParsedDocument:
    check_source_size(path, config)
    converter = get_docling_converter(config)
    try:
        result = converter.convert(
            path,
            raises_on_error=True,
            max_num_pages=int(config["max_pdf_pages"]),
            max_file_size=int(config["max_source_bytes"]),
        )
        page_count = len(result.pages)
        if page_count > int(config["max_pdf_pages"]):
            raise ParserError(f"PDF exceeds max_pdf_pages ({page_count})")
        blocks: list[ParsedBlock] = []
        rendered: list[str] = []
        output_bytes = 0
        for page_number in range(1, page_count + 1):
            page_markdown = result.document.export_to_markdown(page_no=page_number).strip()
            rendered_page = f"<!-- source_page: {page_number} -->\n\n{page_markdown}"
            output_bytes += len(rendered_page.encode("utf-8")) + (2 if rendered else 0)
            if output_bytes > int(config["max_text_bytes"]):
                raise ParserError(f"PDF extracted text exceeds max_text_bytes ({output_bytes})")
            rendered.append(rendered_page)
            if page_markdown:
                blocks.append(
                    ParsedBlock(
                        f"Page {page_number}",
                        page_markdown,
                        {"kind": "pdf_page", "page": page_number, "method": "docling"},
                    )
                )
        if not rendered:
            markdown = result.document.export_to_markdown().strip()
            if markdown:
                check_text_size(markdown, config, subject="PDF extracted text")
                rendered.append(markdown)
                blocks.append(ParsedBlock(path.stem, markdown, {"kind": "pdf_document"}))
    except Exception as exc:
        raise ParserError(f"Docling PDF parsing failed: {exc}") from exc
    if not blocks:
        raise UnsupportedParser("PDF has no usable text after OCR")
    return ParsedDocument("\n\n".join(rendered), blocks, page_count=page_count)


def parse_pdf_pypdf(path: Path, config: dict[str, Any]) -> ParsedDocument:
    check_source_size(path, config)
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise UnsupportedParser("PDF parser unavailable: install pypdf or configure Docling") from exc
    try:
        reader = PdfReader(str(path))
        if reader.is_encrypted and not reader.decrypt(""):
            raise ParserError("encrypted PDF requires a password")
        page_count = len(reader.pages)
        if page_count > int(config["max_pdf_pages"]):
            raise ParserError(f"PDF exceeds max_pdf_pages ({page_count})")
        blocks: list[ParsedBlock] = []
        rendered: list[str] = []
        output_bytes = 0
        for number, page in enumerate(reader.pages, start=1):
            text = (page.extract_text() or "").strip()
            locator = {"kind": "pdf_page", "page": number, "method": "text_layer"}
            if config["pdf"].get("selective_ocr"):
                if __package__:
                    from . import pdf_review
                else:
                    import pdf_review
                layer = pdf_review.analyze_text(text)
                if layer["issues"]:
                    recognized = pdf_review.ocr_text(path, config, number).strip()
                    score = pdf_review.analyze_text(recognized)["score"]
                    locator.update(layer_score=layer["score"], ocr_score=score)
                    if recognized and (not text or score > layer["score"]):
                        text = recognized
                        locator["method"] = "ocr"
            page_markdown = f"<!-- source_page: {number} -->\n\n{text}"
            rendered.append(page_markdown)
            output_bytes += len(page_markdown.encode("utf-8")) + (2 if number > 1 else 0)
            if output_bytes > int(config["max_text_bytes"]):
                raise ParserError(f"PDF extracted text exceeds max_text_bytes ({output_bytes})")
            if text:
                blocks.append(ParsedBlock(f"Page {number}", text, locator))
    except ParserError:
        raise
    except Exception as exc:
        raise ParserError(f"PDF parsing failed: {exc}") from exc
    if not blocks:
        raise UnsupportedParser("PDF has no usable text layer; OCR is required")
    return ParsedDocument("\n\n".join(rendered), blocks, page_count=page_count)


def parse_pdf(path: Path, config: dict[str, Any]) -> ParsedDocument:
    check_source_size(path, config)
    parser_name = str(config["pdf"]["parser"]).casefold()
    if parser_name == "docling":
        return parse_pdf_docling(path, config)
    if parser_name == "pypdf":
        return parse_pdf_pypdf(path, config)
    raise UnsupportedParser(f"unsupported PDF parser: {parser_name}")


W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W = f"{{{W_NS}}}"


def word_text(element: ET.Element) -> str:
    pieces: list[str] = []
    for node in element.iter():
        if node.tag == W + "t":
            pieces.append(node.text or "")
        elif node.tag == W + "tab":
            pieces.append("\t")
        elif node.tag in {W + "br", W + "cr"}:
            pieces.append("\n")
    return "".join(pieces).strip()


def paragraph_heading_level(paragraph: ET.Element) -> int | None:
    style = paragraph.find(f"{W}pPr/{W}pStyle")
    if style is None:
        return None
    value = style.attrib.get(W + "val", "")
    match = re.search(r"(?:Heading|Заголовок)\s*([1-6])", value, re.IGNORECASE)
    return int(match.group(1)) if match else None


def docx_table(table: ET.Element) -> str:
    rows: list[list[str]] = []
    for row in table.findall(f"{W}tr"):
        rows.append([word_text(cell).replace("|", "\\|") for cell in row.findall(f"{W}tc")])
    if not rows:
        return ""
    width = max(len(row) for row in rows)
    rows = [row + [""] * (width - len(row)) for row in rows]
    lines = ["| " + " | ".join(rows[0]) + " |", "| " + " | ".join(["---"] * width) + " |"]
    lines.extend("| " + " | ".join(row) + " |" for row in rows[1:])
    return "\n".join(lines)


def parse_docx(path: Path, config: dict[str, Any]) -> ParsedDocument:
    check_source_size(path, config)
    try:
        with zipfile.ZipFile(path) as archive:
            info = archive.getinfo("word/document.xml")
            if info.file_size > int(config["max_source_bytes"]):
                raise ParserError("DOCX document.xml exceeds max_source_bytes")
            document_xml = archive.read("word/document.xml")
    except (OSError, KeyError, zipfile.BadZipFile) as exc:
        raise ParserError(f"DOCX parsing failed: {exc}") from exc
    try:
        root = ET.fromstring(document_xml)
    except ET.ParseError as exc:
        raise ParserError(f"DOCX XML is invalid: {exc}") from exc
    body = root.find(W + "body")
    if body is None:
        raise ParserError("DOCX has no document body")
    markdown_parts: list[str] = []
    blocks: list[ParsedBlock] = []
    current_title = path.stem
    current_parts: list[str] = []
    block_number = 0

    def flush() -> None:
        nonlocal block_number, current_parts
        content = "\n\n".join(item for item in current_parts if item).strip()
        if content:
            block_number += 1
            blocks.append(
                ParsedBlock(current_title, content, {"kind": "docx_block", "block": block_number})
            )
        current_parts = []

    for child in body:
        if child.tag == W + "p":
            text = word_text(child)
            if not text:
                continue
            heading_level = paragraph_heading_level(child)
            if heading_level:
                flush()
                current_title = text
                rendered = f"{'#' * heading_level} {text}"
            else:
                rendered = text
            markdown_parts.append(rendered)
            current_parts.append(rendered)
        elif child.tag == W + "tbl":
            rendered = docx_table(child)
            if rendered:
                markdown_parts.append(rendered)
                current_parts.append(rendered)
    flush()
    markdown = "\n\n".join(markdown_parts)
    if not blocks and markdown:
        blocks = [ParsedBlock(path.stem, markdown, {"kind": "docx_block", "block": 1})]
    return ParsedDocument(markdown, blocks)


def remember_row(runs: list[list[int]], number: int) -> None:
    # Keep locator metadata bounded since it is repeated in every chunk.
    if len(runs) > 64:
        return
    if runs and number == runs[-1][1] + 1:
        runs[-1][1] = number
    else:
        runs.append([number, number])


def xlsx_merges(sheet, byte_limit: int) -> dict[str, Any]:
    """The read-only worksheet API omits merge definitions after sheetData."""
    from xml.parsers import expat

    ranges: list[str] = []
    parser = expat.ParserCreate(namespace_separator="}")

    def collect(name: str, attributes: dict[str, str]) -> None:
        if name.rsplit("}", 1)[-1] == "mergeCell":
            ref = attributes.get("ref", "")
            if not re.fullmatch(r"[A-Z]{1,3}[1-9]\d{0,6}:[A-Z]{1,3}[1-9]\d{0,6}", ref):
                raise ValueError("Invalid merge range")
            ranges.append(ref)
            if len(ranges) > 64:
                raise ValueError("Too many merge ranges for a chunk locator")

    parser.StartElementHandler = collect
    try:
        # Skip optional metadata if the pinned reader changes or the sheet is too large.
        with sheet._get_source() as stream:
            while data := stream.read(65536):
                byte_limit -= len(data)
                if byte_limit < 0:
                    return {"merged_ranges_incomplete": True}
                parser.Parse(data, False)
            parser.Parse(b"", True)
    except (AttributeError, OSError, ValueError, expat.ExpatError):
        return {"merged_ranges_incomplete": True}
    return {"merged_ranges": ranges} if ranges else {}


def parse_xlsx(path: Path, config: dict[str, Any]) -> ParsedDocument:
    check_source_size(path, config)
    try:
        import openpyxl
    except ImportError as exc:
        raise UnsupportedParser("XLSX parser unavailable: openpyxl is required") from exc
    try:
        workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:
        raise ParserError(f"XLSX parsing failed: {exc}") from exc
    blocks: list[ParsedBlock] = []
    rendered_sheets: list[str] = []
    total_cells = 0
    try:
        for sheet in workbook.worksheets:
            rows: list[list[str]] = []
            runs: list[list[int]] = []
            for number, row in enumerate(sheet.iter_rows(min_row=1, min_col=1, values_only=True), 1):
                total_cells += len(row)
                if total_cells > int(config["max_workbook_cells"]):
                    raise ParserError("workbook exceeds max_workbook_cells")
                values = [clean_cell(value) for value in row]
                while values and not values[-1]:
                    values.pop()
                if values:
                    remember_row(runs, number)
                    rows.append(values)
            if not rows:
                sheet_markdown = f"## Sheet: {sheet.title}\n\n_Empty sheet_"
                rendered_sheets.append(sheet_markdown)
                continue
            width = max(len(row) for row in rows)
            rows = [row + [""] * (width - len(row)) for row in rows]
            lines = [f"## Sheet: {sheet.title}", "", "| " + " | ".join(rows[0]) + " |"]
            lines.append("| " + " | ".join(["---"] * width) + " |")
            lines.extend("| " + " | ".join(row) + " |" for row in rows[1:])
            sheet_markdown = "\n".join(lines)
            rendered_sheets.append(sheet_markdown)
            blocks.append(
                ParsedBlock(
                    sheet.title,
                    sheet_markdown,
                    {"kind": "xlsx_range", "sheet": sheet.title, "range": sheet.calculate_dimension(),
                     **xlsx_merges(sheet, min(int(config["max_source_bytes"]), 16 * 1024 * 1024)),
                     **({"row_runs": runs} if len(runs) <= 64 else {})},
                )
            )
    finally:
        workbook.close()
    return ParsedDocument("\n\n".join(rendered_sheets), blocks, sheet_count=len(workbook.sheetnames))


def parse_xls(path: Path, config: dict[str, Any]) -> ParsedDocument:
    check_source_size(path, config)
    try:
        import xlrd
    except ImportError as exc:
        raise UnsupportedParser("legacy XLS parser unavailable: xlrd is required") from exc
    try:
        workbook = xlrd.open_workbook(path, on_demand=True, formatting_info=True)
    except Exception as exc:
        raise ParserError(f"XLS parsing failed: {exc}") from exc
    blocks: list[ParsedBlock] = []
    rendered_sheets: list[str] = []
    total_cells = 0
    try:
        sheet_count = len(workbook.sheet_names())
        for sheet in workbook.sheets():
            rows: list[list[str]] = []
            runs: list[list[int]] = []
            for row_index in range(sheet.nrows):
                total_cells += sheet.ncols
                if total_cells > int(config["max_workbook_cells"]):
                    raise ParserError("workbook exceeds max_workbook_cells")
                values: list[str] = []
                for cell in sheet.row(row_index):
                    value: Any = cell.value
                    if cell.ctype == xlrd.XL_CELL_DATE:
                        value = xlrd.xldate.xldate_as_datetime(value, workbook.datemode)
                    values.append(clean_cell(value))
                while values and not values[-1]:
                    values.pop()
                if values:
                    remember_row(runs, row_index + 1)
                    rows.append(values)
            if not rows:
                rendered_sheets.append(f"## Sheet: {sheet.name}\n\n_Empty sheet_")
                continue
            width = max(len(row) for row in rows)
            rows = [row + [""] * (width - len(row)) for row in rows]
            lines = [f"## Sheet: {sheet.name}", "", "| " + " | ".join(rows[0]) + " |"]
            lines.append("| " + " | ".join(["---"] * width) + " |")
            lines.extend("| " + " | ".join(row) + " |" for row in rows[1:])
            sheet_markdown = "\n".join(lines)
            rendered_sheets.append(sheet_markdown)
            merges = [f"{xlrd.colname(left)}{top + 1}:{xlrd.colname(right - 1)}{bottom}"
                      for top, bottom, left, right in sheet.merged_cells[:64]]
            blocks.append(
                ParsedBlock(
                    sheet.name,
                    sheet_markdown,
                    {"kind": "xls_range", "sheet": sheet.name, "range": f"A1:{sheet.nrows}x{sheet.ncols}",
                     **({"merged_ranges": merges} if merges else {}),
                     **({"merged_ranges_incomplete": True} if len(sheet.merged_cells) > 64 else {}),
                     **({"row_runs": runs} if len(runs) <= 64 else {})},
                )
            )
    finally:
        workbook.release_resources()
    return ParsedDocument("\n\n".join(rendered_sheets), blocks, sheet_count=sheet_count)


_PARSER_WORKER: Any = None


def worker_request(path: Path, extension: str, config: dict[str, Any], *, review=None) -> dict[str, Any]:
    """Keep parser crashes, memory exhaustion, and hangs outside the index writer."""
    global _PARSER_WORKER
    check_source_size(path, config)
    if _PARSER_WORKER is None:
        specification = importlib.util.spec_from_file_location(
            "doc_index_parser_worker", Path(__file__).with_name("parser_worker.py")
        )
        if specification is None or specification.loader is None:
            raise ParserError("Cannot load the parser worker")
        worker = importlib.util.module_from_spec(specification)
        specification.loader.exec_module(worker)
        _PARSER_WORKER = worker
    timeout = float(config["parser_timeout_seconds"])
    if extension == ".pdf":
        timeout = min(timeout, float(config["pdf"]["document_timeout_seconds"]))
    try:
        return _PARSER_WORKER.parse_document_isolated(
            path, extension, config, timeout_seconds=timeout,
            memory_limit_bytes=config["parser_memory_bytes"], review=review,
        )
    except _PARSER_WORKER.UnsupportedWorkerError as exc:
        raise UnsupportedParser(str(exc)) from exc
    except _PARSER_WORKER.ParserWorkerError as exc:
        raise ParserError(str(exc)) from exc


def parse_document(path: Path, extension: str, config: dict[str, Any]) -> ParsedDocument:
    result = worker_request(path, extension, config)
    return ParsedDocument(
        result["markdown"],
        [ParsedBlock(item["title"], item["text"], item["locator"]) for item in result["blocks"]],
        page_count=result.get("page_count"), sheet_count=result.get("sheet_count"),
    )


def parse_document_in_process(path: Path, extension: str, config: dict[str, Any]) -> ParsedDocument:
    check_source_size(path, config)
    if extension in {".txt", ".md"}:
        document = parse_plain(path, config)
    elif extension == ".csv":
        document = parse_csv(path, config)
    elif extension == ".pdf":
        document = parse_pdf(path, config)
    elif extension == ".docx":
        document = parse_docx(path, config)
    elif extension == ".xlsx":
        document = parse_xlsx(path, config)
    elif extension == ".xls":
        document = parse_xls(path, config)
    elif extension in EXTRA_TYPES:
        if __package__:
            from .extra_formats import parse_extra
        else:
            from extra_formats import parse_extra
        document = parse_extra(path, extension, config)
    else:
        raise UnsupportedParser(f"no parser for {extension}")
    check_text_size(document.markdown, config)
    return document


def split_text(text: str, target_chars: int, overlap_chars: int) -> Iterator[tuple[int, str]]:
    normalized = text.strip()
    if not normalized:
        return
    base = len(text) - len(text.lstrip())
    start = 0
    length = len(normalized)
    while start < length:
        end = min(start + target_chars, length)
        if end < length:
            candidates = [normalized.rfind("\n\n", start, end), normalized.rfind("\n", start, end), normalized.rfind(" ", start, end)]
            boundary = max(candidates)
            if boundary > start + target_chars // 2:
                end = boundary
        piece = normalized[start:end].strip()
        if piece:
            yield base + normalized.index(piece, start, end), piece
        if end >= length:
            break
        next_start = max(end - overlap_chars, start + 1)
        whitespace = normalized.find(" ", next_start, min(end + 1, length))
        start = whitespace + 1 if whitespace != -1 else next_start


def markdown_sections(block: ParsedBlock) -> Iterator[ParsedBlock]:
    """Keep ATX headings and their parent titles, ignoring fenced code."""
    titles: list[tuple[int, str]] = []
    title = block.title
    start = 0
    first_line = block.locator.get("line_start", 1)
    section_line = first_line
    fence = ""
    for line, match in enumerate(re.finditer(r"(?m)^[^\n]*", block.text), first_line):
        value = match.group().rstrip()
        marker = re.match(r" {0,3}(`{3,}|~{3,})", value)
        if fence:
            if marker and marker[1].startswith(fence) and marker.end() == len(value):
                fence = ""
            continue
        if marker:
            fence = marker[1]
            continue
        heading = re.match(r" {0,3}(#{1,6})[ \t]+(.+)", value)
        if not heading:
            continue
        if match.start() > start:
            yield ParsedBlock(title, block.text[start:match.start()], {**block.locator, "line_start": section_line})
        level = len(heading[1])
        while titles and titles[-1][0] >= level:
            titles.pop()
        titles.append((level, re.sub(r"[ \t]+#+$", "", heading[2][:256])))
        title = " / ".join(name for _, name in titles)
        start, section_line = match.start(), line
    yield ParsedBlock(title, block.text[start:], {**block.locator, "line_start": section_line})


def structured_pieces(text: str, target: int, overlap: int) -> Iterator[tuple[int, str]]:
    if __package__:
        from .structured_chunks import split_ranges
    else:
        from structured_chunks import split_ranges
    for start, end in split_ranges(text, target, overlap):
        piece = text[start:end]
        if piece.strip():
            yield start, piece


def make_chunks(document: ParsedDocument, config: dict[str, Any], *, extension: str = "") -> list[Chunk]:
    target = max(200, int(config["chunk_tokens"])) * 4
    overlap = max(0, min(int(config["chunk_overlap_tokens"]) * 4, target // 3))
    chunks: list[Chunk] = []
    structured = config.get("chunk_strategy") == "structured"
    split = structured_pieces if structured else split_text
    blocks = document.blocks
    if structured and extension == ".md":
        blocks = (section for source in document.blocks for section in markdown_sections(source))
    for block in blocks:
        previous_start = 0
        line = block.locator.get("line_start", 1)
        for start, piece in split(block.text, target, overlap):
            locator = block.locator
            if locator["kind"] == "text_lines":
                line += block.text.count("\n", previous_start, start)
                previous_start = start
                end_line = line + piece.count("\n") - int(piece.endswith("\n"))
                locator = {**locator, "line_start": line, "line_end": end_line}
            chunks.append(
                Chunk(
                    index=len(chunks),
                    section_title=block.title,
                    text=piece,
                    token_count=(len(piece.encode("utf-8")) + 3) // 4,
                    locator=locator,
                )
            )
    return chunks


def summarize(markdown: str, limit: int = 500) -> str:
    text = re.sub(r"<!--.*?-->", " ", markdown, flags=re.DOTALL)
    text = re.sub(r"[#|`*_>]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    boundary = text.rfind(" ", 0, limit)
    return text[: boundary if boundary > limit // 2 else limit].rstrip() + "…"


def document_type(extension: str) -> str:
    if extension in EXTRA_TYPES:
        return EXTRA_TYPES[extension]
    return {
        ".pdf": "pdf",
        ".docx": "word_document",
        ".xlsx": "workbook",
        ".xls": "legacy_workbook",
        ".csv": "tabular_text",
        ".txt": "plain_text",
        ".md": "markdown",
    }.get(extension, extension.lstrip("."))


class FolderUpdates:
    """Track only changed folders and their ancestors between checkpoints."""

    def __init__(self, connection: sqlite3.Connection, paths: Sequence[str], *, complete: bool):
        self.ids: dict[str, int] = {}
        self.parents: dict[int, int | None] = {}
        self.depth: dict[int, int] = {}
        self.dirty: set[int] = set()
        previous = {
            row["relative_path_key"]: row
            for row in connection.execute(
                "SELECT id, parent_id, relative_path, relative_path_key, active, content_hash FROM folders"
            )
        }
        keys = storage_keys(paths, previous.values())
        now = utc_now()
        # scan_tree emits parents before children, even on a partial scan.
        for rel in paths:
            key = path_key(rel)
            parent = None if rel == "." else self.ids[path_key(PurePosixPath(rel).parent.as_posix())]
            row = previous.pop(keys[key], None)
            changed = not row or not row["active"] or row["relative_path"] != rel
            if changed:
                name = "." if rel == "." else PurePosixPath(rel).name
                if row:
                    folder_id = row["id"]
                    connection.execute(
                        "UPDATE folders SET active=1, name=?, relative_path=?, parent_id=?, updated_at=? WHERE id=?",
                        (name, rel, parent, now, folder_id),
                    )
                else:
                    cursor = connection.execute(
                        """INSERT INTO folders(parent_id, name, relative_path, relative_path_key, created_at, updated_at)
                           VALUES(?, ?, ?, ?, ?, ?)""",
                        (parent, name, rel, keys[key], now, now),
                    )
                    folder_id = int(cursor.lastrowid)
            else:
                folder_id = row["id"]
            self.ids[key] = folder_id
            self.parents[folder_id] = parent
            self.depth[folder_id] = 0 if parent is None else self.depth[parent] + 1
            if changed or not row["content_hash"]:
                self.dirty.add(folder_id)

        missing = [row for row in previous.values() if row["active"]]
        self.removed = missing if complete else []
        # Missing folders remain visible to readers until the final checkpoint.
        for row in missing:
            self.parents[row["id"]] = row["parent_id"]
            self.depth[row["id"]] = len(PurePosixPath(row["relative_path"]).parts)

    def finish(self, connection: sqlite3.Connection) -> None:
        for row in self.removed:
            connection.execute("UPDATE folders SET active=0 WHERE id=?", (row["id"],))
            if row["parent_id"] is not None:
                self.dirty.add(row["parent_id"])

    def flush(self, connection: sqlite3.Connection) -> None:
        if not self.dirty:
            return
        for folder_id in tuple(self.dirty):
            parent = self.parents[folder_id]
            while parent is not None and parent not in self.dirty:
                self.dirty.add(parent)
                parent = self.parents[parent]
        now = utc_now()
        for folder_id in sorted(self.dirty, key=self.depth.__getitem__, reverse=True):
            refresh_folder_record(connection, folder_id, now)
        self.dirty.clear()


def delete_file_chunks(connection: sqlite3.Connection, file_id: int) -> None:
    connection.execute("DELETE FROM chunks_fts WHERE file_id = ?", (str(file_id),))
    connection.execute("DELETE FROM chunks WHERE file_id = ?", (file_id,))


def insert_file_chunks(
    connection: sqlite3.Connection, file_id: int, filename: str, chunks: Sequence[Chunk]
) -> None:
    # Existing rows were cleared before parsing. FTS file_id is unindexed.
    for chunk in chunks:
        cursor = connection.execute(
            """INSERT INTO chunks(file_id, chunk_index, section_title, text, token_count, source_locator_json)
               VALUES(?, ?, ?, ?, ?, ?)""",
            (file_id, chunk.index, chunk.section_title, chunk.text, chunk.token_count, json_dump(chunk.locator)),
        )
        chunk_id = int(cursor.lastrowid)
        connection.execute(
            "INSERT INTO chunks_fts(text, filename, section_title, file_id, chunk_id) VALUES(?, ?, ?, ?, ?)",
            (chunk.text, filename, chunk.section_title, str(file_id), str(chunk_id)),
        )


def refresh_folder_record(
    connection: sqlite3.Connection, folder_id: int, now: str
) -> int | None:
    folder = connection.execute(
        """SELECT id, parent_id, name, relative_path, content_hash
           FROM folders WHERE id=? AND active=1""",
        (folder_id,),
    ).fetchone()
    if folder is None:
        return None
    files = connection.execute(
        """SELECT id, filename, summary FROM files
           WHERE folder_id = ? AND lifecycle_status = 'active' ORDER BY filename""",
        (folder_id,),
    ).fetchall()
    children = connection.execute(
        "SELECT id, name, summary FROM folders WHERE parent_id = ? AND active = 1 ORDER BY name",
        (folder_id,),
    ).fetchall()
    file_names = [row["filename"] for row in files[:10]]
    child_names = [row["name"] for row in children[:10]]
    parts: list[str] = []
    if file_names:
        suffix = ", …" if len(files) > 10 else ""
        parts.append(f"Direct documents: {', '.join(file_names)}{suffix}.")
    if child_names:
        suffix = ", …" if len(children) > 10 else ""
        parts.append(f"Child folders: {', '.join(child_names)}{suffix}.")
    local_summary = " ".join(parts) if parts else "Empty folder."
    content_payload = {
        "name": folder["name"],
        "files": [
            {"id": row["id"], "filename": row["filename"], "summary": row["summary"]}
            for row in files
        ],
        "children": [
            {"id": row["id"], "name": row["name"], "summary": row["summary"]}
            for row in children
        ],
    }
    content_hash = hashlib.sha256(json_dump(content_payload).encode("utf-8")).hexdigest()
    if folder["content_hash"] != content_hash:
        connection.execute(
            """UPDATE folders SET summary=?, local_summary=?, content_hash=?,
               enrichment_status='pending', enrichment_fingerprint=NULL, enriched_at=NULL,
               updated_at=? WHERE id=?""",
            (local_summary, local_summary, content_hash, now, folder_id),
        )
    return int(folder["parent_id"]) if folder["parent_id"] is not None else None


def refresh_folder_branch(connection: sqlite3.Connection, folder_id: int | None) -> None:
    now = utc_now()
    current = folder_id
    visited: set[int] = set()
    while current is not None and current not in visited:
        visited.add(current)
        current = refresh_folder_record(connection, current, now)


class ParseCache:
    """Bounded per-scan cache. The parser configuration is fixed for the scan."""

    def __init__(self, budget: int = 16 * 1024 * 1024):
        self.budget = budget
        self.used = 0
        self.hits = 0
        self.entries: OrderedDict[tuple[str, str, str], tuple[ParsedDocument, int]] = OrderedDict()

    @staticmethod
    def key(path: Path, extension: str, digest: str) -> tuple[str, str, str]:
        # A DOCX heading may be indistinguishable from a generated filename title.
        return extension, digest, path.stem if extension in {".doc", ".docx"} else ""

    def get(self, path: Path, extension: str, digest: str) -> ParsedDocument | None:
        key = self.key(path, extension, digest)
        if key not in self.entries:
            return None
        self.entries.move_to_end(key)
        document, _ = self.entries[key]
        if extension in {".txt", ".md", ".csv", ".pdf"}:
            blocks = [
                dataclasses.replace(block, title=path.stem)
                if block.locator["kind"] in {"text_lines", "csv_rows", "pdf_document"} else block
                for block in document.blocks
            ]
            return dataclasses.replace(document, blocks=blocks)
        return document

    def put(self, path: Path, extension: str, digest: str, document: ParsedDocument) -> None:
        # Estimate retained memory conservatively, counting shared strings twice.
        size = sys.getsizeof(document.markdown) + 1024
        for block in document.blocks:
            size += sys.getsizeof(block.text) + sys.getsizeof(block.title) + 1024
            if size > self.budget:
                return
        if size > self.budget:
            return
        key = self.key(path, extension, digest)
        if key in self.entries:
            return
        while self.used + size > self.budget or len(self.entries) >= 128:
            _, (_, evicted) = self.entries.popitem(last=False)
            self.used -= evicted
        self.entries[key] = (document, size)
        self.used += size


def parse_stable_document(
    path: Path,
    extension: str,
    config: dict[str, Any],
    *,
    source_hash: str | None = None,
    source_stat: os.stat_result | None = None,
    cache: ParseCache | None = None,
    attempts: int = 2,
) -> tuple[ParsedDocument, str, os.stat_result]:
    """Parse a source only when its bytes remain unchanged through the parse."""
    current_hash = source_hash
    current_stat = source_stat
    for attempt in range(attempts):
        check_source_size(path, config)
        if current_hash is None or current_stat is None:
            current_hash, current_stat = hash_stable_file(path)
        cached = cache.get(path, extension, current_hash) if cache else None
        parsed = cached if cached is not None else parse_document(path, extension, config)
        check_source_size(path, config)
        after_hash, after_stat = hash_stable_file(path)
        if (
            current_hash == after_hash
            and current_stat.st_size == after_stat.st_size
            and current_stat.st_mtime_ns == after_stat.st_mtime_ns
            and file_system_id(current_stat) == file_system_id(after_stat)
        ):
            if cache is not None:
                if cached is None:
                    cache.put(path, extension, after_hash, parsed)
                else:
                    cache.hits += 1
            return parsed, after_hash, after_stat
        current_hash, current_stat = after_hash, after_stat
        if attempt + 1 < attempts:
            continue
    raise ParserError("file changed while it was being parsed")


def process_candidate(
    connection: sqlite3.Connection,
    candidate: Candidate,
    existing: sqlite3.Row | None,
    folder_id: int,
    scan_id: int,
    config: dict[str, Any],
    fingerprint: str,
    counters: dict[str, int],
    *,
    verify: bool,
    state_dir: Path | None = None,
    cache: ParseCache | None = None,
) -> int:
    now = utc_now()
    embedding_state = "pending" if config["embeddings"]["enabled"] else "disabled"
    if (
        existing is not None
        and not verify
        and existing["relative_path"] == candidate.relative_path
        and int(existing["size"]) == candidate.size
        and int(existing["modified_ns"]) == candidate.modified_ns
        and existing["pipeline_fingerprint"] == fingerprint
        and existing["lifecycle_status"] == "active"
        and existing["parse_status"] in {"success", "empty"}
        and existing["full_text_status"] != "failed"
    ):
        connection.execute(
            "UPDATE files SET last_seen_scan_id = ?, file_system_id = ?, updated_at = ? WHERE id = ?",
            (scan_id, candidate.file_system_id, now, existing["id"]),
        )
        counters["unchanged"] += 1
        return int(existing["id"])

    try:
        check_source_size(candidate.path, config)
        source_hash, stable_stat = hash_stable_file(candidate.path)
        counters["hashed"] += 1
    except (OSError, ParserError) as exc:
        source_hash = None
        stable_stat = None
        parse_error = str(exc)
    else:
        parse_error = None

    if existing is not None and source_hash is not None:
        same_content = existing["source_hash"] == source_hash
        same_pipeline = existing["pipeline_fingerprint"] == fingerprint
        if (
            same_content
            and same_pipeline
            and existing["filename"] == candidate.filename
            and existing["parse_status"] in {"success", "empty"}
            and existing["lifecycle_status"] == "active"
            and existing["full_text_status"] != "failed"
        ):
            connection.execute(
                """UPDATE files SET folder_id=?, filename=?, relative_path=?, relative_path_key=?, extension=?,
                   size=?, modified_ns=?, file_system_id=?, last_seen_scan_id=?, lifecycle_status='active',
                   deleted_at=NULL, updated_at=? WHERE id=?""",
                (
                    folder_id,
                    candidate.filename,
                    candidate.relative_path,
                    candidate.relative_path_key,
                    candidate.extension,
                    stable_stat.st_size,
                    stable_stat.st_mtime_ns,
                    file_system_id(stable_stat),
                    scan_id,
                    now,
                    existing["id"],
                ),
            )
            counters["metadata_only"] += 1
            return int(existing["id"])

    if existing is None:
        cursor = connection.execute(
            """INSERT INTO files(
                folder_id, filename, relative_path, relative_path_key, extension, size, modified_ns,
                file_system_id, source_hash, pipeline_fingerprint, document_type, created_at, updated_at,
                last_seen_scan_id, parse_status, enrichment_status, embedding_status, full_text_status
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'pending', ?, 'missing')""",
            (
                folder_id,
                candidate.filename,
                candidate.relative_path,
                candidate.relative_path_key,
                candidate.extension,
                stable_stat.st_size if stable_stat else candidate.size,
                stable_stat.st_mtime_ns if stable_stat else candidate.modified_ns,
                file_system_id(stable_stat) if stable_stat else candidate.file_system_id,
                source_hash,
                fingerprint,
                document_type(candidate.extension),
                now,
                now,
                scan_id,
                embedding_state,
            ),
        )
        file_id = int(cursor.lastrowid)
        counters["new"] += 1
    else:
        file_id = int(existing["id"])
        connection.execute(
            """UPDATE files SET folder_id=?, filename=?, relative_path=?, relative_path_key=?, extension=?,
               size=?, modified_ns=?, file_system_id=?, source_hash=?, pipeline_fingerprint=?,
               document_type=?, updated_at=?, last_seen_scan_id=?, parse_status='pending', error_message=NULL,
               enrichment_status='pending', enrichment_fingerprint=NULL, enriched_at=NULL,
               embedding_status=?, full_text_status=CASE
                   WHEN full_text_status='valid' THEN 'stale' ELSE full_text_status END,
               lifecycle_status='active', deleted_at=NULL, summary='',
               metadata_json=CASE WHEN json_type(metadata_json,'$.manual')='object'
                   THEN json_object('manual',json_extract(metadata_json,'$.manual')) ELSE '{}' END
               WHERE id=?""",
            (
                folder_id,
                candidate.filename,
                candidate.relative_path,
                candidate.relative_path_key,
                candidate.extension,
                stable_stat.st_size if stable_stat else candidate.size,
                stable_stat.st_mtime_ns if stable_stat else candidate.modified_ns,
                file_system_id(stable_stat) if stable_stat else candidate.file_system_id,
                source_hash,
                fingerprint,
                document_type(candidate.extension),
                now,
                scan_id,
                embedding_state,
                file_id,
            ),
        )
        counters["changed"] += 1
        delete_file_chunks(connection, file_id)

    if parse_error:
        connection.execute(
            """UPDATE files SET parse_status='failed', error_message=?, last_attempt_at=?, indexed_at=?
               WHERE id=?""",
            (parse_error[:4000], now, now, file_id),
        )
        counters["failed"] += 1
        return file_id

    try:
        parsed, source_hash, stable_stat = parse_stable_document(
            candidate.path,
            candidate.extension,
            config,
            source_hash=source_hash,
            source_stat=stable_stat,
            cache=cache,
        )
        chunks = make_chunks(parsed, config, extension=candidate.extension)
        insert_file_chunks(connection, file_id, candidate.filename, chunks)
        full_text_status = "missing"
        cache_error = None
        full_text_path: str | None = None
        full_text_source_hash: str | None = None
        full_text_fingerprint: str | None = None
        if state_dir is not None:
            try:
                relative_cache = write_cache(state_dir, file_id, source_hash, fingerprint, parsed.markdown)
            except (OSError, DocIndexError) as exc:
                cache_error = str(exc)[:4000]
                full_text_status = "failed"
                counters["cache_failed"] += 1
            else:
                full_text_path = relative_cache
                full_text_source_hash = source_hash
                full_text_fingerprint = fingerprint
        connection.execute(
            """UPDATE files SET parse_status=?, enrichment_status=?, embedding_status=?,
               error_message=?, last_attempt_at=?, indexed_at=?,
               source_hash=?, size=?, modified_ns=?, file_system_id=?, summary=?, page_count=?, sheet_count=?,
               full_text_status=?, full_text_path=?, full_text_source_hash=?, full_text_pipeline_fingerprint=?
               WHERE id=?""",
            (
                "success" if chunks else "empty",
                "pending" if chunks else "skipped",
                embedding_state if chunks else "disabled",
                cache_error,
                now,
                now,
                source_hash,
                stable_stat.st_size,
                stable_stat.st_mtime_ns,
                file_system_id(stable_stat),
                summarize(parsed.markdown),
                parsed.page_count,
                parsed.sheet_count,
                full_text_status,
                full_text_path,
                full_text_source_hash,
                full_text_fingerprint,
                file_id,
            ),
        )
        counters["parsed"] += 1
    except UnsupportedParser as exc:
        delete_file_chunks(connection, file_id)
        connection.execute(
            """UPDATE files SET parse_status='unsupported', error_message=?, last_attempt_at=?, indexed_at=?
               WHERE id=?""",
            (str(exc)[:4000], now, now, file_id),
        )
        counters["failed"] += 1
    except Exception as exc:
        delete_file_chunks(connection, file_id)
        connection.execute(
            """UPDATE files SET parse_status='failed', error_message=?, last_attempt_at=?, indexed_at=?
               WHERE id=?""",
            (str(exc)[:4000], now, now, file_id),
        )
        counters["failed"] += 1
    return file_id


class Progress:
    """Rate-limited stderr output for interactive sessions and redirected logs."""

    def __init__(self, phase: str, total: int):
        self.phase = phase
        self.total = total
        self.started = time.monotonic()
        self.last = self.started - 1

    def show(self, done: int, path: str = "", failures: int = 0, *, finished: bool = False) -> None:
        now = time.monotonic()
        if not finished and now - self.last < 0.4:
            return
        self.last = now
        rate = done / max(now - self.started, 0.001)
        eta = f"{(self.total - done) / rate:.0f}s" if rate else "?"
        percent = 100 * done / self.total if self.total else 100
        label = " ".join(path.splitlines())
        print(f"{self.phase} {done}/{self.total} ({percent:.0f}%) {rate:.1f}/s "
              f"ETA {eta} errors={failures} {label}".rstrip(), file=sys.stderr, flush=True)


def enable_formats(root: Path, config: dict[str, Any], formats: Sequence[str]) -> None:
    supported = DEFAULT_CONFIG["supported_extensions"]
    requested = set()
    for item in formats:
        if item.casefold() == "all":
            requested.update(supported)
        else:
            extension = extension_key(item)
            if extension not in supported:
                raise DocIndexError(f"Unknown format: {item}", 2)
            requested.add(extension)
    current = {item.casefold() for item in config["supported_extensions"]}
    additional = [ext for ext in supported if ext in requested and ext not in current]
    if additional:
        path = root / STATE_DIR_NAME / CONFIG_NAME
        raw = json.loads(path.read_text(encoding="utf-8"))
        config["supported_extensions"] = [*config["supported_extensions"], *additional]
        raw["supported_extensions"] = config["supported_extensions"]
        atomic_write_text(path, json.dumps(raw, ensure_ascii=False, indent=2) + "\n")


def stale_file_count(db: sqlite3.Connection, config: dict[str, Any]) -> int:
    rows = db.execute(
        """SELECT extension, pipeline_fingerprint, COUNT(*) FROM files
           WHERE lifecycle_status='active' GROUP BY extension, pipeline_fingerprint"""
    )
    return sum(count for ext, digest, count in rows if digest != pipeline_fingerprint(config, ext))


def structured_api():
    if __package__:
        from . import structured_metadata
    else:
        import structured_metadata
    return structured_metadata


def update_index(root: Path, *, verify: bool = False, progress: bool = False,
                 add_formats: Sequence[str] = (), extract: bool = False) -> dict[str, Any]:
    state_dir = root / STATE_DIR_NAME
    with index_lock(state_dir), contextlib.closing(connect_db(root)) as connection:
        config = load_config(root)
        settings = config.get("extraction", {})
        if not isinstance(settings, dict) or type(settings.get("enabled", False)) is not bool:
            raise DocIndexError("Expected extraction settings with a boolean enabled flag", 3)
        extractor = structured_api() if extract or settings.get("enabled") else None
        prepared = extractor.prepare(config) if extractor else None
        if add_formats:
            enable_formats(root, config, add_formats)
        fingerprints = {ext.casefold(): pipeline_fingerprint(config, ext.casefold())
                        for ext in config["supported_extensions"]}
        if progress:
            print(f"Scanning {root}", file=sys.stderr, flush=True)
        folders, candidates, scan_errors = scan_tree(root, config)
        complete_scan = not scan_errors
        meter = Progress("verify" if verify else "index", len(candidates)) if progress else None
        cache = ParseCache()
        counters = {
            "reused": 0,
            "discovered": len(candidates),
            "new": 0,
            "changed": 0,
            "moved": 0,
            "metadata_only": 0,
            "unchanged": 0,
            "deleted": 0,
            "parsed": 0,
            "failed": 0,
            "cache_failed": 0,
            "unresolved_failed": 0,
            "unresolved_cache_failed": 0,
            "hashed": 0,
        }
        if extractor:
            counters["extracted"] = 0
            counters["extraction_failed"] = 0
        started = utc_now()
        # Holding the writer lock proves that an older running scan lost its writer.
        connection.execute(
            """UPDATE scan_runs SET finished_at=?, status='interrupted', errors_json=?
               WHERE status='running'""",
            (started, json_dump(["Writer interrupted; completed batches retained. Restarted with a fresh scan."])),
        )
        cursor = connection.execute(
            "INSERT INTO scan_runs(started_at, mode, status) VALUES(?, ?, 'running')",
            (started, "verify" if verify else "fast"),
        )
        scan_id = int(cursor.lastrowid)
        connection.commit()
        committed_counters = dict(counters)
        try:
            with connection:
                folder_updates = FolderUpdates(connection, folders, complete=not scan_errors)
                existing_rows = connection.execute(
                    """SELECT id, folder_id, filename, relative_path, relative_path_key, file_system_id,
                              size, modified_ns, source_hash, pipeline_fingerprint,
                              lifecycle_status, parse_status, full_text_status, full_text_path,
                              full_text_source_hash, full_text_pipeline_fingerprint FROM files"""
                ).fetchall()
                if os.name == "nt":
                    keys = storage_keys((c.relative_path for c in candidates), existing_rows)
                    candidates = [
                        dataclasses.replace(c, relative_path_key=keys[c.relative_path_key])
                        if keys[c.relative_path_key] != c.relative_path_key else c for c in candidates
                    ]
                by_path = {row["relative_path_key"]: row for row in existing_rows}
                by_fsid = {
                    row["file_system_id"]: row
                    for row in existing_rows
                    if row["lifecycle_status"] == "active" and row["file_system_id"] not in {"", "0:0"}
                }
                candidate_path_keys = {candidate.relative_path_key for candidate in candidates}
                missing_by_stat: dict[tuple[int, int], list[sqlite3.Row]] = {}
                for row in existing_rows:
                    if row["lifecycle_status"] == "active" and row["relative_path_key"] not in candidate_path_keys:
                        missing_by_stat.setdefault((row["size"], row["modified_ns"]), []).append(row)
                seen_ids: set[int] = set()
                for candidate_number, candidate in enumerate(candidates, 1):
                    if meter:
                        meter.show(candidate_number - 1, candidate.relative_path,
                                   counters["failed"] + counters["cache_failed"] + len(scan_errors))
                    existing = by_path.get(candidate.relative_path_key)
                    moved = False
                    if existing is None:
                        fsid_match = by_fsid.get(candidate.file_system_id)
                        if (
                            fsid_match is not None
                            and int(fsid_match["id"]) not in seen_ids
                            and fsid_match["relative_path_key"] not in candidate_path_keys
                            and not (root / PurePosixPath(fsid_match["relative_path"])).exists()
                        ):
                            existing = fsid_match
                            moved = True
                    if existing is None:
                        missing_matches = [
                            row
                            for row in missing_by_stat.get((candidate.size, candidate.modified_ns), [])
                            if int(row["id"]) not in seen_ids
                            and not (root / PurePosixPath(row["relative_path"])).exists()
                        ]
                        if len(missing_matches) == 1:
                            # Size and timestamps alone cannot establish file identity.
                            try:
                                check_source_size(candidate.path, config)
                                digest, _ = hash_stable_file(candidate.path)
                            except (OSError, ParserError):
                                pass  # process_candidate records any persistent read failure.
                            else:
                                if digest == missing_matches[0]["source_hash"]:
                                    existing = missing_matches[0]
                                    moved = True
                    folder_id = folder_updates.ids[candidate.folder_key]
                    changed_before = counters["changed"]
                    file_id = process_candidate(
                        connection,
                        candidate,
                        existing,
                        folder_id,
                        scan_id,
                        config,
                        fingerprints[candidate.extension],
                        counters,
                        verify=verify,
                        state_dir=state_dir,
                        cache=cache,
                    )
                    if (verify and existing is not None and counters["changed"] == changed_before
                            and existing["full_text_path"]):
                        try:
                            path = matching_cache_path(state_dir, existing)
                            if path is None:
                                raise DocIndexError("Cache lacks a matching revision or checksum", 3)
                            with verified_cache(path):
                                pass
                        except (OSError, DocIndexError) as exc:
                            scan_errors.append(f"{candidate.relative_path}: {exc}. Run text {file_id} to rebuild.")
                    counters["reused"] = cache.hits
                    if extractor:
                        try:
                            if extractor.refresh(connection, file_id, prepared):
                                counters["extracted"] += 1
                        except DocIndexError as exc:
                            counters["extraction_failed"] += 1
                            scan_errors.append(f"{candidate.relative_path}: {exc}")
                    if existing is None or moved or counters["changed"] != changed_before:
                        folder_updates.dirty.add(folder_id)
                        if existing is not None and existing["lifecycle_status"] == "active":
                            folder_updates.dirty.add(existing["folder_id"])
                    seen_ids.add(file_id)
                    if moved:
                        counters["moved"] += 1
                    if candidate_number % config["update_batch_size"] == 0:
                        folder_updates.flush(connection)
                        connection.execute(
                            "UPDATE scan_runs SET counters_json=?, errors_json=? WHERE id=?",
                            (json_dump(counters), json_dump(scan_errors), scan_id),
                        )
                        connection.commit()
                        committed_counters = dict(counters)

                folder_updates.finish(connection)
                deleted_rows = []
                if complete_scan:
                    deleted_rows = connection.execute(
                        "SELECT id, folder_id FROM files WHERE lifecycle_status='active' AND COALESCE(last_seen_scan_id, -1) != ?",
                        (scan_id,),
                    ).fetchall()
                for row in deleted_rows:
                    folder_updates.dirty.add(row["folder_id"])
                    delete_file_chunks(connection, int(row["id"]))
                    connection.execute(
                        """UPDATE files SET lifecycle_status='deleted', deleted_at=?, updated_at=?,
                           full_text_status=CASE WHEN full_text_status='valid' THEN 'stale' ELSE full_text_status END
                           WHERE id=?""",
                        (utc_now(), utc_now(), row["id"]),
                    )
                counters["deleted"] = len(deleted_rows)
                folder_updates.flush(connection)
                counters["unresolved_failed"] = int(
                    connection.execute(
                        """SELECT COUNT(*) FROM files
                           WHERE lifecycle_status='active' AND parse_status IN ('failed', 'unsupported')"""
                    ).fetchone()[0]
                )
                counters["unresolved_cache_failed"] = int(
                    connection.execute(
                        """SELECT COUNT(*) FROM files
                           WHERE lifecycle_status='active' AND parse_status IN ('success','empty')
                             AND full_text_status='failed'"""
                    ).fetchone()[0]
                )
                status = (
                    "partial"
                    if counters["unresolved_failed"]
                    or counters["unresolved_cache_failed"]
                    or scan_errors
                    else "success"
                )
                connection.execute(
                    """UPDATE scan_runs SET finished_at=?, status=?, counters_json=?, errors_json=? WHERE id=?""",
                    (utc_now(), status, json_dump(counters), json_dump(scan_errors), scan_id),
                )
        except BaseException as exc:
            connection.execute(
                "UPDATE scan_runs SET finished_at=?, status='failed', counters_json=?, errors_json=? WHERE id=?",
                (utc_now(), json_dump(committed_counters), json_dump([*scan_errors, str(exc) or type(exc).__name__]), scan_id),
            )
            connection.commit()
            raise
    if meter:
        meter.show(len(candidates), failures=counters["failed"] + counters["cache_failed"] + len(scan_errors),
                   finished=True)
    return {
        "root": str(root),
        "mode": "verify" if verify else "fast",
        "status": status,
        **counters,
        "errors": scan_errors,
    }


def init_index(root: Path, *, progress: bool = False, chunk_strategy: str | None = None) -> dict[str, Any]:
    if chunk_strategy not in (None, "classic", "structured"):
        raise DocIndexError("Expected classic or structured chunk strategy", 2)
    state_dir = root / STATE_DIR_NAME
    config_path = state_dir / CONFIG_NAME
    with index_lock(state_dir):
        if not config_path.exists():
            config = dict(DEFAULT_CONFIG)
            if chunk_strategy is not None:
                config["chunk_strategy"] = chunk_strategy
            atomic_write_text(config_path, json.dumps(config, ensure_ascii=False, indent=2) + "\n")
        else:
            config = load_config(root)
            if chunk_strategy is not None and config["chunk_strategy"] != chunk_strategy:
                raise DocIndexError("Existing index uses a different chunk_strategy. Review config.json before reindexing.", 2)
        create_database(root)
    return update_index(root, progress=progress)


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


def scan_history(root: Path, *, limit: int = 20, before: int | None = None,
                 since: dt.date | None = None) -> dict[str, Any]:
    """Page by descending scan ID so a concurrent update cannot shift later pages."""
    if not 1 <= limit <= 50 or (before is not None and not 1 <= before < 2**63):
        raise DocIndexError("Expected a limit of 1..50 and a positive scan ID", 2)
    with contextlib.closing(connect_db(root, read_only=True)) as db:
        rows = db.execute(
            """SELECT id, started_at, finished_at, mode, status, counters_json
               FROM scan_runs WHERE id < ? AND started_at >= ? ORDER BY id DESC LIMIT ?""",
            (before if before is not None else 2**63 - 1, since.isoformat() if since else "", limit + 1),
        ).fetchall()
    scans = []
    for row in rows[:limit]:
        scan = dict(row)
        scan["counters"] = json.loads(scan.pop("counters_json") or "{}")
        scans.append(scan)
    return {"scans": scans, "next_before": scans[-1]["id"] if len(rows) > limit else None}


def status_index(root: Path) -> dict[str, Any]:
    config = load_config(root)
    fingerprint = pipeline_fingerprint(config)
    semantic_fingerprint = embedding_fingerprint(config)
    with contextlib.closing(connect_db(root, read_only=True)) as connection:
        counts = {
            row["lifecycle_status"]: row["count"]
            for row in connection.execute(
                "SELECT lifecycle_status, COUNT(*) AS count FROM files GROUP BY lifecycle_status"
            )
        }
        parse_counts = {
            row["parse_status"]: row["count"]
            for row in connection.execute(
                """SELECT parse_status, COUNT(*) AS count FROM files
                   WHERE lifecycle_status='active' GROUP BY parse_status"""
            )
        }
        full_text_counts = {
            row["full_text_status"]: row["count"]
            for row in connection.execute(
                """SELECT full_text_status, COUNT(*) AS count FROM files
                   WHERE lifecycle_status='active' GROUP BY full_text_status"""
            )
        }
        last_scan = connection.execute(
            "SELECT * FROM scan_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        stale_pipeline = stale_file_count(connection, config)
        coverage = embedding_coverage(connection, str(config["embeddings"]["model"]), semantic_fingerprint, None)
    return {
        "root": str(root),
        "schema_version": SCHEMA_VERSION,
        "pipeline_fingerprint": fingerprint,
        "chunk_strategy": config["chunk_strategy"],
        "active_files": counts.get("active", 0),
        "deleted_files": counts.get("deleted", 0),
        "parse_status": parse_counts,
        "full_text_status": full_text_counts,
        "stale_pipeline_files": stale_pipeline,
        "embeddings": {
            "enabled": bool(config["embeddings"]["enabled"]),
            "model": config["embeddings"]["model"],
            "embedded_chunks": coverage["current"],
            "pending_chunks": coverage["remaining"],
            "missing_chunks": coverage["missing"],
            "stale_chunks": coverage["stale"],
            "fingerprint": semantic_fingerprint,
        },
        "last_scan": dict(last_scan) if last_scan else None,
    }


def query_terms(query: str) -> list[str]:
    terms = re.findall(r"[^\W_]+(?:[-'][^\W_]+)*", query, flags=re.UNICODE)
    unique: list[str] = []
    for term in terms:
        value = term.replace('"', '""')
        if value.casefold() not in {item.casefold() for item in unique}:
            unique.append(value)
            if len(unique) == 20:
                break
    return unique


def fts_query(query: str) -> str:
    return " OR ".join(f'"{term}"' for term in query_terms(query))


def snippet(text: str, query: str, limit: int = 500) -> str:
    flat = re.sub(r"\s+", " ", text).strip()
    terms = re.findall(r"[^\W_]+", query, flags=re.UNICODE)
    position = min(
        (flat.casefold().find(term.casefold()) for term in terms if flat.casefold().find(term.casefold()) >= 0),
        default=0,
    )
    start = max(0, position - limit // 3)
    end = min(len(flat), start + limit)
    value = flat[start:end]
    return ("…" if start else "") + value + ("…" if end < len(flat) else "")


def result_from_row(row: sqlite3.Row, query: str, score: float, channel: str) -> dict[str, Any]:
    return {
        "file_id": row["file_id"],
        "relative_path": row["relative_path"],
        "document_type": row["document_type"],
        "summary": row["summary"],
        "chunk_id": row["chunk_id"],
        "section_title": row["section_title"] or "",
        "parse_status": row["parse_status"],
        "content_available": row["chunk_id"] is not None,
        "error_message": row["error_message"],
        "source_hash": row["source_hash"],
        "snippet": snippet(row["text"] or row["summary"], query),
        "source_locator": json.loads(row["source_locator_json"])
        if row["source_locator_json"]
        else {"kind": "file"},
        "score": score,
        "channels": [channel],
    }


def extension_key(value: str) -> str:
    value = value.strip().casefold().removeprefix(".")
    if not re.fullmatch(r"[a-z0-9]+", value):
        raise DocIndexError("Expected an extension such as pdf or .txt", 2)
    return "." + value


def parse_day(value: str) -> dt.date:
    try:
        day = dt.date.fromisoformat(value)
        if day.isoformat() != value:
            raise ValueError
        return day
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected YYYY-MM-DD") from exc


def amount_value(value: Any) -> Decimal | None:
    try:
        number = Decimal("".join(str(value).split()).replace(",", "."))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def entity_date(value: Any) -> dt.date | None:
    for pattern in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return dt.datetime.strptime(str(value), pattern).date()
        except ValueError:
            continue
    return None


def effective_metadata(data, source_hash, relative_path):
    """Keep automatic, agent and revision-specific manual inputs independently inspectable."""
    extracted = data.get("extracted", {})
    manual = data.get("manual", {}).get(source_hash, {})
    fields = dict(extracted.get("fields", {}))
    for name in ENTITY_FIELDS:
        if data.get(name):
            fields[name] = data[name]
    fields.update(data.get("custom_fields", {}))
    fields.update(manual.get("fields", {}))
    classification = extracted if extracted.get("path") == relative_path else {}
    return {
        "fields": fields,
        "category": manual.get("category", classification.get("category")),
        "tags": manual.get("tags", classification.get("tags", [])),
        "manual_fields": list(manual.get("fields", {})),
        "manual_review_required": bool(data.get("manual")) and not manual,
        "truncated": extracted.get("truncated", False),
    }


@dataclasses.dataclass(frozen=True)
class SearchFilters:
    ext: Sequence[str] = ()
    folder: str | None = None
    document_type: str | None = None
    modified_from: dt.date | None = None
    modified_to: dt.date | None = None
    date_from: dt.date | None = None
    date_to: dt.date | None = None
    organization: str | None = None
    number: str | None = None
    inn: str | None = None
    amount_min: Decimal | None = None
    amount_max: Decimal | None = None
    currency: str | None = None

    min_size: int | None = None
    max_size: int | None = None
    min_pages: int | None = None
    max_pages: int | None = None
    exclude_ext: Sequence[str] = ()
    exclude_folder: Sequence[str] = ()
    category: str | None = None
    tag: Sequence[str] = ()
    where: Sequence[str] = ()

    def matches_metadata(self, raw: str, source_hash=None, relative_path=None) -> bool:
        view = effective_metadata(json.loads(raw), source_hash, relative_path)
        data = view["fields"]
        if self.category and (view["category"] or "").casefold() != self.category.casefold():
            return False
        tags = {tag.casefold() for tag in view["tags"]}
        if any(tag.casefold() not in tags for tag in self.tag):
            return False
        for condition in self.where:
            name, _, expected = condition.partition("=")
            if not any(str(item["value"]).casefold() == expected.casefold() for item in data.get(name, [])):
                return False
        if self.organization and not any(
            self.organization.casefold() in str(item["value"]).casefold()
            for item in data.get("organizations", [])
        ):
            return False
        if self.number and not any(
            self.number.casefold() == str(item["value"]).casefold()
            for field in ("document_numbers", "contract_numbers") for item in data.get(field, [])
        ):
            return False
        if self.date_from or self.date_to:
            if not any(
                day is not None and (not self.date_from or day >= self.date_from)
                and (not self.date_to or day <= self.date_to)
                for day in (entity_date(item["value"]) for item in data.get("dates", []))
            ):
                return False
        if self.amount_min is not None or self.amount_max is not None or self.currency:
            for item in data.get("amounts", []):
                if self.currency and item.get("currency", "").casefold() != self.currency.casefold():
                    continue
                value = amount_value(item["value"])
                if value is not None and (self.amount_min is None or value >= self.amount_min) and (
                    self.amount_max is None or value <= self.amount_max
                ):
                    return True
            return False
        return True

    def sql(self, connection: sqlite3.Connection) -> tuple[str, list[Any]]:
        for value in (self.folder, self.document_type, self.organization, self.number, self.currency):
            if value is not None and not value.strip():
                raise DocIndexError("Filter values cannot be blank", 2)
        for lower, upper in ((self.modified_from, self.modified_to), (self.date_from, self.date_to),
                             (self.amount_min, self.amount_max)):
            if lower is not None and upper is not None and lower > upper:
                raise DocIndexError("Lower filter bound exceeds upper bound", 2)
        clauses: list[str] = []
        params: list[Any] = []
        connection.create_function("fold", 1, str.casefold, deterministic=True)
        for column, lower, upper in (("size", self.min_size, self.max_size),
                                     ("page_count", self.min_pages, self.max_pages)):
            if lower is not None and upper is not None and lower > upper:
                raise DocIndexError("Lower filter bound exceeds upper bound", 2)
            for operator, value in ((">=", lower), ("<=", upper)):
                if value is not None:
                    if not 0 <= value < 2**63:
                        raise DocIndexError("Size and page bounds must be nonnegative SQLite integers", 2)
                    clauses.append(f"f.{column} {operator} ?")
                    params.append(value)
        for extension in self.exclude_ext:
            clauses.append("f.extension != ?")
            params.append(extension_key(extension))
        if self.ext:
            clauses.append("f.extension IN (" + ",".join("?" for _ in self.ext) + ")")
            params.extend(extension_key(value) for value in self.ext)
        for path in self.exclude_folder:
            folder = PurePosixPath(path.replace("\\", "/"))
            if not path.strip() or not folder.parts or folder.is_absolute() or ".." in folder.parts or re.match(r"^[A-Za-z]:", str(folder)):
                raise DocIndexError("--exclude-folder requires a relative subfolder", 2)
            clauses.append("instr(fold(f.relative_path), ?) != 1")
            params.append(folder.as_posix().casefold() + "/")
        if self.folder:
            folder = PurePosixPath(self.folder.replace("\\", "/"))
            if folder.is_absolute() or ".." in folder.parts or re.match(r"^[A-Za-z]:", str(folder)):
                raise DocIndexError("--folder must be relative to the document root", 2)
            if folder.parts:
                clauses.append("instr(fold(f.relative_path), ?) = 1")
                params.append(folder.as_posix().casefold() + "/")
        if self.document_type:
            clauses.append("fold(f.document_type) = ?")
            params.append(self.document_type.casefold())
        if self.modified_from or self.modified_to:
            # UTC calendar dates, including the final nanosecond of the upper day.
            epoch = dt.date(1970, 1, 1)
            if self.modified_from:
                clauses.append("f.modified_ns >= ?")
                params.append((self.modified_from - epoch).days * 86400_000_000_000)
            if self.modified_to:
                clauses.append("f.modified_ns < ?")
                params.append(((self.modified_to - epoch).days + 1) * 86400_000_000_000)
            # Python dates can exceed the range of SQLite signed nanosecond timestamps.
            params = [float(p) if isinstance(p, int) and not -(2**63) <= p < 2**63 else p for p in params]
        if self.inn is not None:
            if not re.fullmatch(r"[0-9]{10}(?:[0-9]{2})?", self.inn):
                raise DocIndexError("--inn expects 10 or 12 digits", 2)
            pattern = re.compile(r"(?<!\d)" + self.inn + r"(?!\d)")
            connection.create_function("matches_inn", 1, lambda text: bool(pattern.search(text)))
            clauses.append("EXISTS (SELECT 1 FROM chunks x WHERE x.file_id=f.id AND matches_inn(x.text))")
        if any(not re.fullmatch(r"[a-z][a-z0-9_]{0,63}=.+", term, re.S) for term in self.where):
            raise DocIndexError("--where expects field_name=value", 2)
        if any(not tag.strip() for tag in self.tag) or (self.category is not None and not self.category.strip()):
            raise DocIndexError("Tag and category must not be blank", 2)
        if self.tag or self.where or any(value is not None for value in (
            self.organization, self.number, self.date_from, self.date_to, self.amount_min, self.amount_max,
            self.currency, self.category,
        )):
            connection.create_function("matches_metadata", 3, self.matches_metadata)
            clauses.append("matches_metadata(f.metadata_json, f.source_hash, f.relative_path)")
        return "".join(" AND " + clause for clause in clauses), params


def semantic_ranked_rows(
    connection: sqlite3.Connection, query: str, config: dict[str, Any], limit: int,
    filter_sql: str = "", filter_params: Sequence[Any] = (),
) -> list[sqlite3.Row]:
    if not config["embeddings"]["enabled"]:
        return []
    model_id = str(config["embeddings"]["model"])
    fingerprint = embedding_fingerprint(config)
    available = connection.execute(
        "SELECT 1 FROM embeddings WHERE model_id=? AND embedding_fingerprint=? LIMIT 1",
        (model_id, fingerprint),
    ).fetchone()
    if not available:
        return []
    model = load_embedding_model(config)
    query_vector = encode_vectors(model, [query], config, query=True)[0]
    cursor = connection.execute(
        f"""SELECT c.id AS chunk_id, e.dimension, e.vector
           FROM embeddings e JOIN chunks c ON c.id=e.chunk_id
           JOIN files f ON f.id=c.file_id
           WHERE e.model_id=? AND e.embedding_fingerprint=? AND f.lifecycle_status='active'
             AND f.parse_status='success' {filter_sql}""",
        (model_id, fingerprint, *filter_params),
    )
    try:
        import numpy as np
    except ImportError:
        np = None
    best: list[tuple[float, int]] = []
    dimension = len(query_vector)
    vector_bytes = dimension * array("f").itemsize
    if np is not None:
        query_array = np.asarray(query_vector, dtype=np.float32)
    while rows := cursor.fetchmany(256):
        if any(row["dimension"] != dimension or len(row["vector"]) != vector_bytes for row in rows):
            raise DocIndexError("Invalid stored embedding dimension; recompute embeddings", 3)
        if np is not None:
            # One contiguous batch instead of a Python array and NumPy conversion per row.
            buffer = b"".join(row["vector"] for row in rows)
            matrix = np.frombuffer(buffer, dtype=np.float32).reshape(len(rows), dimension)
            scores = matrix @ query_array
        else:
            scores = [sum(a * b for a, b in zip(query_vector, memoryview(row["vector"]).cast("f"), strict=True))
                      for row in rows]
        for row, score in zip(rows, scores, strict=True):
            similarity = float(score)
            if not math.isfinite(similarity):
                raise DocIndexError("Invalid stored embedding values; recompute embeddings", 3)
            item = (similarity, -int(row["chunk_id"]))
            if len(best) < limit:
                heapq.heappush(best, item)
            elif item > best[0]:
                heapq.heapreplace(best, item)
    if not best:
        return []
    ids = [-item[1] for item in sorted(best, reverse=True)]
    placeholders = ",".join("?" for _ in ids)
    selected = connection.execute(
        f"""SELECT c.id AS chunk_id, c.file_id, c.section_title, c.text, c.source_locator_json,
                   f.relative_path, f.document_type, f.summary, f.parse_status, f.error_message, f.source_hash
            FROM chunks c JOIN files f ON f.id=c.file_id WHERE c.id IN ({placeholders})""",
        ids,
    ).fetchall()
    by_id = {int(row["chunk_id"]): row for row in selected}
    return [by_id[chunk_id] for chunk_id in ids if chunk_id in by_id]


def search_index(
    root: Path, query: str, limit: int, *, filters: SearchFilters | None = None,
    mode: str = "hybrid", exact: bool = False,
    expression: bool = False, field: str | None = None, offset: int | None = None,
    group_by_file: bool = False, hide_duplicates: bool = False, max_per_file: int | None = None,
    morphology: bool = False, fuzzy: bool = False, synonyms: Path | None = None,
    explain: bool = False,
    keyword_weight: float = 1.0, metadata_weight: float = 1.0, semantic_weight: float = 1.0,
    filename_weight: float = 0.4, title_weight: float = 0.6,
) -> dict[str, Any]:
    channel_weights = {"keyword": keyword_weight, "metadata": metadata_weight, "semantic": semantic_weight}
    for name, weight in (*channel_weights.items(), ("filename", filename_weight), ("title", title_weight)):
        if not isinstance(weight, (int, float)) or not 0.01 <= weight <= 100:
            raise DocIndexError(f"--{name}-weight must be a finite number between 0.01 and 100", 2)
    rrf_k = 60
    ranking = {
        "rrf_k": rrf_k,
        "channel_weights": channel_weights,
        "bm25_weights": {"text": 1.0, "filename": filename_weight, "section_title": title_weight},
    }
    if limit < 1:
        raise DocIndexError("search limit must be positive", 2)
    if exact and mode not in {"hybrid", "keyword"}:
        raise DocIndexError("--exact requires keyword or hybrid mode", 2)
    if offset is not None and not 0 <= offset < 500:
        raise DocIndexError("offset must be between 0 and 499", 2)
    if max_per_file is not None and (max_per_file < 1 or group_by_file):
        raise DocIndexError("Use either --group-by-file or a positive --max-per-file", 2)
    if field not in (None, "text", "filename", "section_title"):
        raise DocIndexError("Unknown search field", 2)
    expand = morphology or fuzzy or synonyms is not None
    if sum((exact, expression, expand)) > 1:
        raise DocIndexError("Choose exact, expression, or word expansion", 2)
    if exact or expression or field or expand:
        if mode not in {"hybrid", "keyword"}:
            raise DocIndexError("Field and advanced searches require keyword or hybrid mode", 2)
        mode = "keyword"
    match = fts_query(query) if mode in {"hybrid", "keyword"} else ""
    if expression:
        if __package__:
            from .search_expression import compile_expression
        else:
            from search_expression import compile_expression
        try:
            match = compile_expression(query)
        except ValueError as exc:
            raise DocIndexError(str(exc), 2) from exc
    if exact and match:
        match = '"' + query.replace('"', '""') + '"'
        field = field or "text"
    if not query.strip():
        payload = {"query": query, "mode": "none", "results": [], "warnings": []}
        if explain:
            payload.update(fts_match=match, ranking=ranking)
        return payload
    candidates: dict[int, dict[str, Any]] = {}
    warnings: list[str] = []
    channels_used: set[str] = set()
    # Keep a fixed ranking pool across explicit pages, including page zero.
    pool = 500 if offset is not None or group_by_file or hide_duplicates or max_per_file else None
    ranks: dict[int, dict[str, int]] = {}
    config = load_config(root)
    with contextlib.closing(connect_db(root, read_only=True)) as connection:
        connection.execute("BEGIN")
        filter_sql, filter_params = (filters or SearchFilters()).sql(connection)
        if expand:
            if __package__:
                from .search_expansion import expand_terms
            else:
                from search_expansion import expand_terms
            try:
                mapping = {}
                if synonyms is not None:
                    with synonyms.open("rb") as stream:
                        data = stream.read(1048577)
                    if len(data) > 1048576:
                        raise ValueError("Synonym file exceeds 1 MiB")
                    mapping = json.loads(data.decode("utf-8-sig"))
                    if not isinstance(mapping, dict):
                        raise ValueError("Expected a JSON object for synonyms")
                expanded = expand_terms(connection, query_terms(query), morphology=morphology,
                                        fuzzy=fuzzy, synonyms=mapping)
            except (OSError, ValueError, RecursionError) as exc:
                raise DocIndexError(str(exc), 2) from exc
            match = " OR ".join('"' + word.replace('"', '""') + '"' for word in expanded)
        if match and field:
            match = f"{field} : ({match})"
        if match:
            rows = connection.execute(
                f"""
                SELECT c.id AS chunk_id, c.file_id, c.section_title, c.text, c.source_locator_json,
                       f.relative_path, f.document_type, f.summary, f.parse_status, f.error_message, f.source_hash,
                       bm25(chunks_fts, 1.0, ?, ?) AS rank
                FROM chunks_fts
                JOIN chunks c ON c.id = CAST(chunks_fts.chunk_id AS INTEGER)
                JOIN files f ON f.id = c.file_id
                WHERE chunks_fts MATCH ? AND f.lifecycle_status='active' {filter_sql}
                ORDER BY rank, c.id
                LIMIT ?
                """,
                (filename_weight, title_weight, match, *filter_params, pool or max(limit * 4, 20)),
            ).fetchall()
            for rank, row in enumerate(rows, start=1):
                if explain:
                    ranks[int(row["chunk_id"])] = {"keyword": rank}
                candidates[int(row["chunk_id"])] = result_from_row(
                    row, query, keyword_weight / (rrf_k + rank), "keyword"
                )
            if rows:
                channels_used.add("keyword")

        terms = re.findall(r"[^\W_]+", query, flags=re.UNICODE)[:10]
        if terms and mode in {"hybrid", "metadata"}:
            conditions = " OR ".join(["instr(fold(f.relative_path), ?) OR instr(fold(f.summary), ?)"] * len(terms))
            params = [term.casefold() for term in terms for _ in range(2)]
            params.extend(filter_params)
            params.append(pool or max(limit * 2, 10))
            path_rows = connection.execute(
                f"""SELECT f.id AS file_id, f.relative_path, f.document_type, f.summary, f.parse_status, f.error_message, f.source_hash,
                           c.id AS chunk_id, c.section_title, c.text, c.source_locator_json
                    FROM files f LEFT JOIN chunks c ON c.file_id=f.id AND c.chunk_index=0
                    WHERE f.lifecycle_status='active' AND ({conditions}) {filter_sql}
                    ORDER BY f.relative_path LIMIT ?""",
                params,
            ).fetchall()
            for rank, row in enumerate(path_rows, start=1):
                key = int(row["chunk_id"]) if row["chunk_id"] is not None else -int(row["file_id"])
                if explain:
                    ranks.setdefault(key, {})["metadata"] = rank
                contribution = metadata_weight / (rrf_k + rank)
                if key in candidates:
                    candidates[key]["score"] += contribution
                    candidates[key]["channels"].append("metadata")
                else:
                    candidates[key] = result_from_row(row, query, contribution, "metadata")
            if path_rows:
                channels_used.add("metadata")
        semantic_rows = []
        if mode in {"hybrid", "semantic"}:
            try:
                semantic_rows = semantic_ranked_rows(
                    connection, query, config, pool or max(limit * 4, 20), filter_sql, filter_params
                )
            except DocIndexError as exc:
                warnings.append(str(exc))
            if mode == "semantic" and not semantic_rows and not warnings:
                warnings.append("No matching vectors. Check filters and embedding status, then run embed if needed.")
        for rank, row in enumerate(semantic_rows, start=1):
            key = int(row["chunk_id"])
            if explain:
                ranks.setdefault(key, {})["semantic"] = rank
            contribution = semantic_weight / (rrf_k + rank)
            if key in candidates:
                candidates[key]["score"] += contribution
                candidates[key]["channels"].append("semantic")
            else:
                candidates[key] = result_from_row(row, query, contribution, "semantic")
        if semantic_rows:
            channels_used.add("semantic")
    ordered = sorted(candidates.values(), key=lambda item: (-item["score"], item["relative_path"]))
    counts: dict[int, int] = {}
    representatives: dict[str, int] = {}
    cap = 1 if group_by_file else max_per_file
    selected = []
    for item in ordered:
        file_id = item["file_id"]
        digest = item["source_hash"]
        if hide_duplicates and digest and representatives.setdefault(digest, file_id) != file_id:
            continue
        if cap and counts.get(file_id, 0) >= cap:
            continue
        counts[file_id] = counts.get(file_id, 0) + 1
        if explain:
            item["channel_ranks"] = ranks[item["chunk_id"] or -file_id]
            item["channel_contributions"] = {
                channel: channel_weights[channel] / (rrf_k + rank)
                for channel, rank in item["channel_ranks"].items()
            }
        selected.append(item)
    start = offset or 0
    end = start + limit if offset is None else min(500, start + limit)
    results = selected[start:end]
    for item in results:
        item["score"] = round(item["score"], 8)
    for item in results:
        if not item["content_available"]:
            reason = item["error_message"] or "No text extracted"
            warnings.append(f"{item['relative_path']} ({item['parse_status']}): {reason}")
    mode = "hybrid" if len(channels_used) > 1 else (next(iter(channels_used)) if channels_used else "none")
    payload = {"query": query, "mode": mode, "results": results, "warnings": warnings}
    if offset is not None:
        payload["next_offset"] = end if end < min(500, len(selected)) else None
    if explain:
        payload["fts_match"] = match
        payload["ranking"] = ranking
    return payload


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


ENTITY_FIELDS = (
    "topics",
    "organizations",
    "persons",
    "dates",
    "document_numbers",
    "contract_numbers",
    "amounts",
    "keywords",
)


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


# Older schema-2 indexes lack the final Markdown digest. Keep their artifacts
# eligible for backup and explicit pruning, but never trust them on read.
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


def doctor(root: Path) -> dict[str, Any]:
    """Inspect local capabilities without installing packages or initializing an index."""
    checks = []

    def report(name: str, status: str, detail: str) -> None:
        checks.append({"name": name, "status": status, "detail": detail})

    report("python", "ok" if sys.version_info >= (3, 12) else "error",
           f"{sys.version.split()[0]} ({sys.executable})")
    worker = Path(__file__).with_name("parser_worker.py")
    report("parser_worker", "ok" if worker.is_file() else "error", str(worker))
    try:
        with contextlib.closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE VIRTUAL TABLE probe USING fts5(text)")
        report("fts5", "ok", f"SQLite {sqlite3.sqlite_version}")
    except sqlite3.Error as exc:
        report("fts5", "error", str(exc))

    state = root / STATE_DIR_NAME
    config = DEFAULT_CONFIG
    if not root.is_dir():
        report("root", "error", f"Directory does not exist: {root}")
    elif not state.exists():
        report("index", "info", "No index yet. Run init on the intended document folder.")
    else:
        try:
            config = load_config(root)
            report("config", "ok", str(state / CONFIG_NAME))
        except (DocIndexError, ValueError, TypeError) as exc:
            report("config", "error", str(exc))
        try:
            uri = (state / DB_NAME).as_uri() + "?mode=ro"
            with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
                row = db.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
                if not row or row[0] != str(SCHEMA_VERSION):
                    raise ValueError(f"Expected schema {SCHEMA_VERSION}, found {row[0] if row else 'unknown'}")
                db.execute("SELECT rowid FROM chunks_fts LIMIT 0")
                stale = stale_file_count(db, config)
                failed = db.execute(
                    """SELECT COUNT(*) FROM files WHERE lifecycle_status='active'
                       AND (parse_status IN ('failed','unsupported') OR full_text_status='failed')"""
                ).fetchone()[0]
            report("index", "ok", f"Schema {SCHEMA_VERSION}")
            if stale:
                report("pipeline", "warning", f"{stale} stale files. Run update.")
            if failed:
                report("files", "warning", f"{failed} file errors. Run errors for details.")
        except (sqlite3.Error, ValueError) as exc:
            report("index", "error", f"{state / DB_NAME}: {exc}")
    target = state if state.exists() else root
    report("write_access", "ok" if os.access(target, os.W_OK) else "error", str(target))

    pdf = config["pdf"]
    packages = ["openpyxl", "xlrd", pdf["parser"].casefold()]
    extensions = {suffix.casefold() for suffix in config["supported_extensions"]}
    if extensions.intersection(EXTRA_TYPES):
        readers = Path(__file__).with_name("extra_formats.py")
        report("extra_formats", "ok" if readers.is_file() else "error", str(readers))
    for ext, package in ((".rtf", "striprtf"), (".doc", "olefile"), (".msg", "python-oxmsg")):
        if ext in extensions:
            packages.append(package)
    images = any(EXTRA_TYPES.get(ext) == "image" for ext in extensions)
    if images:
        packages.append("pillow")
        if pdf["parser"].casefold() != "docling":
            packages.append("docling")
        if not pdf["ocr_enabled"]:
            report("image_ocr", "warning", "Image formats enabled but pdf.ocr_enabled is false")
    if pdf["parser"].casefold() == "docling" or images:
        model_dir = resolve_model_path(pdf["artifacts_path"], "DOC_INDEX_DOCLING_ARTIFACTS", "docling")
        present = model_dir and (model_dir / "docling-project--docling-models").is_dir()
        report("pdf_models", "ok" if present else "warning",
               str(model_dir) if present else "Docling artifacts not detected. Check the runtime model directory.")
        if pdf["ocr_enabled"]:
            packages.append("rapidocr")
            ocr = model_dir and (model_dir / "RapidOcr")
            found = ocr and any(ocr.rglob("*.onnx"))
            report("ocr_models", "ok" if found else "warning",
                   str(ocr) if found else "RapidOCR models not detected. Check setup-runtime.ps1.")
    if config["embeddings"]["enabled"]:
        packages.append("sentence-transformers")
        model = config["embeddings"]["model"]
        cache = embedding_cache_folder(config)
        if cache is None:
            cache = Path(os.environ.get("HF_HUB_CACHE", Path(os.environ.get("HF_HOME", "~/.cache/huggingface")) / "hub")).expanduser()
        snapshots = cache / ("models--" + model.replace("/", "--")) / "snapshots"
        found = (Path(model) / "config.json").is_file() or any(snapshots.glob("*/config.json"))
        report("embedding_model", "ok" if found else "warning",
               model if found else f"{model} not detected in {cache}. Check the embedding model cache.")
    for package in packages:
        version = package_version(package)
        report(package, "ok" if version else "warning", version or "Optional package missing. See runtime setup.")
    status = next((level for level in ("error", "warning") if any(c["status"] == level for c in checks)), "ok")
    return {"root": str(root), "status": status, "checks": checks}


def list_errors(root: Path, *, ext: str | None = None, kind: str | None = None,
                limit: int = 50, offset: int = 0) -> dict[str, Any]:
    if not 1 <= limit <= 500 or not 0 <= offset <= sys.maxsize:
        raise DocIndexError("Expected limit 1..500 and non-negative offset", 2)
    where = ["lifecycle_status='active'"]
    params = []
    if ext:
        where.append("extension=?")
        params.append(extension_key(ext))
    failures = {
        "parse": "parse_status IN ('failed','unsupported')",
        "cache": "full_text_status='failed' AND parse_status IN ('success','empty')",
    }
    if kind == "scan":
        if ext:
            raise DocIndexError("Scan errors have no file extension", 2)
        where.append("0")
    elif kind:
        where.append(failures[kind])
    else:
        where.append("(" + " OR ".join(failures.values()) + ")")
    condition = " AND ".join(where)
    with contextlib.closing(connect_db(root, read_only=True)) as db:
        db.execute("BEGIN")
        total = db.execute(f"SELECT COUNT(*) FROM files WHERE {condition}", params).fetchone()[0]
        rows = db.execute(
            f"""SELECT id AS file_id, relative_path, parse_status, error_message, last_attempt_at
                FROM files WHERE {condition} ORDER BY relative_path LIMIT ? OFFSET ?""",
            (*params, limit, offset),
        )
        items = []
        for row in rows:
            category = "parse" if row["parse_status"] in ("failed", "unsupported") else "cache"
            items.append({**dict(row), "kind": category,
                          "hint": "Check format and parser availability, then run update." if category == "parse"
                          else "Check free space and write permissions, then run update."})
        if not ext and kind in (None, "scan"):
            scan = db.execute("SELECT errors_json FROM scan_runs WHERE status!='running' ORDER BY id DESC LIMIT 1").fetchone()
            errors = json.loads(scan[0] or "[]") if scan else []
            start = max(0, offset - total)
            for message in errors[start:start + limit - len(items)]:
                items.append({"kind": "scan", "file_id": None, "relative_path": None,
                              "error_message": message, "hint": "Check path access and retry update."})
            total += len(errors)
    end = offset + len(items)
    return {"errors": items, "total": total, "offset": offset, "next_offset": end if end < total else None}


def format_human(command: str, payload: dict[str, Any]) -> str:
    if command == "doctor":
        lines = [f"DocIndex {payload['status']} — {payload['root']}"]
        lines.extend(f"[{c['status']}] {c['name']}: {c['detail']}" for c in payload["checks"])
        return "\n".join(lines)
    if command == "errors":
        lines = [f"Errors: {payload['total']}"]
        for item in payload["errors"]:
            source = f"{item['relative_path']} — " if item["relative_path"] else ""
            lines.append(f"[{item['kind']}] {source}{item['error_message'] or 'Unknown error'}\n  {item['hint']}")
        if payload["next_offset"] is not None:
            lines.append(f"Continue with --offset {payload['next_offset']}")
        return "\n".join(lines)
    if command in {"init", "update", "verify"}:
        return (
            f"{payload['mode']}: discovered={payload['discovered']} new={payload['new']} "
            f"changed={payload['changed']} moved={payload['moved']} deleted={payload['deleted']} "
            f"parsed={payload['parsed']} reused={payload['reused']} failed={payload['failed']} hashed={payload['hashed']} "
            f"status={payload['status']} unresolved_failed={payload['unresolved_failed']}"
            + (f" extracted={payload['extracted']} extraction_failed={payload['extraction_failed']}"
               if "extracted" in payload else "")
        )
    if command == "search" and payload.get("mode") == "collections":
        lines = [f"[{r['document_id']}:{r['chunk_id']}] {r['relative_path']} — {r['snippet']}"
                 for r in payload["results"]] or ["No matching documents."]
        lines.extend(f"Warning: {c['name']} {c['status']}" for c in payload["collections"] if c["status"] != "ok")
        lines.extend(f"Warning: {message}" for message in payload["warnings"])
        return "\n".join(lines)
    if command == "search" and "fts_match" not in payload:
        if not payload["results"]:
            return "No matching documents." + "".join(f"\nWarning: {w}" for w in payload["warnings"])
        return "\n".join(
            f"[{item['file_id']}:{item['chunk_id']}] {item['relative_path']} — {item['snippet']}"
            for item in payload["results"]
        ) + "".join(f"\nWarning: {warning}" for warning in payload["warnings"])
    if command == "text":
        return payload["text"]
    return json.dumps(payload, ensure_ascii=False, indent=2, default=str)


def add_json_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")


def parse_amount(value: str) -> Decimal:
    amount = amount_value(value)
    if amount is None:
        raise argparse.ArgumentTypeError("expected a finite amount")
    return amount


def add_filters(search_parser: argparse.ArgumentParser) -> None:
    search_parser.add_argument("--min-size", type=int, help="minimum bytes")
    search_parser.add_argument("--max-size", type=int, help="maximum bytes")
    search_parser.add_argument("--min-pages", type=int)
    search_parser.add_argument("--max-pages", type=int)
    search_parser.add_argument("--exclude-ext", action="append", default=[])
    search_parser.add_argument("--exclude-folder", action="append", default=[])
    search_parser.add_argument("--category", help="exact classification category")
    search_parser.add_argument("--tag", action="append", default=[], help="required tag, repeat for AND")
    search_parser.add_argument("--where", action="append", default=[], metavar="NAME=VALUE",
                               help="exact normalized field value, repeat for AND")
    search_parser.add_argument("--ext", "--format", action="append", default=[], help="extension, repeat for OR")
    search_parser.add_argument("--folder", help="relative folder including descendants")
    search_parser.add_argument("--type", dest="document_type", help="indexed document type")
    search_parser.add_argument("--modified-from", type=parse_day, help="first UTC modification date (YYYY-MM-DD)")
    search_parser.add_argument("--modified-to", type=parse_day, help="last UTC modification date (YYYY-MM-DD)")
    search_parser.add_argument("--inn", help="10 or 12 digit identifier in the source text")
    entities = search_parser.add_argument_group("filters requiring enriched document metadata")
    entities.add_argument("--organization", "--org", help="part of an organization name")
    entities.add_argument("--number", help="document or contract number")
    entities.add_argument("--date-from", type=parse_day, help="earliest extracted date (YYYY-MM-DD)")
    entities.add_argument("--date-to", type=parse_day, help="latest extracted date (YYYY-MM-DD)")
    entities.add_argument("--amount-min", type=parse_amount)
    entities.add_argument("--amount-max", type=parse_amount)
    entities.add_argument("--currency", help="currency of the same extracted amount")


def add_search_arguments(search_parser: argparse.ArgumentParser) -> None:
    search_parser.add_argument("query")
    search_parser.add_argument("--limit", type=int, default=10, choices=range(1, 51), metavar="1..50")
    search_parser.add_argument("--mode", choices=("hybrid", "keyword", "metadata", "semantic"), default="hybrid")
    search_parser.add_argument("--exact", action="store_true", help="match a phrase in chunk text using FTS5")
    search_parser.add_argument("--expression", action="store_true", help="explicit AND, OR, NOT, NEAR/N, phrases and prefixes")
    search_parser.add_argument("--field", choices=("text", "filename", "section_title"))
    search_parser.add_argument("--morphology", action="store_true", help="expand common Russian and English endings")
    search_parser.add_argument("--fuzzy", action="store_true", help="include similar words in the index")
    search_parser.add_argument("--synonyms", type=Path, help="UTF-8 JSON dictionary")
    search_parser.add_argument("--offset", type=int, help="start at 0 for stable paging (0..499)")
    grouping = search_parser.add_mutually_exclusive_group()
    grouping.add_argument("--group-by-file", action="store_true", help="return only the best hit per file")
    grouping.add_argument("--max-per-file", type=int, help="limit hits per file")
    search_parser.add_argument("--hide-duplicates", action="store_true", help="keep one file per content hash")
    ranking = search_parser.add_argument_group("ranking weights (0.01..100)")
    ranking.add_argument("--keyword-weight", type=float, default=1.0, help="keyword channel weight (default 1.0)")
    ranking.add_argument("--metadata-weight", type=float, default=1.0, help="metadata channel weight (default 1.0)")
    ranking.add_argument("--semantic-weight", type=float, default=1.0, help="semantic channel weight (default 1.0)")
    ranking.add_argument("--filename-weight", type=float, default=0.4, help="filename BM25 weight (default 0.4)")
    ranking.add_argument("--title-weight", type=float, default=0.6, help="section title BM25 weight (default 0.6)")
    add_filters(search_parser)
    add_json_flag(search_parser)


def build_parser() -> argparse.ArgumentParser:
    parser = CommandParser(prog="doc-index" if __package__ else "doc_index.py")
    parser.add_argument("--version", action="version", version=f"DocIndex {VERSION}")
    location = parser.add_mutually_exclusive_group()
    location.add_argument("--root", help="document root; defaults to marker discovery")
    location.add_argument("--catalog", type=Path, help="local collection registry for collections, search or mcp")
    subparsers = parser.add_subparsers(dest="command", required=True)

    catalog = subparsers.add_parser("collections", help="manage a local collection registry")
    catalog.add_argument("action", choices=("list", "add", "enable", "disable"))
    catalog.add_argument("name", nargs="?")
    catalog.add_argument("directory", nargs="?", type=Path)
    add_json_flag(catalog)
    for action, description in (
        ("check", "check index integrity and compatibility"),
        ("backup", "copy index state to a new directory outside the archive"),
        ("restore", "preview restoring a trusted index backup"),
        ("upgrade", "preview an index schema upgrade"),
        ("repair", "preview rebuilding one indexed document"),
    ):
        task = subparsers.add_parser(action, help=description)
        if action in {"backup", "restore"}:
            task.add_argument("directory", type=Path)
        if action == "repair":
            task.add_argument("file_id", type=int)
        if action in {"upgrade", "restore", "repair"}:
            task.add_argument("--apply", action="store_true", help="perform the operation after review")
        add_json_flag(task)
    mcp_parser = subparsers.add_parser("mcp", help="serve the specified index over MCP stdio (optional SDK)")
    mcp_parser.add_argument("--collection", action="append", help="allow this named collection (repeatable)")
    mcp_parser.add_argument("--allow-update", action="store_true", help="expose index update and embedding tools")

    doctor_parser = subparsers.add_parser("doctor", help="check the runtime, optional models and index")
    add_json_flag(doctor_parser)

    decision = subparsers.add_parser("relation", help="review a pair of indexed revisions")
    decision.add_argument("left_id", type=int)
    decision.add_argument("right_id", type=int)
    decision.add_argument("status", choices=("confirmed", "rejected", "reset"))
    decision.add_argument("--left-hash", required=True)
    decision.add_argument("--right-hash", required=True)
    decision.add_argument("--note", default="")
    add_json_flag(decision)

    for action, description in (
        ("relations", "show document links and evidence"),
        ("timeline", "order linked documents by document date"),
        ("missing", "check references and required document counts"),
        ("duplicates", "list exact copies or similar text groups"),
        ("related", "find similar documents by indexed text"),
        ("versions", "list possible versions in modification order"),
        ("compare", "compare verified documents by lines, sections or fields"),
    ):
        cmd = subparsers.add_parser(action, help=description)
        cmd.add_argument("--offset", type=int, default=0, help="number of records to skip")
        cmd.add_argument("--limit", type=int, default=10, help="page size (1..50)")
        add_json_flag(cmd)
        if action in {"relations", "timeline", "missing"}:
            cmd.add_argument("file_id", type=int)
            if action == "relations":
                cmd.add_argument("--include-rejected", action="store_true")
            if action == "missing":
                cmd.add_argument("--require", action="append", help="required KIND or KIND:COUNT (repeatable)")
        elif action == "compare":
            cmd.add_argument("left_id", type=int)
            cmd.add_argument("right_id", type=int)
            cmd.add_argument("--mode", choices=("lines", "sections", "fields"), default="lines")
            cmd.add_argument("--left-hash", help="expected source_hash of the first file")
            cmd.add_argument("--right-hash", help="expected source_hash of the second file")
        elif action == "duplicates":
            cmd.add_argument("--similar", action="store_true", help="compare normalized text instead of source hashes")
            cmd.add_argument("--threshold", type=float, help="minimum text similarity with --similar (default 0.8)")
        else:
            if action == "related":
                cmd.add_argument("file_id", type=int, nargs="?")
                cmd.add_argument("--inn")
                cmd.add_argument("--organization", "--org")
            else:
                cmd.add_argument("file_id", type=int)
            cmd.add_argument("--threshold", type=float, help="minimum text similarity (default 0.5)")

    errors_parser = subparsers.add_parser("errors", help="list active file failures and latest scan errors")
    errors_parser.add_argument("--ext", "--format", help="file extension, e.g. pdf")
    errors_parser.add_argument("--kind", choices=("parse", "cache", "scan"))
    errors_parser.add_argument("--limit", type=int, default=50, help="page size (1..500)")
    errors_parser.add_argument("--offset", type=int, default=0)
    add_json_flag(errors_parser)

    quality = subparsers.add_parser("quality", help="check the indexed text for extraction issues")
    add_filters(quality)
    quality.add_argument("--file-id", type=int)
    quality.add_argument("--pages", action="store_true", help="inspect PDF pages with --file-id")
    quality.add_argument("--issues-only", action="store_true", help="hide clean items in each checked batch")
    quality.add_argument("--offset", type=int, default=0)
    quality.add_argument("--limit", type=int, default=20, help="items checked per batch (1..50)")
    add_json_flag(quality)

    review = subparsers.add_parser("pdf-review", help="inspect one PDF page without changing the index")
    review.add_argument("file_id", type=int)
    review.add_argument("page", type=int, help="page number starting at 1")
    review.add_argument("--source-hash")
    review.add_argument("--ocr", action="store_true", help="compare the text layer to local OCR")
    add_json_flag(review)

    tables = subparsers.add_parser("tables", help="list indexed tables or retrieve rows")
    tables.add_argument("file_id", type=int)
    tables.add_argument("--table-id", type=int, help="one-based table number")
    tables.add_argument("--source-hash")
    tables.add_argument("--column", type=int, help="one-based column for --contains")
    tables.add_argument("--contains", help="case-insensitive substring")
    tables.add_argument("--offset", type=int, default=0)
    tables.add_argument("--limit", type=int, help="JSON page size (default 20, maximum 100)")
    output = tables.add_mutually_exclusive_group()
    output.add_argument("--csv", action="store_true", help="stream all matching rows from one table to stdout")
    output.add_argument("--json", action="store_true", help="emit machine-readable JSON")

    init_parser = subparsers.add_parser("init", help="initialize or update an index")
    init_parser.add_argument("--chunk-strategy", choices=("classic", "structured"),
                             help="strategy for a new index (default: classic)")
    init_parser.add_argument("--strict", action="store_true", help="exit nonzero for a partial or failed index update")
    add_json_flag(init_parser)

    update_parser = subparsers.add_parser("update", help="incrementally update an index")
    update_parser.add_argument("--strict", action="store_true", help="exit nonzero for a partial or failed index update")
    update_parser.add_argument("--verify", action="store_true", help="hash every supported source file")
    update_parser.add_argument("--extract", action="store_true", help="extract local fields, categories and tags")
    update_parser.add_argument("--add-format", action="append", default=[], metavar="EXT",
                               help="enable and save an extension, repeat or specify all")
    add_json_flag(update_parser)

    watch_parser = subparsers.add_parser("watch", help="poll an initialized folder and update after changes settle")
    watch_parser.add_argument("--interval", type=float, default=10.0, help="seconds between scans (default: 10)")
    watch_parser.add_argument("--settle", type=float, default=2.0, help="stable seconds before updating (default: 2)")
    watch_parser.add_argument("--embed-limit", type=int, default=0, help="optional embedding batch per polling cycle")
    watch_parser.add_argument("--once", action="store_true", help="exit after the first stable update")
    watch_parser.add_argument("--strict", action="store_true", help="stop with exit code 1 on a partial update")
    add_json_flag(watch_parser)

    scans = subparsers.add_parser("scans", help="show recent scan counters, newest first")
    scans.add_argument("--limit", type=int, default=20, help="page size (1..50)")
    scans.add_argument("--before", type=int, help="exclusive scan ID from next_before")
    scans.add_argument("--since", type=parse_day, help="first UTC day (YYYY-MM-DD)")
    add_json_flag(scans)

    verify_parser = subparsers.add_parser("verify", help="verify all source hashes and update")
    verify_parser.add_argument("--strict", action="store_true", help="exit nonzero for a partial or failed index update")
    add_json_flag(verify_parser)

    status_parser = subparsers.add_parser("status", help="show index state")
    add_json_flag(status_parser)

    cache_parser = subparsers.add_parser("cache-prune", help="preview orphaned generated cache artifacts")
    cache_parser.add_argument("--apply", action="store_true", help="delete the orphaned artifacts; default is preview only")
    add_json_flag(cache_parser)

    search_parser = subparsers.add_parser("search", help="search indexed chunks and metadata")
    add_search_arguments(search_parser)
    search_parser.add_argument("--collection", action="append", help="search this named collection (repeatable)")
    search_parser.add_argument("--explain", action="store_true", help="include ranking weights, contributions and compiled query")
    if __package__:
        from . import document_list
    else:
        import document_list
    document_list.register_parser(subparsers, add_filters)

    collect_parser = subparsers.add_parser(
        "collect",
        help="collect verified search excerpts within an estimated token budget",
    )
    add_search_arguments(collect_parser)
    collect_parser.set_defaults(explain=False)
    collect_parser.add_argument("--max-tokens", type=int, default=2000, help="estimated budget (256..8000)")
    collect_parser.add_argument("--per-file", type=int, default=2, help="maximum excerpts per file (1..10)")

    for name, description in (("outline", "list consecutive sections by title"),
                              ("section", "read a section containing the specified chunk")):
        reader = subparsers.add_parser(name, help=description)
        reader.add_argument("file_id", type=int)
        if name == "section":
            reader.add_argument("chunk_id", type=int)
        reader.add_argument("--source-hash", help="pin the source revision returned by search")
        reader.add_argument("--offset", type=int, default=0)
        reader.add_argument("--limit", type=int, default=20 if name == "outline" else 4000,
                            help="sections (1..50)" if name == "outline" else "characters (1..16000)")
        add_json_flag(reader)

    get_parser = subparsers.add_parser("get", help="show indexed metadata")
    get_parser.add_argument("file_id", type=int)
    add_json_flag(get_parser)

    text_parser = subparsers.add_parser("text", help="get or create normalized full text")
    text_parser.add_argument("file_id", type=int)
    add_json_flag(text_parser)

    embed_parser = subparsers.add_parser("embed", help="compute missing local semantic embeddings")
    embed_parser.add_argument(
        "--limit", type=int, default=1000, help="maximum chunks to embed in this run (default: 1000)"
    )
    embed_parser.add_argument("--file-id", type=int, help="restrict processing to a single file")
    embed_parser.add_argument("--force", action="store_true", help="atomically refresh all chunks of --file-id")
    add_json_flag(embed_parser)
    coverage_parser = subparsers.add_parser("embedding-status", help="count current, missing and stale embeddings")
    coverage_parser.add_argument("--file-id", type=int)
    add_json_flag(coverage_parser)
    for operation in (init_parser, update_parser, verify_parser, embed_parser):
        operation.add_argument("--progress", action=argparse.BooleanOptionalAction,
                               help="show progress on stderr (default: interactive terminal)")

    extract_parser = subparsers.add_parser("extract", help="preview or save locally extracted structured metadata")
    extract_parser.add_argument("file_id", type=int)
    extract_parser.add_argument("--source-hash", help="require the specified file revision")
    extract_parser.add_argument("--save", action="store_true", help="store the result in this index")
    add_json_flag(extract_parser)
    annotate_parser = subparsers.add_parser("annotate", help="apply manual fields, category or tags to a revision")
    annotate_parser.add_argument("file_id", type=int)
    annotate_parser.add_argument("--source-hash", required=True)
    annotate_parser.add_argument("--input", required=True, help="JSON file path or - for stdin")
    add_json_flag(annotate_parser)

    pending_parser = subparsers.add_parser(
        "enrichment-pending", help="list documents awaiting Sub agent metadata"
    )
    pending_parser.add_argument("--limit", type=int, default=10, choices=range(1, 101), metavar="1..100")
    add_json_flag(pending_parser)

    payload_parser = subparsers.add_parser(
        "enrichment-payload", help="export bounded document chunks for a Sub agent"
    )
    payload_parser.add_argument("file_id", type=int)
    payload_parser.add_argument("--max-tokens", type=int, default=16000)
    payload_parser.add_argument("--offset-chunk", type=int, default=0)
    add_json_flag(payload_parser)

    apply_parser = subparsers.add_parser(
        "apply-metadata", help="validate and store Sub agent document metadata"
    )
    apply_parser.add_argument("file_id", type=int)
    apply_parser.add_argument("--input", required=True, help="JSON file path or - for stdin")
    apply_parser.add_argument("--fingerprint", required=True)
    add_json_flag(apply_parser)

    folder_pending_parser = subparsers.add_parser(
        "folder-pending", help="list bottom-up folders awaiting semantic summaries"
    )
    folder_pending_parser.add_argument("--limit", type=int, default=10, choices=range(1, 101), metavar="1..100")
    add_json_flag(folder_pending_parser)

    folder_payload_parser = subparsers.add_parser(
        "folder-payload", help="export direct child summaries for a Sub agent"
    )
    folder_payload_parser.add_argument("folder_id", type=int)
    folder_payload_parser.add_argument("--max-items", type=int, default=200)
    folder_payload_parser.add_argument("--offset", type=int, default=0)
    add_json_flag(folder_payload_parser)

    apply_folder_parser = subparsers.add_parser(
        "apply-folder-summary", help="validate and store a Sub agent folder summary"
    )
    apply_folder_parser.add_argument("folder_id", type=int)
    apply_folder_parser.add_argument("--input", required=True, help="JSON file path or - for stdin")
    apply_folder_parser.add_argument("--fingerprint", required=True)
    add_json_flag(apply_folder_parser)
    if __package__:
        from . import document_export, document_queries
    else:
        import document_export
        import document_queries
    registry = subparsers.add_parser("registry", help="select and aggregate saved document fields")
    add_filters(registry)
    registry.add_argument("--fields", "--field", action="append", help="field or comma-separated field names")
    registry.add_argument("--missing", action="append", help="require an absent field (repeat for AND)")
    registry.add_argument("--conflict", action="append", help="require differing values of a field (repeat for AND)")
    registry.add_argument("--group-by", help="group by a file attribute or field")
    registry.add_argument("--sum-field", "--sum", help="total a numeric field by currency and role")
    registry.add_argument("--offset", type=int, default=0)
    size = registry.add_mutually_exclusive_group()
    size.add_argument("--limit", type=int, help="page size (1..500, default 50)")
    size.add_argument("--all", action="store_true", help="return the whole registry in memory")
    size.add_argument("--totals-only", action="store_true", help="return document totals and sums only")
    add_json_flag(registry)
    query = subparsers.add_parser("query", help="run a named local query")
    query.add_argument("name")
    query.add_argument("--offset", type=int, help="override the saved page offset")
    add_json_flag(query)
    add_json_flag(subparsers.add_parser("queries", help="list named local queries"))
    for action in document_queries.COMMANDS:
        subparsers.choices[action].add_argument("--save-query", metavar="NAME", help="save under a new local name")
    for action in (*document_queries.COMMANDS, "query", "relations", "timeline", "missing", "compare",
                   "related", "versions", "duplicates", "extract"):
        report = subparsers.choices[action]
        report.add_argument("--export", choices=document_export.FORMATS, help="export the returned results")
        report.add_argument("--output", help="new export path (default stdout, path required for XLSX)")
    return parser


def run(args: argparse.Namespace) -> dict[str, Any]:
    command = args.command
    if command == "collections":
        if __package__:
            from . import document_collections as catalogs
        else:
            import document_collections as catalogs
        if not args.catalog:
            raise DocIndexError("collections requires --catalog PATH", 2)
        path = args.catalog.expanduser().absolute()
        if args.action == "list" and args.name is None:
            return catalogs.inventory(path)
        if args.action == "add" and args.name and args.directory:
            return catalogs.register(path, args.name, args.directory.expanduser().absolute())
        if args.action in {"enable", "disable"} and args.name and not args.directory:
            return catalogs.set_enabled(path, args.name, args.action == "enable")
        raise DocIndexError("Use collections list, add NAME ROOT, enable NAME or disable NAME", 2)
    if command in {"check", "repair", "upgrade", "backup", "restore"}:
        if command == "restore" and not args.root:
            raise DocIndexError("restore requires an explicit --root", 2)
        root = Path(args.root).expanduser().absolute() if args.root else resolve_root(None)
        if command in {"backup", "restore"}:
            if __package__:
                from . import index_backup
            else:
                import index_backup
            path = args.directory.expanduser().absolute()
            if command == "backup":
                return index_backup.backup(root, path)
            return index_backup.restore(root, path, apply=args.apply)
        if __package__:
            from . import index_maintenance as maintenance
        else:
            import index_maintenance as maintenance
        if command == "check":
            return maintenance.check(root)
        if command == "repair":
            return maintenance.repair(root, args.file_id, apply=args.apply)
        return maintenance.upgrade(root, apply=args.apply)
    if command == "doctor":
        root = Path(args.root).expanduser().resolve() if args.root else Path.cwd()
        if not args.root:
            root = next((p for p in (root, *root.parents) if (p / STATE_DIR_NAME).exists()), root)
        return doctor(root)
    progress = getattr(args, "progress", None)
    if progress is None:
        progress = sys.stderr.isatty() and not args.json
    if command == "init":
        root = resolve_root(args.root, initializing=True)
        if (root / STATE_DIR_NAME / DB_NAME).exists():
            with contextlib.closing(connect_db(root, read_only=True)):
                pass
        return init_index(root, progress=progress, chunk_strategy=args.chunk_strategy)
    if command == "search" and args.catalog:
        if __package__:
            from . import document_collections
        else:
            import document_collections
        root = document_collections.select(args.catalog.expanduser().absolute(), args.collection)
    else:
        root = resolve_root(args.root)
    if command == "queries":
        if __package__:
            from . import document_queries
        else:
            import document_queries
        return document_queries.inventory(root)
    if command == "registry":
        if __package__:
            from .document_registry import registry
        else:
            from document_registry import registry
        if ((args.all or args.totals_only) and args.offset) or (args.totals_only and args.group_by):
            raise DocIndexError("Use --all without offset or --totals-only without offset and grouping", 2)
        filters = SearchFilters(**{f.name: getattr(args, f.name) for f in dataclasses.fields(SearchFilters)})
        fields = [name.strip() for value in args.fields or [] for name in value.split(",")]
        limit = None if args.all else (1 if args.totals_only else (50 if args.limit is None else args.limit))
        data = registry(root, filters, fields=fields, group_by=args.group_by, sum_field=args.sum_field,
                        missing=args.missing, conflict=args.conflict, offset=args.offset, limit=limit)
        return data["totals"] if args.totals_only else data
    if command == "relation":
        if __package__:
            from .relation_decisions import decide
        else:
            from relation_decisions import decide
        return decide(root, args.left_id, args.right_id, args.status, left_hash=args.left_hash,
                      right_hash=args.right_hash, note=args.note)
    if command in {"relations", "timeline", "missing"} or (
        command == "related" and (args.file_id is None or args.inn is not None or args.organization is not None)
    ):
        if __package__:
            from . import document_relations
        else:
            import document_relations
        if command == "related":
            return document_relations.counterparty(root, file_id=args.file_id, inn=args.inn,
                organization=args.organization, offset=args.offset, limit=args.limit, threshold=args.threshold)
        return document_relations.report(root, command, args.file_id, offset=args.offset, limit=args.limit,
            include_rejected=getattr(args, "include_rejected", False), require=getattr(args, "require", None))
    if command in {"duplicates", "related", "versions", "compare"}:
        if __package__:
            from . import document_revisions as revisions
        else:
            import document_revisions as revisions
        if command == "duplicates":
            return revisions.duplicates(root, args.offset, args.limit, similar=args.similar, threshold=args.threshold)
        if command == "compare":
            return revisions.compare(root, args.left_id, args.right_id, mode=args.mode, offset=args.offset,
                                     limit=args.limit, left_hash=args.left_hash, right_hash=args.right_hash)
        find = revisions.related if command == "related" else revisions.versions
        return find(root, args.file_id, threshold=0.5 if args.threshold is None else args.threshold,
                    offset=args.offset, limit=args.limit)
    if command == "extract":
        return structured_api().extract(root, args.file_id, save=args.save, source_hash=args.source_hash)
    if command == "annotate":
        return structured_api().annotate(root, args.file_id, args.source_hash, read_json_input(args.input))
    if command in {"quality", "pdf-review"}:
        if __package__:
            from . import document_quality
        else:
            import document_quality
        if command == "pdf-review":
            return document_quality.review_pdf(root, args.file_id, args.page, source_hash=args.source_hash, ocr=args.ocr)
        filters = SearchFilters(**{field.name: getattr(args, field.name) for field in dataclasses.fields(SearchFilters)})
        return document_quality.quality(root, filters, file_id=args.file_id, pages=args.pages,
                                        issues_only=args.issues_only, offset=args.offset, limit=args.limit)
    if command == "tables":
        if __package__:
            from . import document_tables
        else:
            import document_tables
        if args.csv and (args.table_id is None or args.offset or args.limit is not None):
            raise DocIndexError("--csv requires --table-id and exports all matches without paging", 2)
        return document_tables.tables(root, args.file_id, source_hash=args.source_hash, table_id=args.table_id,
                                      offset=args.offset, limit=20 if args.limit is None else args.limit,
                                      column=args.column, contains=args.contains,
                                      writer=csv.writer(sys.stdout, lineterminator="\n") if args.csv else None)
    if command == "embedding-status":
        return embedding_status(root, file_id=args.file_id)
    if command == "scans":
        return scan_history(root, limit=args.limit, before=args.before, since=args.since)
    if command == "watch":
        if __package__:
            from .document_watch import watch
        else:
            from document_watch import watch

        def emit(event: dict[str, Any]) -> None:
            if args.json:
                print(json.dumps({"contract_version": CONTRACT_VERSION, **event}, separators=(",", ":")), flush=True)
            elif event["event"] == "update":
                print(format_human("update", event), flush=True)
            elif event["event"] == "embedding":
                print(f"Embedded: {event['embedded']}, remaining: {event['remaining']}", flush=True)

        return watch(root, interval=args.interval, settle=args.settle, embed_limit=args.embed_limit,
                     once=args.once, strict=args.strict, emit=None if args.once else emit)
    if command not in {"collect", "outline", "section", "stats"} and not args.catalog:
        with contextlib.closing(connect_db(root, read_only=True)):
            pass
    if command == "update":
        return update_index(root, verify=args.verify, progress=progress, add_formats=args.add_format, extract=args.extract)
    if command == "verify":
        return update_index(root, verify=True, progress=progress)
    if command == "errors":
        return list_errors(root, ext=args.ext, kind=args.kind, limit=args.limit, offset=args.offset)
    if command == "status":
        return status_index(root)
    if command == "cache-prune":
        return prune_cache(root, apply=args.apply)
    if command in {"outline", "section"}:
        if __package__:
            from . import document_sections
        else:
            import document_sections
        page = dict(source_hash=args.source_hash, offset=args.offset, limit=args.limit)
        if command == "outline":
            return document_sections.outline(root, args.file_id, **page)
        return document_sections.section(root, args.file_id, args.chunk_id, **page)
    if command in {"search", "list", "collect", "stats"}:
        filters = SearchFilters(**{field.name: getattr(args, field.name) for field in dataclasses.fields(SearchFilters)})
        if command in {"list", "stats"}:
            if __package__:
                from . import document_list
            else:
                import document_list
            if command == "stats":
                return document_list.document_stats(root, filters, group_by=args.group_by,
                                                    limit=args.limit, offset=args.offset, overview=args.overview)
            return document_list.list_documents(root, filters, limit=args.limit, offset=args.offset,
                                                sort=args.sort, descending=args.descending)
        find = document_collections.search if args.catalog else search_index
        result = find(
            root, args.query, args.limit, filters=filters, mode=args.mode, exact=args.exact,
            expression=args.expression, field=args.field, morphology=args.morphology, fuzzy=args.fuzzy,
            synonyms=args.synonyms, offset=args.offset, group_by_file=args.group_by_file,
            max_per_file=args.max_per_file, hide_duplicates=args.hide_duplicates, explain=args.explain,
            keyword_weight=args.keyword_weight, metadata_weight=args.metadata_weight, semantic_weight=args.semantic_weight,
            filename_weight=args.filename_weight, title_weight=args.title_weight,
        )
        if command == "collect":
            if __package__:
                from .document_collect import collect
            else:
                from document_collect import collect
            return collect(root, result, max_tokens=args.max_tokens, per_file=args.per_file)
        return result
    if command == "get":
        return get_file(root, args.file_id)
    if command == "text":
        return get_full_text(root, args.file_id)
    if command == "embed":
        return embed_index(root, args.limit, progress=progress, file_id=args.file_id, force=args.force)
    if command == "enrichment-pending":
        return enrichment_pending(root, args.limit)
    if command == "enrichment-payload":
        return enrichment_payload(root, args.file_id, args.max_tokens, args.offset_chunk)
    if command == "apply-metadata":
        return apply_metadata(root, args.file_id, args.input, args.fingerprint)
    if command == "folder-pending":
        return folder_pending(root, args.limit)
    if command == "folder-payload":
        return folder_payload(root, args.folder_id, args.max_items, args.offset)
    if command == "apply-folder-summary":
        return apply_folder_summary(root, args.folder_id, args.input, args.fingerprint)
    raise DocIndexError(f"Unknown command: {command}", 2)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    tokens = list(sys.argv[1:] if argv is None else argv)
    machine = "--json" in tokens

    def failure(message, code):
        body = json_dump(error_payload(message, code)) if machine else f"doc-index: {message}"
        print(body, file=sys.stderr)
        return code
    # Keep model loading bars out of CLI output. DocIndex owns progress on stderr.
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    try:
        args = parser.parse_args(tokens)
        machine = getattr(args, "json", False) or getattr(args, "export", None) == "json"
        if args.catalog and args.command not in {"collections", "search", "mcp"}:
            parser.error("--catalog supports collections, search and mcp")
        if getattr(args, "collection", None) and not args.catalog:
            parser.error("--collection requires --catalog")
        if args.catalog and getattr(args, "save_query", None) is not None:
            parser.error("Saved queries require a single archive")
        if args.command == "mcp":
            if not args.root and not args.catalog:
                parser.error("mcp requires an explicit --root or --catalog before the command")
            if __package__:
                from .mcp_server import serve
            else:
                from mcp_server import serve
            return serve(args.root, allow_update=args.allow_update, catalog=args.catalog, names=args.collection)
        if args.command == "query" or getattr(args, "save_query", None) is not None:
            if __package__:
                from . import document_queries
            else:
                import document_queries
            root = resolve_root(args.root)
            if args.command == "query":
                args = document_queries.replay(root, args, parser)
        if getattr(args, "output", None) is not None and not args.export:
            raise DocIndexError("--output requires --export", 2)
        if getattr(args, "export", None) and (args.json or getattr(args, "save", False)):
            raise DocIndexError("Use --export separately from --json and --save", 2)
        payload = run(args)
        if machine:
            payload = {"contract_version": CONTRACT_VERSION, **payload}
        if getattr(args, "save_query", None) is not None:
            document_queries.save(root, args)
        if getattr(args, "export", None):
            if __package__:
                from . import document_export
            else:
                import document_export
            document_export.export(payload, args.export, args.output)
            if payload.get("next_offset") is not None:
                print(f"More results available at --offset {payload['next_offset']}", file=sys.stderr)
            return 0
        if args.command == "tables" and args.csv:
            return 0
        if args.command == "watch" and not args.once and payload["status"] != "interrupted":
            return 0 if payload["status"] == "success" else 1
        if args.command == "watch" and payload["status"] == "interrupted":
            if not args.json:
                print(f"Stopped after {payload['updates']} updates.")
            elif args.once:
                print(json.dumps(payload))
            return 130
        if args.command == "collect":
            print(json_dump(payload) if sys.stdout.encoding in ("utf-8", "utf8") else
                  json.dumps(payload, ensure_ascii=True, separators=(",", ":")))
        elif args.json:
            # Escapes keep JSON portable on Windows pipes using legacy code pages.
            ascii_only = getattr(sys.stdout, "encoding", None) not in ("utf-8", "utf8")
            print(json.dumps(payload, ensure_ascii=ascii_only, indent=2, default=str))
        else:
            print(format_human(args.command, payload))
        if getattr(args, "strict", False) and payload.get("status") != "success":
            return 1
        if args.command == "check" and not payload["ok"]:
            return 3
        if args.command == "upgrade" and payload["status"] == "blocked":
            return 3
        if args.command == "doctor" and payload["status"] == "error":
            return 1
        if args.command == "cache-prune" and payload.get("errors"):
            return 1
        return 0
    except DocIndexError as exc:
        return failure(str(exc), exc.exit_code)
    except argparse.ArgumentTypeError as exc:
        return failure(str(exc), 2)
    except sqlite3.DatabaseError as exc:
        return failure(f"Cannot access index: {exc}", 3)
    except KeyboardInterrupt:
        return failure("interrupted", 130)
    except Exception as exc:
        if not machine and os.environ.get("DOC_INDEX_DEBUG") == "1":
            traceback.print_exc()
        return failure(f"unexpected failure: {exc}", 1)


if __name__ == "__main__":
    if not __package__:
        sys.modules.setdefault("doc_index", sys.modules[__name__])
    raise SystemExit(main())
