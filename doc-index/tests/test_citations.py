import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import doc_index as core
import document_collect
import mcp_server


class CitationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "insurance.txt").write_text("Meeting agenda: lunch at noon.", encoding="utf-8")
        core.init_index(self.root)

    def call(self, name, **args):
        return mcp_server.execute(self.root, "document_" + name, args, False)

    def test_path_and_filename_are_discoverable_but_are_not_quotes(self):
        for mode, fields in (("keyword", ["filename", "section_title"]), ("metadata", ["relative_path"])):
            with self.subTest(mode=mode):
                hit = self.call("search", query="insurance", mode=mode)["results"][0]
                self.assertEqual(hit["matched_fields"], fields)
                packet = self.call("collect", query="insurance", mode=mode)
                self.assertEqual(packet["quotes"], [])
                self.assertEqual(packet["skipped"]["non_content"], 1)

    def test_pinned_mcp_and_cli_reads(self):
        hit = self.call("search", query="lunch", fields=["score"])["results"][0]
        self.assertIn("text", hit["matched_fields"])
        ref = {key: hit[key] for key in ("file_id", "chunk_id", "source_hash", "chunk_revision")}
        quote = self.call("collect", query="lunch")["quotes"][0]
        self.assertEqual(quote["chunk_revision"], ref["chunk_revision"])
        self.assertIn("lunch", quote["text"])
        forged = dict(ref, chunk_revision="f" * 64)
        for tool in ("context", "section", "evidence"):
            with self.subTest(tool=tool):
                self.assertIn("chunk_revision", mcp_server.READ_TOOLS["document_" + tool][1]["properties"])
                self.assertEqual(self.call(tool, **ref)["chunk_revision"], ref["chunk_revision"])
                with self.assertRaises(core.DocIndexError):
                    self.call(tool, **forged)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(core.main(["--root", str(self.root), "section", str(ref["file_id"]),
                                        str(ref["chunk_id"]), "--chunk-revision", ref["chunk_revision"], "--json"]), 0)
        self.assertEqual(json.loads(output.getvalue())["anchor_chunk_id"], ref["chunk_id"])
        stale = dict(hit, **forged)
        packet = document_collect.collect(self.root, {"query": "lunch", "mode": "keyword", "results": [stale]})
        self.assertEqual(packet["quotes"], [])
        self.assertEqual(packet["skipped"]["unverified"], 1)

    def test_load_entry_point_by_path_outside_checkout(self):
        code = """
import importlib.util, sys
from pathlib import Path
original = sys.path.copy()
spec = importlib.util.spec_from_file_location('external', sys.argv[1])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
assert module.search_index(Path.cwd(), 'lunch', 1)['results']
assert module.main(['collect', 'lunch', '--json']) == 0
assert original == sys.path
"""
        child = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(SCRIPTS / "doc_index.py")],
                               cwd=self.root, capture_output=True, text=True, timeout=30)
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertIn("lunch", json.loads(child.stdout)["quotes"][0]["text"])
