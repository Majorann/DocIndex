"""Evidence-backed document sets derived from a bounded index snapshot."""
from __future__ import annotations

import contextlib
import json
import re
from collections import defaultdict

if __package__:
    from . import doc_index as core, document_mentions, relation_decisions as reviews, relation_matching as match
    from . import relation_index
else:
    import doc_index as core
    import document_mentions
    import relation_decisions as reviews
    import relation_matching as match
    import relation_index


KINDS = {"contract", "addendum", "specification", "appendix", "invoice", "act", "payment", "other"}
MAX_FILES = 2000
MAX_CHARS = 8_000_000


def _scan(root, offset, limit, anchor=None, priority=(), *, snapshot=None, capture_mentions=False,
          inn=None, organization=None, depth=2, linked_only=False):
    if not 0 <= offset < 2**31 or not 1 <= limit <= 50:
        raise core.DocIndexError("Expected offset 0..2147483647 and limit 1..50", 2)
    documents = {}
    remaining = MAX_CHARS
    connection = (contextlib.nullcontext(snapshot) if snapshot is not None
                  else contextlib.closing(core.connect_db(root, read_only=True)))
    with connection as db:
        if snapshot is None:
            db.execute("BEGIN")
        active = "FROM files WHERE lifecycle_status='active'"
        total = db.execute("SELECT COUNT(*) " + active).fetchone()[0]
        eligible = active + " AND parse_status IN ('success','empty')"
        readable = db.execute("SELECT COUNT(*) " + eligible).fetchone()[0]
        preferred = set(priority)
        coverage = relation_index.coverage(db, total, readable)
        if coverage is not None:
            documents = relation_index.read(db, coverage, anchor, preferred, inn, organization, capture_mentions,
                                            depth, linked_only=linked_only)
            if anchor is not None and anchor not in documents:
                raise core.DocIndexError("Expected a readable active file", 4)
            return documents, coverage
        db.create_function("preferred", 1, lambda fid: int(fid in preferred))
        order = " ORDER BY id=? DESC, preferred(id) DESC, id" if anchor else " ORDER BY id"
        params = (anchor, MAX_FILES) if anchor else (MAX_FILES,)
        rows = db.execute("SELECT id, filename, relative_path, source_hash, metadata_json, extension, page_count " +
                          eligible + order + " LIMIT ?", params)
        for row in rows:
            if remaining <= 0:
                break
            doc = document_mentions.inspect_document(db, row, max_chars=min(100_000, remaining),
                                                     capture_mentions=capture_mentions,
                                                     pdf_pages=row["page_count"] if row["extension"] == ".pdf" else None)
            remaining -= doc.pop("scanned_chars")
            documents[row["id"]] = dict(doc, file_id=row["id"], relative_path=row["relative_path"],
                                         source_hash=row["source_hash"])
    if anchor is not None and anchor not in documents:
        raise core.DocIndexError("Expected a readable active file", 4)
    partial = sum(d["truncated"] or d["partial_pdf"] for d in documents.values())
    partial_pdfs = sum(d["partial_pdf"] for d in documents.values())
    return documents, {"strategy": "scan", "active": total, "scanned": len(documents), "unreadable": total - readable,
                       "skipped": readable - len(documents), "partial_documents": partial, "partial_pdfs": partial_pdfs,
                       "incomplete": bool(total != len(documents) or partial)}


def _identity(doc):
    return {key: doc[key] for key in ("file_id", "relative_path", "source_hash", "kind", "numbers", "date", "truncated")}


def _page(items, coverage, offset, limit):
    page = []
    remaining = 52000
    for item in items[offset:offset + limit]:
        size = len(json.dumps(item, ensure_ascii=False))
        if page and size > remaining:
            break
        page.append(item)
        remaining -= size
    end = offset + len(page)
    return {"results": page, "total": len(items), "offset": offset,
            "next_offset": end if end < len(items) else None, "coverage": coverage}


