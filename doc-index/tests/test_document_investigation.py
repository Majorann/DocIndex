"""Regression coverage for read-only exploration, typed links and change review."""
from contextlib import closing
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
import doc_index as core
import document_mentions
import mcp_server
import relation_decisions


class InvestigationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        files = {
            "old": "Договор № 247 от 01.02.2025\nЦена договора: 15 000,00 руб.\n"
                   "Срок поставки: 10.04.2025\nСамовывоз со склада. ООО «Маяк» ИНН 1234567890",
            "new": "Договор № 247 от 01.02.2025\nЦена договора: 18000 руб.\n"
                   "Срок поставки: 20.04.2025\nДоставка до офиса. ООО «Маяк» ИНН 1234567890",
            "bill": "Счет № 19 по договору № 247. К оплате 15000 рублей.",
            "payment": "Платежное поручение № 7 по счету № 19. Оплачено 15000 руб.",
            "act": "Акт выполненных работ № 5 по договору № 247. Итого 18 000 ₽.",
            "reconciliation": "Акт сверки № 18 по договору № 247. Итого 15000 USD.",
            "spec": "Спецификация № 3 к договору № 247. Дата 10.04.2025. Самовывоз со склада.",
            "amend": "Дополнительное соглашение № 2 к договору № 247.",
            "foreign": "Договор № 247 от 01.02.2025\nИНН 9999999999",
            "other": "Счет № 45 по договору № 555. К оплате 15000 руб.",
            "party": "Письмо от ООО «Маяк»",
        }
        for name, body in files.items():
            (self.root / (name + ".txt")).write_text(body, encoding="utf-8")
        self.assertEqual(core.init_index(self.root)["status"], "success")
        with closing(core.connect_db(self.root, read_only=True)) as db:
            rows = db.execute("SELECT id, filename, source_hash FROM files")
            self.files = {Path(row["filename"]).stem: (row["id"], row["source_hash"]) for row in rows}

    def fid(self, name):
        return self.files[name][0]

    def call(self, tool, **args):
        return mcp_server.execute(self.root, "document_" + tool, args, False)

    def review(self, name, status):
        relation_decisions.decide(self.root, self.fid("old"), self.fid(name), status,
                                  left_hash=self.files["old"][1], right_hash=self.files[name][1])

    def proof(self, item):
        return self.call("evidence", **{k: item[k] for k in
                         ("file_id", "chunk_id", "source_hash", "chunk_revision")})["text"]

    def test_graph_endpoints_review_and_ambiguity(self):
        self.review("spec", "confirmed")
        self.review("reconciliation", "rejected")
        args = dict(file_id=self.fid("old"), limit=50)
        graph = self.call("graph", **args)
        edges = graph["edges"]
        kinds = {e["type"] for e in edges}
        self.assertTrue({"amends", "supplements", "possible_revision", "mentions", "shared_entity",
                         "relates_to_contract", "evidence_of_performance"} <= kinds)
        self.assertEqual([e["target"] for e in edges if e["type"] == "possible_revision"],
                         [f"doc:{self.fid('new')}"])
        self.assertTrue(all(not e["directed"] for e in edges if e["type"] == "shared_contract_number"))
        self.assertEqual(edges[0]["status"], "confirmed")
        self.assertTrue(edges[0]["basis"]["ambiguous"])
        self.assertNotIn("rejected", {e["status"] for e in edges})
        for edge in edges:
            self.assertIn(edge["source"], graph["nodes"])
            self.assertIn(edge["target"], graph["nodes"])
            for proof in edge["evidence"]:
                self.assertIn(proof["quote"], self.proof(graph["nodes"][proof["node"]]))
        hop = next(e for e in edges if e["source"] == f"doc:{self.fid('payment')}")
        self.assertEqual(hop["target"], f"doc:{self.fid('bill')}")
        direct = self.call("graph", **args, depth=1, include_rejected=True)
        self.assertNotIn(hop, direct["edges"])
        self.assertEqual([e["type"] for e in direct["edges"] if e["status"] == "rejected"],
                         ["relates_to_contract"])

    def test_explore_budget_and_stale_file(self):
        self.review("bill", "confirmed")
        args = dict(query="самовывоз", file_id=self.fid("old"), require=["invoice:2"])
        for budget in (768, 2000, 8000):
            packet = self.call("explore", **args, max_tokens=budget)
            self.assertLessEqual(len(core.json_dump(packet).encode()), 4 * budget)
            self.assertIn(self.fid("old"), {q["file_id"] for q in packet["quotes"]})
        self.assertEqual(packet["gaps"][0]["shortfall"], 1)
        for quote in packet["quotes"]:
            self.assertIn(quote["text"], self.proof(quote))
        self.assertEqual(self.call("explore", query="несуществующийтермин")["status"], "no_match")
        (self.root / "bill.txt").write_text("changed", encoding="utf-8")
        stale = self.call("explore", **args, max_tokens=8000)
        self.assertEqual(stale["status"], "incomplete")
        self.assertEqual(stale["skipped"]["unverified"], 1)
        self.assertNotIn(self.fid("bill"), {q["file_id"] for q in stale["quotes"]})

    def test_impact_pages_and_stale_path(self):
        args = dict(left_id=self.fid("old"), right_id=self.fid("new"))
        packet = self.call("impact", **args)
        self.assertEqual(packet["change_total"], 4)
        self.assertEqual({r["link"]["file_id"] for r in packet["results"]},
                         {self.fid(name) for name in ("bill", "spec", "payment", "act")})
        for result in packet["results"]:
            item = result["evidence"]
            self.assertIn(item["excerpt"], self.proof(item))
        first = self.call("impact", **args, limit=1)
        rest = self.call("impact", **args, offset=first["next_offset"])
        self.assertEqual(first["results"] + rest["results"], packet["results"])
        literal = self.call("impact", **args, before="Самовывоз со склада", after="Доставка до офиса")
        self.assertEqual([r["link"]["file_id"] for r in literal["results"]], [self.fid("spec")])
        (self.root / "bill.txt").write_text("changed", encoding="utf-8")
        stale = self.call("impact", **args)
        self.assertEqual(stale["coverage"]["unverified_ids"], [self.fid("bill")])
        self.assertTrue(stale["coverage"]["incomplete"])
        self.assertNotIn(self.fid("payment"), {r["link"]["file_id"] for r in stale["results"]})
        with self.assertRaises(core.DocIndexError):
            self.call("impact", **args, right_hash="0" * 64)


