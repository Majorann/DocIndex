"""Bounded text similarity over a read-only snapshot of indexed chunks."""
from __future__ import annotations

import contextlib
import hashlib
import heapq
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

if __package__:
    from . import doc_index as core
else:
    import doc_index as core


MAX_DOCUMENTS = 2_000
MAX_CHARS = 100_000
MAX_TOTAL_CHARS = 8_000_000
MAX_CHUNKS = 256
SKETCH_SIZE = 128
MAX_POSTING = 32
MAX_CANDIDATES = 32
MAX_MEMBERS = 50
MAX_PAGE = 500

_TOKENS = re.compile(r"[^\W_]+", re.UNICODE)
_FILES = """SELECT id AS file_id, relative_path, source_hash, extension
            FROM files WHERE lifecycle_status='active' AND parse_status='success'"""


@dataclass(slots=True)
class _Document:
    metadata: dict
    digest: bytes | None
    sketch: frozenset[int]
    partial: bool


def _validate(threshold: float, offset: int, limit: int) -> None:
    if type(threshold) not in (int, float) or not 0 < threshold <= 1:
        raise core.DocIndexError("Expected similarity threshold in (0, 1].", 2)
    if type(offset) is not int or type(limit) is not int or not (
        0 <= offset <= sys.maxsize and 1 <= limit <= MAX_PAGE
    ):
        raise core.DocIndexError(f"Expected non-negative offset and limit 1..{MAX_PAGE}.", 2)


def _read_document(db, row, budget: int) -> tuple[_Document, int]:
    remaining = min(MAX_CHARS, budget)
    chunks = []
    partial = False
    rows = db.execute(
        """SELECT substr(text, 1, ?) AS snippet
           FROM chunks WHERE file_id=? ORDER BY chunk_index LIMIT ?""",
        (remaining + 1, row["file_id"], MAX_CHUNKS + 1),
    )
    for index, chunk in enumerate(rows):
        if index == MAX_CHUNKS or len(chunk["snippet"]) > remaining:
            if index < MAX_CHUNKS:
                # The cut can split a token. Omit that token from the sketch.
                prefix = chunk["snippet"][:remaining]
                splits_token = prefix and _TOKENS.match(prefix[-1]) and _TOKENS.match(
                    chunk["snippet"][remaining]
                )
                chunks.append(_TOKENS.sub("", prefix[::-1], count=1)[::-1] if splits_token else prefix)
                remaining = 0
            partial = True
            break
        chunks.append(chunk["snippet"])
        remaining -= len(chunk["snippet"])
    consumed = min(MAX_CHARS, budget) - remaining
    normalized = unicodedata.normalize("NFKC", " ".join(chunks)).casefold()
    tokens = _TOKENS.findall(normalized)
    digest = None
    if tokens and not partial:
        digest = hashlib.sha256(" ".join(tokens).encode()).digest()
    width = min(len(tokens), 3)
    hashes = {
        int.from_bytes(hashlib.blake2b(" ".join(tokens[i:i + width]).encode(), digest_size=8).digest(),
                       "big")
        for i in range(len(tokens) - width + 1)
    } if width else set()
    return _Document(dict(row), digest, frozenset(heapq.nsmallest(SKETCH_SIZE, hashes)), partial), consumed


def _scan(db, query=None, budget: int = MAX_TOTAL_CHARS) -> tuple[list[_Document], dict]:
    documents = []
    skipped = Counter()
    query_id = query.metadata["file_id"] if query else 0
    eligible = db.execute(f"SELECT count(*) FROM ({_FILES} AND id != ?)", (query_id,)).fetchone()[0]
    scanned = 0
    for row in db.execute(f"{_FILES} AND id != ? ORDER BY id LIMIT ?", (query_id, MAX_DOCUMENTS)):
        # Stop before a document that would receive less than the regular per-file allowance.
        if budget < MAX_CHARS:
            break
        document, consumed = _read_document(db, row, budget)
        budget -= consumed
        scanned += 1
        if not document.sketch:
            skipped["no_normalized_text"] += 1
            if document.partial:
                skipped["partial_text"] += 1
            continue
        documents.append(document)
        if document.partial:
            skipped["partial_text"] += 1
    coverage = {
        "eligible_documents": eligible,
        "scanned_documents": scanned,
        "excluded_documents": eligible - scanned,
        "no_normalized_text": skipped["no_normalized_text"],
        "partial_text": skipped["partial_text"],
        "document_limit_reached": scanned == MAX_DOCUMENTS and eligible > scanned,
        "character_budget_reached": budget < MAX_CHARS and eligible > scanned,
    }
    return documents, coverage


def _score(left: _Document, right: _Document) -> tuple[float, str]:
    if left.digest is not None and left.digest == right.digest:
        return 1.0, "same_normalized_text"
    shared = left.sketch & right.sketch
    if not shared:
        return 0.0, "shared_word_shingles"
    sample = heapq.nsmallest(SKETCH_SIZE, left.sketch | right.sketch)
    return sum(value in shared for value in sample) / len(sample), "shared_word_shingles"


