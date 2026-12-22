from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

if __package__:
    from .index_config import (
        CONFIG_NAME,
        DB_NAME,
        DEFAULT_CONFIG,
        EXTRA_TYPES,
        SCHEMA_VERSION,
        STATE_DIR_NAME,
        DocIndexError,
        embedding_fingerprint,
        load_config,
        package_version,
        pipeline_fingerprint,
    )
    from .index_database import connect_db
    from .index_embeddings import embedding_cache_folder, embedding_coverage
    from .index_parsers import resolve_model_path
    from .index_search import extension_key
    from .index_writer import stale_file_count
else:
    from index_config import (
        CONFIG_NAME,
        DB_NAME,
        DEFAULT_CONFIG,
        EXTRA_TYPES,
        SCHEMA_VERSION,
        STATE_DIR_NAME,
        DocIndexError,
        embedding_fingerprint,
        load_config,
        package_version,
        pipeline_fingerprint,
    )
    from index_database import connect_db
    from index_embeddings import embedding_cache_folder, embedding_coverage
    from index_parsers import resolve_model_path
    from index_search import extension_key
    from index_writer import stale_file_count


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
