"""Serialize DocIndex reports to an output stream or a new file."""
from __future__ import annotations

import csv
import io
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path

if __package__:
    from . import doc_index as core
else:
    import doc_index as core


FORMATS = ("json", "jsonl", "csv", "markdown", "xlsx")
_ROW_KEYS = ("results", "groups", "changes", "files", "rows", "errors")
_FORMULA_START = re.compile(r"^[\s\x00-\x1f\ufeff]*[=+@-]|^[\t\r\n]")
_MARKDOWN_SPECIAL = re.compile(r"""[&<>"'\x60|\\*_~\[\]$]""")
_ILLEGAL_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


def _records(payload):
    for key in _ROW_KEYS:
        value = payload.get(key)
        if isinstance(value, list):
            return value
    return [payload]


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _column(values):
    return values[0] if len(values) == 1 else values or None


def _table_records(payload):
    """Project registry fields without dropping the currency or role of a value."""
    if "sum_field" in payload and "results" in payload:
        for doc in payload["results"]:
            if payload["group_by"] is not None:
                for subtotal in doc["sums"] or [{}]:
                    yield {"value": doc["value"], "group_documents": doc["documents"], **subtotal}
                continue
            row = {"file_id": doc["file_id"], "relative_path": doc["relative_path"]}
            for name, values in doc["values"].items():
                row[name] = _column(values)
                for key in ("currency", "role"):
                    attributes = [item.get(key) for item in doc["fields"][name]]
                    if any(attributes):
                        row[f"{name}.{key}"] = _column(attributes)
            yield row
    elif "sums" in payload and "known_pages" in payload:
        base = {key: value for key, value in payload.items() if key != "sums"}
        for subtotal in payload["sums"] or [{}]:
            yield {**base, **{f"sum_{key}" if key != "sum" else key: value for key, value in subtotal.items()}}
    elif "fields" in payload and "saved" in payload:
        for name, items in payload["fields"].items():
            for item in items:
                yield {"file_id": payload["file_id"], "relative_path": payload["relative_path"],
                       "field": name, **item}
    else:
        yield from _records(payload)


def _table(records):
    rows = [record if isinstance(record, dict) else {"value": record} for record in records]
    columns = list(dict.fromkeys(column for row in rows for column in row))
    return columns, rows


def _text(value):
    if value is None:
        return ""
    return value if isinstance(value, str) else _json(value)


def _csv_cell(value):
    text = _text(value)
    return "'" + text if isinstance(value, str) and _FORMULA_START.match(text) else text


def _markdown_cell(value):
    text = _MARKDOWN_SPECIAL.sub(lambda match: f"&#{ord(match[0])};", _text(value))
    return text.replace("\r\n", "<br>").replace("\r", "<br>").replace("\n", "<br>")


def _write_text(stream, payload, format):
    if format == "json":
        json.dump(payload, stream, ensure_ascii=False, allow_nan=False, indent=2)
        stream.write("\n")
        return

    records = _records(payload)
    if format == "jsonl":
        for record in records:
            stream.write(_json(record) + "\n")
        return

    columns, rows = _table(_table_records(payload))
    if not columns:
        return
    if format == "csv":
        writer = csv.writer(stream)
        writer.writerow(_csv_cell(column) for column in columns)
        writer.writerows([_csv_cell(row.get(column)) for column in columns] for row in rows)
    else:
        def write_row(values):
            stream.write("| " + " | ".join(values) + " |\n")

        write_row(_markdown_cell(column) for column in columns)
        write_row("---" for _ in columns)
        for row in rows:
            write_row(_markdown_cell(row.get(column)) for column in columns)


def _write_xlsx(stream, payload):
    try:
        from openpyxl import Workbook
    except ImportError as exc:
        raise core.DocIndexError("XLSX export requires openpyxl", 2) from exc

    columns, rows = _table(_table_records(payload))
    if len(columns) > 16_384 or (columns and len(rows) + 1 > 1_048_576):
        raise core.DocIndexError("XLSX export exceeds the Excel worksheet size limit", 2)

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Report"

    def write_cell(row, column, value):
        if value is None:
            return
        if type(value) is bool or (type(value) is int and abs(value) < 10**15):
            sheet.cell(row, column, value)
            return
        text = _text(value)
        if len(text.encode("utf-16-le")) // 2 > 32_767:
            raise core.DocIndexError(f"XLSX cell at row {row}, column {column} exceeds the Excel text limit", 2)
        if _ILLEGAL_XML.search(text):
            raise core.DocIndexError(f"XLSX cell at row {row}, column {column} contains invalid XML characters", 2)
        cell = sheet.cell(row, column, text)
        cell.data_type = "s"

    if columns:
        for index, column in enumerate(columns, 1):
            write_cell(1, index, column)
        for row_index, row in enumerate(rows, 2):
            for column_index, column in enumerate(columns, 1):
                write_cell(row_index, column_index, row.get(column))
    workbook.save(stream)


def export(payload: dict, format: str, output: str | None = None) -> None:
    """Write a report, creating the destination exclusively if specified."""
    if format not in FORMATS:
        raise core.DocIndexError(f"Unsupported export format: {format}", 2)
    stdout = output is None or output == "-"
    if stdout and format == "xlsx":
        raise core.DocIndexError("XLSX export requires an output file", 2)

    try:
        if stdout:
            if hasattr(sys.stdout, "buffer") and not sys.stdout.isatty():
                # Avoid Windows newline translation of csv.writer's CRLF and legacy pipe encodings.
                sys.stdout.flush()
                stream = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", newline="")
                try:
                    _write_text(stream, payload, format)
                finally:
                    stream.detach()
            else:
                _write_text(sys.stdout, payload, format)
        elif format == "xlsx":
            with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as stream:
                _write_xlsx(stream, payload)
                stream.seek(0)
                with Path(output).open("xb") as destination:
                    shutil.copyfileobj(stream, destination)
        else:
            with tempfile.SpooledTemporaryFile(
                max_size=8 * 1024 * 1024, mode="w+t", encoding="utf-8", newline=""
            ) as stream:
                _write_text(stream, payload, format)
                stream.seek(0)
                with Path(output).open("x", encoding="utf-8", newline="") as destination:
                    shutil.copyfileobj(stream, destination)
    except FileExistsError as exc:
        raise core.DocIndexError(f"Export destination already exists: {output}", 2) from exc
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        raise core.DocIndexError(f"Export failed: {exc}", 2) from exc
