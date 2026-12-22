"""Read tables from revision-matched indexed Markdown."""
from __future__ import annotations

import contextlib
import json
import re
from pathlib import Path

if __package__:
    from . import doc_index as core
else:
    import doc_index as core


TABLE_LIMIT = 100
PAGE_BYTES = 1_000_000
MAX_COLUMNS = 16_384
MAX_OFFSET = 2**31 - 1
WORKBOOKS = {".xlsx", ".xls"}
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
HEADING = re.compile(r"^ {0,3}#{1,6}(?:[ \t]|$)")
DIVIDER = re.compile(r":?-+:?")
MARKDOWN_CELL = re.compile(r"\\\||\\\\|\|")
PDF_PAGE = re.compile(r"<!-- source_page: ([1-9][0-9]{0,8}) -->")


def _cells(line: str, generated: bool) -> list[str] | None:
    if generated:
        if not (line.startswith("| ") and line.endswith(" |")):
            return None
        parts = line[2:-2].split(" | ", MAX_COLUMNS)
        if len(parts) > MAX_COLUMNS:
            raise core.DocIndexError("Indexed table exceeds the column limit.", 2)
        return [part.replace(r"\|", "|") for part in parts]
    if line.startswith(("    ", "\t")) or line.lstrip().startswith(">") or HEADING.match(line):
        return None
    line = line.strip()
    start = 0
    parts = []
    for token in MARKDOWN_CELL.finditer(line):
        if token.group() != "|":
            continue
        if token.start() or start:
            parts.append(line[start:token.start()].strip().replace(r"\|", "|"))
        start = token.end()
        if len(parts) > MAX_COLUMNS:
            raise core.DocIndexError("Indexed table exceeds the column limit.", 2)
    if not start:
        return None
    if start < len(line):
        parts.append(line[start:].strip().replace(r"\|", "|"))
    if len(parts) > MAX_COLUMNS:
        raise core.DocIndexError("Indexed table exceeds the column limit.", 2)
    return parts or None


def _events(handle, extension: str, locators: dict, byte_limit: int):
    pdf = extension == ".pdf"
    generated = not pdf and extension != ".md"
    previous = None
    width = 0
    sheet = None
    page = None
    active_headers = None
    continuation = None
    fence = None
    size = 0
    for number, line in enumerate(iter(lambda: handle.readline(byte_limit + 1), b""), 1):
        size += len(line)
        if size > byte_limit:
            raise core.DocIndexError("Indexed text exceeds max_text_bytes.", 2)
        line = line.decode("utf-8").rstrip("\r\n")
        if extension in WORKBOOKS and line.startswith("## Sheet: "):
            sheet = line.removeprefix("## Sheet: ")
        if not generated:
            marker = FENCE.match(line)
            if fence:
                if marker and marker[1].startswith(fence) and not marker[2].strip():
                    fence = None
                continue
            if marker:
                fence = marker[1]
                previous = None
                width = 0
                active_headers = continuation = None
                continue
        if pdf:
            page_marker = PDF_PAGE.fullmatch(line)
            if page_marker:
                new_page = int(page_marker[1])
                continuation = active_headers if page is not None and new_page == page + 1 else None
                page = new_page
                active_headers = previous = None
                width = 0
                continue
            if page is None:
                continue
        cells = _cells(line, generated)
        if not cells:
            if line.strip():
                active_headers = continuation = None
            elif previous is not None and not width:
                continuation = None
            previous = None
            width = 0
            continue
        if width:
            locator = {"kind": "pdf_page", "page": page, "line": number} if pdf else None
            yield False, number, (cells[:width] + [""] * max(0, width - len(cells))), locator
            continue
        if previous is not None and len(previous) == len(cells) and all(DIVIDER.fullmatch(cell) for cell in cells):
            width = len(cells)
            if extension in WORKBOOKS:
                locator = locators.get(sheet, {"kind": extension[1:] + "_range", "sheet": sheet})
            elif extension == ".csv":
                locator = locators.get(None, {"kind": "csv_rows", "row_start": 1})
            elif pdf:
                locator = {"kind": "pdf_page", "page": page, "page_end": page,
                           "line_start": number - 1, "line_end": number}
            else:
                locator = {"kind": "text_lines", "line_start": number - 1, "line_end": number}
            active_headers = previous
            if previous != continuation:
                yield True, number - 1, previous, locator
            continuation = None
        elif previous is not None:
            active_headers = continuation = None
        else:
            active_headers = None
        previous = cells


def _sheet_rows(locator: dict, width: int):
    column = ""
    while width:
        width, remainder = divmod(width - 1, 26)
        column = chr(ord("A") + remainder) + column
    for first, last in locator.get("row_runs", []):
        for row in range(first, last + 1):
            yield {"kind": locator["kind"], "sheet": locator["sheet"],
                   "row": row, "range": f"A{row}:{column}{row}"}


def _csv_cell(value: str) -> str:
    stripped = value.lstrip()
    if stripped.startswith(("=", "+", "-", "@")) and not re.fullmatch(r"[+-]\d+(?:[.,]\d+)?", stripped):
        return "'" + value
    return value