def counterparty(root, *, inn=None, organization=None, file_id=None, threshold=None, offset=0, limit=10):
    if file_id is not None or threshold is not None or (inn is None and organization is None):
        raise core.DocIndexError("Supply file_id for similarity or --inn and/or --organization for lookup", 2)
    if inn is not None and not re.fullmatch(r"[0-9]{10}(?:[0-9]{2})?", inn):
        raise core.DocIndexError("Expected a 10 or 12 digit INN", 2)
    if organization is not None and not organization.strip():
        raise core.DocIndexError("Expected a non-empty organization", 2)
    docs, coverage = _scan(root, offset, limit, inn=inn, organization=organization)
    items = []
    for doc in docs.values():
        fields = doc["fields"]
        if inn and inn not in fields.get("inn", []):
            continue
        evidence = {"inn": inn} if inn else {}
        if organization:
            name = next((v for v in fields.get("organizations", []) + fields.get("parties", [])
                         if organization.strip().casefold() in v.casefold()), None)
            if not name:
                continue
            evidence["organization"] = name
        items.append(dict(_identity(doc), matched=evidence))
    return _page(items, coverage, offset, limit)


def _rules(entries):
    counts = {}
    for value in entries or ():
        kind, sep, count = value.partition(":")
        if kind not in KINDS or kind in counts or (sep and not re.fullmatch("[1-9][0-9]{0,3}", count)):
            raise core.DocIndexError("Each requirement must be a unique KIND or KIND:COUNT (1..9999)", 2)
        counts[kind] = int(count or "1")
    return counts


def _review(decisions, left, right):
    return reviews.lookup(decisions, left["file_id"], right["file_id"],
                          left["source_hash"], right["source_hash"]) or {"status": "suggested"}


def _link(anchor, doc, decision):
    proof, cut = match.evidence(anchor, doc)
    if not proof and decision["status"] == "suggested":
        return None
    strong = any(reason["strength"] == "strong" for reason in proof)
    return dict(_identity(doc), **decision, reasons=proof, evidence_truncated=cut,
                strength="strong" if strong else "weak", conflicts=match.conflicts(anchor, doc))


def _indirect(docs, members, decisions, links, strict):
    """Follow one additional explicit reference, avoiding ambiguous targets."""
    anchor = members[0]
    direct = {d["file_id"] for d in members}
    targets = match.reference_targets(docs, direct)
    for source in docs.values():
        for ref in source["references"]:
            candidates = match.compatible_targets(targets, ref)
            if len(candidates) != 1:
                continue
            target = next(iter(candidates.values()))
            if (source["file_id"] in direct) == (target["file_id"] in direct):
                continue
            via, doc = (source, target) if source["file_id"] in direct else (target, source)
            fid = doc["file_id"]
            if fid in links and links[fid]["strength"] == "strong":
                continue
            decision = _review(decisions, anchor, doc)
            if decision["status"] == "rejected" or _review(decisions, via, doc)["status"] == "rejected":
                continue
            link = _link(anchor, doc, decision)
            if link is None:
                link = dict(_identity(doc), **decision, reasons=[], conflicts=match.conflicts(anchor, doc),
                            evidence_truncated=False)
            if any(c["kind"] in {"different_contract_number", "different_reference_date"}
                   for c in link["conflicts"]):
                continue
            if strict and (link["conflicts"] or match.conflicts(via, doc)):
                continue
            link["strength"] = "strong"
            link["resolution"] = match.resolution(link, targets)
            if strict and link["resolution"] != "probable":
                continue
            link["reasons"].insert(0, {"kind": "indirect_reference", "via_file_id": via["file_id"],
                                       "source_file_id": source["file_id"], "target_file_id": target["file_id"],
                                       "reference": ref, "strength": "strong"})
            links[fid] = link
            members.append(doc)


def _gaps(members, decisions, rules):
    inventory = defaultdict(set)
    targets = defaultdict(list)
    for doc in members:
        # Count a numbered document once even if multiple copies or editions exist.
        key = tuple(match.number_key(n) for n in doc["numbers"]) or (doc["source_hash"],)
        inventory[doc["kind"]].add(key)
        for number in doc["numbers"]:
            targets[doc["kind"], match.number_key(number)].append(doc)
    gaps = []
    for doc in members:
        for ref in doc["references"]:
            candidates = targets[ref["kind"], match.number_key(ref["number"])]
            for other in candidates:
                if other["file_id"] == doc["file_id"]:
                    continue
                status = _review(decisions, doc, other)["status"]
                dated = ref.get("date") and other["date"]
                if status == "confirmed" or (status != "rejected" and (not dated or ref["date"] == other["date"])):
                    break
            else:
                gaps.append({"kind": "unresolved_reference", "source_file_id": doc["file_id"],
                             "reference": ref, "scope": "linked_documents"})
    for kind, count in rules.items():
        found = len(inventory[kind])
        if found < count:
            gaps.append({"kind": "requirement", "document_kind": kind, "required": count,
                         "found": found, "shortfall": count - found})
    return gaps, {k: len(v) for k, v in inventory.items()}


