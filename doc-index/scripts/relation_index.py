"""Disposable, versioned SQLite projection of document identities and references.

Edges connect files to normalized keys. A new
target or changed party only needs its own postings replaced. Review decisions
are deliberately applied at read time against the current source hashes.
"""
from __future__ import annotations

import json

if __package__:
    from . import document_mentions, relation_matching as match
else:
    import document_mentions
    import relation_matching as match


VERSION = "1"
MAX_NODES = 10_000
MAX_PAYLOAD = 32_000_000
_READABLE = "f.lifecycle_status='active' AND f.parse_status IN ('success','empty')"


def available(db):
    row = db.execute("SELECT value FROM schema_meta WHERE key='relation_index'").fetchone()
    return row is not None and row[0] == VERSION


def install(db):
    """Called under the writer lock, before the first scan transaction."""
    if available(db):
        return
    db.executescript("""
        BEGIN;
        CREATE TABLE IF NOT EXISTS document_mentions (
            file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
            kind TEXT NOT NULL, partial INTEGER NOT NULL, partial_pdf INTEGER NOT NULL,
            evidence TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_relation_coverage ON document_mentions(partial, partial_pdf);
        CREATE INDEX IF NOT EXISTS idx_relation_readable ON files(lifecycle_status, parse_status);
        CREATE TABLE IF NOT EXISTS document_edges (
            file_id INTEGER NOT NULL REFERENCES document_mentions(file_id) ON DELETE CASCADE,
            kind TEXT NOT NULL, number TEXT NOT NULL, own INTEGER NOT NULL,
            PRIMARY KEY(file_id, kind, number, own)
        ) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS idx_document_target ON document_edges(kind, number, own, file_id);
        CREATE TABLE IF NOT EXISTS document_entities (
            file_id INTEGER NOT NULL REFERENCES document_mentions(file_id) ON DELETE CASCADE,
            field TEXT NOT NULL, value TEXT NOT NULL,
            PRIMARY KEY(file_id, field, value)
        ) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS idx_document_entity ON document_entities(field, value, file_id);

        CREATE TRIGGER IF NOT EXISTS relation_file_change AFTER UPDATE OF
            lifecycle_status, parse_status, filename, relative_path, source_hash, pipeline_fingerprint,
            metadata_json, extension, page_count ON files
        WHEN OLD.lifecycle_status IS NOT NEW.lifecycle_status OR OLD.parse_status IS NOT NEW.parse_status
          OR OLD.filename IS NOT NEW.filename OR OLD.relative_path IS NOT NEW.relative_path
          OR OLD.source_hash IS NOT NEW.source_hash OR OLD.pipeline_fingerprint IS NOT NEW.pipeline_fingerprint
          OR OLD.metadata_json IS NOT NEW.metadata_json OR OLD.extension IS NOT NEW.extension
          OR OLD.page_count IS NOT NEW.page_count
        BEGIN
            DELETE FROM document_mentions WHERE file_id=OLD.id;
        END;
        CREATE TRIGGER IF NOT EXISTS relation_chunk_remove AFTER DELETE ON chunks
        BEGIN
            DELETE FROM document_mentions WHERE file_id=OLD.file_id;
        END;
        CREATE TRIGGER IF NOT EXISTS relation_chunk_insert AFTER INSERT ON chunks
        BEGIN
            DELETE FROM document_mentions WHERE file_id=NEW.file_id;
        END;
        CREATE TRIGGER IF NOT EXISTS relation_chunk_change AFTER UPDATE OF
            id, file_id, text, chunk_index, source_locator_json ON chunks
        BEGIN
            DELETE FROM document_mentions WHERE file_id IN (OLD.file_id, NEW.file_id);
        END;
        DELETE FROM document_mentions;
    """)
    db.execute("INSERT OR REPLACE INTO schema_meta(key,value) VALUES('relation_index',?)", (VERSION,))
    db.commit()


def _store(db, row):
    fid = row["id"]
    doc = document_mentions.inspect_document(
        db, row, capture_mentions=True, pdf_pages=row["page_count"] if row["extension"] == ".pdf" else None)
    doc.pop("scanned_chars")
    doc["fields"] = {k: v for k, v in doc["fields"].items() if k in match.PARTY_FIELDS}
    doc["mentions"] = [[field, value, m] for (field, value), m in doc["mentions"].items()]
    db.execute("INSERT INTO document_mentions VALUES(?,?,?,?,?)",
               (fid, doc["kind"], doc["truncated"] or doc["partial_pdf"], doc["partial_pdf"],
                json.dumps(doc, ensure_ascii=False, separators=(",", ":"))))
    edges = {(fid, doc["kind"], match.number_key(n), 1) for n in doc["numbers"]}
    edges.update((fid, ref["kind"], match.number_key(ref["number"]), 0) for ref in doc["references"])
    if edges:
        db.executemany("INSERT INTO document_edges VALUES(?,?,?,?)", sorted(edges))
    if doc["fields"]:
        db.executemany("INSERT INTO document_entities VALUES(?,?,?)",
                       ((fid, k, v) for k in doc["fields"] for v in match.field_keys(doc, k)))


