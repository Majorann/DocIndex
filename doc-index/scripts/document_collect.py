"""Build a bounded read-only evidence packet from ranked search hits."""
from __future__ import annotations

import json
import re
from collections import Counter
from contextlib import closing
from pathlib import Path

if __package__:
    from . import doc_index as core
else:
    import doc_index as core


def _tokens(packet: dict | list) -> int:
    return (len(core.json_dump(packet).encode("utf-8")) + 3) // 4


def _overlap(left: str, right: str) -> int:
    # Only remove substantial, exact suffix-prefix matches.
    start = left.find(right[:16], max(0, len(left) - len(right)))
    while start >= 0 and len(left) - start >= 16:
        if right.startswith(left[start:]):
            return len(left) - start
        start = left.find(right[:16], start + 1)
    return 0


def _fit(packet: dict, quote: dict, text: str, terms: list[str], budget: int, span=None) -> bool:
    packet["quotes"].append(quote)
    quote.update(text=text, truncated=False)
    if _tokens(packet) <= budget:
        return True
    # Prefer the FTS match. Semantic and legacy hits may only have literal terms.
    focus = span[0] if span else min(
        (m.start() for word in terms if (m := re.search(re.escape(word), text, re.I))), default=0)
    base = quote["offset"]

    def window(size: int) -> None:
        start = min(len(text) - size, max(0, focus - size // 3))
        if span:
            start = max(start, span[1] - size)
        quote.update(offset=base + start, text=text[start:start + size])

    low, high = 0, len(text)
    while high - low > 1:
        mid = (low + high) // 2
        window(mid)
        if _tokens(packet) <= budget:
            low = mid
        else:
            high = mid
    if low < 16 or (span and low < span[1] - span[0]):
        packet["quotes"].pop()
        return False
    window(low)
    return True


def collect(root: Path, search_result: dict, *, max_tokens=2000, per_file=2, share_budget=False) -> dict:
    if type(max_tokens) is not int or not 256 <= max_tokens <= 8000:
        raise core.DocIndexError("max_tokens must be in 256..8000", 2)
    if type(per_file) is not int or not 1 <= per_file <= 10:
        raise core.DocIndexError("per_file must be in 1..10", 2)

    hits = search_result["results"]
    terms = [word for word in core.query_terms(search_result.get("query", ""))
             if word.upper() not in {"AND", "OR", "NOT", "NEAR"} and len(word) <= 128]
    # Reserve room for all counters before fitting any text.
    reasons = ("non_content", "unavailable", "unverified", "duplicate", "per_file", "budget")
    packet = dict(contract_version=core.CONTRACT_VERSION, mode=search_result["mode"], max_tokens=max_tokens, estimated_tokens=max_tokens,
                  truncated=False, skipped=dict.fromkeys(reasons, len(hits)), warnings=["Some sources could not be verified."], quotes=[])
    if "next_offset" in search_result:
        packet["next_offset"] = search_result["next_offset"]
    for warning in search_result.get("warnings", []):
        if len(warning) > max_tokens or _tokens(packet) + _tokens([warning]) > max_tokens // 2:
            packet["warnings"].append("Further search warnings omitted.")
            packet["truncated"] = True
            break
        packet["warnings"].append(warning)

    counts, skipped = Counter(), Counter()
    accepted = {}
    verified = {}
    config = core.load_config(root)
    cap = 32000
    with closing(core.connect_db(root, read_only=True)) as db:
        db.execute("BEGIN")
        for position, hit in enumerate(hits):
            fid, cid = hit["file_id"], hit["chunk_id"]
            if cid is None:
                skipped["unavailable"] += 1
                continue
            matches = hit.get("matched_fields")
            if matches is not None and not {"text", "semantic"}.intersection(matches):
                skipped["non_content"] += 1
                continue
            if counts[fid] >= per_file:
                skipped["per_file"] += 1
                continue
            span = hit.get("match_span")
            base = max(0, span[0] - cap // 3, span[1] - cap) if span and span[1] > cap else 0
            if span and (base > span[0] or span[0] >= span[1]):
                skipped["budget"] += 1
                continue
            row = db.execute(
                """SELECT f.relative_path, f.source_hash, f.pipeline_fingerprint, c.chunk_index,
                          substr(c.text,?,?) AS body, length(c.text) AS body_size,
                          substr(c.source_locator_json,1,?) AS locator
                   FROM chunks c JOIN files f ON f.id=c.file_id
                   WHERE c.id=? AND f.id=? AND f.source_hash=? AND f.relative_path=?
                     AND f.lifecycle_status='active' AND f.parse_status='success'""",
                (base + 1, cap, cap, cid, fid, hit["source_hash"], hit["relative_path"]),
            ).fetchone()
            if row is None:
                skipped["unverified"] += 1
                continue
            if len(row["locator"]) >= cap:
                skipped["budget"] += 1
                continue
            if fid not in verified:
                try:
                    core.checked_source(root, row, config)
                except (core.DocIndexError, OSError):
                    verified[fid] = False
                else:
                    verified[fid] = True
            if not verified[fid]:
                skipped["unverified"] += 1
                continue
            try:
                revision = core.chunk_revision(db, fid, cid, hit.get("chunk_revision"))
            except core.DocIndexError:
                skipped["unverified"] += 1
                continue
            body, index = row["body"], row["chunk_index"]
            if (fid, index) in accepted or any(body in q["text"] for q in packet["quotes"]):
                skipped["duplicate"] += 1
                continue
            start = _overlap(accepted.get((fid, index - 1), ""), body)
            end = len(body) - _overlap(body, accepted.get((fid, index + 1), ""))
            if span:
                # Never trim the hit away when adjacent chunks overlap.
                if span[1] > base + len(body):
                    skipped["budget"] += 1
                    continue
                start = min(start, span[0] - base)
                end = max(end, span[1] - base)
                span = (span[0] - base - start, span[1] - base - start)
            text = body[start:end]
            if not text.strip():
                skipped["duplicate"] += 1
                continue
            quote = dict(file_id=fid, chunk_id=cid, relative_path=row["relative_path"],
                         source_hash=row["source_hash"], source_locator=json.loads(row["locator"]),
                         offset=base + start, chunk_revision=revision, matched_fields=matches or [])
            budget = max_tokens
            if share_budget:
                used = _tokens(packet)
                budget = min(max_tokens, used + max(160, (max_tokens - used) // (len(hits) - position)))
            if not _fit(packet, quote, text, terms, budget, span):
                skipped["budget"] += 1
                continue
            quote["truncated"] = len(quote["text"]) < row["body_size"]
            packet["truncated"] |= quote["truncated"]
            accepted[fid, index] = quote["text"]
            counts[fid] += 1

    if not skipped["unverified"]:
        packet["warnings"].pop(0)
    packet["skipped"] = dict(skipped)
    packet["truncated"] |= bool(skipped)
    while packet["estimated_tokens"] != (size := _tokens(packet)):
        packet["estimated_tokens"] = size
    return packet

