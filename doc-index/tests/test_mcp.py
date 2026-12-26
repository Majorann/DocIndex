"""MCP tests use a real stdio subprocess and the official Python client."""
from __future__ import annotations

import contextlib
import datetime as dt
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import doc_index as index
import mcp_server

HAS_SDK = importlib.util.find_spec("mcp") is not None


class ServerStartupTests(unittest.TestCase):
    def test_explicit_root_required_and_no_implicit_init(self):
        with tempfile.TemporaryDirectory() as tmp:
            for args, code in ((["mcp"], 2), (["--root", tmp, "mcp"], 3)):
                run = subprocess.run([sys.executable, str(SCRIPTS / "doc_index.py"), *args],
                                     cwd=tmp, input="", text=True, capture_output=True, timeout=15)
                self.assertEqual(run.returncode, code, run.stderr)
                self.assertEqual(run.stdout, "")
                self.assertFalse((Path(tmp) / ".doc-index").exists())

    def test_legacy_schema_does_not_migrate_on_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            index.init_index(root)
            with contextlib.closing(index.connect_db(root)) as db:
                db.execute("UPDATE schema_meta SET value='1' WHERE key='schema_version'")
                db.commit()
            run = subprocess.run([sys.executable, str(SCRIPTS / "mcp_server.py"), "--root", tmp],
                                 input="", text=True, capture_output=True, timeout=15)
            self.assertEqual(run.returncode, 3)
            self.assertEqual(run.stdout, "")
            with contextlib.closing(sqlite3.connect(root / ".doc-index/index.db")) as db:
                self.assertEqual(db.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[0], "1")

    def test_write_guard_is_enforced_by_dispatch(self):
        for name in ("document_update", "document_embed", "unknown"):
            with self.assertRaisesRegex(index.DocIndexError, "disabled"):
                mcp_server.execute(Path.cwd(), name, {}, False)

    def test_missing_optional_sdk(self):
        with tempfile.TemporaryDirectory() as tmp:
            index.init_index(Path(tmp))
            run = subprocess.run([sys.executable, "-S", str(SCRIPTS / "mcp_server.py"), "--root", tmp],
                                 input="", text=True, capture_output=True, timeout=15)
            self.assertEqual(run.returncode, 2)
            self.assertIn("requirements-mcp.txt", run.stderr)
            self.assertEqual(run.stdout, "")


