from __future__ import annotations

import argparse
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

if __package__:
    from .index_config import VERSION, CommandParser
    from .index_search import amount_value, parse_day
else:
    from index_config import VERSION, CommandParser
    from index_search import amount_value, parse_day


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
    mcp_parser.add_argument("--profile", choices=("full", "lite"), default="full", help="select the exposed MCP tools")

    overview = subparsers.add_parser("map", help="browse a compact archive map one folder at a time")
    overview.add_argument("--folder", default=".", help="archive-relative folder")
    overview.add_argument("--limit", type=int, default=10)
    overview.add_argument("--offset", type=int, default=0)
    add_json_flag(overview)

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
        ("graph", "show typed document edges and indexed evidence"),
        ("timeline", "order linked documents by document date"),
        ("missing", "check references and required document counts"),
        ("duplicates", "list exact copies or similar text groups"),
        ("related", "find similar documents by indexed text"),
        ("versions", "list possible versions in modification order"),
        ("compare", "compare verified documents by lines, sections or fields"),
        ("impact", "find changed values in documents linked to the earlier revision"),
    ):
        cmd = subparsers.add_parser(action, help=description)
        cmd.add_argument("--offset", type=int, default=0, help="number of records to skip")
        cmd.add_argument("--limit", type=int, default=10, help="page size (1..50)")
        add_json_flag(cmd)
        if action in {"relations", "graph", "timeline", "missing"}:
            cmd.add_argument("file_id", type=int)
            if action in {"relations", "graph"}:
                cmd.add_argument("--include-rejected", action="store_true")
            if action == "graph":
                cmd.add_argument("--depth", type=int, choices=range(1, 6), default=2)
            if action == "missing":
                cmd.add_argument("--strict", action="store_true", help="exclude ambiguous or conflicting links and fail on gaps or incomplete coverage")
                cmd.add_argument("--require", action="append", help="required KIND or KIND:COUNT (repeatable)")
        elif action in {"compare", "impact"}:
            cmd.add_argument("left_id", type=int)
            cmd.add_argument("right_id", type=int)
            if action == "compare":
                cmd.add_argument("--mode", choices=("lines", "sections", "fields"), default="lines")
            else:
                cmd.add_argument("--depth", type=int, choices=(1, 2), default=2)
                cmd.add_argument("--before", help="literal old clause, paired with --after")
                cmd.add_argument("--after", help="literal replacement clause")
                cmd.add_argument("--change-offset", type=int, default=0, help="skip changed values")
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
            reader.add_argument("--chunk-revision", help="pin the indexed chunk returned by search")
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