def _linked_set(docs, decisions, file_id, include_rejected, depth, *, strict=False):
    anchor = docs[file_id]
    links = {}
    members = [anchor]
    targets = match.reference_targets(docs)
    for fid, doc in docs.items():
        if fid == file_id:
            continue
        decision = _review(decisions, anchor, doc)
        if decision["status"] == "rejected" and not include_rejected:
            continue
        link = _link(anchor, doc, decision)
        if not link:
            continue
        links[fid] = link
        link["resolution"] = match.resolution(link, targets)
        eligible = link["status"] == "suggested" and link["strength"] == "strong"
        if strict:
            eligible &= link["resolution"] == "probable"
        elif any(c["kind"] in {"different_reference_date", "different_contract_date"} for c in link["conflicts"]):
            eligible = False
        if link["status"] == "confirmed" or eligible:
            members.append(doc)
    for _ in range(1, depth):
        previous = len(members)
        _indirect(docs, members, decisions, links, strict)
        if len(members) == previous:
            break
    return links, members


def report(root, mode, file_id, *, include_rejected=False, require=None, offset=0, limit=10, depth=2,
           strict=False):
    if not 1 <= file_id < 2**63:
        raise core.DocIndexError("Expected a positive file ID", 2)
    rules = _rules(require)
    decisions = reviews.load(root)
    if mode == "graph":
        if __package__:
            from . import document_graph
        else:
            import document_graph
        return document_graph.graph(root, file_id, decisions, include_rejected, depth, offset, limit)
    docs, coverage = _scan(root, offset, limit, file_id, reviews.peers(decisions, file_id, include_rejected),
                           depth=depth, linked_only=mode in {"missing", "timeline", "explore"})
    anchor = docs[file_id]
    links, members = _linked_set(docs, decisions, file_id, include_rejected, depth, strict=strict)
    extra = {}
    if mode == "relations":
        items = sorted(links.values(), key=lambda x: (x["status"] != "confirmed", x["status"] == "rejected",
                                              x["strength"] != "strong", x["file_id"]))
    elif mode == "explore":
        if __package__:
            from .document_graph import describe_reference
        else:
            from document_graph import describe_reference
        gaps, counts = _gaps(members, decisions, rules)
        items = sorted((links[d["file_id"]] for d in members[1:]),
                       key=lambda x: (x["status"] != "confirmed", not x["date"], x["date"], x["file_id"]))
        targets = match.reference_targets(docs)
        for link in items[offset:offset + limit]:
            for reason in link["reasons"][:3]:
                if reason["kind"] in {"explicit_reference", "indirect_reference"}:
                    reason.update(describe_reference(docs, targets, reason))
        # Explore renders compact reasons, so large saved reviews must not
        # consume the page budget before the compact projection is built.
        return {"anchor": _identity(anchor), "counts": counts, "gaps": gaps, "coverage": coverage,
                "results": items[offset:offset + limit], "total": len(items)}
    elif mode == "timeline":
        events = [dict(_identity(anchor), status="anchor")] + [links[d["file_id"]] for d in members[1:]]
        items = sorted(events, key=lambda x: (not x["date"], x["date"], x["file_id"]))
    elif mode == "missing":
        items, counts = _gaps(members, decisions, rules)
        included = {d["file_id"] for d in members}
        excluded = {state: sum(fid not in included and link["strength"] == "strong" and link["resolution"] == state
                               for fid, link in links.items())
                    for state in ("ambiguous", "conflicting")}
        extra = {"counts": counts, "requirements": rules, "strict": strict, "excluded": excluded,
                 "status": "incomplete" if coverage["incomplete"] else ("missing" if items else "success")}
    else:
        raise core.DocIndexError("Unknown relation report", 2)
    return {"anchor": _identity(anchor), **extra, **_page(items, coverage, offset, limit)}