class RevisionRoleTests(unittest.TestCase):
    def test_deadlines_keep_roles_when_dates_swap(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, delivery, payment in (("a", "10", "20"), ("b", "20", "10")):
            (root / f"{name}.txt").write_text(
                f"Договор № 247\nСрок поставки: {delivery}.04.2025\nСрок оплаты: {payment}.04.2025",
                encoding="utf-8")
        (root / "c.txt").write_text("Спецификация № 3 к договору № 247.\nСрок поставки: 10.04.2025",
                                    encoding="utf-8")
        core.init_index(root)
        report = mcp_server.execute(root, "document_impact", {"left_id": 1, "right_id": 2}, False)
        self.assertEqual(report["change_total"], 4)
        self.assertEqual({c["role"] for c in report["changes"]}, {"delivery", "payment"})
        self.assertEqual(report["total"], 1)
        self.assertEqual(report["results"][0]["match"], "removed")
        self.assertEqual(report["results"][0]["evidence"]["role"], "delivery")

    def test_exact_copies_share_quote_without_losing_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in ("first", "second"):
                (root / f"{name}.txt").write_text("Договор № 148. Поставка мебели.", encoding="utf-8")
            core.init_index(root)
            graph = mcp_server.execute(root, "document_graph", {"file_id": 1}, False)
            copy = next(e for e in graph["edges"] if e["type"] == "exact_copy")
            self.assertFalse(copy["directed"])
            self.assertEqual(copy["basis"]["kind"], "source_hash")
            packet = mcp_server.execute(root, "document_explore", {"file_id": 1, "query": "мебели"}, False)
            self.assertEqual(packet["links"][0]["duplicate_of"], 1)
            self.assertEqual(len(packet["quotes"]), 1)
            self.assertEqual(packet["status"], "found")

    def test_numbered_ocr_heading_preserves_number_and_quote(self):
        heading = "KOHTPAKT N00123-A"
        self.assertEqual(document_mentions._heading("## " + heading)[:2], ("contract", "00123-A"))
        self.assertEqual(document_mentions._TYPED.search(heading)[0], heading)
        self.assertEqual(document_mentions._heading("KOHTPAKT без номера")[0], "other")
        self.assertEqual(document_mentions._heading("КOНTРАКТ № 52")[0], "contract")

    def test_role_swap_and_amount_due(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name, total, advance in (("old", 100, 200), ("new", 200, 100)):
                (root / f"{name}.txt").write_text(
                    f"Договор № 74\nЦена договора: {total} руб.\nАванс: {advance} руб.", encoding="utf-8")
            (root / "invoice.txt").write_text("Счет № 1 по договору № 74. К оплате 100 руб.", encoding="utf-8")
            core.init_index(root)
            with closing(core.connect_db(root, read_only=True)) as db:
                ids = {Path(r["filename"]).stem: r["id"] for r in db.execute("SELECT id, filename FROM files")}
            packet = mcp_server.execute_collections({"sample": root}, "document_impact", {
                "collection": "sample", "left_id": ids["old"], "right_id": ids["new"]})
            self.assertEqual(packet["collection"], "sample")
            self.assertEqual(packet["change_total"], 4)
            self.assertEqual([(r["match"], packet["changes"][r["change_id"]]["role"])
                              for r in packet["results"]], [("removed", "contract_total"), ("added", "advance")])
            self.assertTrue(all(r["evidence"]["role"] == "due" for r in packet["results"]))