@unittest.skipUnless(HAS_SDK, "install the optional MCP SDK to run stdio integration tests")
class ServerIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "Тест #1"
        self.root.mkdir()
        self.text = "Договор поставки 2026\nБиблиотека. Сумма 12345 рублей."
        self.source = self.root / "source.txt"
        self.source.write_text(self.text, encoding="utf-8")
        (self.root / "copy.md").write_text(self.text, encoding="utf-8")
        (self.root / "broken.docx").write_bytes(b"bad")
        index.init_index(self.root)

    @contextlib.asynccontextmanager
    async def session(self, maintenance=False, timeout=30, profile="full"):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        args = [str(SCRIPTS / "mcp_server.py"), "--root", str(self.root)]
        if maintenance:
            args = [str(SCRIPTS / "doc_index.py"), "--root", str(self.root), "mcp", "--allow-update"]
        if profile != "full":
            args.extend(["--profile", profile])
        params = StdioServerParameters(command=sys.executable, args=args, cwd=self.root.parent,
                                       env={**os.environ, "HF_HUB_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1"})
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer, read_timeout_seconds=dt.timedelta(seconds=timeout)) as client:
                hello = await client.initialize()
                self.assertEqual(hello.serverInfo.name, "doc-index")
                self.assertIsNotNone(hello.capabilities.tools)
                await client.send_ping()
                yield client

    async def call(self, client, name, **args):
        reply = await client.call_tool(name, args)
        self.assertFalse(reply.isError, reply.content)
        self.assertEqual(json.loads(reply.content[0].text), reply.structuredContent)
        return reply.structuredContent

    async def test_lite_profile_restricts_listing_and_dispatch(self):
        async with self.session(profile="lite") as client:
            names = {t.name for t in (await client.list_tools()).tools}
            self.assertEqual(names, mcp_server.LITE_TOOLS)
            self.assertEqual((await self.call(client, "document_map"))["unreadable"], 1)
            self.assertTrue((await client.call_tool("document_stats", {})).isError)
            self.assertTrue((await client.call_tool("document_update", {})).isError)
        multi = mcp_server.exposed_tools({"one": self.root}, False, "lite")
        self.assertEqual(set(multi), mcp_server.LITE_TOOLS | {"document_collections"})
        self.assertIn("collection", multi["document_map"][1]["required"])
        self.assertEqual(set(mcp_server.exposed_tools(self.root, True, "lite")),
                         mcp_server.LITE_TOOLS | set(mcp_server.WRITE_TOOLS))

    async def test_search_get_evidence_and_text_paging(self):
        async with self.session() as client:
            tools = (await client.list_tools()).tools
            self.assertEqual({tool.name for tool in tools}, set(mcp_server.READ_TOOLS))
            self.assertTrue(all(tool.annotations.readOnlyHint for tool in tools))
            result = await self.call(client, "document_search", query="договор поставки", ext=["txt"], exact=True)
            self.assertEqual(len(result["results"]), 1)
            hit = result["results"][0]
            args = {"file_id": hit["file_id"], "source_hash": hit["source_hash"]}
            info = await self.call(client, "document_get", **args)
            self.assertEqual(info["chunks"][0]["chunk_id"], hit["chunk_id"])
            proof = await self.call(client, "document_evidence", chunk_id=hit["chunk_id"], **args)
            self.assertEqual(proof["text"], self.text)
            self.assertEqual(proof["source_locator"], hit["source_locator"])
            first = await self.call(client, "document_text", limit=9, **args)
            second = await self.call(client, "document_text", offset=first["next_offset"], **args)
            self.assertEqual(first["text"] + second["text"], self.text)
            self.assertIsNone(second["next_offset"])
            self.assertEqual(index.get_file(self.root, hit["file_id"])["full_text_status"], "missing")
            self.source.write_text("changed", encoding="utf-8")
            for name, extra in (("document_text", {}), ("document_evidence", {"chunk_id": hit["chunk_id"]})):
                failure = await client.call_tool(name, {**args, **extra})
                self.assertTrue(failure.isError)
                self.assertIn("stale", failure.content[0].text)

    async def test_corrupt_cache_is_not_returned_over_stdio(self):
        async with self.session() as client:
            result = await self.call(client, "document_search", query="договор", ext=["txt"])
            hit = result["results"][0]
            args = {"file_id": hit["file_id"], "source_hash": hit["source_hash"]}
            cache = next((self.root / ".doc-index/parsed").glob(f"{hit['file_id']}-*.md"))
            cache.write_text("wrong quote", encoding="utf-8")
            failure = await client.call_tool("document_text", args)
            self.assertTrue(failure.isError)
            self.assertIn("checksum", failure.content[0].text)
            proof = await self.call(client, "document_evidence", chunk_id=hit["chunk_id"], **args)
            self.assertEqual(proof["text"], self.text)

    async def test_status_errors_duplicates_and_input_validation(self):
        async with self.session() as client:
            status = await self.call(client, "document_status")
            self.assertNotIn("root", status)
            self.assertFalse(status["maintenance_enabled"])
            errors = await self.call(client, "document_errors", kind="parse")
            self.assertEqual(errors["errors"][0]["relative_path"], "broken.docx")
            page = await self.call(client, "document_duplicates", limit=1)
            last = await self.call(client, "document_duplicates", offset=page["next_offset"])
            self.assertEqual(page["files"][0]["source_hash"], last["files"][0]["source_hash"])
            self.assertIsNone(last["next_offset"])
            for name, args in (
                ("document_update", {}), ("document_embed", {}), ("document_text", {"file_id": 0}),
                ("document_get", {"file_id": 1, "root": str(self.root.parent)}),
                ("document_search", {"query": "text", "folder": "../outside"}),
                ("document_search", {"query": "text", "date_from": "2026-02-31"}),
                ("document_search", {"query": "text", "limit": 9999}),
                ("document_text", {"file_id": 3, "limit": 200000}),
                ("document_evidence", {"file_id": 3, "chunk_id": 999999}),
            ):
                answer = await client.call_tool(name, args)
                self.assertTrue(answer.isError, (name, args, answer))
            self.assertEqual((await self.call(client, "document_status"))["active_files"], 3)

    @unittest.skipUnless(os.environ.get("DOC_INDEX_TEST_MODEL") == "1", "requires the local embedding model")
    async def test_real_embeddings_search_and_evidence(self):
        async with self.session(maintenance=True, timeout=90) as client:
            batch = await self.call(client, "document_embed")
            self.assertGreater(batch["embedded"], 0)
            self.assertEqual(batch["remaining"], 0)
            data = await self.call(client, "document_search", query="договор", ext=["txt"])
            hit = data["results"][0]
            self.assertIn("semantic", hit["channels"])
            self.assertIn("keyword", hit["channels"])
            proof = await self.call(client, "document_evidence", file_id=hit["file_id"],
                                    chunk_id=hit["chunk_id"], source_hash=hit["source_hash"])
            self.assertEqual(proof["text"], self.text)
            self.assertEqual(proof["relative_path"], "source.txt")

    async def test_entity_filters_and_proof(self):
        async with self.session() as client:
            hit = (await self.call(client, "document_search", query="поставки", ext=["txt"]))["results"][0]
            fid = hit["file_id"]
            version = index.enrichment_payload(self.root, fid, 1000)["version"]
            quote = "Сумма 12345 рублей."
            payload = {"version": version, "summary": self.text, "document_type": "contract",
                       "amounts": [{"value": 12345, "currency": "RUB", "chunk_id": hit["chunk_id"],
                                    "quote": quote, "confidence": 1}]}
            path = self.root.parent / "metadata.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            index.apply_metadata(self.root, fid, str(path), "example")
            result = await self.call(client, "document_search", query="поставки", amount_min=12344.5,
                                     amount_max=12345, currency="RUB", document_type="contract")
            self.assertEqual([row["file_id"] for row in result["results"]], [fid])
            info = await self.call(client, "document_get", file_id=fid, field="amounts")
            self.assertEqual(info["items"][0]["quote"], quote)
            self.assertEqual(info["items"][0]["chunk_id"], hit["chunk_id"])

    async def test_opt_in_updates_and_revision_checks(self):
        config = index.load_config(self.root)
        config["embeddings"]["enabled"] = False
        (self.root / ".doc-index/config.json").write_text(json.dumps(config), encoding="utf-8")
        async with self.session(maintenance=True) as client:
            tools = {t.name for t in (await client.list_tools()).tools}
            self.assertEqual(tools, set(mcp_server.READ_TOOLS) | set(mcp_server.WRITE_TOOLS))
            old = (await self.call(client, "document_search", query="поставки", ext=["txt"]))["results"][0]
            copy = (await self.call(client, "document_search", query="поставки", ext=["md"]))["results"][0]
            self.source.write_text("Revised conditions", encoding="utf-8")
            (self.root / "copy.md").unlink()
            stats = await self.call(client, "document_update", verify=True)
            self.assertEqual((stats["failed"], stats["deleted"]), (1, 1))
            self.assertEqual(stats["status"], "partial")
            self.assertNotIn("root", stats)
            old_args = {"file_id": old["file_id"], "source_hash": old["source_hash"]}
            self.assertTrue((await client.call_tool("document_text", old_args)).isError)
            self.assertTrue((await client.call_tool("document_get", {"file_id": copy["file_id"]})).isError)
            self.assertFalse((await self.call(client, "document_duplicates"))["files"])
            self.assertEqual((await self.call(client, "document_embed", limit=1))["enabled"], False)
            hits = await self.call(client, "document_search", query="Revised")
            self.assertEqual(hits["results"][0]["file_id"], old["file_id"])


if __name__ == "__main__":
    unittest.main()
