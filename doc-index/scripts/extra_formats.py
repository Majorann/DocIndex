"""Additional document readers. Imported lazily inside the isolated parser worker."""
from __future__ import annotations

import io
import posixpath
import re
import struct
import tempfile
import zipfile
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from typing import Any
from xml.etree import ElementTree as ET

if __package__:
    from . import doc_index as core
else:
    import doc_index as core


Config = dict[str, Any]


def read_bytes(path: Path, limit: int) -> bytes:
    size = path.stat().st_size
    if size > limit:
        raise core.ParserError(f"Input exceeds {limit} bytes")
    with path.open("rb") as stream:
        data = stream.read(size + 1)
    if len(data) != size:
        raise core.ParserError("Input changed size during parsing")
    return data


def single(text: str, kind: str, title: str) -> core.ParsedDocument:
    text = text.replace("\x00", "").strip()
    return core.ParsedDocument(text, [core.ParsedBlock(title, text, {"kind": kind})] if text else [])


class Sections:
    """Bound aggregated UTF-8 output while reading multipart documents."""

    def __init__(self, config: Config):
        self.remaining = config["max_text_bytes"]
        self.blocks: list[core.ParsedBlock] = []
        self.parts: list[str] = []

    def add(self, title: str, text: str, locator: dict[str, Any]) -> None:
        # make_chunks counts leading newlines against the member's original line_start.
        if locator["kind"] != "text_lines":
            text = text.strip()
        if not text.strip():
            return
        part = f"## {title}\n\n{text}"
        self.remaining -= len(part.encode("utf-8")) + (2 if self.parts else 0)
        if self.remaining < 0:
            raise core.ParserError("Extracted text exceeds max_text_bytes")
        self.parts.append(part)
        self.blocks.append(core.ParsedBlock(title, text, locator))

    def document(self, **counts: int) -> core.ParsedDocument:
        return core.ParsedDocument("\n\n".join(self.parts), self.blocks, **counts)


def parse_image(path: Path, config: Config) -> core.ParsedDocument:
    if not config["pdf"]["ocr_enabled"]:
        raise core.UnsupportedParser("Image recognition requires pdf.ocr_enabled=true")
    from PIL import Image, ImageOps
    from docling.datamodel.base_models import DocumentStream

    output = Sections(config)
    with Image.open(path, formats=["PNG", "JPEG", "TIFF"]) as image:
        count = getattr(image, "n_frames", 1)
        if count > config["max_pdf_pages"]:
            raise core.ParserError("Image exceeds max_pdf_pages")
        converter = core.get_docling_converter(config)
        for i in range(count):
            image.seek(i)
            if image.width * image.height > 50_000_000:
                raise core.ParserError("Image frame exceeds 50 megapixels")
            frame = ImageOps.exif_transpose(image).convert("RGBA")
            background = Image.new("RGB", frame.size, "white")
            background.paste(frame, mask=frame.getchannel("A"))
            stream = io.BytesIO()
            background.save(stream, format="PNG")
            stream.seek(0)
            result = converter.convert(DocumentStream(name="scan.png", stream=stream), raises_on_error=True)
            text = result.document.export_to_markdown()
            output.add(f"Image {i + 1}", text, {"kind": "image_frame", "frame": i + 1})
    if not output.blocks:
        raise core.UnsupportedParser("Image has no usable text after OCR")
    return output.document(page_count=count)


class HTMLText(HTMLParser):
    hidden = {"script", "style", "template", "noscript", "head"}
    breaks = {"address", "article", "br", "div", "h1", "h2", "h3", "h4", "h5", "h6",
              "hr", "li", "p", "pre", "section", "table", "tr", "td", "th"}

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self.skip: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self.hidden:
            self.skip.append(tag)
        elif not self.skip and tag in self.breaks:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self.skip and self.skip[-1] == tag:
            self.skip.pop()
        elif not self.skip and tag in self.breaks:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def html_text(source: str) -> str:
    parser = HTMLText()
    parser.feed(source)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
    return "\n".join(line for line in lines if line)


def xml_root(raw: bytes) -> ET.Element:
    if b"<!DOCTYPE" in raw.replace(b"\x00", b""):
        raise core.UnsupportedParser("XML documents with DTDs are not supported")
    return ET.fromstring(raw)


