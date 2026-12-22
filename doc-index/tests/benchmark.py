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
        with patch.object(index, "parse_document", index.parse_document_in_process):
            initial = index.update_index(root)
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
            with patch.object(index, "load_embedding_model", return_value=None), \
                    patch.object(index, "encode_vectors", return_value=[query]):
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
    parser.add_argument("--vectors", type=int, default=0, help="optional synthetic vector count (requires NumPy)")
    args = parser.parse_args()
    if args.files == 1 or args.repeats < 1 or min(args.files, args.cold, args.vectors) < 0:
        parser.error("Use zero or at least two files, one or more repetitions and nonnegative optional sizes")
    if args.cold:
        cold(args.cold, False)
        cold(args.cold, True)
    if args.files:
        archive(args.files, args.repeats)
    if args.vectors:
        vector_scan(args.vectors)
