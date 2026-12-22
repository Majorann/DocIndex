from __future__ import annotations

import importlib.util
import contextlib
import json
import io
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).parents[1] / "scripts" / "doc_index.py"
SPEC = importlib.util.spec_from_file_location("doc_index", SCRIPT)
assert SPEC and SPEC.loader
doc_index = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = doc_index
SPEC.loader.exec_module(doc_index)


class DocIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def write(self, relative: str, text: str) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def cli(self, *args: str, expected: int = 0) -> subprocess.CompletedProcess:
        run = subprocess.run(
            [sys.executable, "-X", "utf8", str(SCRIPT), "--root", str(self.root), *args],
            capture_output=True, encoding="utf-8",
        )
        self.assertEqual(run.returncode, expected, run.stderr)
        return run

    @unittest.skipUnless(os.name == "nt", "Windows short paths")
    def test_short_parent_alias_preserves_index_access(self):
        import ctypes
        root = self.root / "LongArchiveDirectory"
        root.mkdir()
        (root / "note.txt").write_text("alias")
        buffer = ctypes.create_unicode_buffer(32768)
        size = ctypes.windll.kernel32.GetShortPathNameW(str(root), buffer, len(buffer))
        self.assertTrue(0 < size < len(buffer))
        alias = Path(buffer.value)
        if alias == root.resolve():
            self.skipTest("8.3 aliases disabled on this volume")
        self.assertTrue(alias.samefile(root))
        self.assertEqual(doc_index.init_index(alias)["status"], "success")
        self.assertEqual(doc_index.get_full_text(alias, 1)["text"], "alias")
        (root / "note.txt").write_text("replacement")
        self.assertEqual(doc_index.update_index(alias, verify=True)["status"], "success")
        self.assertEqual(doc_index.prune_cache(alias, apply=True)["deleted"], 1)
        self.assertEqual(doc_index.get_full_text(alias, 1)["text"], "replacement")

    def test_redirected_state_refused_before_init(self):
        archive = self.root / "archive"
        target = self.root / "outside"
        archive.mkdir()
        target.mkdir()
        link = archive / ".doc-index"
        self.write("archive/doc.txt", "local only")
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
        else:
            link.symlink_to(target, target_is_directory=True)
        try:
            with self.assertRaisesRegex(doc_index.DocIndexError, "redirected"):
                doc_index.init_index(archive)
            self.assertEqual(list(target.iterdir()), [])
        finally:
            if os.name == "nt":
                link.rmdir()
            else:
                link.unlink()

    def test_distinct_casefold_names_keep_their_sources(self):
        self.write("straße.txt", "alpha")
        self.write("straße/a.txt", "gamma")
        doc_index.init_index(self.root)
        if os.name == "nt":
            # Simulate the keys persisted by previous releases.
            with contextlib.closing(doc_index.connect_db(self.root)) as db, db:
                for table in ("folders", "files"):
                    db.execute(f"UPDATE {table} SET relative_path_key=replace(relative_path_key,'ß','ss')")
        self.write("strasse.txt", "beta")
        self.write("strasse/a.txt", "delta")
        for verify in (False, True):
            result = doc_index.update_index(self.root, verify=verify)
            self.assertEqual(result["status"], "success")
            for word, path in (("alpha", "straße.txt"), ("beta", "strasse.txt"),
                               ("gamma", "straße/a.txt"), ("delta", "strasse/a.txt")):
                hits = doc_index.search_index(self.root, word, 10, exact=True)["results"]
                self.assertEqual([hit["relative_path"] for hit in hits], [path])
                self.assertEqual(doc_index.get_full_text(self.root, hits[0]["file_id"])["text"], word)
        self.cli("check", "--json")

    def test_zip_leading_blank_lines(self):
        with zipfile.ZipFile(self.root / "sample.zip", "w") as archive:
            archive.writestr("folder/source.txt", "\n\nuniquephrase\n")
        doc_index.init_index(self.root)
        result = json.loads(self.cli("collect", "uniquephrase").stdout)
        self.assertEqual(result["quotes"][0]["source_locator"], {
            "kind": "text_lines", "archive_member": "folder/source.txt",
            "entry": 1, "line_start": 3, "line_end": 3,
        })

    def test_corrupt_markdown_is_detected_and_rebuilt(self):
        self.write("a.txt", "original")
        doc_index.init_index(self.root)
        cache = next((self.root / ".doc-index/parsed").glob("*.md"))
        cache.write_text("modified", encoding="utf-8")
        self.cli("verify", "--strict", "--json", expected=1)
        issues = json.loads(self.cli("check", "--json", expected=3).stdout)["issues"]
        self.assertEqual(issues[0]["code"], "cache")
        self.assertEqual(doc_index.get_full_text(self.root, 1)["text"], "original")
        self.assertEqual(cache.read_text(), "original")
        cache.write_text("modified", encoding="utf-8")
        self.cli("repair", "1", "--apply", "--json")
        self.assertEqual(cache.read_text(), "original")
        self.cli("check", "--json")

    def test_doctor_before_init_and_invalid_schema(self) -> None:
        before = json.loads(self.cli("doctor", "--json").stdout)
        checks = {row["name"]: row for row in before["checks"]}
        self.assertEqual(checks["fts5"]["status"], "ok")
        self.assertEqual(checks["index"]["status"], "info")
        state = self.root / ".doc-index"
        self.assertFalse(state.exists())
        doc_index.init_index(self.root)
        self.assertIn("[ok] index", self.cli("doctor").stdout)
        with contextlib.closing(sqlite3.connect(state / "index.db")) as db:
            db.execute("UPDATE schema_meta SET value='1' WHERE key='schema_version'")
            db.commit()
        failed = json.loads(self.cli("doctor", "--json", expected=1).stdout)
        self.assertEqual(failed["status"], "error")
        with contextlib.closing(sqlite3.connect(state / "index.db")) as db:
            self.assertEqual(db.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[0], "1")

    def test_doctor_reports_broken_config_and_optional_packages(self) -> None:
        doc_index.init_index(self.root)
        self.write(".doc-index/config.json", "{")
        with mock.patch.object(doc_index, "package_version", return_value=None):
            data = doc_index.doctor(self.root)
        checks = {row["name"]: row["status"] for row in data["checks"]}
        self.assertEqual(checks["config"], "error")
        self.assertEqual(checks["openpyxl"], "warning")

    def test_errors_pagination_filters_recovery_and_scan(self) -> None:
        source = self.write("broken.docx", "broken")
        self.write("good.txt", "valid")
        doc_index.init_index(self.root)
        error = json.loads(self.cli("errors", "--format", ".DOCX", "--json").stdout)
        self.assertEqual(error["total"], 1)
        self.assertEqual(error["errors"][0]["relative_path"], "broken.docx")
        self.assertTrue(error["errors"][0]["error_message"])
        self.assertEqual(doc_index.list_errors(self.root, ext="txt")["total"], 0)
        with mock.patch.object(doc_index, "scan_tree", return_value=(["."], [], ["restricted: denied"])):
            doc_index.update_index(self.root)
        first = doc_index.list_errors(self.root, limit=1)
        self.assertEqual((first["total"], first["next_offset"]), (2, 1))
        second = doc_index.list_errors(self.root, limit=1, offset=first["next_offset"])
        self.assertEqual(second["errors"][0]["kind"], "scan")
        self.assertIsNone(second["next_offset"])
        self.assertIn("restricted: denied", self.cli("errors", "--kind", "scan").stdout)
        source.unlink()
        doc_index.update_index(self.root)
        self.assertEqual(doc_index.list_errors(self.root)["total"], 0)

    def test_cache_error_keeps_message_and_clears_after_recovery(self) -> None:
        doc_index.init_index(self.root)
        self.write("note.txt", "test")
        with mock.patch.object(doc_index, "atomic_write_text", side_effect=OSError("disk full")):
            result = doc_index.update_index(self.root)
        self.assertEqual(result["cache_failed"], 1)
        item = doc_index.list_errors(self.root, kind="cache")["errors"][0]
        self.assertEqual(item["error_message"], "disk full")
        self.assertEqual(doc_index.list_errors(self.root, kind="parse")["total"], 0)
        doc_index.update_index(self.root)
        self.assertEqual(doc_index.list_errors(self.root)["total"], 0)

    def test_progress_is_separate_from_json_and_optional(self) -> None:
        self.write("документ.txt", "пример")
        self.write("bad.docx", "bad")
        run = self.cli("init", "--progress", "--json", "--strict", expected=1)
        self.assertEqual(json.loads(run.stdout)["failed"], 1)
        self.assertIn("bad.docx", run.stderr)
        self.assertIn("2/2 (100%)", run.stderr)
        self.assertIn("errors=1", run.stderr)
        self.assertEqual(self.cli("update", "--no-progress", "--json").stderr, "")
        self.assertIn("verify 2/2", self.cli("verify", "--progress", "--json").stderr)

    def test_filter_before_limit_and_metadata_casefold(self) -> None:
        for i in range(12):
            self.write(f"Папка2/{i}.txt", "поиск")
        self.write("Папка/архив/искомый.md", "Поиск")
        doc_index.init_index(self.root)
        result = self.cli("search", "ПОИСК", "--mode", "metadata", "--folder", "папка",
                          "--limit", "1", "--json")
        self.assertEqual(json.loads(result.stdout)["results"][0]["relative_path"], "Папка/архив/искомый.md")
        result = self.cli("search", "поиск", "--mode", "keyword", "--ext", ".MD", "--ext", "csv",
                          "--type", "markdown", "--json")
        self.assertEqual(len(json.loads(result.stdout)["results"]), 1)

    def test_exact_phrase_and_modification_date_and_inn(self) -> None:
        source = self.write("a.txt", "Акт приема работ ИНН 0123456789")
        self.write("b.txt", "Акт проверки приема работ 012345678901")
        os.utime(source, (1704067200, 1704067200))
        doc_index.init_index(self.root)
        exact = json.loads(self.cli("search", "акт приема", "--exact", "--json").stdout)
        self.assertEqual([x["relative_path"] for x in exact["results"]], ["a.txt"])
        self.assertEqual(exact["mode"], "keyword")
        matches = self.cli("search", "работ", "--inn", "0123456789", "--json")
        self.assertEqual([x["relative_path"] for x in json.loads(matches.stdout)["results"]], ["a.txt"])
        matches = self.cli("search", "акт", "--modified-from", "2024-01-01", "--modified-to", "2024-01-01", "--json")
        self.assertEqual([x["relative_path"] for x in json.loads(matches.stdout)["results"]], ["a.txt"])

    def test_enriched_filters_share_date_and_amount_bounds(self) -> None:
        text = "Договор Н-19 ООО Север 02.03.2025 100,25 RUB 700 USD"
        self.write("a.txt", text)
        self.write("b.txt", text)
        doc_index.init_index(self.root)
        page = doc_index.enrichment_payload(self.root, 1, 1000)
        proof = {"quote": text, "confidence": 1, "chunk_id": page["chunks"][0]["chunk_id"]}
        payload = {
            "version": page["version"], "summary": text, "document_type": "contract",
            "organizations": [{**proof, "value": "ООО Север"}],
            "contract_numbers": [{**proof, "value": "Н-19"}],
            "dates": [{**proof, "value": "02.03.2025"}],
            "amounts": [{**proof, "value": "100,25", "currency": "RUB"},
                        {**proof, "value": 700, "currency": "USD"}],
        }
        path = self.write("metadata.json", json.dumps(payload))
        doc_index.apply_metadata(self.root, 1, str(path), "example")
        result = self.cli("search", "договор", "--org", "север", "--number", "н-19",
                          "--date-from", "2025-03-02", "--date-to", "2025-03-02",
                          "--amount-min", "100.25", "--amount-max", "100,25", "--currency", "rub", "--json")
        self.assertEqual([r["file_id"] for r in json.loads(result.stdout)["results"]], [1])
        for options in (("--amount-min", "600", "--currency", "RUB"),
                        ("--date-to", "2025-03-01"), ("--number", "Н-1"), ("--org", "South")):
            self.assertEqual(json.loads(self.cli("search", "договор", *options, "--json").stdout)["results"], [])

    def test_invalid_filters_and_error_bounds(self) -> None:
        doc_index.init_index(self.root)
        for args in (("--folder", "../outside"), ("--date-from", "2025-02-29"),
                     ("--amount-min", "NaN"), ("--amount-min", "9", "--amount-max", "1"),
                     ("--mode", "semantic", "--exact"), ("--inn", "123"), ("--ext", "*")):
            self.cli("search", "text", *args, expected=2)
        self.cli("errors", "--limit", "0", expected=2)
        self.cli("errors", "--offset", "-1", expected=2)

    def test_incremental_update_search_delete_and_cache(self) -> None:
        source = self.write("contracts/abris.md", "# Contract\n\nООО Абрис Торг agrees to pay 155000 rubles.")
        self.write("notes/readme.txt", "Unrelated operational notes.")

        initial = doc_index.init_index(self.root)
        self.assertEqual(initial["new"], 2)
        self.assertEqual(initial["parsed"], 2)
        self.assertEqual(initial["failed"], 0)

        unchanged = doc_index.update_index(self.root)
        self.assertEqual(unchanged["unchanged"], 2)
        self.assertEqual(unchanged["hashed"], 0)
        self.assertEqual(unchanged["parsed"], 0)

        results = doc_index.search_index(self.root, "Абрис Торг", 5)["results"]
        self.assertTrue(results)
        self.assertEqual(results[0]["relative_path"], "contracts/abris.md")
        file_id = results[0]["file_id"]

        first_text = doc_index.get_full_text(self.root, file_id)
        second_text = doc_index.get_full_text(self.root, file_id)
        self.assertFalse(first_text["cached"])
        self.assertTrue(second_text["cached"])
        self.assertEqual(first_text["text"], second_text["text"])

        source.unlink()
        deleted = doc_index.update_index(self.root)
        self.assertEqual(deleted["deleted"], 1)
        self.assertEqual(doc_index.search_index(self.root, "Абрис", 5)["results"], [])

    def test_verify_detects_same_size_and_mtime_change(self) -> None:
        source = self.write("sample.txt", "alpha")
        doc_index.init_index(self.root)
        original = source.stat()

        source.write_text("omega", encoding="utf-8")
        os.utime(source, ns=(original.st_atime_ns, original.st_mtime_ns))
        fast = doc_index.update_index(self.root)
        self.assertEqual(fast["hashed"], 0)
        self.assertTrue(doc_index.search_index(self.root, "alpha", 5)["results"])

        verified = doc_index.update_index(self.root, verify=True)
        self.assertEqual(verified["hashed"], 1)
        self.assertEqual(verified["changed"], 1)
        self.assertFalse(doc_index.search_index(self.root, "alpha", 5)["results"])
        self.assertTrue(doc_index.search_index(self.root, "omega", 5)["results"])

    def test_move_reuses_file_identity_without_reparse(self) -> None:
        source = self.write("old/report.txt", "quarterly revenue details")
        doc_index.init_index(self.root)
        before = doc_index.search_index(self.root, "revenue", 5)["results"][0]

        target = self.root / "new" / "report.txt"
        target.parent.mkdir()
        source.rename(target)
        result = doc_index.update_index(self.root)

        self.assertEqual(result["moved"], 1)
        self.assertEqual(result["parsed"], 0)
        after = doc_index.search_index(self.root, "revenue", 5)["results"][0]
        self.assertEqual(after["file_id"], before["file_id"])
        self.assertEqual(after["relative_path"], "new/report.txt")

    def test_docx_parser_preserves_heading_and_table(self) -> None:
        path = self.root / "sample.docx"
        document_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
        <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
          <w:body>
            <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Purchase</w:t></w:r></w:p>
            <w:p><w:r><w:t>Supplier Abris</w:t></w:r></w:p>
            <w:tbl><w:tr><w:tc><w:p><w:r><w:t>Item</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>Price</w:t></w:r></w:p></w:tc></w:tr>
            <w:tr><w:tc><w:p><w:r><w:t>Server</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>155000</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
          </w:body>
        </w:document>"""
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("word/document.xml", document_xml)

        result = doc_index.init_index(self.root)
        self.assertEqual(result["parsed"], 1)
        matches = doc_index.search_index(self.root, "Supplier Abris", 5)["results"]
        self.assertTrue(matches)
        full_text = doc_index.get_full_text(self.root, matches[0]["file_id"])["text"]
        self.assertIn("# Purchase", full_text)
        self.assertIn("| Item | Price |", full_text)

    def test_state_paths_and_structured_status(self) -> None:
        self.write("one.txt", "content")
        doc_index.init_index(self.root)
        status = doc_index.status_index(self.root)
        self.assertEqual(status["active_files"], 1)
        self.assertEqual(status["parse_status"], {"success": 1})

        config = json.loads((self.root / ".doc-index" / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(config["root"], ".")
        with contextlib.closing(sqlite3.connect(self.root / ".doc-index" / "index.db")) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1)

    def test_parser_failure_is_isolated(self) -> None:
        self.write("valid.txt", "searchable survivor")
        (self.root / "broken.pdf").write_bytes(b"not a PDF")
        with mock.patch.dict(doc_index.DEFAULT_CONFIG["pdf"], {"parser": "pypdf"}):
            result = doc_index.init_index(self.root)
        self.assertEqual(result["discovered"], 2)
        self.assertEqual(result["parsed"], 1)
        self.assertEqual(result["failed"], 1)
        self.assertTrue(doc_index.search_index(self.root, "survivor", 5)["results"])

    def test_cli_json_contract(self) -> None:
        self.write("cli.txt", "command contract marker")
        completed = subprocess.run(
            [sys.executable, str(SCRIPT), "--root", str(self.root), "init", "--json"],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["new"], 1)
        completed = subprocess.run(
            [sys.executable, str(SCRIPT), "--root", str(self.root), "search", "contract", "--json"],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["results"][0]["relative_path"], "cli.txt")

    def test_xlsx_parser_when_openpyxl_is_available(self) -> None:
        try:
            import openpyxl
        except ImportError:
            self.skipTest("openpyxl is not available in this Python runtime")
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "Contracts"
        sheet.append(["Supplier", "Amount"])
        sheet.append(["Abris", 155000])
        workbook.save(self.root / "contracts.xlsx")
        workbook.close()

        result = doc_index.init_index(self.root)
        self.assertEqual(result["parsed"], 1)
        matches = doc_index.search_index(self.root, "Abris", 5)["results"]
        self.assertTrue(matches)
        self.assertEqual(matches[0]["source_locator"]["sheet"], "Contracts")

    def test_scan_error_does_not_tombstone_unseen_files(self) -> None:
        self.write("restricted/keep.txt", "must remain searchable")
        doc_index.init_index(self.root)
        with mock.patch.object(doc_index, "scan_tree", return_value=(["."], [], ["restricted: denied"])):
            result = doc_index.update_index(self.root)
        self.assertEqual(result["deleted"], 0)
        self.assertEqual(result["errors"], ["restricted: denied"])
        self.assertTrue(doc_index.search_index(self.root, "searchable", 5)["results"])

    def test_embeddings_enable_semantic_only_retrieval(self) -> None:
        self.write("procurement.txt", "supplier contract and procurement details")
        self.write("people.txt", "employee vacation policy")
        doc_index.init_index(self.root)

        class FakeModel:
            def encode(self, texts, **kwargs):
                vectors = []
                for text in texts:
                    lowered = text.casefold()
                    vectors.append([1.0, 0.0] if "procurement" in lowered or "vendor" in lowered else [0.0, 1.0])
                return vectors

        with mock.patch.object(doc_index, "load_embedding_model", return_value=FakeModel()):
            progress = io.StringIO()
            with contextlib.redirect_stderr(progress):
                embedded = doc_index.embed_index(self.root, progress=True)
            self.assertIn("embed 2/2 (100%)", progress.getvalue())
            filtered = doc_index.search_index(
                self.root, "vendor", 1, mode="semantic", filters=doc_index.SearchFilters(ext=["md"])
            )
            self.assertEqual(filtered["results"], [])
            self.assertTrue(filtered["warnings"])
            results = doc_index.search_index(self.root, "vendor", 5)
            repeated = doc_index.embed_index(self.root)
        self.assertEqual(embedded["embedded"], 2)
        self.assertEqual(repeated["embedded"], 0)
        self.assertEqual(results["mode"], "semantic")
        self.assertEqual(results["results"][0]["relative_path"], "procurement.txt")
        self.assertEqual(results["results"][0]["channels"], ["semantic"])

    def test_evidence_validated_metadata_and_bottom_up_folder_summary(self) -> None:
        self.write("contracts/abris.txt", "Contract with ООО Абрис Торг dated 2026-03-05.")
        doc_index.init_index(self.root)
        pending = doc_index.enrichment_pending(self.root, 10)["files"]
        file_id = pending[0]["file_id"]
        exported = doc_index.enrichment_payload(self.root, file_id, 16000)
        chunk_id = exported["chunks"][0]["chunk_id"]
        metadata = {
            "version": exported["version"],
            "summary": "Contract with ООО Абрис Торг.",
            "document_type": "contract",
            "organizations": [
                {
                    "value": "ООО Абрис Торг",
                    "confidence": 0.99,
                    "chunk_id": chunk_id,
                    "quote": "ООО Абрис Торг",
                }
            ],
        }
        metadata_path = self.write("metadata.json", json.dumps(metadata, ensure_ascii=False))
        doc_index.apply_metadata(self.root, file_id, str(metadata_path), "test-agent-v1")
        stored = doc_index.get_file(self.root, file_id)
        self.assertEqual(stored["enrichment_status"], "success")
        self.assertEqual(stored["metadata"]["organizations"][0]["chunk_id"], chunk_id)

        folders = doc_index.folder_pending(self.root, 10)["folders"]
        contract_folder = next(item for item in folders if item["relative_path"] == "contracts")
        folder_data = doc_index.folder_payload(self.root, contract_folder["folder_id"], 200)
        folder_summary_path = self.write(
            "folder-summary.json",
            json.dumps(
                {
                    "content_hash": folder_data["folder"]["content_hash"],
                    "summary": "Contracts and procurement documents.",
                }
            ),
        )
        doc_index.apply_folder_summary(
            self.root,
            contract_folder["folder_id"],
            str(folder_summary_path),
            "test-agent-v1",
        )
        root_pending = doc_index.folder_pending(self.root, 10)["folders"]
        self.assertTrue(any(item["relative_path"] == "." for item in root_pending))

    def test_metadata_rejects_fabricated_evidence(self) -> None:
        self.write("evidence.txt", "The actual organization is Abris.")
        doc_index.init_index(self.root)
        file_id = doc_index.enrichment_pending(self.root, 1)["files"][0]["file_id"]
        exported = doc_index.enrichment_payload(self.root, file_id, 1000)
        chunk_id = exported["chunks"][0]["chunk_id"]
        invalid = {
            "version": exported["version"],
            "summary": "Invalid extraction.",
            "document_type": "note",
            "organizations": [
                {"value": "Invented LLC", "confidence": 0.9, "chunk_id": chunk_id, "quote": "Invented LLC"}
            ],
        }
        path = self.write("invalid.json", json.dumps(invalid))
        with self.assertRaises(doc_index.DocIndexError):
            doc_index.apply_metadata(self.root, file_id, str(path), "test-agent-v1")

    def test_metadata_update_immediately_invalidates_folder_payload(self) -> None:
        self.write("contracts/abris.txt", "Contract with ООО Абрис Торг.")
        doc_index.init_index(self.root)
        file_id = doc_index.enrichment_pending(self.root, 1)["files"][0]["file_id"]
        folder = next(
            item
            for item in doc_index.folder_pending(self.root, 10)["folders"]
            if item["relative_path"] == "contracts"
        )
        stale = doc_index.folder_payload(self.root, folder["folder_id"], 20)
        exported = doc_index.enrichment_payload(self.root, file_id, 1000)
        chunk_id = exported["chunks"][0]["chunk_id"]
        metadata = {
            "version": exported["version"],
            "summary": "Procurement contract with Abris.",
            "document_type": "contract",
            "organizations": [
                {
                    "value": "ООО Абрис Торг",
                    "confidence": 1.0,
                    "chunk_id": chunk_id,
                    "quote": "ООО Абрис Торг",
                }
            ],
        }
        metadata_path = self.write("updated-metadata.json", json.dumps(metadata, ensure_ascii=False))
        doc_index.apply_metadata(self.root, file_id, str(metadata_path), "test-agent-v1")
        stale_summary = self.write(
            "stale-folder.json",
            json.dumps(
                {"content_hash": stale["folder"]["content_hash"], "summary": "Stale summary"}
            ),
        )
        with self.assertRaises(doc_index.DocIndexError):
            doc_index.apply_folder_summary(
                self.root, folder["folder_id"], str(stale_summary), "test-agent-v1"
            )

    def test_folder_payload_is_paginated_without_omissions(self) -> None:
        for name in ("a.txt", "b.txt", "c.txt"):
            self.write(f"many/{name}", name)
        doc_index.init_index(self.root)
        folder_id = next(
            item["folder_id"]
            for item in doc_index.folder_pending(self.root, 10)["folders"]
            if item["relative_path"] == "many"
        )
        first = doc_index.folder_payload(self.root, folder_id, 2)
        second = doc_index.folder_payload(self.root, folder_id, 2, first["next_offset"])
        names = [item["filename"] for item in first["direct_files"] + second["direct_files"]]
        self.assertEqual(names, ["a.txt", "b.txt", "c.txt"])
        self.assertEqual(first["total_items"], 3)
        self.assertTrue(first["truncated"])
        self.assertIsNone(second["next_offset"])

    def test_enrichment_payload_paginates_large_documents(self) -> None:
        self.write("large.txt", " ".join(f"token-{index}" for index in range(3000)))
        doc_index.init_index(self.root)
        file_id = doc_index.enrichment_pending(self.root, 1)["files"][0]["file_id"]
        budget = doc_index.get_file(self.root, file_id)["chunks"][0]["token_count"]
        first = doc_index.enrichment_payload(self.root, file_id, budget)
        second = doc_index.enrichment_payload(
            self.root, file_id, budget, first["next_offset_chunk"]
        )
        self.assertEqual(first["offset_chunk"], 0)
        self.assertEqual(first["next_offset_chunk"], 1)
        self.assertEqual(second["offset_chunk"], 1)
        self.assertNotEqual(
            first["chunks"][0]["chunk_id"], second["chunks"][0]["chunk_id"]
        )

    def test_cyrillic_budget_counts_utf8_bytes(self) -> None:
        self.write("text.txt", "Привет")
        doc_index.init_index(self.root)
        with self.assertRaisesRegex(doc_index.DocIndexError, "at least 3"):
            doc_index.enrichment_payload(self.root, 1, 2)
        page = doc_index.enrichment_payload(self.root, 1, 3)
        self.assertEqual(page["selected_tokens"], 3)
        self.assertEqual(page["chunks"][0]["text"], "Привет")

    def test_small_budget_rejects_first_chunk(self) -> None:
        self.write("long.txt", "long " * 100)
        doc_index.init_index(self.root)
        with self.assertRaisesRegex(doc_index.DocIndexError, "at least 125") as error:
            doc_index.enrichment_payload(self.root, 1, 10)
        self.assertEqual(error.exception.exit_code, 2)

    def test_rename_refreshes_fts_and_switches_parser(self) -> None:
        source = self.write("previousname.txt", "first,second\none,two")
        doc_index.init_index(self.root)
        source = source.rename(self.root / "currentname.txt")
        doc_index.update_index(self.root)
        self.assertFalse(doc_index.search_index(self.root, "previousname", 5)["results"])
        hit = doc_index.search_index(self.root, "currentname", 5)["results"][0]
        self.assertIn("keyword", hit["channels"])
        self.assertEqual(hit["section_title"], "currentname")
        source.rename(self.root / "currentname.csv")
        doc_index.update_index(self.root, verify=True)
        record = doc_index.get_file(self.root, hit["file_id"])
        self.assertEqual(record["document_type"], "tabular_text")
        self.assertEqual(record["chunks"][0]["source_locator"]["kind"], "csv_rows")

    def test_different_file_with_matching_stat_is_not_a_move(self) -> None:
        source = self.write("old.txt", "alpha")
        doc_index.init_index(self.root)
        stat = source.stat()
        target = self.write("new.txt", "omega")
        os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        source.unlink()
        result = doc_index.update_index(self.root)
        self.assertEqual((result["new"], result["deleted"], result["moved"]), (1, 1, 0))

    def test_warm_cache_requires_current_source(self) -> None:
        source = self.write("doc.txt", "alpha")
        doc_index.init_index(self.root)
        doc_index.get_full_text(self.root, 1)
        stat = source.stat()
        source.write_text("omega", encoding="utf-8")
        os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        with self.assertRaisesRegex(doc_index.DocIndexError, "stale"):
            doc_index.get_full_text(self.root, 1)
        doc_index.update_index(self.root, verify=True)
        self.assertEqual(doc_index.get_full_text(self.root, 1)["text"], "omega")
        source.unlink()
        with self.assertRaises(doc_index.DocIndexError):
            doc_index.get_full_text(self.root, 1)

    def test_metadata_requires_matching_revision(self) -> None:
        source = self.write("doc.txt", "alpha")
        doc_index.init_index(self.root)
        version = doc_index.enrichment_payload(self.root, 1, 100)["version"]
        data = {"summary": "Old summary", "document_type": "note"}
        for change in (None, {"schema": 0}, {"pipeline_fingerprint": "old"}, {"file_id": 2}):
            payload = data if change is None else {**data, "version": {**version, **change}}
            path = self.write("metadata.json", json.dumps(payload))
            with self.assertRaisesRegex(doc_index.DocIndexError, "version"):
                doc_index.apply_metadata(self.root, 1, str(path), "agent")
        path = self.write("metadata.json", json.dumps({**data, "version": version}))
        source.write_text("revised", encoding="utf-8")
        with self.assertRaisesRegex(doc_index.DocIndexError, "stale"):
            doc_index.apply_metadata(self.root, 1, str(path), "agent")
        doc_index.update_index(self.root)
        with self.assertRaisesRegex(doc_index.DocIndexError, "Stale metadata"):
            doc_index.apply_metadata(self.root, 1, str(path), "agent")
        self.assertEqual(doc_index.get_file(self.root, 1)["enrichment_status"], "pending")

    def test_prune_deleted_cache_preserves_active_and_unmanaged_files(self) -> None:
        source = self.write("gone.txt", "old")
        self.write("keep.txt", "current")
        doc_index.init_index(self.root)
        folder = self.root / ".doc-index" / "parsed"
        unmanaged = self.write(".doc-index/parsed/manual.md", "manual")
        source.unlink()
        doc_index.update_index(self.root)
        preview = doc_index.prune_cache(self.root)
        self.assertEqual((preview["orphaned"], preview["deleted"]), (1, 0))
        self.assertEqual(len(list(folder.glob("*.md"))), 3)
        self.assertEqual(doc_index.prune_cache(self.root, apply=True)["deleted"], 1)
        self.assertTrue(unmanaged.exists())
        self.assertEqual(sorted(p.read_text() for p in folder.glob("*.md")), ["current", "manual"])
        self.assertEqual(doc_index.prune_cache(self.root)["orphaned"], 0)

    def test_line_ranges_include_leading_blanks_and_overlap(self) -> None:
        lines = ["", ""] + [f"line-{i:05d}" for i in range(3000)]
        self.write("lines.md", "\n".join(lines))
        doc_index.init_index(self.root)
        chunks = doc_index.enrichment_payload(self.root, 1, 50000)["chunks"]
        self.assertGreater(len(chunks), 2)
        for chunk in chunks:
            locator = chunk["source_locator"]
            start, end = locator["line_start"], locator["line_end"]
            self.assertEqual(chunk["text"].splitlines()[-1], lines[end - 1])
            self.assertTrue(lines[start - 1].endswith(chunk["text"].splitlines()[0]))
        self.assertEqual(chunks[-1]["source_locator"]["line_end"], len(lines))

    def test_empty_and_failed_documents_are_reported_and_skipped(self) -> None:
        self.write("blank.txt", "   \n")
        self.write("broken.docx", "broken")
        doc_index.init_index(self.root)
        self.assertEqual(doc_index.enrichment_pending(self.root, 10)["files"], [])
        self.assertEqual(doc_index.update_index(self.root)["unchanged"], 1)
        for query, status in (("blank", "empty"), ("broken", "failed")):
            result = doc_index.search_index(self.root, query, 5)
            item = result["results"][0]
            self.assertEqual(item["parse_status"], status)
            self.assertFalse(item["content_available"])
            self.assertTrue(result["warnings"])
            if status == "failed":
                self.assertTrue(item["error_message"])

    def test_only_dirty_folder_branches_refresh(self) -> None:
        source = self.write("contracts/2026/one.txt", "original")
        self.write("contracts/2026/two.txt", "another")
        self.write("unrelated/note.txt", "other")
        doc_index.init_index(self.root)
        with contextlib.closing(doc_index.connect_db(self.root)) as db:
            names = {row["id"]: row["relative_path"] for row in db.execute("SELECT id, relative_path FROM folders")}
        with mock.patch.object(doc_index, "refresh_folder_record", wraps=doc_index.refresh_folder_record) as refresh:
            doc_index.update_index(self.root)
            doc_index.update_index(self.root, verify=True)
            doc_index.folder_pending(self.root, 20)
            refresh.assert_not_called()
            source.write_text("changed source", encoding="utf-8")
            self.write("contracts/2026/two.txt", "also changed")
            doc_index.update_index(self.root)
            self.assertEqual([names[call.args[1]] for call in refresh.call_args_list],
                             ["contracts/2026", "contracts", "."])

    def test_folder_move_delete_and_reactivate(self) -> None:
        source = self.write("old/report.txt", "move me")
        doc_index.init_index(self.root)

        def summaries():
            with contextlib.closing(doc_index.connect_db(self.root)) as db:
                return {row["relative_path"]: row["local_summary"] for row in db.execute(
                    "SELECT relative_path, local_summary FROM folders WHERE active=1"
                )}

        target = self.root / "new" / "report.txt"
        target.parent.mkdir()
        source.rename(target)
        doc_index.update_index(self.root)
        moved = summaries()
        self.assertIn("report.txt", moved["new"])
        self.assertNotIn("report.txt", moved["old"])
        target.unlink()
        target.parent.rmdir()
        doc_index.update_index(self.root)
        self.assertNotIn("new", summaries())
        self.assertNotIn("new", summaries()["."])
        target.parent.mkdir()
        doc_index.update_index(self.root)
        self.assertIn("new", summaries()["."])
        self.assertNotIn("report.txt", summaries()["new"])

    def test_interrupted_scan_preserves_checkpoint_summaries(self) -> None:
        self.write("a/first.txt", "first")
        self.write("b/second.txt", "second")
        original = doc_index.process_candidate

        def process(*args, **kwargs):
            if args[1].filename == "second.txt":
                raise KeyboardInterrupt
            return original(*args, **kwargs)

        with mock.patch.dict(doc_index.DEFAULT_CONFIG, {"update_batch_size": 1}), \
                mock.patch.object(doc_index, "process_candidate", side_effect=process):
            with self.assertRaises(KeyboardInterrupt):
                doc_index.init_index(self.root)
        pending = {row["relative_path"]: row for row in doc_index.folder_pending(self.root, 10)["folders"]}
        self.assertIn("first.txt", pending["a"]["local_summary"])
        self.assertNotIn("second.txt", pending["b"]["local_summary"])
        result = doc_index.update_index(self.root)
        self.assertEqual((result["unchanged"], result["parsed"]), (1, 1))
        self.assertTrue(doc_index.search_index(self.root, "second", 5)["results"])

    def test_duplicate_cache_keeps_paths_formats_and_fts_separate(self) -> None:
        for name in ("alpha.txt", "bravo.txt", "table.csv"):
            self.write(name, "column,amount\nitem,100")
        with mock.patch.object(doc_index, "parse_document", wraps=doc_index.parse_document) as parse:
            stats = doc_index.init_index(self.root)
            self.assertEqual((stats["parsed"], stats["reused"], parse.call_count), (3, 1, 2))
        matches = doc_index.search_index(self.root, "bravo", 5, mode="keyword")["results"]
        self.assertEqual([item["relative_path"] for item in matches], ["bravo.txt"])
        self.assertEqual(matches[0]["section_title"], "bravo")
        csv = doc_index.search_index(self.root, "table", 5, mode="keyword")["results"][0]
        self.assertEqual(csv["source_locator"]["kind"], "csv_rows")
        self.write("charlie.txt", "column,amount\nitem,100")
        self.assertEqual(doc_index.update_index(self.root)["reused"], 0)

    def test_cache_eviction_and_oversized_entries(self) -> None:
        document = doc_index.ParsedDocument("hello", [])
        cache = doc_index.ParseCache(budget=1500)
        path = self.root / "test.txt"
        cache.put(path, ".txt", "first", document)
        cache.put(path, ".txt", "large", doc_index.ParsedDocument("x" * 2000, []))
        self.assertIsNotNone(cache.get(path, ".txt", "first"))
        cache.put(path, ".txt", "other", document)
        self.assertIsNone(cache.get(path, ".txt", "first"))
        self.assertIsNone(cache.get(path, ".txt", "large"))
        self.assertLessEqual(cache.used, cache.budget)

    def test_cache_hit_rechecks_source_before_return(self) -> None:
        source = self.write("doc.txt", "original")
        cache = doc_index.ParseCache()
        config = doc_index.DEFAULT_CONFIG
        digest, stat = doc_index.hash_stable_file(source)
        cache.put(source, ".txt", digest, doc_index.parse_plain(source, config))
        source.write_text("replacement", encoding="utf-8")
        parsed, new_digest, _ = doc_index.parse_stable_document(
            source, ".txt", config, source_hash=digest, source_stat=stat, cache=cache
        )
        self.assertNotEqual(digest, new_digest)
        self.assertEqual(parsed.markdown, "replacement")
        self.assertEqual(cache.hits, 0)

    def test_duplicate_embeddings_resume_and_fallback_order(self) -> None:
        for i in range(5):
            self.write(f"doc{i}.txt", "identical")
        with mock.patch.dict(doc_index.DEFAULT_CONFIG["embeddings"], {"batch_size": 2}):
            doc_index.init_index(self.root)
        batch_sizes = []

        class FakeModel:
            def encode(self, texts, **kwargs):
                # The encoder reuses its list after each call.
                batch_sizes.append(len(texts))
                return [[0.6, 0.8] for _ in texts]

        model = FakeModel()
        with mock.patch.object(doc_index, "load_embedding_model", return_value=model):
            result = doc_index.embed_index(self.root, 3)
            self.assertEqual((result["embedded"], result["remaining"]), (3, 2))
            self.assertEqual(doc_index.embed_index(self.root)["embedded"], 2)
            self.assertEqual(batch_sizes, [1, 1, 1])
            self.assertEqual(doc_index.embed_index(self.root)["embedded"], 0)
            normal = doc_index.search_index(self.root, "query", 5, mode="semantic")
            with mock.patch.dict(sys.modules, {"numpy": None}):
                fallback = doc_index.search_index(self.root, "query", 5, mode="semantic")
            self.assertEqual(normal, fallback)
            self.assertEqual([r["file_id"] for r in normal["results"]], list(range(1, 6)))
            for i in range(1, 6):
                self.assertEqual(doc_index.get_file(self.root, i)["embedding_status"], "success")

    def test_schema_v1_is_migrated_in_place(self) -> None:
        self.write("one.txt", "content")
        doc_index.init_index(self.root)
        database = self.root / ".doc-index" / "index.db"
        with contextlib.closing(sqlite3.connect(database)) as connection:
            connection.execute("UPDATE schema_meta SET value='1' WHERE key='schema_version'")
            connection.commit()
        doc_index.ensure_current_schema(self.root)
        with contextlib.closing(sqlite3.connect(database)) as connection:
            version = connection.execute(
                "SELECT value FROM schema_meta WHERE key='schema_version'"
            ).fetchone()[0]
        self.assertEqual(version, str(doc_index.SCHEMA_VERSION))


if __name__ == "__main__":
    unittest.main()