def local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_xml(raw: bytes) -> core.ParsedDocument:
    root = xml_root(raw)
    lines = []
    # Preserve the order of mixed content, including text after nested tags.
    stack = [(root, False)]
    while stack:
        node, closing = stack.pop()
        if closing:
            if node.tail and node.tail.strip():
                lines.append(node.tail.strip())
            continue
        attributes = " ".join(f"{local(key)}={value}" for key, value in node.attrib.items())
        text = (node.text or "").strip()
        if attributes or text:
            lines.append(" ".join(filter(None, (local(node.tag), attributes, text))))
        stack.append((node, True))
        stack.extend((child, False) for child in reversed(node))
    return single("\n".join(lines), "xml", local(root.tag))


def parse_mail(path: Path, extension: str, config: Config) -> core.ParsedDocument:
    output = Sections(config)
    if extension == ".eml":
        message = BytesParser(policy=policy.default).parsebytes(read_bytes(path, config["max_source_bytes"]))
        part = message.get_body(preferencelist=("plain", "html"))
        body = ""
        if part is not None:
            body = part.get_content()
            if part.get_content_type() == "text/html":
                body = html_text(body)
        fields = {name: str(message.get(name, "")) for name in ("Subject", "From", "To", "Cc", "Date")}
        if not any(fields.values()) and not message.keys():
            raise core.ParserError("Missing email headers")
    else:
        from oxmsg import Message

        msg = Message.load(str(path))
        fields = {name: value for name, value in msg.message_headers.items()
                  if name.lower() in {"from", "to", "cc", "date"}}
        fields["Subject"] = msg.subject
        if msg.sender and not any(key.lower() == "from" for key in fields):
            fields["From"] = msg.sender
        if msg.sent_date:
            fields.setdefault("Date", msg.sent_date.isoformat())
        body = msg.body or html_text(msg.html_body or "")
        if not body and not any(fields.values()):
            raise core.UnsupportedParser("MSG has no supported headers or text body")
    headers = "\n".join(f"{name}: {value}" for name, value in fields.items() if value)
    output.add("Headers", headers, {"kind": "email", "part": "headers"})
    output.add("Message", body, {"kind": "email", "part": "body"})
    return output.document()


def read_rtf(raw: bytes) -> core.ParsedDocument:
    from striprtf.striprtf import rtf_to_text

    if not raw.lstrip().startswith(b"{\\rtf"):
        raise core.ParserError("Invalid RTF header")
    codepage = re.search(rb"\\ansicpg(\d+)", raw[:2048])
    codec = "cp" + codepage[1].decode("ascii") if codepage else "cp1252"
    source = raw.decode(codec, errors="replace")
    text = rtf_to_text(source, encoding=codec, errors="replace")
    return single(text, "rtf", "RTF")


def word_body(word: bytes, table: bytes) -> str:
    """Read the main story from the Word 97+ piece table (MS-DOC sections 2.4.1 and 2.9)."""
    def u32(data: bytes, offset: int) -> int:
        return struct.unpack_from("<I", data, offset)[0]

    characters = u32(word, 0x4C)
    start, size = struct.unpack_from("<II", word, 0x1A2)
    if start + size > len(table) or not size:
        raise core.ParserError("Invalid DOC text table")
    clx = table[start:start + size]
    pos = 0
    while clx[pos:pos + 1] == b"\x01":
        pos += 3 + struct.unpack_from("<H", clx, pos + 1)[0]
    if clx[pos:pos + 1] != b"\x02":
        raise core.ParserError("DOC has no piece table")
    length = u32(clx, pos + 1)
    if length < 4 or (length - 4) % 12 or pos + 5 + length > len(clx):
        raise core.ParserError("Malformed DOC piece table")
    pieces = (length - 4) // 12
    first_cp = pos + 5
    descriptors = first_cp + 4 * (pieces + 1)
    if u32(clx, first_cp) or u32(clx, first_cp + pieces * 4) < characters:
        raise core.ParserError("Incomplete DOC main body")
    parts = []
    for i in range(pieces):
        begin, end = struct.unpack_from("<II", clx, first_cp + 4 * i)
        if begin >= characters:
            break
        fc = u32(clx, descriptors + 8 * i + 2)
        compressed = bool(fc & 0x40000000)
        offset = (fc & 0x3FFFFFFF) // (2 if compressed else 1)
        stop = offset + (min(end, characters) - begin) * (1 if compressed else 2)
        if stop < offset or stop > len(word):
            raise core.ParserError("DOC piece outside the WordDocument stream")
        parts.append(word[offset:stop].decode("cp1252" if compressed else "utf-16le", errors="replace"))
    text = "".join(parts).replace("\x07", "\t")
    text = re.sub(r"\x13[^\x13\x14\x15]*[\x14\x15]", "", text)
    return re.sub(r"[\x00-\x06\x08\x0e-\x1f]", "", re.sub(r"[\r\v\f]", "\n", text))


