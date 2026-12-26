"""Opt-in local benchmark. Uses synthetic files in disposable directories only."""
from __future__ import annotations

import argparse
import contextlib
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import doc_index as index
import index_embeddings
import index_parsing
import document_relations
import document_collect


def measure(name, count, operation):
    samples = []
    for i in range(count):
        start = time.perf_counter()
        result = operation(i)
        samples.append(round((time.perf_counter() - start) * 1000, 3))
    print(json.dumps({"scenario": name, "median_ms": statistics.median(samples), "ms": samples}), flush=True)
    return result


def cold(size, copies):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for i in range(size):
            (root / f"report{i}.txt").write_text(f"Document {0 if copies else i}", encoding="utf-8")
        stats = measure("copies" if copies else "unique", 1, lambda _: index.init_index(root))
        assert stats["parsed"] == size and stats["status"] == "success", stats
        print("reused:", stats.get("reused", 0), flush=True)


def archive(size, repeats):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        index.init_index(root)
        for i in range(size):
            folder = root / f"group{i // 10:05}"
            folder.mkdir(exist_ok=True)
            (folder / f"file{i}.txt").write_text(
                f"reference{i} Договор поставки {i}\n" + "стоимость и сроки оплаты\n" * 24, encoding="utf-8"
            )
        # Setup only. Avoid thousands of Python startups while creating the initial snapshot.
        config_file = root / ".doc-index/config.json"
        config = index.load_config(root)
        config_file.write_text(json.dumps({**config, "update_batch_size": size}), encoding="utf-8")
        with patch.object(index_parsing, "parse_document", index.parse_document_in_process):
            initial = measure("prepare_archive_in_process", 1, lambda _: index.update_index(root))
        config_file.write_text(json.dumps(config), encoding="utf-8")
        assert initial["parsed"] == size and initial["status"] == "success", initial
        print("archive ready", size, flush=True)
        stats = measure("unchanged", repeats, lambda _: index.update_index(root))
        assert stats["unchanged"] == size and not stats["hashed"], stats
        stats = measure("verify", repeats, lambda _: index.update_index(root, verify=True))
        assert stats["hashed"] == size and not stats["parsed"], stats

        def change(i):
            (root / "group00000/file0.txt").write_text(f"revision {i}" + "." * i, encoding="utf-8")
            stats = index.update_index(root)
            assert stats["parsed"] == 1 and stats["unchanged"] == size - 1, stats

        measure("one_change", repeats, change)
        query = f"reference{size - 1}"
        matches = measure("search", 9, lambda _: index.search_index(root, query, 10))
        assert len(matches["results"]) == 1, matches
        file_id = matches["results"][0]["file_id"]
        index.get_full_text(root, file_id)
        hit = measure("cached_text", 9, lambda _: index.get_full_text(root, file_id))
        assert hit["cached"] and query in hit["text"]
        measure("folder_pending", repeats, lambda _: index.folder_pending(root, 10))
        with contextlib.closing(index.connect_db(root)) as db:
            assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
            assert db.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0] == size


def links(size, repeats):
    """Measure indexed links in both directions. Report misses on pre-index releases."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "contract.txt").write_text("Договор № 82351 от 01.02.2025", encoding="utf-8")
        index.init_index(root)
        for i in range(size - 2):
            (root / f"note{i}.txt").write_text(
                f"Внутренняя записка {i}. Обновление каталога и сверка остатков на складе.", encoding="utf-8")
        with patch.object(index_parsing, "parse_document", index.parse_document_in_process):
            initial = measure("prepare_notes_in_process", 1, lambda _: index.update_index(root))
        assert initial["parsed"] == size - 2, initial
        (root / "act.txt").write_text("Акт выполненных работ № 5 по договору № 82351.", encoding="utf-8")
        change = measure("append_act", 1, lambda _: index.update_index(root))
        assert change["parsed"] == 1, change
        with contextlib.closing(index.connect_db(root, read_only=True)) as db:
            ids = dict(db.execute("SELECT filename,id FROM files WHERE filename IN ('act.txt','contract.txt')"))
            print(json.dumps({"files": size, "database_bytes": db.execute("PRAGMA page_size").fetchone()[0]
                              * db.execute("PRAGMA page_count").fetchone()[0]}))
        anchor, act = ids["contract.txt"], ids["act.txt"]
        assert {anchor, act} == {x["file_id"] for x in index.search_index(root, "82351", 10)["results"]}
        for mode, fid in (("relations", anchor), ("relations", act), ("graph", anchor), ("missing", anchor)):
            def report(_):
                return document_relations.report(root, mode, fid, require=["act"])
            report(0)
            result = measure(f"{mode}_{fid}", repeats, report)
            if mode == "missing":
                found = not result["results"]
            elif mode == "graph":
                found = any(e["source"] == f"doc:{act}" and e["target"] == f"doc:{anchor}"
                            for e in result["edges"])
            else:
                found = {r["file_id"] for r in result["results"]} == {anchor, act} - {fid}
            print(json.dumps({"found": found, "coverage": result["coverage"]}))
            if result["coverage"].get("strategy") == "indexed":
                assert not result["coverage"]["incomplete"], result
            if not result["coverage"]["incomplete"]:
                assert found, result


def shared_party(pairs, repeats):
    """Only one numbered act is relevant even when every file shares a party."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        party = '\nООО «Маяк» ИНН 1234567890'
        for i in range(pairs):
            number = 10000 + i
            contract = f"Договор № {number} от 01.02.2025"
            act = f"Акт выполненных работ № {20000 + i} по договору № {number}."
            for name, body in (("contract", contract), ("act", act)):
                (root / f"{name}{i:04d}.txt").write_text(body + party, encoding="utf-8")
        with patch.object(index_parsing, "parse_document", index.parse_document_in_process):
            initial = index.init_index(root)
        assert initial["parsed"] == 2 * pairs and initial["status"] == "success", initial
        with contextlib.closing(index.connect_db(root, read_only=True)) as db:
            ids = dict(db.execute("SELECT filename,id FROM files WHERE filename IN ('act0000.txt','contract0000.txt')"))
        anchor, target = ids["contract0000.txt"], ids["act0000.txt"]
        for mode in ("missing", "relations", "graph"):
            def report(_):
                return document_relations.report(root, mode, anchor, require=["act"])
            report(0)
            result = measure("shared_party_" + mode, repeats, report)
            print(json.dumps({"total": result["total"], "coverage": result["coverage"]}))
            if result["coverage"]["incomplete"]:
                continue
            if mode == "missing":
                assert result["total"] == 0 and result["counts"] == {"contract": 1, "act": 1}, result
                assert not any(result.get("excluded", {}).values()), result
            elif mode == "relations":
                assert result["total"] == 2 * pairs - 1 and result["results"][0]["file_id"] == target, result
            else:
                assert any(e["source"] == f"doc:{target}" and e["target"] == f"doc:{anchor}" for e in result["edges"])


