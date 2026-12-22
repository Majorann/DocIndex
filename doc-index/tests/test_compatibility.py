from __future__ import annotations

import contextlib
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))

import doc_index
import document_sections
import index_config
import index_writer
import structured_metadata


class FingerprintTests(unittest.TestCase):
    def test_readers_are_scoped_to_formats_and_zip_uses_all_allowed_formats(self):
        config = copy.deepcopy(index_config.DEFAULT_CONFIG)
        config["pdf"]["parser"] = "pypdf"
        versions = dict.fromkeys(
            ("pypdf", "openpyxl", "xlrd", "pillow", "docling", "rapidocr",
             "striprtf", "olefile", "python-oxmsg"), "initial"
        )
        with mock.patch.object(index_config, "package_version", side_effect=versions.get):
            formats = config["supported_extensions"]
            original = {ext: index_config.pipeline_fingerprint(config, ext) for ext in formats}
            for package, affected in (
                ("pypdf", {".pdf"}),
                ("openpyxl", {".xlsx"}),
                ("xlrd", {".xls"}),
                ("pillow", {ext for ext, kind in index_config.EXTRA_TYPES.items() if kind == "image"}),
                ("striprtf", {".doc", ".rtf"}),
                ("olefile", {".doc", ".msg"}),
                ("python-oxmsg", {".msg"}),
            ):
                with self.subTest(package=package), mock.patch.dict(versions, {package: "upgraded"}):
                    changed = {ext for ext in formats
                               if index_config.pipeline_fingerprint(config, ext) != original[ext]}
                    self.assertEqual(changed, affected | {".zip"})

            config["supported_extensions"] = [".zip", ".txt"]
            zip_hash = index_config.pipeline_fingerprint(config, ".zip")
            self.assertNotEqual(zip_hash, original[".zip"])
            with mock.patch.dict(versions, {"pypdf": "upgraded", "openpyxl": "upgraded"}):
                self.assertEqual(index_config.pipeline_fingerprint(config, ".zip"), zip_hash)
            config["text_encoding"] = "utf-8"
            self.assertNotEqual(index_config.pipeline_fingerprint(config, ".zip"), zip_hash)


class IndexCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.root / ".doc-index"
        self.config_path = self.state / "config.json"
        self.versions = {"pypdf": "before"}
        self.enterContext(mock.patch.object(index_config, "package_version", side_effect=self.versions.get))

    def configure(self, edit):
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        edit(config)
        self.config_path.write_text(json.dumps(config), encoding="utf-8")

    def snapshot(self):
        with contextlib.closing(doc_index.connect_db(self.root)) as db:
            row = dict(db.execute("SELECT * FROM files").fetchone())
            chunks = [tuple(chunk) for chunk in db.execute("SELECT * FROM chunks ORDER BY chunk_index")]
        return row, chunks

    def prepare_text(self):
        (self.root / "note.txt").write_text("Price 15000.", encoding="utf-8")
        self.assertEqual(doc_index.init_index(self.root)["status"], "success")

        def setup(config):
            config["pdf"]["parser"] = "pypdf"
            config["extraction"] = {"fields": {"price": {"type": "number", "regex": "Price ([0-9]+)"}}}

        self.configure(setup)
        doc_index.update_index(self.root)
        structured_metadata.extract(self.root, 1, save=True)
        self.assertIn("15000", self.snapshot()[0]["metadata_json"])

    def restore_legacy_fingerprint(self):
        row, _ = self.snapshot()
        config = index_config.load_config(self.root)
        fingerprint = index_config.legacy_fingerprint(config, ".txt")
        self.assertNotEqual(row["pipeline_fingerprint"], fingerprint)
        relative = index_writer.write_cache(self.state, row["id"], row["source_hash"], fingerprint, "Price 15000.")
        with contextlib.closing(doc_index.connect_db(self.root)) as db, db:
            db.execute(
                "UPDATE files SET pipeline_fingerprint=?, full_text_pipeline_fingerprint=?, full_text_path=?",
                (fingerprint, fingerprint, relative),
            )

    def assert_preserved(self, before, previous_chunks, old_cache):
        after, chunks = self.snapshot()
        self.assertEqual(chunks, previous_chunks)
        for key in ("id", "source_hash", "metadata_json", "full_text_status"):
            self.assertEqual(after[key], before[key], key)
        expected = index_config.pipeline_fingerprint(index_config.load_config(self.root), ".txt")
        self.assertEqual(after["pipeline_fingerprint"], expected)
        self.assertEqual(after["full_text_pipeline_fingerprint"], expected)
        self.assertEqual((self.state / after["full_text_path"]).read_bytes(), old_cache)
        self.assertEqual(doc_index.get_full_text(self.root, after["id"])["text"], "Price 15000.")

    def check_legacy_refresh(self, *, changed_environment):
        self.prepare_text()
        self.restore_legacy_fingerprint()
        before, chunks = self.snapshot()
        self.assertTrue(chunks)
        old_cache = (self.state / before["full_text_path"]).read_bytes()
        if changed_environment:
            self.versions["pypdf"] = "after"
            self.assertNotEqual(
                before["pipeline_fingerprint"],
                index_config.legacy_fingerprint(index_config.load_config(self.root), ".txt"),
            )
        with mock.patch.object(index_writer, "parse_stable_document",
                               wraps=index_writer.parse_stable_document) as parse:
            result = doc_index.update_index(self.root)
            self.assertEqual(parse.call_count, int(changed_environment))
        self.assertEqual(result["status"], "success")
        self.assertNotEqual(self.snapshot()[0]["full_text_path"], before["full_text_path"])
        self.assert_preserved(before, chunks, old_cache)

    def test_legacy_update_transfers_cache_without_reparsing(self):
        self.check_legacy_refresh(changed_environment=False)

    def test_legacy_ocr_requires_fresh_parse_and_tracks_image_timeout(self):
        config = json.loads(json.dumps(index_config.DEFAULT_CONFIG))
        config["pdf"].update(parser="pypdf", selective_ocr=True, ocr_enabled=True)
        for ext in (".pdf", ".png", ".zip"):
            digest = index_config.legacy_fingerprint(config, ext)
            self.assertFalse(index_config.compatible_legacy(config, ext, digest))
        original = index_config.pipeline_fingerprint(config, ".png")
        config["pdf"]["document_timeout_seconds"] += 1
        self.assertNotEqual(index_config.pipeline_fingerprint(config, ".png"), original)

    def test_cache_transfer_failure_preserves_previous_revision_until_retry(self):
        self.prepare_text()
        self.restore_legacy_fingerprint()
        before, chunks = self.snapshot()
        with mock.patch.object(index_writer, "write_cache", side_effect=OSError("disk full")):
            for version in ("before", "after"):
                self.versions["pypdf"] = version
                result = doc_index.update_index(self.root)
                self.assertEqual((result["status"], result["cache_failed"]), ("partial", 1))
                self.assertIn("disk full", result["errors"][0])
                after, current = self.snapshot()
                self.assertEqual(current, chunks)
                for key in ("pipeline_fingerprint", "metadata_json", "full_text_path", "lifecycle_status"):
                    self.assertEqual(after[key], before[key])
        self.assertEqual(doc_index.update_index(self.root, verify=True)["status"], "success")
        self.assertEqual(self.snapshot()[0]["metadata_json"], before["metadata_json"])

    def test_unsupported_reader_on_refresh_retains_specific_status(self):
        self.prepare_text()
        self.restore_legacy_fingerprint()
        self.versions["pypdf"] = "after"
        with mock.patch.object(index_writer, "parse_stable_document",
                               side_effect=index_writer.UnsupportedParser("reader unavailable")):
            self.assertEqual(doc_index.update_index(self.root)["status"], "partial")
        self.assertEqual(self.snapshot()[0]["parse_status"], "unsupported")

    def test_legacy_update_with_different_reader_version_reuses_identical_chunks(self):
        self.check_legacy_refresh(changed_environment=True)

    def test_pypdf_upgrade_does_not_invalidate_current_txt(self):
        self.prepare_text()
        before, chunks = self.snapshot()
        old_cache = (self.state / before["full_text_path"]).read_bytes()
        self.versions["pypdf"] = "after"
        with mock.patch.object(index_writer, "parse_stable_document") as parse:
            result = doc_index.update_index(self.root)
            parse.assert_not_called()
        self.assertEqual(result["unchanged"], 1)
        self.assertEqual(self.snapshot()[0]["full_text_path"], before["full_text_path"])
        self.assert_preserved(before, chunks, old_cache)

    def test_chunk_ids_are_not_reused_after_rechunking_or_restoring(self):
        source = self.root / "note.md"
        text = "# uniquealpha\nBody text.\n\n# uniquebeta\nOther text."
        source.write_text(text, encoding="utf-8")
        doc_index.init_index(self.root, chunk_strategy="classic")

        def hit(query):
            return doc_index.search_index(self.root, query, 10, exact=True)["results"][0]

        def section(citation):
            keys = ("file_id", "chunk_id", "source_hash", "chunk_revision")
            return document_sections.section(self.root, **{key: citation[key] for key in keys})

        classic = hit("uniquealpha")
        section(classic)
        self.configure(lambda config: config.update(chunk_strategy="structured"))
        self.assertEqual(doc_index.update_index(self.root)["status"], "success")
        structured = hit("uniquealpha")
        for key in ("file_id", "source_hash"):
            self.assertEqual(classic[key], structured[key], key)
        self.assertGreater(structured["chunk_id"], classic["chunk_id"])
        self.assertNotEqual(classic["chunk_revision"], structured["chunk_revision"])
        section(structured)
        with self.assertRaises(doc_index.DocIndexError):
            section(classic)

        source.unlink()
        self.assertEqual(doc_index.update_index(self.root)["deleted"], 1)
        with self.assertRaises(doc_index.DocIndexError):
            section(structured)
        source.write_text(text, encoding="utf-8")
        self.assertEqual(doc_index.update_index(self.root)["status"], "success")
        restored = hit("uniquealpha")
        for key in ("file_id", "source_hash"):
            self.assertEqual(restored[key], classic[key], key)
        self.assertGreater(restored["chunk_id"], structured["chunk_id"])
        section(restored)
        with self.assertRaises(doc_index.DocIndexError):
            section(classic)
        with self.assertRaises(doc_index.DocIndexError):
            section(structured)