def parse_doc(path: Path, config: Config) -> core.ParsedDocument:
    with path.open("rb") as f:
        prefix = f.read(256).lstrip()
    if prefix.startswith(b"{\\rtf"):
        return read_rtf(read_bytes(path, config["max_source_bytes"]))
    if prefix.lower().startswith((b"<html", b"<!doctype html")):
        return single(html_text(core.parse_plain(path, config).markdown), "html", "HTML")
    if prefix.startswith(b"PK\x03\x04"):
        return core.parse_docx(path, config)

    from olefile import OleFileIO

    with OleFileIO(str(path)) as ole:
        if not ole.exists("WordDocument"):
            raise core.UnsupportedParser("Not a binary Word document")
        word = ole.openstream("WordDocument").read()
        magic, version = struct.unpack_from("<HH", word)
        flags = struct.unpack_from("<H", word, 10)[0]
        if magic != 0xA5EC or version < 0xC1:
            raise core.UnsupportedParser("Only binary Word 97–2003 DOC is supported")
        if flags & 0x8100:
            raise core.UnsupportedParser("Encrypted DOC requires an unprotected copy")
        table = ole.openstream("1Table" if flags & 0x0200 else "0Table").read()
        return single(word_body(word, table), "doc_body", "Word")


def read_xml_member(archive: zipfile.ZipFile, name: str, limit: int) -> ET.Element:
    info = archive.getinfo(name)
    if info.file_size > limit:
        raise core.ParserError(f"{name} exceeds max_source_bytes")
    return xml_root(archive.read(info))


def parse_pptx(path: Path, config: Config) -> core.ParsedDocument:
    output = Sections(config)
    with zipfile.ZipFile(path) as archive:
        limit = config["max_source_bytes"]
        presentation = read_xml_member(archive, "ppt/presentation.xml", limit)
        relations = read_xml_member(archive, "ppt/_rels/presentation.xml.rels", limit)
        targets = {item.get("Id"): item.get("Target") for item in relations
                   if item.get("TargetMode") != "External" and item.get("Type", "").endswith("/slide")}
        slides = presentation.findall("./{*}sldIdLst/{*}sldId")
        for number, slide in enumerate(slides, 1):
            rid = next((v for k, v in slide.attrib.items() if k.endswith("}id")), None)
            target = targets.get(rid)
            if not target:
                raise core.ParserError(f"Missing slide relationship {number}")
            name = posixpath.normpath(posixpath.join("ppt", target)).lstrip("/")
            node = read_xml_member(archive, name, limit)
            limit -= archive.getinfo(name).file_size
            lines = []
            for p in node.iter():
                if local(p.tag) != "p":
                    continue
                text = "".join("\n" if local(t.tag) == "br" else t.text or ""
                               for t in p.iter() if local(t.tag) in {"br", "t"})
                if text.strip():
                    lines.append(text.strip())
            output.add(f"Slide {number}", "\n".join(lines), {"kind": "pptx_slide", "slide": number})
    return output.document(page_count=len(slides))


OFFICE = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"
TABLE = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
TEXT = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"


def odf_text(node: ET.Element) -> str:
    parts = []
    for element in node.iter():
        if element.tag in {TEXT + "p", TEXT + "h"}:
            parts.append("".join(element.itertext()))
    return " ".join(parts).strip()