def _read_events(events, table_id, offset, limit, column, contains, writer=None):
    descriptors = []
    selected = None
    rows = []
    row_locators = []
    matching = 0
    total = 0
    size = 0
    page_full = False
    current = None
    sheet_rows = iter(())
    for header, line, cells, locator in events:
        if header:
            if selected is not None:
                break
            total += 1
            current = None
            if total == table_id or (table_id is None and offset < total <= offset + limit):
                current = {"table_id": total, "column_count": len(cells), "row_count": 0,
                           "source_locator": {key: value for key, value in locator.items() if key != "row_runs"}}
                if table_id is None:
                    descriptors.append(current)
                else:
                    if column is not None and column > len(cells):
                        raise core.DocIndexError("Column is outside the selected table.", 2)
                    selected = current
                    current["headers"] = cells
                    if writer is not None:
                        writer.writerow(map(_csv_cell, cells))
                        continue
                    sheet_rows = _sheet_rows(locator, len(cells))
                    header_locator = next(sheet_rows, None)
                    if header_locator is not None:
                        current["header_locator"] = header_locator
                    size = len(json.dumps(cells, ensure_ascii=False).encode("utf-8"))
                    if size > PAGE_BYTES:
                        raise core.DocIndexError("Indexed table headers exceed the response budget.", 2)
            continue
        if current is None:
            continue
        current["row_count"] += 1
        locator_kind = current["source_locator"]["kind"]
        row_locator = next(sheet_rows, None)
        if locator_kind == "text_lines":
            current["source_locator"]["line_end"] = line
        elif locator_kind == "pdf_page":
            current["source_locator"].update(page_end=locator["page"], line_end=line)
        if selected is None or (
            contains is not None and contains not in cells[column - 1].casefold()
        ):
            continue
        if writer is not None:
            writer.writerow(map(_csv_cell, cells))
        elif offset <= matching < offset + limit and not page_full:
            row_size = len(json.dumps(cells, ensure_ascii=False).encode("utf-8")) + 96
            if size + row_size <= PAGE_BYTES:
                rows.append(cells)
                size += row_size
                if locator_kind == "csv_rows":
                    row_locators.append({"kind": locator_kind, "row": current["row_count"] + 1})
                elif locator_kind == "text_lines":
                    row_locators.append({"kind": locator_kind, "line": line})
                elif locator_kind == "pdf_page":
                    row_locators.append(locator)
                elif row_locator is not None:
                    row_locators.append(row_locator)
            elif not rows:
                raise core.DocIndexError("Indexed table row exceeds the response budget.", 2)
            else:
                page_full = True
        matching += 1
    if table_id is None:
        end = offset + len(descriptors)
        return {"tables": descriptors, "total": total, "next_offset": end if end < total else None}
    if selected is None:
        raise core.DocIndexError("Indexed table not found.", 4)
    end = matching if writer is not None else offset + len(rows)
    return {**selected, "rows": rows, "row_locators": row_locators, "total": matching,
            "next_offset": end if end < matching else None}


def tables(root: Path, file_id: int, *, source_hash: str | None = None,
           table_id: int | None = None, offset: int = 0, limit: int = 20,
           column: int | None = None, contains: str | None = None, writer=None) -> dict:
    if type(offset) is not int or type(limit) is not int or not (
        0 <= offset <= MAX_OFFSET and 1 <= limit <= TABLE_LIMIT
    ):
        raise core.DocIndexError(f"Expected offset 0..{MAX_OFFSET} and limit 1..{TABLE_LIMIT}.", 2)
    if table_id is not None and (type(table_id) is not int or not 1 <= table_id <= MAX_OFFSET):
        raise core.DocIndexError("Expected a positive table ID.", 2)
    if (column is None) != (contains is None) or (column is not None and (
        type(column) is not int or not 1 <= column <= MAX_COLUMNS or table_id is None
        or not isinstance(contains, str) or not 1 <= len(contains) <= 1024
    )):
        raise core.DocIndexError("Search requires a table ID, a positive column, and 1..1024 characters.", 2)
    config = core.load_config(root)
    with contextlib.closing(core.connect_db(root, read_only=True)) as db:
        db.execute("BEGIN")
        file = db.execute(
            "SELECT * FROM files WHERE id=? AND lifecycle_status='active'", (file_id,)
        ).fetchone()
        if file is None:
            raise core.DocIndexError("Active file not found. Search again.", 4)
        if source_hash is not None and source_hash != file["source_hash"]:
            raise core.DocIndexError("The indexed revision changed. Search again.", 3)
        if file["parse_status"] not in {"success", "empty"}:
            raise core.DocIndexError("No readable content. Check document_errors.", 4)
        core.checked_source(root, file, config)
        extension = file["extension"]
        if extension not in {".csv", ".md", ".pdf", *WORKBOOKS}:
            raise core.DocIndexError("Tables are supported for CSV, XLSX, XLS, Markdown, and page-marked PDF.", 2)
        cache = core.matching_cache_path(root / core.STATE_DIR_NAME, file)
        if cache is None:
            raise core.DocIndexError("Matching indexed Markdown is unavailable.", 4)
        locators = {}
        if extension == ".csv" or extension in WORKBOOKS:
            for record in db.execute(
                "SELECT DISTINCT source_locator_json FROM chunks WHERE file_id=?", (file_id,)
            ):
                locator = json.loads(record[0])
                if locator.get("kind") in {"csv_rows", "xlsx_range", "xls_range"}:
                    locators[locator.get("sheet")] = locator
        try:
            with core.verified_cache(cache) as handle:
                result = _read_events(
                    _events(handle, extension, locators, int(config["max_text_bytes"])),
                    table_id, offset, limit, column, contains.casefold() if contains is not None else None, writer,
                )
        except (OSError, UnicodeError) as exc:
            raise core.DocIndexError("Matching indexed Markdown is unreadable.", 4) from exc
        return {**result, "file_id": file_id, "relative_path": file["relative_path"],
                "source_hash": file["source_hash"], "offset": offset}
