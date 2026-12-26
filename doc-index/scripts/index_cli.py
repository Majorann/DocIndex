from __future__ import annotations

import argparse
import contextlib
import csv
import dataclasses
import json
import os
import sqlite3
import sys
import traceback
from pathlib import Path
from typing import Any, Sequence

if __package__:
    from .index_arguments import build_parser, format_human
    from .index_cache import get_full_text, prune_cache
    from .index_config import (
        CONTRACT_VERSION,
        DB_NAME,
        STATE_DIR_NAME,
        DocIndexError,
        error_payload,
        json_dump,
        resolve_root,
    )
    from .index_database import connect_db
    from .index_embeddings import embed_index, embedding_status
    from .index_metadata import (
        apply_folder_summary,
        apply_metadata,
        enrichment_payload,
        enrichment_pending,
        folder_payload,
        folder_pending,
        get_file,
        read_json_input,
    )
    from .index_search import SearchFilters, search_index
    from .index_status import doctor, list_errors, scan_history, status_index
    from .index_writer import init_index, structured_api, update_index
else:
    from index_arguments import build_parser, format_human
    from index_cache import get_full_text, prune_cache
    from index_config import (
        CONTRACT_VERSION,
        DB_NAME,
        STATE_DIR_NAME,
        DocIndexError,
        error_payload,
        json_dump,
        resolve_root,
    )
    from index_database import connect_db
    from index_embeddings import embed_index, embedding_status
    from index_metadata import (
        apply_folder_summary,
        apply_metadata,
        enrichment_payload,
        enrichment_pending,
        folder_payload,
        folder_pending,
        get_file,
        read_json_input,
    )
    from index_search import SearchFilters, search_index
    from index_status import doctor, list_errors, scan_history, status_index
    from index_writer import init_index, structured_api, update_index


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
    if command == "map":
        if __package__:
            from .document_list import document_map
        else:
            from document_list import document_map
        return document_map(root, folder=args.folder, offset=args.offset, limit=args.limit)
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
    if command in {"relations", "graph", "timeline", "missing"} or (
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
            include_rejected=getattr(args, "include_rejected", False), require=getattr(args, "require", None),
            depth=getattr(args, "depth", 2), strict=getattr(args, "strict", False))
    if command == "impact":
        if __package__:
            from .document_impact import impact
        else:
            from document_impact import impact
        return impact(root, args.left_id, args.right_id, left_hash=args.left_hash, right_hash=args.right_hash,
                      depth=args.depth, before=args.before, after=args.after, change_offset=args.change_offset,
                      offset=args.offset, limit=args.limit)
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
        return document_sections.section(root, args.file_id, args.chunk_id, chunk_revision=args.chunk_revision, **page)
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
            return serve(args.root, allow_update=args.allow_update, catalog=args.catalog, names=args.collection,
                         profile=args.profile)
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
            if args.command == "missing" and args.strict and payload["status"] != "success":
                return 1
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
