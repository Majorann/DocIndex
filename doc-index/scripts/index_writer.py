from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import sqlite3
import sys
from pathlib import Path, PurePosixPath
from typing import Any, Sequence

if __package__:
    from .index_cache import matching_cache_path, verified_cache, write_cache
    from .index_chunks import document_type, make_chunks, summarize
    from .index_config import (
        CONFIG_NAME,
        DEFAULT_CONFIG,
        STATE_DIR_NAME,
        Candidate,
        DocIndexError,
        ParserError,
        Progress,
        UnsupportedParser,
        atomic_write_text,
        compatible_legacy,
        json_dump,
        load_config,
        pipeline_fingerprint,
        storage_keys,
        utc_now,
    )
    from .index_database import connect_db, create_database, index_lock
    from .index_folders import FolderUpdates, delete_file_chunks, insert_file_chunks
    from .index_parsers import check_source_size
    from .index_parsing import ParseCache, parse_stable_document
    from .index_scanner import file_system_id, hash_stable_file, scan_tree
    from .index_search import extension_key
else:
    from index_cache import matching_cache_path, verified_cache, write_cache
    from index_chunks import document_type, make_chunks, summarize
    from index_config import (
        CONFIG_NAME,
        DEFAULT_CONFIG,
        STATE_DIR_NAME,
        Candidate,
        DocIndexError,
        ParserError,
        Progress,
        UnsupportedParser,
        atomic_write_text,
        compatible_legacy,
        json_dump,
        load_config,
        pipeline_fingerprint,
        storage_keys,
        utc_now,
    )
    from index_database import connect_db, create_database, index_lock
    from index_folders import FolderUpdates, delete_file_chunks, insert_file_chunks
    from index_parsers import check_source_size
    from index_parsing import ParseCache, parse_stable_document
    from index_scanner import file_system_id, hash_stable_file, scan_tree
    from index_search import extension_key


def _legacy_markdown(state, row):
    try:
        path = matching_cache_path(state, row)
        if path is None:
            return None
        with verified_cache(path) as stream:
            return stream.read().decode("utf-8")
    except (OSError, UnicodeError, DocIndexError):
        return None


def _reuse_revision(connection, state, row, fingerprint, markdown):
    """Keep the original chunk IDs, metadata and embeddings on a compatible refresh."""
    relative = write_cache(state, row["id"], row["source_hash"], fingerprint, markdown)
    connection.execute(
        """UPDATE files SET pipeline_fingerprint=?, full_text_pipeline_fingerprint=?,
           full_text_source_hash=source_hash, full_text_path=?,
           error_message=NULL WHERE id=?""",
        (fingerprint, fingerprint, relative, row["id"]),
    )


def _same_chunks(connection, file_id, chunks):
    rows = connection.execute(
        """SELECT chunk_index, section_title, text, source_locator_json
           FROM chunks WHERE file_id=? ORDER BY chunk_index""", (file_id,)
    )
    for chunk in chunks:
        row = rows.fetchone()
        if row is None or tuple(row) != (chunk.index, chunk.section_title, chunk.text, json_dump(chunk.locator)):
            return False
    return rows.fetchone() is None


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
    scan_errors: list[str] | None = None,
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

    prepared = None
    preparation_error = None
    if existing is not None and source_hash is not None:
        same_content = existing["source_hash"] == source_hash
        same_pipeline = existing["pipeline_fingerprint"] == fingerprint
        if (same_content and not same_pipeline and state_dir is not None
                and existing["relative_path"] == candidate.relative_path
                and existing["lifecycle_status"] == "active"
                and existing["parse_status"] in {"success", "empty"}
                and existing["full_text_status"] != "failed"):
            markdown = None
            if compatible_legacy(config, candidate.extension, existing["pipeline_fingerprint"]):
                markdown = _legacy_markdown(state_dir, existing)
            if markdown is None:
                try:
                    parsed, digest, stat = parse_stable_document(
                        candidate.path, candidate.extension, config, source_hash=source_hash,
                        source_stat=stable_stat, cache=cache,
                    )
                    chunks = make_chunks(parsed, config, extension=candidate.extension)
                except Exception as exc:
                    preparation_error = exc
                else:
                    prepared = parsed, digest, stat, chunks
                    if digest == source_hash and _same_chunks(connection, existing["id"], chunks):
                        markdown = parsed.markdown
                        stable_stat = stat
            if markdown is not None:
                try:
                    _reuse_revision(connection, state_dir, existing, fingerprint, markdown)
                except (OSError, DocIndexError) as exc:
                    # Leave the old revision intact so the next update can retry.
                    counters["cache_failed"] += 1
                    if scan_errors is not None:
                        scan_errors.append(f"{candidate.relative_path}: {exc}")
                    connection.execute("UPDATE files SET last_seen_scan_id=? WHERE id=?", (scan_id, existing["id"]))
                    return int(existing["id"])
                same_pipeline = True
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
        if preparation_error is not None:
            raise preparation_error
        if prepared is None:
            parsed, source_hash, stable_stat = parse_stable_document(
                candidate.path, candidate.extension, config,
                source_hash=source_hash, source_stat=stable_stat, cache=cache,
            )
            chunks = make_chunks(parsed, config, extension=candidate.extension)
        else:
            parsed, source_hash, stable_stat, chunks = prepared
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
    return sum(count for ext, digest, count in rows if digest != pipeline_fingerprint(config, ext)
               and not compatible_legacy(config, ext, digest))


def structured_api():
    if __package__:
        from . import structured_metadata
    else:
        import structured_metadata
    return structured_metadata


def update_index(root: Path, *, verify: bool = False, progress: bool = False,
                 add_formats: Sequence[str] = (), extract: bool = False) -> dict[str, Any]:
    if __package__:
        from . import relation_index
    else:
        import relation_index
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
        relation_index.install(connection)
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
                        scan_errors=scan_errors,
                    )
                    if (verify and existing is not None and counters["changed"] == changed_before
                            and existing["full_text_path"]):
                        try:
                            current = existing
                            if existing["pipeline_fingerprint"] != fingerprints[candidate.extension]:
                                current = connection.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
                            path = matching_cache_path(state_dir, current)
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
                counters["relation_files_refreshed"] = relation_index.refresh(connection)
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
