"""Read-only, paginated document inventory with the same filters as search."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

if __package__:
    from . import doc_index as core
else:
    import doc_index as core


_SORT_COLUMNS = {
    "name": "fold(f.filename)",
    "size": "f.size",
    "modified": "f.modified_ns",
    "pages": "f.page_count",
}
GROUPS = {
    "extension": "f.extension", "document_type": "f.document_type",
    "parse_status": "f.parse_status", "enrichment_status": "f.enrichment_status",
    "embedding_status": "f.embedding_status",
    "folder": "(SELECT relative_path FROM folders WHERE id=f.folder_id)",
    "category": "effective_category(f.metadata_json, f.source_hash, f.relative_path)",
    "year": "strftime('%Y', f.modified_ns / 1000000000.0, 'unixepoch')",
}


def register_parser(subparsers, add_filters) -> argparse.ArgumentParser:
    stats = subparsers.add_parser("stats", help="summarize active documents matching filters")
    add_filters(stats)
    stats.add_argument("--group-by", choices=tuple(GROUPS), default="extension")
    stats.add_argument("--limit", type=int, default=50)
    stats.add_argument("--offset", type=int, default=0)
    stats.add_argument("--overview", action="store_true", help="include archive coverage, storage and scan statistics")
    core.add_json_flag(stats)
    parser = subparsers.add_parser("list", help="list active documents without a text query")
    add_filters(parser)
    parser.add_argument("--sort", choices=tuple(_SORT_COLUMNS), default="name")
    parser.add_argument("--descending", "--desc", action="store_true", help="reverse the primary sort order")
    parser.add_argument("--limit", type=int, default=50, help="page size (1..500)")
    parser.add_argument("--offset", type=int, default=0, help="number of matching documents to skip")
    core.add_json_flag(parser)
    return parser


def _checked_stat(path: Path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise OSError("Statistics do not follow links or reparse points")
    return info


def _check_index_path(root: Path) -> None:
    db_path = root.absolute() / core.STATE_DIR_NAME / core.DB_NAME
    try:
        for path in (*reversed(db_path.parents), db_path):
            _checked_stat(path)
        for suffix in ("-wal", "-shm", "-journal"):
            try:
                _checked_stat(db_path.with_name(db_path.name + suffix))
            except FileNotFoundError:
                pass
    except OSError as exc:
        raise core.DocIndexError(f"Cannot safely read DocIndex database: {db_path}", 3) from exc


def _cache_size(root: Path) -> dict[str, Any]:
    cache = root / core.STATE_DIR_NAME / "parsed"
    try:
        _checked_stat(cache)
    except FileNotFoundError:
        return {"bytes": 0, "files": 0, "complete": True}
    except OSError:
        return {"bytes": None, "files": None, "complete": False}

    size = files = 0
    complete = True
    pending = [cache]
    while pending:
        directory = pending.pop()
        try:
            _checked_stat(Path(directory))
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        info = _checked_stat(Path(entry.path))
                    except OSError:
                        complete = False
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(entry.path)
                    elif stat.S_ISREG(info.st_mode):
                        size += info.st_size
                        files += 1
        except OSError:
            complete = False
    return {"bytes": size, "files": files, "complete": complete}


def _metadata_view(raw, source_hash, relative_path):
    return core.effective_metadata(json.loads(raw), source_hash, relative_path)


def _archive_overview(db, source, params) -> dict[str, Any]:
    def has_metadata(raw, source_hash, relative_path):
        view = _metadata_view(raw, source_hash, relative_path)
        return any(view[name] for name in ("fields", "category", "tags"))

    db.create_function("has_metadata", 3, has_metadata, deterministic=True)
    coverage = dict(db.execute(
        f"""SELECT COUNT(*) AS files, COUNT(NULLIF(f.source_hash, '')) AS with_source_hash,
                   COUNT(CASE WHEN f.embedding_status='success' THEN 1 END) AS embedding_success,
                   COUNT(CASE WHEN f.enrichment_status='success' THEN 1 END) AS enrichment_success,
                   COUNT(CASE WHEN has_metadata(f.metadata_json, f.source_hash, f.relative_path)
                         THEN 1 END) AS with_effective_metadata,
                   COUNT(CASE WHEN EXISTS (
                       SELECT 1 FROM chunks c WHERE c.file_id=f.id
                         AND json_extract(c.source_locator_json, '$.method')='ocr'
                   ) THEN 1 END) AS with_recorded_ocr
            {source}""", params,
    ).fetchone())
    coverage["ocr_measurement"] = "explicit_chunk_markers_only"
    duplicates = dict(db.execute(
        f"""SELECT COUNT(*) AS groups, COALESCE(SUM(copies), 0) AS files,
                   COALESCE(SUM(copies - 1), 0) AS extra_copies
            FROM (SELECT COUNT(*) AS copies {source}
                  AND NULLIF(f.source_hash, '') IS NOT NULL GROUP BY f.source_hash HAVING COUNT(*) > 1)""",
        params,
    ).fetchone())
    scans = [dict(row) for row in db.execute(
        """WITH measured AS (
               SELECT mode, status,
                      ROUND((julianday(finished_at) - julianday(started_at)) * 86400, 3) AS seconds
               FROM scan_runs
           )
           SELECT mode, status, COUNT(*) AS runs,
                  COUNT(CASE WHEN seconds >= 0 THEN 1 END) AS timed_runs,
                  MIN(CASE WHEN seconds >= 0 THEN seconds END) AS min_seconds,
                  ROUND(AVG(CASE WHEN seconds >= 0 THEN seconds END), 3) AS mean_seconds,
                  MAX(CASE WHEN seconds >= 0 THEN seconds END) AS max_seconds
           FROM measured GROUP BY mode, status ORDER BY mode, status"""
    )]
    page_count = db.execute("PRAGMA page_count").fetchone()[0]
    page_size = db.execute("PRAGMA page_size").fetchone()[0]
    return {"document_scope": "matching_active_files", "storage_and_scan_scope": "archive",
            "coverage": coverage, "duplicates": duplicates, "scan_performance": scans,
            "index_bytes": page_count * page_size}


def document_stats(root: Path, filters: core.SearchFilters, *, group_by: str = "extension",
                   limit: int = 50, offset: int = 0, overview: bool = False) -> dict[str, Any]:
    if group_by not in GROUPS or not 1 <= limit <= 500 or not 0 <= offset <= sys.maxsize:
        raise core.DocIndexError("Expected a valid grouping, limit 1..500 and non-negative offset", 2)
    metrics = """COUNT(*) AS files, COALESCE(SUM(f.size), 0) AS bytes,
                 COUNT(f.page_count) AS files_with_page_count, SUM(f.page_count) AS known_pages,
                 COUNT(CASE WHEN f.parse_status='success' THEN 1 END) AS parsed"""
    _check_index_path(root)
    with contextlib.closing(core.connect_db(root, read_only=True)) as db:
        db.execute("BEGIN")
        where, params = filters.sql(db)
        source = f"FROM files f WHERE f.lifecycle_status='active' {where}"
        totals = dict(db.execute(f"SELECT {metrics} {source}", params).fetchone())
        if group_by == "category":
            db.create_function("effective_category", 3, lambda *args: _metadata_view(*args)["category"],
                               deterministic=True)
        rows = db.execute(
            f"""SELECT {GROUPS[group_by]} AS value, {metrics} {source}
                GROUP BY 1 ORDER BY files DESC, value LIMIT ? OFFSET ?""",
            (*params, limit + 1, offset),
        ).fetchall()
        archive = _archive_overview(db, source, params) if overview else None
    result = {"group_by": group_by, "totals": totals, "groups": [dict(row) for row in rows[:limit]],
              "offset": offset, "next_offset": offset + limit if len(rows) > limit else None}
    if archive is not None:
        archive["cache"] = _cache_size(root)
        result["overview"] = archive
    return result


def list_documents(root: Path, filters: core.SearchFilters, *, limit: int = 50, offset: int = 0,
                   sort: str = "name", descending: bool = False) -> dict[str, Any]:
    if not 1 <= limit <= 500 or not 0 <= offset <= sys.maxsize:
        raise core.DocIndexError("Expected limit 1..500 and non-negative offset", 2)
    if sort not in _SORT_COLUMNS:
        raise core.DocIndexError("Expected sort by name, size, modified or pages", 2)
    direction = "DESC" if descending else "ASC"
    with contextlib.closing(core.connect_db(root, read_only=True)) as db:
        db.execute("BEGIN")
        filter_sql, params = filters.sql(db)
        source = f"FROM files f WHERE f.lifecycle_status='active' {filter_sql}"
        total = db.execute(f"SELECT COUNT(*) {source}", params).fetchone()[0]
        rows = db.execute(
            f"""SELECT f.id AS file_id, f.filename, f.relative_path, f.extension, f.size,
                       f.modified_ns, f.document_type, f.page_count, f.sheet_count,
                       f.parse_status, f.enrichment_status, f.embedding_status
                {source}
                ORDER BY {_SORT_COLUMNS[sort]} {direction} NULLS LAST, f.relative_path, f.id
                LIMIT ? OFFSET ?""",
            (*params, limit, offset),
        )
        results = [dict(row) for row in rows]
    end = offset + len(results)
    return {"results": results, "total": total, "offset": offset, "next_offset": end if end < total else None}


def document_map(root: Path, *, folder=".", offset=0, limit=10):
    """Summarize direct files and immediate subtrees without reading document bodies."""
    if __package__:
        from . import relation_index
    else:
        import relation_index
    if not 0 <= offset < 2**31 or not 1 <= limit <= 50:
        raise core.DocIndexError("Expected map offset >= 0 and limit 1..50", 2)
    folder = folder.replace("\\", "/").rstrip("/")
    if not folder or (folder != "." and any(p in {"", ".", ".."} for p in folder.split("/"))):
        raise core.DocIndexError("Use a relative folder from the archive map", 2)
    prefix = "" if folder == "." else folder + "/"
    groups = {}
    files = unreadable = classified = 0
    with contextlib.closing(core.connect_db(root, read_only=True)) as db:
        db.execute("BEGIN")
        indexed = relation_index.available(db)
        join = "LEFT JOIN document_mentions m ON m.file_id=f.id" if indexed else ""
        kind = "m.kind" if indexed else "NULL"
        rows = db.execute(f"""
            WITH entries AS (
                SELECT substr(f.relative_path,?) AS path, f.id, f.extension, {kind} AS kind,
                       f.parse_status IN ('success','empty') AS readable
                FROM files f {join}
                WHERE f.lifecycle_status='active' AND substr(f.relative_path,1,?)=?
            )
            SELECT CASE WHEN instr(path,'/') THEN substr(path,1,instr(path,'/')-1) ELSE '' END AS branch,
                   extension, kind, readable, COUNT(*) AS n, MIN(id) AS sample
            FROM entries GROUP BY 1,2,3,4 ORDER BY branch, extension, kind
            """, (len(prefix) + 1, len(prefix), prefix))
        for row in rows:
            name = prefix + row["branch"] if row["branch"] else folder
            item = groups.setdefault(name, dict(folder=name, direct=not row["branch"], files=0,
                                                unreadable=0, kinds={}, extensions={}, sample_file_id=None))
            n = row["n"]
            files += n
            item["files"] += n
            ext = row["extension"]
            item["extensions"][ext] = item["extensions"].get(ext, 0) + n
            if row["readable"]:
                if item["sample_file_id"] is None:
                    item["sample_file_id"] = row["sample"]
                if row["kind"]:
                    classified += n
                    key = row["kind"]
                    item["kinds"][key] = item["kinds"].get(key, 0) + n
            else:
                unreadable += n
                item["unreadable"] += n
    ordered = sorted(groups.values(), key=lambda item: (-item["files"], item["folder"]))
    end = offset + limit
    return dict(folder=folder, files=files, unreadable=unreadable, indexed_kinds=classified,
                kinds_available=indexed and classified == files - unreadable,
                results=ordered[offset:end], total=len(groups), offset=offset,
                next_offset=end if end < len(groups) else None)
