"""Build a bounded overview of one linked set, keeping verified quotes separate."""
from __future__ import annotations

if __package__:
    from . import doc_index as core, document_collect as evidence, document_relations as relations
else:
    import doc_index as core
    import document_collect as evidence
    import document_relations as relations


def _summary(link):
    item = {key: link[key] for key in ("file_id", "relative_path", "source_hash", "kind", "date",
                                        "status", "strength", "resolution", "evidence_truncated")}
    item["conflicts"] = [c["kind"] for c in link["conflicts"]]
    item["reasons"] = []
    for reason in link["reasons"][:3]:
        fields = ("kind", "number", "source_file_id", "target_file_id", "via_file_id", "chunk_id",
                  "field", "date", "suggested_type", "target_versions", "ambiguous")
        proof = {key: reason[key] for key in fields if key in reason}
        if "reference" in reason:
            proof.update({key: reason["reference"][key] for key in ("number", "chunk_id")})
        if reason.get("right_references"):
            proof.update(source_file_id=link["file_id"], chunk_id=reason["right_references"][0]["chunk_id"])
        item["reasons"].append(proof)
    item["evidence_truncated"] |= len(link["reasons"]) > 3
    return item


def _candidate(doc, hits):
    fid = doc["file_id"]
    hit = hits.get(fid)
    if hit and hit["source_hash"] != doc["source_hash"]:
        raise core.DocIndexError("Index changed during exploration. Retry the search.", 4)
    if hit and {"text", "semantic"}.intersection(hit["matched_fields"]):
        return hit
    # A linked file may mention the contract without matching the search words.
    for reason in doc.get("reasons", []):
        if reason.get("source_file_id") == fid and "chunk_id" in reason:
            return dict(file_id=fid, relative_path=doc["relative_path"], source_hash=doc["source_hash"],
                        chunk_id=reason["chunk_id"])
    return hit


def explore(root, query, *, file_id=None, limit=6, depth=2, max_tokens=2000, require=None, mode="hybrid",
            strict=False):
    if not 1 <= limit <= 20 or depth not in (1, 2) or not 768 <= max_tokens <= 8000:
        raise core.DocIndexError("Expected limit 1..20, depth 1..2 and max_tokens 768..8000", 2)
    search = core.search_index(root, query, 20, mode=mode, group_by_file=True, offset=0)
    hits = {hit["file_id"]: hit for hit in search["results"]}
    if file_id is None:
        readable = [fid for fid, hit in hits.items() if hit["content_available"]]
        file_id = next((fid for fid in readable if {"text", "semantic"}.intersection(hits[fid]["matched_fields"])),
                       readable[0] if readable else None)
    if file_id is None:
        relations._rules(require)
        index = core.status_index(root)
        unreadable = index["active_files"] - index["parse_status"].get("success", 0)
        partial = bool(unreadable or index["stale_pipeline_files"] or
                       (index["last_scan"] or {}).get("status") != "success")
        if index["active_files"] and not partial:
            _, coverage = relations._scan(root, 0, limit)
            partial = coverage["incomplete"]
        else:
            coverage = dict(active=index["active_files"], unreadable=unreadable, incomplete=partial)
        overview = dict(anchor=None, links=[], gaps=[], coverage=coverage,
                        status="incomplete" if partial or hits or search["warnings"] else "no_match")
        packet = evidence.collect(root, search, max_tokens=max_tokens - evidence._tokens(overview) - 32)
    else:
        report = relations.report(root, "explore", file_id, require=require, depth=depth, limit=limit, strict=strict)
        anchor = report["anchor"]
        overview = dict(anchor=anchor, links=[], gaps=[], counts=report["counts"],
                        coverage=report["coverage"], link_count=report["total"],
                        gap_count=len(report["gaps"]), status="incomplete")
        # Reserve space for excerpts even if paths or reference lists are unusually long.
        if evidence._tokens(overview) > max_tokens - 300:
            raise core.DocIndexError("Anchor metadata exceeds budget. Increase max_tokens.", 2)
        for gap in report["gaps"][:limit]:
            if "reference" in gap:
                # The indexed mention has not been checked against the current source.
                gap = dict(gap, reference={k: gap["reference"][k] for k in ("kind", "number", "chunk_id")})
            if evidence._tokens(overview) + evidence._tokens(gap) > max_tokens // 3:
                break
            overview["gaps"].append(gap)
        representatives = {anchor["source_hash"]: anchor["file_id"]}
        for link in report["results"][:limit - 1]:
            item = _summary(link)
            representative = representatives.setdefault(item["source_hash"], item["file_id"])
            if representative != item["file_id"]:
                item["duplicate_of"] = representative
            if evidence._tokens(overview) + evidence._tokens(item) > max_tokens // 2:
                break
            overview["links"].append(item)
        docs = [anchor, *(link for link in overview["links"] if "duplicate_of" not in link)]
        candidates = [hit for doc in docs if (hit := _candidate(doc, hits))]
        packet = evidence.collect(root, {**search, "results": candidates},
                                  max_tokens=max_tokens - evidence._tokens(overview) - 32,
                                  per_file=1, share_budget=True)
        if (not report["coverage"]["incomplete"] and len(overview["links"]) == report["total"]
                and not any(link["evidence_truncated"] for link in overview["links"])
                and len(overview["gaps"]) == len(report["gaps"]) and not packet["truncated"]
                and not packet["warnings"] and search["next_offset"] is None
                and len(packet["quotes"]) == len(docs)):
            overview["status"] = "found"
    packet.update(overview, max_tokens=max_tokens)
    packet["truncated"] |= overview["status"] == "incomplete"
    while packet["estimated_tokens"] != (size := evidence._tokens(packet)):
        packet["estimated_tokens"] = size
    return packet
