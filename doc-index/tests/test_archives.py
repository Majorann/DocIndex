"""Synthetic end-to-end CLI scenarios with isolated copies of a small archive."""
import contextlib
import io
import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import doc_index as core
import mcp_server


class ArchiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.template = Path(temp.name).resolve()
        for name, amount, day in (("contract.md", 15000, "today"), ("contract_v2.md", 16000, "tomorrow")):
            (cls.template / name).write_text(
                f"# Договор № 123 от 01.03.2025\nИНН 1234567890\nСумма {amount} рублей.\n"
                f"## Delivery\nThe red chair arrives {day}.", encoding="utf-8")
        (cls.template / "items.csv").write_text("Name,City\nAlice,London\nBob,Paris", encoding="utf-8")
        core.init_index(cls.template, chunk_strategy="structured")
        core.update_index(cls.template, extract=True)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = shutil.copytree(self.template, self.base / "docs")

    def cli(self, *args, root=None, catalog=None, code=0):
        out, err = io.StringIO(), io.StringIO()
        prefix = ["--catalog", str(catalog)] if catalog else ["--root", str(root or self.root)]
        export = "--export" in args
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = core.main([*prefix, *map(str, args), *([] if export else ["--json"])])
        self.assertEqual(status, code, (args, err.getvalue(), out.getvalue()[:300]))
        if not export:
            return json.loads(out.getvalue() or err.getvalue())

    def test_backup_restore_and_replacement(self):
        snap = self.base / "backup"
        self.cli("list", "--save-query", "all")
        self.cli("backup", snap)
        dest = self.base / "restored"
        dest.mkdir()
        shutil.copy(self.root / "items.csv", dest)
        self.assertFalse(self.cli("restore", snap, root=dest)["applied"])
        self.assertFalse((dest / ".doc-index").exists())
        self.assertTrue(self.cli("restore", snap, "--apply", root=dest)["applied"])
        self.assertTrue(self.cli("check", root=dest)["ok"])
        self.assertIn("Alice", self.cli("text", 3, root=dest)["text"])
        self.assertEqual(self.cli("query", "all", root=dest)["total"], 3)
        result = self.cli("restore", snap, "--apply", root=dest)
        self.assertTrue((Path(result["previous_index"]) / "index.db").is_file())

    def test_corruption_blocks_restore_before_replacement(self):
        snap = self.base / "backup"
        self.cli("backup", snap)
        (snap / "config.json").write_text("{}")
        self.cli("restore", snap, "--apply", code=3)
        self.assertTrue(self.cli("check")["ok"])
        self.assertEqual(self.cli("list")["total"], 3)

    def test_upgrade_and_repair_are_explicit(self):
        with contextlib.closing(core.connect_db(self.root)) as db, db:
            db.execute("UPDATE schema_meta SET value='1' WHERE key='schema_version'")
        self.assertEqual(self.cli("upgrade")["status"], "ready")
        self.cli("status", code=3)
        result = self.cli("upgrade", "--apply")
        self.assertEqual(result["status"], "upgraded")
        self.assertTrue((Path(result["backup"]) / "manifest.json").is_file())
        with contextlib.closing(core.connect_db(self.root)) as db, db:
            db.execute("DELETE FROM chunks_fts WHERE file_id='1'")
        self.assertIn("rebuild_fts", self.cli("repair", 1)["actions"])
        self.cli("check", code=3)
        self.cli("repair", 1, "--apply")
        self.assertTrue(self.cli("check")["ok"])

    def test_allowlist_and_disabled_collections(self):
        catalog = self.base / "catalog.json"
        other = shutil.copytree(self.template, self.base / "other")
        for key, path in (("a", self.root), ("b", other)):
            self.cli("collections", "add", key, path, catalog=catalog)
        self.assertEqual(len(self.cli("collections", "list", catalog=catalog)["collections"]), 2)
        hits = self.cli("search", "London", catalog=catalog)["results"]
        self.assertEqual({row["document_id"] for row in hits}, {"a:3", "b:3"})
        self.cli("collections", "disable", "b", catalog=catalog)
        self.assertEqual([x["collection"] for x in self.cli("search", "London", catalog=catalog)["results"]], ["a"])
        self.cli("collections", "enable", "b", catalog=catalog)
        with self.assertRaises(core.DocIndexError):
            mcp_server.execute_collections({"a": self.root}, "document_search", {"query": "London", "collections": ["b"]})

    def test_watch_and_statistics(self):
        (self.root / "items.csv").unlink()
        result = self.cli("watch", "--once", "--strict")
        self.assertEqual(result["update"]["deleted"], 1)
        self.assertEqual(self.cli("stats", "--overview")["totals"]["files"], 2)
        self.assertEqual(self.cli("quality")["checked"], 2)
        self.assertEqual(self.cli("list", "--limit", 1)["next_offset"], 1)

    def test_expression_paging_and_saved_query(self):
        query = "(red NEAR/2 chair) AND arriv*"
        first = self.cli("search", query, "--expression", "--offset", 0, "--limit", 1, "--save-query", "chairs")
        self.assertEqual(first["next_offset"], 1)
        self.assertEqual(self.cli("queries")["results"][0]["name"], "chairs")
        second = self.cli("query", "chairs", "--offset", 1)
        self.assertNotEqual(first["results"][0]["file_id"], second["results"][0]["file_id"])
        self.cli("search", "red AND (", "--expression", code=2)
        self.assertTrue(self.cli("search", "chairs", "--morphology")["results"])
        self.assertTrue(self.cli("search", "chaor", "--fuzzy")["results"])

    def test_sections_and_tables(self):
        sections = self.cli("outline", 1)["sections"]
        content = self.cli("section", 1, sections[-1]["chunk_id"])
        self.assertIn("today", content["text"])
        self.assertEqual(content["source_locator"]["line_start"], 4)
        table = self.cli("tables", 3, "--table-id", 1, "--column", 2, "--contains", "paris")
        self.assertEqual(table["rows"], [["Bob", "Paris"]])
        self.assertEqual(table["headers"], ["Name", "City"])

    def test_revision_evidence_and_similarity(self):
        self.assertEqual(self.cli("duplicates", "--similar", "--threshold", 0.3)["results"][0]["member_count"], 2)
        for command in ("versions", "related"):
            self.assertEqual(self.cli(command, 1, "--threshold", 0.3)["results"][0]["file_id"], 2)
        for mode in ("lines", "sections", "fields"):
            comparison = self.cli("compare", 1, 2, "--mode", mode)
            self.assertIn("15000", str(comparison))
            self.assertIn("16000", str(comparison))
        (self.root / "contract.md").write_text("new revision")
        self.cli("compare", 1, 2, code=3)

    def test_decisions_are_revision_specific(self):
        report = self.cli("relations", 1)
        self.assertEqual(report["results"][0]["file_id"], 2)
        self.assertEqual(self.cli("related", "--inn", "1234567890")["total"], 2)
        self.assertEqual(self.cli("timeline", 1)["total"], 2)
        missing = self.cli("missing", 1, "--require", "act")["results"]
        self.assertEqual(missing[0]["shortfall"], 1)
        hashes = ["--left-hash", report["anchor"]["source_hash"], "--right-hash", report["results"][0]["source_hash"]]
        self.cli("relation", 1, 2, "rejected", *hashes)
        self.assertEqual(self.cli("relations", 1)["total"], 0)
        self.assertEqual(self.cli("relations", 1, "--include-rejected")["total"], 1)
        (self.root / "contract_v2.md").write_text("updated")
        self.cli("update")
        self.cli("relation", 1, 2, "confirmed", *hashes, code=3)

    def test_registry_exports_are_exclusive(self):
        args = ["registry", "--fields", "inn,amounts", "--all"]
        report = self.cli(*args)
        self.assertEqual(report["total"], 3)
        self.assertIn("1234567890", str(report["results"]))
        for fmt in ("json", "jsonl", "csv", "markdown"):
            dest = self.base / ("report." + fmt)
            self.cli(*args, "--export", fmt, "--output", dest)
            before = dest.read_bytes()
            self.assertIn(b"1234567890", before)
            self.cli(*args, "--export", fmt, "--output", dest, code=2)
            self.assertEqual(dest.read_bytes(), before)

    def test_backup_rejects_nested_paths_and_manifest_changes(self):
        self.cli("backup", self.root / "nested", code=3)
        dest = self.base / "snapshot"
        self.cli("backup", dest)
        manifest = dest / "manifest.json"
        original = manifest.read_bytes()
        for data in ("{}", "invalid"):
            manifest.write_text(data)
            self.cli("restore", dest, code=3)
        manifest.write_bytes(original)
        (dest / "unexpected.txt").write_text("extra")
        self.cli("restore", dest, code=3)
        self.assertTrue(self.cli("check")["ok"])

    def test_failed_install_rolls_back_and_failed_copy_cleans_stage(self):
        from unittest.mock import patch
        snap = self.base / "backup"
        with patch("index_backup._copy_file", side_effect=OSError("disk full")):
            self.cli("backup", snap, code=3)
        self.assertFalse(snap.exists())
        self.cli("backup", snap)
        original = Path.rename

        def fail_install(path, destination):
            if path.name == ".doc-index" and path.parent != self.root:
                raise OSError("install failed")
            return original(path, destination)

        with patch.object(Path, "rename", fail_install):
            self.cli("restore", snap, "--apply", code=3)
        self.assertEqual(self.cli("list")["total"], 3)
        self.assertTrue(self.cli("check")["ok"])

    def test_database_guards(self):
        root = self.base / "broken"
        state = root / ".doc-index"
        state.mkdir(parents=True)
        for action in (core.connect_db, core.ensure_current_schema):
            with self.assertRaises(core.DocIndexError):
                action(root)
        self.cli("check", root=root, code=3)
        (state / "index.db").write_bytes(b"")
        for action in (core.connect_db, core.ensure_current_schema):
            with self.assertRaises(core.DocIndexError):
                action(root)
        with contextlib.closing(core.connect_db(self.root)) as db, db:
            db.execute("UPDATE schema_meta SET value='999' WHERE key='schema_version'")
        for action in (core.ensure_current_schema, core.create_database):
            with self.assertRaises(core.DocIndexError):
                action(self.root)
        self.assertEqual(self.cli("upgrade", code=3)["status"], "blocked")

    def test_bad_cache_does_not_replace_good_chunks(self):
        from unittest.mock import patch
        self.cli("text", 999, code=4)
        self.cli("repair", 999, code=4)
        self.cli("repair", 0, code=2)
        cache = next((self.root / ".doc-index/parsed").glob("1-*.md"))
        cache.unlink()
        with patch("index_cache.write_cache", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(core.DocIndexError, "disk full"):
                core.get_full_text(self.root, 1)
        self.assertEqual(self.cli("check", code=3)["issues"][0]["code"], "cache")
        self.assertEqual(self.cli("search", "today", "--exact")["results"][0]["file_id"], 1)
        self.cli("repair", 1, "--apply")
        self.assertTrue(self.cli("check")["ok"])

    def test_document_limits_and_format_configuration(self):
        config = self.root / ".doc-index/config.json"
        settings = json.loads(config.read_text(encoding="utf-8"))
        settings.update(max_source_bytes=50, supported_extensions=[".md"])
        config.write_text(json.dumps(settings), encoding="utf-8")
        self.cli("update", "--add-format", "unknown", code=2)
        report = self.cli("update", "--add-format", "csv", "--strict", code=1)
        self.assertEqual(report["failed"], 2)
        self.assertEqual(self.cli("errors", "--kind", "parse")["total"], 2)
        self.assertEqual(self.cli("update", "--add-format", "all")["discovered"], 3)

    def test_extraction_and_manual_corrections(self):
        config = self.root / ".doc-index/config.json"
        settings = json.loads(config.read_text(encoding="utf-8"))
        settings["extraction"] = {"fields": {
            "price": {"type": "number", "regex": "Сумма ([0-9]+)"},
            "department": {"type": "string"}, "due": {"type": "date"},
        }}
        config.write_text(json.dumps(settings), encoding="utf-8")
        self.assertIn("15000", str(self.cli("extract", 1, "--save")))
        digest = self.cli("get", 1)["source_hash"]
        path = self.base / "manual.json"
        args = ["annotate", 1, "--input", path, "--source-hash"]
        path.write_text(json.dumps({"fields": {"due": "2026-02-31"}}))
        self.cli(*args, digest, code=2)
        fields = {"price": "14,50", "department": "East", "due": "2026-02-28"}
        path.write_text(json.dumps({"fields": fields, "tags": ["priority"], "category": "contract"}))
        self.cli(*args, "0" * 64, code=3)
        self.assertIn("14.5", str(self.cli(*args, digest)["manual"]))
        self.assertEqual(self.cli("list", "--tag", "priority", "--where", "department=East")["total"], 1)
        self.assertEqual(self.cli("registry", "--sum-field", "price", "--group-by", "department")
                         ["totals"]["sums"][0]["sum"], "14.5")

    def test_mcp_archive_views_and_batches(self):
        def call(name, **kwargs):
            return mcp_server.execute(self.root, "document_" + name, kwargs, False)

        self.assertEqual(call("registry", totals_only=True)["documents"], 3)
        self.assertEqual(call("quality")["checked"], 3)
        self.assertEqual(call("list", ext=["md"])["total"], 2)
        self.assertEqual(call("stats")["totals"]["files"], 3)
        self.assertEqual(call("tables", file_id=3, table_id=1)["headers"], ["Name", "City"])
        self.assertIn("15000", str(call("extract", file_id=1, field="amounts")))
        self.assertEqual(call("relations", file_id=1)["total"], 1)
        self.assertEqual(call("timeline", file_id=1)["total"], 2)
        self.assertTrue(call("missing", file_id=1, require=["act"])["results"])
        self.assertEqual(call("related", inn="1234567890")["total"], 2)
        self.assertTrue(call("compare", left_id=1, right_id=2)["changes"])
        self.assertTrue(call("versions", file_id=1, threshold=0.3)["results"])
        self.assertTrue(call("duplicates", similar=True, threshold=0.3)["results"])
        self.assertIn("today", call("collect", query="today")["quotes"][0]["text"])
        section = call("outline", file_id=1)["sections"][-1]
        args = dict(file_id=1, chunk_id=section["chunk_id"])
        self.assertIn("today", call("section", **args)["text"])
        self.assertEqual(len(call("context", **args)["chunks"]), 2)
        items = call("multi_get", files=[{"file_id": 1}, {"file_id": 999}])["items"]
        self.assertIn("today", items[0]["text"])
        self.assertIn("error", items[1])
        self.assertEqual(len(call("batch_search", queries=[{"query": "London"}, {"query": "red"}])["items"]), 2)

    def test_structured_long_paragraphs_preserve_text(self):
        from structured_chunks import split_ranges
        for word in ("line\n\n", "a" * 200, "Example sentence. ", "line\n", "chair "):
            body = word * 180
            ranges = list(split_ranges(body, 180, 20))
            self.assertGreater(len(ranges), 1)
            covered = set()
            for start, stop in ranges:
                self.assertTrue(0 <= start < stop <= len(body))
                covered.update(range(start, stop))
            self.assertFalse(any(i not in covered for i, char in enumerate(body) if not char.isspace()))

    def test_pdf_page_review(self):
        try:
            from pypdf import PdfWriter
        except ImportError:
            self.skipTest("requires pypdf")
        root = self.base / "pdf"
        root.mkdir()
        core.init_index(root)
        cfg = root / ".doc-index/config.json"
        data = json.loads(cfg.read_text(encoding="utf-8"))
        data["pdf"]["parser"] = "pypdf"
        cfg.write_text(json.dumps(data), encoding="utf-8")
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=300)
        writer.write(root / "empty.pdf")
        self.cli("update", root=root)
        self.assertEqual(self.cli("pdf-review", 1, 1, root=root)["page_count"], 1)
        self.cli("pdf-review", 1, 2, root=root, code=3)

    def test_spreadsheet_report_and_table(self):
        try:
            import openpyxl
        except ImportError:
            self.skipTest("requires openpyxl")
        dest = self.root / "report.xlsx"
        self.cli("list", "--export", "xlsx", "--output", dest)
        wb = openpyxl.load_workbook(dest)
        self.assertEqual(wb.active.max_row, 4)
        wb.close()
        self.cli("update", "--strict")
        file_id = self.cli("list", "--ext", "xlsx")["results"][0]["file_id"]
        self.assertIn("contract.md", str(self.cli("tables", file_id, "--table-id", 1)["rows"]))