def quotes(repeats):
    """Measure exact-phrase retrieval and check whether each small quote actually contains the hit."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        phrase = "срок оплаты"
        for n in (40, 82, 125, 170):
            body = "Срок гарантии на товар установлен производителем.\n" + "Другие условия договора.\n" * n
            (root / f"{n:03}.txt").write_text(body + "Срок оплаты составляет 30 дней с даты приёмки.", encoding="utf-8")
        index.init_index(root)

        def retrieve(_):
            result = index.search_index(root, phrase, 10, exact=True)
            assert len(result["results"]) == 4, result
            hits = 0
            for hit in result["results"]:
                packet = document_collect.collect(root, {**result, "results": [hit]}, max_tokens=512)
                assert packet["estimated_tokens"] <= 512
                hits += any(phrase in q["text"].casefold() for q in packet["quotes"])
            return hits

        retrieve(0)
        hits = measure("four_exact_quotes", repeats, retrieve)
        print(json.dumps({"quoted": hits, "expected": 4}))


def vector_scan(size):
    import numpy as np

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "seed.txt").write_text("seed", encoding="utf-8")
        index.init_index(root)
        config = index.load_config(root)
        fingerprint = index.embedding_fingerprint(config)
        model = config["embeddings"]["model"]
        rng = np.random.default_rng(42)
        with contextlib.closing(index.connect_db(root)) as db, db:
            for start in range(0, size, 1000):
                batch = rng.standard_normal((min(1000, size - start), 384), dtype=np.float32)
                batch /= np.linalg.norm(batch, axis=1, keepdims=True)
                db.executemany(
                    """INSERT OR IGNORE INTO chunks(id,file_id,chunk_index,text,token_count,source_locator_json)
                       VALUES(?,1,?,'seed',1,'{}')""",
                    ((i + 1, i) for i in range(start, start + len(batch))),
                )
                db.executemany(
                    "INSERT INTO embeddings VALUES(?,?,?,384,?,'synthetic','benchmark')",
                    ((i + 1, model, fingerprint, v.tobytes()) for i, v in enumerate(batch, start)),
                )
            db.commit()
            query = batch[-1].tolist()
            with patch.object(index_embeddings, "load_embedding_model", return_value=None), \
                    patch.object(index_embeddings, "encode_vectors", return_value=[query]):
                def rank(_):
                    return [row["chunk_id"] for row in index.semantic_ranked_rows(db, "seed", config, 10)]

                expected = rank(0)
                assert expected[0] == size
                assert measure("vector_scan", 5, rank) == expected
                print("top10:", expected)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", type=int, default=2000, help="archive size (0 skips the archive)")
    parser.add_argument("--cold", type=int, default=24)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--links", type=int, default=0, help="size of the linked-document scenario (at least 2)")
    parser.add_argument("--shared-party", type=int, default=0, help="contract/act pairs with one common INN")
    parser.add_argument("--quotes", action="store_true", help="check exact phrases in four short quotes")
    parser.add_argument("--vectors", type=int, default=0, help="optional synthetic vector count (requires NumPy)")
    args = parser.parse_args()
    if args.links == 1 or args.files == 1 or args.repeats < 1 or min(
            args.links, args.files, args.cold, args.vectors, args.shared_party) < 0:
        parser.error("Use zero or at least two files, one or more repetitions and nonnegative optional sizes")
    if args.cold:
        cold(args.cold, False)
        cold(args.cold, True)
    if args.files:
        archive(args.files, args.repeats)
    if args.links:
        links(args.links, args.repeats)
    if args.shared_party:
        shared_party(args.shared_party, args.repeats)
    if args.quotes:
        quotes(args.repeats)
    if args.vectors:
        vector_scan(args.vectors)