def parse_odf(path: Path, extension: str, config: Config) -> core.ParsedDocument:
    with zipfile.ZipFile(path) as archive:
        root = read_xml_member(archive, "content.xml", config["max_source_bytes"])
    body = root.find(OFFICE + "body")
    if body is None:
        raise core.ParserError("Missing OpenDocument body")
    for item in body.iter():
        if item.tag in {TEXT + "s", TEXT + "tab", TEXT + "line-break"}:
            item.text = {TEXT + "s": " ", TEXT + "tab": "\t", TEXT + "line-break": "\n"}[item.tag]
    output = Sections(config)
    if extension == ".odt":
        text = body.find(OFFICE + "text")
        if text is None:
            raise core.ParserError("Missing ODT text")
        title = "Document"
        number = 0
        for item in text.iter():
            if item.tag in {TEXT + "p", TEXT + "h"}:
                number += 1
                value = "".join(item.itertext()).strip()
                if item.tag == TEXT + "h" and value:
                    title = value[:200]
                output.add(title, value, {"kind": "odt_paragraph", "paragraph": number})
        return output.document()

    spreadsheet = body.find(OFFICE + "spreadsheet")
    if spreadsheet is None:
        raise core.ParserError("Missing ODS spreadsheet")
    sheets = spreadsheet.findall(TABLE + "table")
    cells = 0
    for sheet in sheets:
        name = sheet.get(TABLE + "name", "Sheet")
        row_num = 1
        for row in sheet.iter(TABLE + "table-row"):
            repeats = int(row.get(TABLE + "number-rows-repeated", "1"))
            if not 1 <= repeats <= 2**31:
                raise core.ParserError("Invalid ODS row count")
            values = []
            column = 1
            for cell in row:
                if cell.tag not in {TABLE + "table-cell", TABLE + "covered-table-cell"}:
                    continue
                width = int(cell.get(TABLE + "number-columns-repeated", "1"))
                if not 1 <= width <= 2**31:
                    raise core.ParserError("Invalid ODS column count")
                value = odf_text(cell) or next((cell.get(OFFICE + key) for key in
                    ("date-value", "value", "boolean-value", "time-value", "string-value") if cell.get(OFFICE + key)), "")
                if value:
                    cells += repeats * width
                    if cells > config["max_workbook_cells"]:
                        raise core.ParserError("ODS exceeds max_workbook_cells")
                    label = str(column) if width == 1 else f"{column}-{column + width - 1}"
                    values.append(f"[{label}] {value}")
                column += width
            output.add(name, " | ".join(values), {"kind": "ods_rows", "sheet": name,
                       "row_start": row_num, "row_end": row_num + repeats - 1})
            row_num += repeats
    return output.document(sheet_count=len(sheets))


def parse_zip(path: Path, config: Config) -> core.ParsedDocument:
    output = Sections(config)
    extensions = {suffix.casefold() for suffix in config["supported_extensions"]} - {".zip"}
    remaining = config["max_source_bytes"]
    with zipfile.ZipFile(path) as archive, tempfile.TemporaryDirectory() as tmp:
        if len(archive.infolist()) > min(1000, config["max_scan_entries"]):
            raise core.ParserError("ZIP exceeds the entry limit")
        for index, info in enumerate(archive.infolist(), 1):
            member = PurePosixPath(info.filename.replace("\\", "/"))
            if member.is_absolute() or ".." in member.parts or re.match("^[a-zA-Z]:", str(member)):
                raise core.ParserError("Invalid ZIP member path")
            if info.is_dir() or (info.external_attr >> 16) & 0o170000 == 0o120000:
                continue
            ext = member.suffix.casefold()
            if ext not in extensions or core.excluded(str(member), config["exclude"]):
                continue
            if info.flag_bits & 1:
                raise core.UnsupportedParser(f"Encrypted ZIP member: {member}")
            remaining -= info.file_size
            if remaining < 0:
                raise core.ParserError("ZIP decompressed data exceeds max_source_bytes")
            # Never use an entry path as a filesystem destination.
            target = Path(tmp) / f"entry{index}{ext}"
            try:
                with archive.open(info) as source, target.open("wb") as dest:
                    for part in iter(lambda: source.read(1024 * 1024), b""):
                        dest.write(part)
                document = core.parse_document_in_process(target, ext, config)
                for block in document.blocks:
                    title = block.title if block.title != target.stem else member.stem
                    output.add(f"{member} / {title}", block.text,
                               {**block.locator, "archive_member": str(member), "entry": index})
            except Exception as exc:
                raise core.ParserError(f"ZIP member {member}: {exc}") from exc
            finally:
                target.unlink(missing_ok=True)
    if not output.blocks:
        raise core.UnsupportedParser("ZIP contains no supported readable documents")
    return output.document()


def parse_extra(path: Path, extension: str, config: Config) -> core.ParsedDocument:
    try:
        if core.EXTRA_TYPES[extension] == "image":
            return parse_image(path, config)
        if extension == ".doc":
            return parse_doc(path, config)
        if extension == ".rtf":
            return read_rtf(read_bytes(path, config["max_source_bytes"]))
        if extension in {".eml", ".msg"}:
            return parse_mail(path, extension, config)
        if extension in {".html", ".htm"}:
            return single(html_text(core.parse_plain(path, config).markdown), "html", "HTML")
        if extension == ".xml":
            return parse_xml(read_bytes(path, config["max_source_bytes"]))
        if extension == ".pptx":
            return parse_pptx(path, config)
        if extension in {".odt", ".ods"}:
            return parse_odf(path, extension, config)
        if extension == ".zip":
            return parse_zip(path, config)
    except ImportError as exc:
        raise core.UnsupportedParser(f"{extension} requires an optional reader ({exc.name}). Install the full runtime.") from exc
    raise core.UnsupportedParser(f"No parser for {extension}")
