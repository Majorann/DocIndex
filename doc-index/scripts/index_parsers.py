from __future__ import annotations

import csv
import datetime as dt
import importlib.metadata
import importlib.util
import io
import os
import re
import sys
import zipfile
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

if __package__:
    from .index_config import EXTRA_TYPES, ParsedBlock, ParsedDocument, ParserError, UnsupportedParser, json_dump
else:
    from index_config import EXTRA_TYPES, ParsedBlock, ParsedDocument, ParserError, UnsupportedParser, json_dump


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
        source = path
        if os.name == "nt" and not str(path).isascii():
            # The native PDF backend can fail to open Unicode paths on Windows.
            from docling.datamodel.base_models import DocumentStream
            with path.open("rb") as handle:
                data = handle.read(int(config["max_source_bytes"]) + 1)
            if len(data) > int(config["max_source_bytes"]):
                raise ParserError("PDF exceeds max_source_bytes")
            source = DocumentStream(name="source.pdf", stream=io.BytesIO(data))
        result = converter.convert(
            source,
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
