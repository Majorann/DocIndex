"""Integration checks for graph refresh, archive coverage and competing references."""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import doc_index as core
import document_mentions
import entity_extraction
import document_relations as relations
import index_parsing
import mcp_server
import relation_decisions
import relation_index


class RelationIndexTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(index_parsing, "parse_document", core.parse_document_in_process))
        self.write("a", "Договор № 247 от 01.02.2025\nООО «Маяк» ИНН 1234567890")
        core.init_index(self.root)

    def write(self, name, text):
        (self.root / (name + ".txt")).write_text(text, encoding="utf-8")

    def read(self, tool, fid=1, **args):
        return mcp_server.execute(self.root, "document_" + tool, {"file_id": fid, **args}, False)

    def cli(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = core.main(["--root", str(self.root), *args, "--json"])
        return code, json.loads(output.getvalue())

    def test_graph_index_survives_incremental_edits_and_path_changes(self):
        self.write("b", "Счёт № 12 по договору № 247")
        self.write("c", "Платежное поручение № 2 по счету № 12")
        self.assertEqual(core.update_index(self.root)["relation_files_refreshed"], 2)
        with patch.object(document_mentions, "inspect_document", side_effect=AssertionError("unexpected rescan")):
            self.assertEqual(core.update_index(self.root)["relation_files_refreshed"], 0)
            self.assertEqual(core.update_index(self.root, verify=True)["relation_files_refreshed"], 0)
            self.assertEqual(self.read("relations")["total"], 2)
            self.assertEqual(self.read("missing", require=["payment"], strict=True)["status"], "success")
        (self.root / "b.txt").rename(self.root / "renamed.txt")
        self.assertEqual(core.update_index(self.root)["relation_files_refreshed"], 1)
        self.assertIn("renamed.txt", {r["relative_path"] for r in self.read("relations")["results"]})
        self.write("renamed", "Счёт № 12 по договору № 88. Исправлен.")
        self.assertEqual(core.update_index(self.root)["relation_files_refreshed"], 1)
        self.assertEqual(self.read("relations")["total"], 0)
        (self.root / "renamed.txt").unlink()
        core.update_index(self.root)
        with contextlib.closing(core.connect_db(self.root, read_only=True)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM document_mentions").fetchone()[0], 2)
            self.assertFalse(db.execute("SELECT 1 FROM document_edges WHERE number='88'").fetchall())
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_old_schema_two_is_readable_without_writes_and_update_backfills(self):
        self.write("b", "Счёт № 12 по договору № 247")
        core.update_index(self.root)
        with contextlib.closing(core.connect_db(self.root)) as db, db:
            db.execute("DELETE FROM schema_meta WHERE key='relation_index'")
            db.execute("DROP TABLE document_edges")
            db.execute("DROP TABLE document_entities")
            db.execute("DROP TABLE document_mentions")
        legacy = self.read("graph")
        self.assertEqual(legacy["coverage"]["strategy"], "scan")
        with contextlib.closing(core.connect_db(self.root, read_only=True)) as db:
            self.assertFalse(relation_index.available(db))
        update = core.update_index(self.root)
        self.assertEqual((update["parsed"], update["relation_files_refreshed"]), (0, 2))
        indexed = self.read("graph")
        self.assertEqual(indexed["coverage"]["strategy"], "indexed")
        self.assertEqual(indexed["edges"], legacy["edges"])
        self.assertEqual(indexed["nodes"], legacy["nodes"])

    def test_indexed_lookup_beyond_legacy_window(self):
        # A tiny scan window exercises the same boundary as the 2001-file benchmark.
        for n in range(7):
            self.write(f"n{n}", f"Прочее {n}")
        core.update_index(self.root)
        self.write("z", "Акт выполненных работ № 5 по договору № 247")
        core.update_index(self.root)
        with patch.object(relations, "MAX_FILES", 3):
            for source, target in ((1, 9), (9, 1)):
                report = self.read("relations", source)
                self.assertEqual([r["file_id"] for r in report["results"]], [target])
                self.assertEqual(report["coverage"]["loaded"], 2)
                self.assertFalse(report["coverage"]["incomplete"])
            self.assertEqual(self.read("missing", require=["act"])["total"], 0)
        with patch.object(relation_index, "MAX_NODES", 1):
            self.assertTrue(self.read("relations")["coverage"]["incomplete"])
            self.assertEqual(self.cli("missing", "1", "--strict")[0], 1)

    def test_annotation_changes_lookup_without_rescan(self):
        self.write("b", "Прочее")
        core.update_index(self.root)
        digest = core.get_file(self.root, 2)["source_hash"]
        core.structured_api().annotate(self.root, 2, digest, {"fields": {"inn": "1234567890"}})
        self.assertEqual(self.read("relations")["results"][0]["resolution"], "weak")
        self.assertEqual(relations.counterparty(self.root, inn="1234567890")["total"], 2)
        self.assertEqual(relations.counterparty(self.root, organization="Маяк")["total"], 1)
        core.structured_api().annotate(self.root, 2, digest, {"fields": {"inn": "0000000000"}})
        self.assertEqual(self.read("relations")["total"], 0)

    def test_strong_reference_takes_priority_over_shared_party(self):
        self.write("b", "Письмо от ООО «Маяк»")
        self.write("c", "Акт выполненных работ № 5 по договору № 247.")
        core.update_index(self.root)
        with patch.object(relation_index, "MAX_NODES", 2):
            report = self.read("missing", strict=True, require=["act"])
            self.assertEqual(report["status"], "success")
            self.assertEqual(report["counts"]["act"], 1)
            self.assertEqual(report["coverage"]["loaded"], 2)
            links = self.read("relations")
            self.assertTrue(links["coverage"]["neighborhood_limited"])
            self.assertEqual(links["results"][0]["kind"], "act")

    def test_set_ignores_weak_party_matches_but_keeps_reviewed_peers(self):
        self.write("b", "Договор № 99 от 01.03.2026\nООО «Маяк» ИНН 1234567890")
        self.write("c", "Счёт № 12\nООО «Маяк» ИНН 1234567890")
        self.write("d", "Платежное поручение № 7 по счету № 12")
        core.update_index(self.root)
        self.assertEqual(self.read("relations")["total"], 2)
        self.assertEqual(self.read("timeline")["total"], 1)
        for indexed in (True, False):
            with patch.object(relation_index, "available", return_value=indexed):
                result = self.read("missing", strict=True, require=["invoice"])
                self.assertEqual(result["status"], "missing")
                self.assertEqual(result["excluded"]["conflicting"], 0)
        relation_decisions.decide(self.root, 1, 3, "confirmed",
                                  left_hash=core.get_file(self.root, 1)["source_hash"],
                                  right_hash=core.get_file(self.root, 3)["source_hash"])
        report = self.read("missing", strict=True, require=["invoice", "payment"])
        self.assertEqual(report["status"], "success")
        self.assertEqual(report["coverage"]["loaded"], 3)
        self.assertEqual(self.read("timeline")["total"], 3)

    def test_selective_extraction_preserves_party_rules(self):
        for value in ("ОГРНИП 123456789012345", "АО «Волна»", "ИНН/КПП 1234567890/123456789",
                      "Подрядчик: Маяк", "Ф.И.О. Иванов Иван Иванович", "Директор Петров П. А.",
                      "ОГРН 1234567890123", "Прочее"):
            expected = [i for i in entity_extraction.extract(value) if i["field"] in entity_extraction.PARTY_FIELDS]
            self.assertEqual(expected, entity_extraction.extract(value, fields=entity_extraction.PARTY_FIELDS))

    def test_graph_depth_follows_only_unambiguous_numbered_references(self):
        self.write("b", "Счёт № 12 по договору № 247")
        self.write("c", "Платежное поручение № 2 по счету № 12")
        self.write("d", "Приложение № 8 к платежному поручению № 2")
        core.update_index(self.root)
        self.assertNotIn("doc:4", self.read("graph", depth=2)["nodes"])
        graph = self.cli("graph", "1", "--depth", "3")[1]
        self.assertIn(("doc:4", "doc:3"), [(e["source"], e["target"]) for e in graph["edges"]])
        self.write("e", "Платежное поручение № 2 по счету № 18")
        core.update_index(self.root)
        self.assertNotIn("doc:4", self.read("graph", depth=5)["nodes"])
        with self.assertRaises(core.DocIndexError):
            self.read("graph", depth=6)

    def test_map_paging_and_exact_subfolder(self):
        for folder in ("Планы", "Планы/2025", "Планы-старые"):
            (self.root / folder).mkdir()
            self.write(folder + "/b", "Счёт № 12 по договору № 247")
        core.update_index(self.root)
        code, first = self.cli("map", "--limit", "1")
        self.assertEqual(code, 0)
        self.assertEqual((first["total"], first["files"], first["next_offset"]), (3, 4, 1))
        self.assertEqual(first["results"][0]["kinds"], {"invoice": 2})
        sub = mcp_server.execute(self.root, "document_map", {"folder": "Планы"}, False)
        self.assertTrue(sub["kinds_available"])
        self.assertEqual(sub["files"], 2)
        self.assertEqual([r["direct"] for r in sub["results"]], [True, False])
        self.assertEqual(sub["results"][1]["folder"], "Планы/2025")
        self.assertIsNone(sub["next_offset"])
        with self.assertRaises(core.DocIndexError):
            mcp_server.execute(self.root, "document_map", {"folder": "../outside"}, False)

    def test_date_resolves_two_contracts_and_manual_review_overrides(self):
        self.write("b", "Договор № 247 от 01.03.2026\nООО «Волна» ИНН 9999999999")
        self.write("c", "Акт выполненных работ № 5 по договору № 247 от 01.03.2026.\nООО «Волна»")
        core.update_index(self.root)
        self.assertEqual(self.read("missing", require=["act"])["total"], 1)
        self.assertEqual(self.cli("missing", "1", "--require", "act", "--strict")[0], 1)
        self.assertEqual(self.cli("missing", "2", "--require", "act", "--strict")[0], 0)
        edge = next(e for e in self.read("graph", 2)["edges"] if e["source"] == "doc:3")
        self.assertFalse(edge["basis"]["ambiguous"])
        self.assertEqual(edge["basis"]["target_versions"], 2)
        self.write("c", "Акт выполненных работ № 5 по договору № 247.")
        core.update_index(self.root)
        report = self.read("missing", require=["act"], strict=True)
        self.assertEqual(report["excluded"]["ambiguous"], 1)
        self.assertEqual(report["results"][0]["shortfall"], 1)
        self.assertEqual(self.read("explore", query="Маяк", require=["act"], strict=True)["gap_count"], 1)
        relation_decisions.decide(self.root, 1, 3, "confirmed",
                                  left_hash=core.get_file(self.root, 1)["source_hash"],
                                  right_hash=core.get_file(self.root, 3)["source_hash"])
        self.assertEqual(self.read("missing", strict=True, require=["act"])["status"], "success")
        self.write("c", "Акт выполненных работ № 6 по договору № 247.")
        core.update_index(self.root)
        self.assertEqual(self.read("missing", strict=True, require=["act"])["status"], "missing")