def refresh(db, file_id=None):
    """Rebuild only missing projections at scan completion or after a metadata edit."""
    if file_id is not None and not available(db):
        return 0
    sql = f"""SELECT f.id, f.filename, f.relative_path, f.source_hash, f.metadata_json, f.extension, f.page_count
              FROM files f WHERE {_READABLE}
              AND NOT EXISTS (SELECT 1 FROM document_mentions m WHERE m.file_id=f.id)"""
    if file_id is not None:
        sql += " AND f.id=?"
    count = 0
    for row in db.execute(sql, () if file_id is None else (file_id,)):
        _store(db, row)
        count += 1
    return count


def coverage(db, active, readable):
    if not available(db):
        return None
    n, partial, pdfs = db.execute(
        "SELECT COUNT(*), COALESCE(SUM(partial),0), COALESCE(SUM(partial_pdf),0) FROM document_mentions"
    ).fetchone()
    if n != readable:
        # A legacy writer, interrupted backfill or a repair can leave missing postings.
        # Never combine an incomplete projection with an apparently complete answer.
        return None
    return dict(strategy="indexed", active=active, scanned=n, unreadable=active - readable, skipped=0,
                partial_documents=partial, partial_pdfs=pdfs, incomplete=bool(active != n or partial))


def _neighbors(db, ids, *, direct):
    # Traverse each distinct key once, even for thousands of copies of an invoice.
    condition = "a.kind='contract' OR a.own=1 OR b.own=1" if direct else "a.own=1 OR b.own=1"
    return db.execute(f"""
        WITH keys AS (SELECT DISTINCT kind, number, own FROM document_edges
                      WHERE file_id IN (SELECT value FROM json_each(?)))
        SELECT DISTINCT b.file_id FROM keys a
        JOIN document_edges b ON a.kind=b.kind AND a.number=b.number
        WHERE {condition} ORDER BY b.file_id LIMIT ?
        """, (json.dumps(sorted(ids)), MAX_NODES + 1))


def _candidates(db, anchor, priority, inn, organization, depth, *, linked_only):
    if anchor is None:
        if inn is not None:
            rows = db.execute("SELECT file_id FROM document_entities WHERE field='inn' AND value=? LIMIT ?",
                              (inn, MAX_NODES + 1))
        elif organization is not None:
            # Final substring matching uses the original (unfolded) field values.
            rows = db.execute("SELECT DISTINCT file_id FROM document_entities "
                              "WHERE field IN ('organizations','parties') ORDER BY file_id LIMIT ?", (MAX_NODES + 1,))
        else:
            return set(), set()  # Coverage check for Explore without an anchor.
        return {r[0] for r in rows}, set()
    ids = {anchor, *priority}
    ids.update(row[0] for row in _neighbors(db, [anchor], direct=True))
    frontier = ids.copy()
    for _ in range(1, depth):
        if not frontier or len(ids) > MAX_NODES:
            break
        frontier = {row[0] for row in _neighbors(db, frontier, direct=False)} - ids
        ids.update(frontier)
    # A shared party or identical bytes alone cannot add an unconfirmed file to a set.
    # Confirmed peers were seeded above, including their numbered neighbors.
    if linked_only:
        return ids, ids
    numbered = ids.copy()
    ids.update(row[0] for row in db.execute(
        "SELECT b.file_id FROM document_entities a JOIN document_entities b "
        "ON a.field=b.field AND a.value=b.value WHERE a.file_id=? "
        "GROUP BY b.file_id ORDER BY b.file_id LIMIT ?", (anchor, MAX_NODES + 1)))
    ids.update(row[0] for row in db.execute(
        "SELECT id FROM files WHERE source_hash=(SELECT source_hash FROM files WHERE id=?) "
        "AND lifecycle_status='active' ORDER BY id LIMIT ?", (anchor, MAX_NODES + 1)))
    return ids, numbered


def read(db, info, anchor, priority, inn, organization, capture_mentions, depth, *, linked_only=False):
    ids, numbered = _candidates(db, anchor, priority, inn, organization, depth, linked_only=linked_only)
    # A common counterparty must not crowd a numbered reference out of the evidence budget.
    order = sorted(ids, key=lambda fid: (fid != anchor, fid not in priority, fid not in numbered, fid))
    budget = MAX_PAYLOAD
    docs = {}
    # Fetch in bounded batches to avoid sorting all evidence blobs in a temporary SQLite table.
    def rows():
        for start in range(0, min(len(order), MAX_NODES), 32):
            batch = order[start:min(start + 32, MAX_NODES)]
            yield from db.execute("""
                SELECT f.id, f.relative_path, f.source_hash, m.evidence FROM json_each(?) j
                JOIN document_mentions m ON m.file_id=j.value JOIN files f ON f.id=m.file_id
                ORDER BY CAST(j.key AS INTEGER)
                """, (json.dumps(batch),))

    for row in rows():
        budget -= len(row["evidence"])
        if budget < 0:
            break
        doc = json.loads(row["evidence"])
        mentions = doc.pop("mentions")
        if capture_mentions:
            doc["mentions"] = {(field, value): evidence for field, value, evidence in mentions}
        doc.update(file_id=row["id"], relative_path=row["relative_path"], source_hash=row["source_hash"])
        docs[row["id"]] = doc
    info["loaded"] = len(docs)
    if len(ids) > MAX_NODES or budget < 0:
        info.update(incomplete=True, neighborhood_limited=True)
    return docs