def _match(document: _Document, anchor: _Document, score: float, reason: str) -> dict:
    same_bytes = bool(anchor.metadata["source_hash"]) and (
        anchor.metadata["source_hash"] == document.metadata["source_hash"]
    )
    return {**document.metadata, "similarity": score, "reason": reason,
            "same_source_hash": same_bytes, "partial_text": document.partial}


def _page(results: list[dict], offset: int, limit: int, coverage: dict) -> dict:
    end = offset + limit
    return {"results": results[offset:end], "total": len(results), "offset": offset,
            "next_offset": end if end < len(results) else None, "coverage": coverage}


def related(root: Path, file_id: int, *, threshold: float = 0.5,
            offset: int = 0, limit: int = 20) -> dict:
    """Rank the scanned documents against a single active indexed file."""
    _validate(threshold, offset, limit)
    with contextlib.closing(core.connect_db(root, read_only=True)) as db:
        db.execute("BEGIN")
        snapshot = related_snapshot(db, file_id, threshold)
    return {**_page(snapshot["results"], offset, limit, snapshot["coverage"]),
            "query": snapshot["query"]}


def related_snapshot(db, file_id: int, threshold: float) -> dict:
    """Return all bounded matches within a transaction owned by the caller."""
    _validate(threshold, 0, 1)
    if type(file_id) is not int or not 1 <= file_id <= 2**63 - 1:
        raise core.DocIndexError("Expected a positive file ID.", 2)
    row = db.execute(f"{_FILES} AND id=?", (file_id,)).fetchone()
    if row is None:
        raise core.DocIndexError("Active parsed file not found.", 4)
    anchor, consumed = _read_document(db, row, MAX_CHARS)
    if not anchor.sketch:
        raise core.DocIndexError("The indexed file has no usable text in the sampled region.", 4)
    documents, coverage = _scan(db, anchor, MAX_TOTAL_CHARS - consumed)
    results = []
    for document in documents:
        score, reason = _score(anchor, document)
        if score >= threshold:
            results.append(_match(document, anchor, score, reason))
    results.sort(key=lambda item: (-item["similarity"], item["reason"] != "same_normalized_text",
                                   item["file_id"]))
    return {"results": results, "total": len(results), "coverage": coverage, "query": {
        **anchor.metadata, "partial_text": anchor.partial,
    }}


def _exact_groups(documents: list[_Document]) -> tuple[list[dict], list[_Document]]:
    exact = defaultdict(list)
    representatives = []
    for document in documents:
        if document.digest is None:
            representatives.append(document)
        else:
            exact[document.digest].append(document)
    groups = []
    for members in exact.values():
        anchor = members[0]
        representatives.append(anchor)
        if len(members) > 1:
            groups.append({"kind": "same_normalized_text", "similarity": 1.0,
                           "member_count": len(members),
                           "members": [_match(member, anchor, 1.0, "same_normalized_text")
                                       for member in members[:MAX_MEMBERS]]})
    representatives.sort(key=lambda doc: doc.metadata["file_id"])
    return groups, representatives


def similar_groups(root: Path, *, threshold: float = 0.8,
                   offset: int = 0, limit: int = 20) -> dict:
    """Return exact-text groups and bounded pairs of near-text representatives."""
    _validate(threshold, offset, limit)
    with contextlib.closing(core.connect_db(root, read_only=True)) as db:
        db.execute("BEGIN")
        documents, coverage = _scan(db)
    exact, representatives = _exact_groups(documents)
    postings = defaultdict(list)
    for index, document in enumerate(representatives):
        for value in document.sketch:
            posting = postings[value]
            if len(posting) <= MAX_POSTING:
                posting.append(index)
    coverage["frequent_shingles_ignored"] = sum(len(posting) > MAX_POSTING for posting in postings.values())
    coverage["anchors_with_candidate_limit"] = 0
    approximate = []
    for index, anchor in enumerate(representatives):
        candidates = Counter(
            candidate for value in anchor.sketch if len(postings[value]) <= MAX_POSTING
            for candidate in postings[value] if candidate > index
        )
        if len(candidates) > MAX_CANDIDATES:
            coverage["anchors_with_candidate_limit"] += 1
        for candidate in heapq.nsmallest(MAX_CANDIDATES, candidates, key=lambda i: (-candidates[i], i)):
            document = representatives[candidate]
            score, _ = _score(anchor, document)
            if score >= threshold:
                approximate.append((score, index, candidate))
    approximate.sort(key=lambda pair: (-pair[0], pair[1], pair[2]))
    # Materialize pair metadata only for the requested page.
    total = len(exact) + len(approximate)
    end = offset + limit
    results = exact[offset:end]
    for score, first, second in approximate[max(0, offset - len(exact)):max(0, end - len(exact))]:
        anchor, document = representatives[first], representatives[second]
        results.append({"kind": "near_text", "similarity": score, "member_count": 2,
                        "members": [_match(anchor, anchor, 1.0, "group_anchor"),
                                    _match(document, anchor, score, "shared_word_shingles")]})
    return {"results": results, "total": total, "offset": offset,
            "next_offset": end if end < total else None, "coverage": coverage}
