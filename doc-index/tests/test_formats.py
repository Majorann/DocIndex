"""Synthetic fixtures exercising the actual isolated format readers."""
from __future__ import annotations

import importlib.util
import struct
import sys
import tempfile
import unittest
import zipfile
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import doc_index as index


def compound(streams: dict[str, bytes]) -> bytes:
    """Small OLE container with one directory sector and mini streams for DOC/MSG."""
    free, end, fat = 0xFFFFFFFF, 0xFFFFFFFE, 0xFFFFFFFD
    header = bytearray(512)
    header[:8] = bytes.fromhex("D0CF11E0A1B11AE1")
    struct.pack_into("<5H", header, 24, 62, 3, 0xFFFE, 9, 6)
    struct.pack_into("<9I", header, 40, 0, 1, 1, 0, 4096, 2, 1, end, 0)
    struct.pack_into("<109I", header, 76, 0, *([free] * 108))
    directory = bytearray(512)
    mini = bytearray()
    links = []

    def entry(number, name, start, size, sibling):
        offset = number * 128
        label = (name + "\0").encode("utf-16le")
        directory[offset:offset + len(label)] = label
        struct.pack_into("<HBBIII", directory, offset + 64, len(label), 2 if number else 5, 1,
                         free, sibling, free if number else 1)
        struct.pack_into("<IQ", directory, offset + 116, start, size)

    for i, (name, data) in enumerate(streams.items(), 1):
        first = len(links)
        count = (len(data) + 63) // 64
        links.extend([*range(first + 1, first + count), end])
        mini.extend(data.ljust(count * 64, b"\0"))
        entry(i, name, first, len(data), i + 1 if i < len(streams) else free)
    entry(0, "Root Entry", 3, len(mini), free)
    count = (len(mini) + 511) // 512
    chains = [fat, end, end, *range(4, 3 + count), end]

    def sector(items):
        return struct.pack("<128I", *(items + [free] * (128 - len(items))))

    return bytes(header + sector(chains) + directory + sector(links) + mini.ljust(count * 512, b"\0"))


class FormatTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def archive(self, name, members):
        with zipfile.ZipFile(self.root / name, "w", zipfile.ZIP_DEFLATED) as z:
            for path, data in members.items():
                z.writestr(path, data)

    def init(self, count):
        stats = index.init_index(self.root)
        self.assertEqual(stats["parsed"], count, index.list_errors(self.root))
        self.assertEqual(stats["status"], "success")
        self.assertEqual(index.status_index(self.root)["stale_pipeline_files"], 0)

    def find(self, term):
        hits = index.search_index(self.root, term, 10, mode="keyword")["results"]
        self.assertTrue(hits, term)
        return hits[0]["source_locator"]

    def test_pptx_uses_presentation_order(self):
        self.archive("slides.pptx", {
            "ppt/presentation.xml": '<p xmlns:r="rels"><sldIdLst><sldId r:id="b"/><sldId r:id="a"/></sldIdLst></p>',
            "ppt/_rels/presentation.xml.rels": '<Relationships>'
                '<Relationship Id="a" Type="uri/slide" Target="slides/slide1.xml"/>'
                '<Relationship Id="b" Type="uri/slide" Target="/ppt/slides/slide2.xml"/></Relationships>',
            "ppt/slides/slide1.xml": "<sld><p><r><t>Заклю</t></r><r><t>чение</t></r></p></sld>",
            "ppt/slides/slide2.xml": "<sld><p><t>Введение</t></p></sld>",
        })
        self.init(1)
        self.assertEqual(self.find("Заключение"), {"kind": "pptx_slide", "slide": 2})
        self.assertEqual(self.find("Введение")["slide"], 1)

    def test_opendocument_paragraphs_and_repeated_rows(self):
        def content(body):
            return ('<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
                    'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
                    'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0"><office:body>'
                    + body + "</office:body></office:document-content>")
        self.archive("letter.odt", {"content.xml": content(
            "<office:text><text:h>Сводка</text:h><text:p>Сумма<text:s/>выплат</text:p></office:text>")})
        self.archive("book.ods", {"content.xml": content(
            '<office:spreadsheet><table:table table:name="Бюджет">'
            '<table:table-row table:number-rows-repeated="3"/>'
            '<table:table-row table:number-rows-repeated="2"><table:table-cell office:value="98765"/>'
            '</table:table-row></table:table></office:spreadsheet>')})
        self.init(2)
        self.assertEqual(self.find("выплат"), {"kind": "odt_paragraph", "paragraph": 2})
        self.assertEqual(self.find("98765"), {"kind": "ods_rows", "sheet": "Бюджет", "row_start": 4, "row_end": 5})

    def test_email_headers_html_and_attachments(self):
        mail = EmailMessage()
        mail["Subject"] = "Командировка"
        mail["From"] = "manager@example.org"
        mail.set_content("<p>Отправление</p><script>hiddenword</script>", subtype="html")
        mail.add_attachment("secretword", filename="attachment.txt")
        (self.root / "mail.eml").write_bytes(mail.as_bytes())
        self.init(1)
        self.assertEqual(self.find("командировка")["part"], "headers")
        self.assertEqual(self.find("отправление")["part"], "body")
        self.assertFalse(index.search_index(self.root, "secretword hiddenword", 10)["results"])

    @unittest.skipUnless(importlib.util.find_spec("oxmsg"), "python-oxmsg unavailable")
    def test_outlook_unicode_message(self):
        subject = "Расчёты".encode("utf-16le")
        body = "Возмещение".encode("utf-16le")
        properties = bytes(32) + b"".join(struct.pack("<HHIII", 31, pid, 6, len(text) + 2, 0)
                                            for pid, text in [(0x0037, subject), (0x1000, body)])
        (self.root / "draft.msg").write_bytes(compound({
            "__properties_version1.0": properties,
            "__substg1.0_0037001F": subject,
            "__substg1.0_1000001F": body,
        }))
        self.init(1)
        self.assertEqual(self.find("Расчёты")["part"], "headers")
        self.assertEqual(self.find("Возмещение")["part"], "body")

    @unittest.skipUnless(importlib.util.find_spec("olefile"), "olefile unavailable")
    def test_word_binary_mixed_pieces_only_main_text(self):
        data = bytearray(1024)
        struct.pack_into("<HH", data, 0, 0xA5EC, 0xC1)
        struct.pack_into("<H", data, 10, 0x0200)
        data.extend(b"Invoice ")
        data.extend("Оплата\rFootnote".encode("utf-16le"))
        struct.pack_into("<I", data, 0x4C, 15)
        pieces = struct.pack("<III", 0, 8, 23)
        pieces += struct.pack("<HIH", 0, 0x40000000 | 2048, 0)
        pieces += struct.pack("<HIH", 0, 1032, 0)
        table = b"\x02" + struct.pack("<I", len(pieces)) + pieces
        struct.pack_into("<II", data, 0x1A2, 0, len(table))
        (self.root / "letter.doc").write_bytes(compound({"WordDocument": data, "1Table": table}))
        self.init(1)
        self.assertEqual(self.find("Оплата")["kind"], "doc_body")
        self.assertEqual(index.get_full_text(self.root, 1)["text"], "Invoice Оплата")

    @unittest.skipUnless(importlib.util.find_spec("striprtf"), "striprtf unavailable")
    def test_rtf_cp1251_and_disguised_doc(self):
        for name in ("test.rtf", "legacy.doc"):
            (self.root / name).write_bytes(br"{\rtf1\ansi\ansicpg1251 \'cf\'f0\'e8\'e2\'e5\'f2}")
        self.init(2)
        self.assertEqual(len(index.search_index(self.root, "Привет", 5)["results"]), 2)

    def test_markup_and_ignored_scripts(self):
        (self.root / "page.htm").write_text("<style>ignoreword</style><p>Договор &amp; смета</p>", encoding="utf-8")
        (self.root / "doc.xml").write_text('<d><product code="B498">Товар</product></d>', encoding="utf-8")
        self.init(2)
        self.assertEqual(self.find("смета")["kind"], "html")
        self.assertEqual(self.find("B498")["kind"], "xml")
        self.assertFalse(index.search_index(self.root, "ignoreword", 5)["results"])

    def test_zip_nested_path_and_cached_text(self):
        self.archive("docs.zip", {"Акты/май.txt": "Доставка", "skip.bin": "ignoreword",
                                  "nested.zip": b"not inspected", "report.html": "<b>Отчёт</b>"})
        self.init(1)
        loc = self.find("Доставка")
        self.assertEqual(loc["archive_member"], "Акты/май.txt")
        self.assertEqual(loc["line_start"], 1)
        self.assertEqual(self.find("Отчёт")["archive_member"], "report.html")
        self.assertFalse(index.search_index(self.root, "ignoreword", 5)["results"])
        self.assertIn("Акты/май.txt", index.get_full_text(self.root, 1)["text"])
        self.assertEqual(index.update_index(self.root)["unchanged"], 1)

    def test_bad_files_are_isolated_and_zip_is_bounded(self):
        self.archive("bad.zip", {"../outside.txt": "ignored"})
        self.archive("large.zip", {"long.txt": "x" * 10000})
        (self.root / "bad.xml").write_text("<!DOCTYPE a><a>ignored</a>")
        (self.root / "bad.pptx").write_bytes(b"bad")
        (self.root / "good.txt").write_text("survivor")
        with patch.dict(index.DEFAULT_CONFIG, {"max_source_bytes": 2048}):
            stats = index.init_index(self.root)
        self.assertEqual(stats["failed"], 4)
        self.assertEqual(stats["parsed"], 1)
        self.assertEqual(self.find("survivor")["kind"], "text_lines")
        errors = {e["relative_path"]: e["error_message"] for e in index.list_errors(self.root)["errors"]}
        self.assertIn("max_source_bytes", errors["large.zip"])
        self.assertIn("member path", errors["bad.zip"])

    def test_add_format_preserves_existing_index(self):
        (self.root / "one.txt").write_text("original")
        (self.root / "two.xml").write_text("<test>extra</test>")
        with patch.dict(index.DEFAULT_CONFIG, {"supported_extensions": [".txt"]}):
            self.init(1)
        self.assertEqual(index.update_index(self.root)["discovered"], 1)
        result = index.update_index(self.root, add_formats=["XML"])
        self.assertEqual((result["parsed"], result["unchanged"]), (1, 1))
        self.assertEqual(index.load_config(self.root)["supported_extensions"], [".txt", ".xml"])
        with self.assertRaises(index.DocIndexError):
            index.update_index(self.root, add_formats=[".unknown"])
        self.assertEqual(index.status_index(self.root)["stale_pipeline_files"], 0)
        self.assertEqual(self.find("extra")["kind"], "xml")

    def test_image_ocr_can_be_disabled(self):
        (self.root / "scan.tif").write_bytes(b"unreadable")
        with patch.dict(index.DEFAULT_CONFIG["pdf"], {"ocr_enabled": False}):
            result = index.init_index(self.root)
        self.assertEqual(result["failed"], 1)
        self.assertIn("ocr_enabled", index.list_errors(self.root)["errors"][0]["error_message"])


if __name__ == "__main__":
    unittest.main()
