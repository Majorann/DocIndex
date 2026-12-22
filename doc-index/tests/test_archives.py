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

    def test_package_entry_points_and_script_interoperability(self):
        # Load the same directory as a package, just as setuptools does in the wheel.
        import importlib.util
        scripts = Path(core.__file__).parent
        name = "archive_test_package"
        spec = importlib.util.spec_from_file_location(name, scripts / "__init__.py")
        package = importlib.util.module_from_spec(spec)
        sys.modules[name] = package
        try:
            spec.loader.exec_module(package)
            api = importlib.import_module(name + ".doc_index")
            server = importlib.import_module(name + ".mcp_server")
            parser = api.build_parser()

            def run(*tokens):
                return api.run(parser.parse_args(["--root", str(self.root), *tokens, "--json"]))

            self.assertEqual(api.VERSION, core.VERSION)
            self.assertEqual(run("verify")["status"], "success")
            self.assertTrue(run("check")["ok"])
            self.assertEqual(run("upgrade")["status"], "current")
            self.assertEqual(run("repair", "1")["status"], "healthy")
            self.assertEqual(run("watch", "--once")["status"], "success")
            self.assertEqual(run("update", "--extract")["extraction_failed"], 0)
            self.assertEqual(run("registry")["total"], 3)
            self.assertEqual(run("list")["total"], 3)
            self.assertEqual(run("stats")["totals"]["files"], 3)
            self.assertEqual(run("outline", "1")["total"], 2)
            self.assertIn("red", run("section", "1", "2")["text"])
            self.assertEqual(run("tables", "3", "--table-id", "1")["total"], 2)
            self.assertEqual(run("quality")["checked"], 3)
            self.assertTrue(run("relations", "1")["results"])
            self.assertTrue(run("versions", "1", "--threshold", "0.3")["results"])
            self.assertTrue(run("compare", "1", "2")["changes"])
            self.assertTrue(run("duplicates", "--similar", "--threshold", "0.3")["results"])
            self.assertTrue(run("search", "red AND chair", "--expression")["results"])
            self.assertTrue(run("search", "chairs", "--morphology")["results"])
            hit = run("collect", "today")["quotes"][0]
            args = {k: hit[k] for k in ("file_id", "chunk_id", "source_hash")}
            self.assertEqual(server.execute(self.root, "document_evidence", args, False)["text"], hit["text"])
            self.assertEqual(run("text", "1")["text"], self.cli("text", 1)["text"])
        finally:
            for key in list(sys.modules):
                if key == name or key.startswith(name + "."):
                    del sys.modules[key]

    def test_lock_timeout_and_recovery(self):
        state = self.root / ".doc-index"
        with core.index_lock(state):
            with self.assertRaises(core.DocIndexError) as caught:
                with core.index_lock(state, timeout=0.01):
                    self.fail("concurrent writer acquired lock")
        self.assertEqual(caught.exception.exit_code, 5)
        self.assertTrue(self.cli("check")["ok"])

    def test_invalid_store_is_diagnosed(self):
        state = self.root / ".doc-index"
        empty = self.base / "empty"
        empty.mkdir()
        self.cli("upgrade", root=empty, code=3)
        self.cli("repair", 1, root=empty, code=3)
        with contextlib.closing(core.connect_db(self.root)) as db, db:
            db.execute("DROP TABLE embeddings")
        issues = self.cli("check", code=3)["issues"]
        self.assertIn("schema_table", [issue["code"] for issue in issues])
        (state / "config.json").write_text("{")
        (state / "index.db").write_bytes(b"not sqlite")
        issues = self.cli("check", code=3)["issues"]
        self.assertEqual({issue["code"] for issue in issues}, {"configuration", "sqlite_error"})

    def test_cache_legacy_and_missing_artifacts(self):
        state = self.root / ".doc-index"
        cache = next((state / "parsed").glob("1-*.md"))
        old = cache.with_name(cache.stem.rsplit("-", 1)[0] + ".md")
        cache.rename(old)
        with contextlib.closing(core.connect_db(self.root)) as db, db:
            db.execute("UPDATE files SET full_text_path=? WHERE id=1", ("parsed/" + old.name,))
        self.assertIn("checksum", str(self.cli("check", code=3)["issues"]))
        self.assertIn("today", self.cli("text", 1)["text"])
        self.assertTrue(cache.exists())
        self.assertEqual(self.cli("cache-prune")["orphaned"], 1)
        self.assertTrue(old.exists())
        self.assertEqual(self.cli("cache-prune", "--apply")["deleted"], 1)
        self.assertTrue(cache.exists())
        shutil.rmtree(state / "parsed")
        self.assertEqual(self.cli("cache-prune")["orphaned"], 0)
        self.assertIn("today", self.cli("text", 1)["text"])

    def test_source_disappearing_and_scan_limits(self):
        with self.assertRaises(core.DocIndexError):
            core.scan_tree(self.root, dict(core.DEFAULT_CONFIG, max_scan_entries=1))
        self.assertTrue(core.scan_tree(self.base / "missing", core.DEFAULT_CONFIG)[2])
        (self.root / "contract.md").unlink()
        self.cli("text", 1, code=3)
        with contextlib.closing(core.connect_db(self.root)) as db, db:
            db.execute("UPDATE files SET relative_path='../outside.md' WHERE id=1")
        self.assertIn("Invalid or redirected", self.cli("text", 1, code=3)["error"]["message"])

    def test_bounded_quotes_refuse_replaced_sources(self):
        from document_collect import collect
        path = self.root / "long.txt"
        path.write_text("before " * 400 + "uniquequote " + "after " * 400)
        self.cli("update")
        hits = core.search_index(self.root, "uniquequote", 5)
        packet = collect(self.root, hits, max_tokens=256)
        self.assertLessEqual(packet["estimated_tokens"], 256)
        self.assertTrue(packet["truncated"])
        self.assertIn("uniquequote", packet["quotes"][0]["text"])
        path.write_text("unrelated")
        stale = collect(self.root, hits)
        self.assertFalse(stale["quotes"])
        self.assertEqual(stale["skipped"]["unverified"], 1)

    def test_long_embedding_windows_include_the_tail(self):
        from types import SimpleNamespace

        class Tokenizer:
            def __call__(self, value, **kwargs):
                return {"input_ids": list(value)}

            def decode(self, tokens, **kwargs):
                return "".join(tokens)

        model = SimpleNamespace(max_seq_length=64, tokenizer=Tokenizer())
        source = "0123456789" * 30 + "last"
        windows = list(core.embedding_windows(model, source, "query: "))
        self.assertEqual(sum(weight for _, weight in windows), len(source))
        self.assertTrue(windows[-1][0].endswith("last"))
        self.assertTrue(all(len(text) + 7 <= 64 for text, _ in windows))
        model.max_seq_length = 4
        with self.assertRaises(core.DocIndexError):
            list(core.embedding_windows(model, source, "query: "))

    def test_hash_retries_and_exclusions(self):
        from unittest.mock import patch
        path = self.root / "items.csv"
        before = path.stat()
        path.write_text("changed")
        after = path.stat()
        with patch.object(Path, "stat", side_effect=[before, after, before, after]):
            with self.assertRaisesRegex(core.ParserError, "changed"):
                core.hash_stable_file(path)
        (self.root / "~$note.txt").write_text("excluded")
        paths = {f.filename for f in core.scan_tree(self.root, core.DEFAULT_CONFIG)[1]}
        self.assertNotIn("~$note.txt", paths)

    def test_metadata_validates_custom_values_and_evidence(self):
        cfg = self.root / ".doc-index/config.json"
        data = json.loads(cfg.read_text(encoding="utf-8"))
        data["extraction"] = {"fields": {"price": {"type": "number"}}}
        cfg.write_text(json.dumps(data), encoding="utf-8")
        item = {"value": 15000, "confidence": 1, "chunk_id": 1, "quote": "Сумма 15000 рублей."}
        export = core.enrichment_payload(self.root, 1, 2000)
        payload = {"summary": "Contract", "document_type": "contract", "version": export["version"],
                   "schema_fingerprint": export["schema_fingerprint"],
                   "custom_fields": {"price": [{**item, "raw": "15000"}]},
                   "amounts": [{**item, "currency": "RUB", "role": "Total"}]}
        path = self.base / "input.json"

        def apply(value):
            path.write_text(json.dumps(value), encoding="utf-8")
            return core.apply_metadata(self.root, 1, str(path), "example")

        for changes in ({"schema_fingerprint": "obsolete"}, {"custom_fields": {"unknown": []}},
                        {"summary": ""}, {"document_type": ""}, {"amounts": [None]}, {"amounts": "abc"},
                        {"unexpected": True}, {"custom_fields": {"price": [item, item]}},
                        {"custom_fields": {"price": [{**item, "raw": "99"}]}},
                        {"custom_fields": {"price": [{**item, "value": "invalid"}]}}):
            with self.subTest(changes=changes), self.assertRaises(core.DocIndexError):
                apply({**payload, **changes})
        for key, invalid in (("role", ""), ("currency", 1), ("quote", ""), ("chunk_id", 999),
                             ("confidence", 2), ("value", True), ("value", "")):
            with self.subTest(key=key), self.assertRaises(core.DocIndexError):
                apply({**payload, "amounts": [{**item, key: invalid}]})
        apply(payload)
        metadata = self.cli("get", 1)["metadata"]
        self.assertEqual(metadata["amounts"][0]["role"], "total")
        self.assertEqual(metadata["custom_fields"]["price"][0]["value"], "15000")
        self.assertIn("extracted", metadata)

    def test_search_rejects_ambiguous_options(self):
        for options in ({"field": "bad"}, {"offset": 500}, {"mode": "metadata", "exact": True},
                        {"keyword_weight": float("inf")}, {"max_per_file": 2, "group_by_file": True},
                        {"morphology": True, "exact": True}, {"mode": "semantic", "expression": True}):
            with self.subTest(options=options), self.assertRaises(core.DocIndexError):
                core.search_index(self.root, "red", 5, **options)
        self.assertEqual(core.search_index(self.root, " ", 5, explain=True)["results"], [])
        for expr in ("red AND", "(red OR", "red NOT", "red NEAR/9999 chair", 'red OR "chair', "red " * 2049):
            with self.subTest(expr=expr), self.assertRaises(core.DocIndexError):
                core.search_index(self.root, expr, 5, expression=True)

    def test_watch_interrupt_and_limits(self):
        from unittest.mock import patch
        from document_watch import watch
        events = []
        with patch("document_watch.time.sleep", side_effect=KeyboardInterrupt):
            result = watch(self.root, settle=0, emit=events.append)
        self.assertEqual(result["status"], "interrupted")
        self.assertEqual([event["event"] for event in events], ["update", "stopped"])
        for args in ({"interval": 0}, {"settle": -1}, {"embed_limit": -1}):
            with self.assertRaises(core.DocIndexError):
                watch(self.root, once=True, **args)

    def test_markdown_and_pdf_tables_keep_row_locations(self):
        import document_tables
        body = "# Header\n~~~\nA|B\n---|---\nignore|this\n~~~\nA|B\n---|---\nleft\\|right|value\n"
        (self.root / "table.md").write_text(body, encoding="utf-8")
        self.cli("update")
        fid = self.cli("search", "left", "--exact")["results"][0]["file_id"]
        self.assertEqual(self.cli("tables", fid)["total"], 1)
        self.assertEqual(self.cli("tables", fid, "--table-id", 1)["rows"], [["left|right", "value"]])
        self.cli("tables", fid, "--table-id", 1, "--column", 3, "--contains", "x", code=2)
        pdf = b"preamble\n<!-- source_page: 1 -->\nA|B\n---|---\na|1\n<!-- source_page: 2 -->\nA|B\n---|---\nb|2\n"
        events = list(document_tables._events(io.BytesIO(pdf), ".pdf", {}, len(pdf)))
        self.assertEqual([(cells, loc["page"]) for head, _, cells, loc in events if not head],
                         [(["a", "1"], 1), (["b", "2"], 2)])

    def test_synonyms_are_validated_and_searchable(self):
        path = self.base / "synonyms.json"
        path.write_text(json.dumps({"seat": ["red chair"]}))
        hits = self.cli("search", "seat", "--synonyms", path, "--explain")["results"]
        self.assertEqual({hit["file_id"] for hit in hits}, {1, 2})
        for invalid in ([], {"a b": ["x"]}, {"a": []}, {"a": ['"']}):
            path.write_text(json.dumps(invalid))
            self.cli("search", "a", "--synonyms", path, code=2)

    def test_embedding_provider_failures_are_explicit(self):
        from unittest.mock import Mock
        for response in ([], [[]], [[float("nan")]], [[0, 0]]):
            model = Mock(tokenizer=None)
            model.encode.return_value = response
            with self.assertRaises(core.DocIndexError):
                core.encode_vectors(model, ["test"], core.DEFAULT_CONFIG, query=False)
        model.encode.side_effect = RuntimeError("offline")
        with self.assertRaisesRegex(core.DocIndexError, "offline"):
            core.encode_vectors(model, ["test"], core.DEFAULT_CONFIG, query=True)

    def test_folder_enrichment_invalid_inputs_leave_index_unchanged(self):
        for action, args in (
            (core.folder_pending, (0,)), (core.enrichment_pending, (0,)),
            (core.enrichment_payload, (1, 0)), (core.enrichment_payload, (1, 100, -1)),
            (core.enrichment_payload, (999, 100)), (core.folder_payload, (1, 0)),
            (core.folder_payload, (1, 10, -1)), (core.folder_payload, (999, 10)),
            (core.get_file, (999,)),
        ):
            with self.subTest(action=action, args=args), self.assertRaises(core.DocIndexError):
                action(self.root, *args)
        path = self.base / "input.json"
        for text in ("{", "{}", '{"content_hash":"old","summary":" "}', '{"content_hash":"old","summary":"test"}'):
            path.write_text(text)
            with self.assertRaises(core.DocIndexError):
                core.apply_folder_summary(self.root, 999, str(path), "example")
        self.assertTrue(self.cli("check")["ok"])

    def test_mcp_scope_and_invalid_batches(self):
        roots = {"a": self.root}
        allowed = mcp_server.collection_tools(roots)
        self.assertNotIn("document_update", allowed)
        dispatch = mcp_server.execute_collections
        self.assertEqual(dispatch(roots, "document_collections", {})["collections"], ["a"])
        hit = dispatch(roots, "document_search", {"query": "London", "compact": True})["results"][0]
        self.assertEqual(hit["document_id"], "a:3")
        response = dispatch(roots, "document_text", {"collection": "a", "file_id": 3})
        self.assertIn("London", response["text"])
        for action, args in (("document_embed", {}), ("document_text", {"collection": "b"}),
                             ("document_batch_search", {"collection": "a", "queries": [{"query": "a", "limit": 15}]*2}),
                             ("document_registry", {"collection": "a", "totals_only": True, "offset": 1})):
            with self.subTest(action=action), self.assertRaises(core.DocIndexError):
                dispatch(roots, action, args)

    def test_invalid_configuration_does_not_change_archive(self):
        path = self.root / ".doc-index/config.json"
        original = json.loads(path.read_text(encoding="utf-8"))
        invalid = [
            {"root": ".."}, {"pdf": 1}, {"supported_extensions": ["txt"]}, {"exclude": None},
            {"exclude": [""]}, {"max_scan_entries": 0}, {"chunk_strategy": "bad"},
            {"chunk_overlap_tokens": original["chunk_tokens"]}, {"parser_timeout_seconds": -1},
            {"parser_memory_bytes": sys.maxsize + 1}, {"text_encoding": ""}, {"text_encoding": "unknown_codec"},
            {"pdf": {"ocr_enabled": 1}}, {"pdf": {"parser": "other"}}, {"pdf": {"selective_ocr": True}},
            {"pdf": {"selective_ocr": 1}}, {"pdf": {"document_timeout_seconds": 0}},
            {"embeddings": {"enabled": "true"}}, {"embeddings": {"batch_size": 0}},
            {"embeddings": {"device": ""}}, {"embeddings": {"cache_folder": 3}},
        ]
        for change in invalid:
            path.write_text(json.dumps({**original, **change}))
            with self.subTest(change=change), self.assertRaises(core.DocIndexError):
                core.update_index(self.root)
        path.write_text(json.dumps(original))
        self.assertTrue(self.cli("check")["ok"])

    def test_embedding_limits_are_checked_before_loading_model(self):
        for options in ({"limit": 0}, {"force": True}, {"file_id": 1, "force": True, "limit": 1},
                        {"file_id": 999}):
            with self.subTest(options=options), self.assertRaises(core.DocIndexError):
                core.embed_index(self.root, **options)
        path = self.root / ".doc-index/config.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["embeddings"]["enabled"] = False
        path.write_text(json.dumps(config))
        self.assertFalse(core.embed_index(self.root)["enabled"])

    def test_pdf_quality_reports_blank_pages(self):
        try:
            from pypdf import PdfWriter
            from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
        except ImportError:
            self.skipTest("requires pypdf")
        root = self.base / "pages"
        root.mkdir()
        core.init_index(root)
        cfg = root / ".doc-index/config.json"
        config = json.loads(cfg.read_text(encoding="utf-8"))
        config["pdf"]["parser"] = "pypdf"
        cfg.write_text(json.dumps(config))
        writer = PdfWriter()
        page = writer.add_blank_page(width=400, height=400)
        font = DictionaryObject({NameObject(k): NameObject(v) for k, v in
                                 [("/Type", "/Font"), ("/Subtype", "/Type1"), ("/BaseFont", "/Helvetica")]})
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
        stream = DecodedStreamObject()
        stream.set_data(b"BT /F1 14 Tf 20 300 Td (The library opens on Monday) Tj ET")
        page.replace_contents(stream)
        writer.add_blank_page(width=400, height=400)
        writer.write(root / "pages.pdf")
        self.cli("update", "--strict", root=root)
        report = self.cli("quality", "--file-id", 1, root=root)["results"][0]
        self.assertEqual(report["pages_with_text"], 1)
        pages = self.cli("quality", "--file-id", 1, "--pages", root=root)["results"]
        self.assertEqual(pages[0]["method"], "text_layer")
        self.assertIn("missing_page_text", pages[1]["issues"])
        for query in ("library", "absentword"):
            packet = mcp_server.execute(root, "document_explore", {"query": query}, False)
            self.assertEqual(packet["status"], "incomplete")
            self.assertEqual(packet["coverage"]["partial_pdfs"], 1)
        review = mcp_server.execute(root, "document_pdf_review", {"file_id": 1, "page": 1}, False)
        self.assertIn("library", review["text_layer"]["text"])
        self.cli("quality", "--pages", root=root, code=2)
