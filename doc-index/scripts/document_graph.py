"""Read-only, paged projection of the linked set in one SQLite snapshot."""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
import json
import re

if __package__:
    from . import doc_index as core, document_relations as relations, relation_matching as match
else:
    import doc_index as core
    import document_relations as relations
    import relation_matching as match


_ACCEPTANCE = re.compile(r"^\s*(?:#+\s*)?акт\s+(?:выполненных работ|оказанных услуг|при[её]ма[- ]передачи)\b", re.I)


def reference_type(source, target):
    """Classify a numbered citation, never a shared party or an indirect path."""
    if target["kind"] != "contract":
        return "references"
    kind = source["kind"]
    if kind == "addendum":
        return "amends"
    if kind in {"specification", "appendix"}:
        return "supplements"
    if kind == "act" and source.get("heading") and _ACCEPTANCE.match(source["heading"]["quote"]):
        return "evidence_of_performance"
    return "relates_to_contract"


def reference_targets(docs):
    targets = defaultdict(set)
    for doc in docs.values():
        for number in doc["numbers"]:
            targets[doc["kind"], match.number_key(number)].add(doc["source_hash"])
    return targets


def describe_reference(docs, targets, reason):
    source, target = docs[reason["source_file_id"]], docs[reason["target_file_id"]]
    ref = reason.get("reference", reason)
    count = len(targets[target["kind"], match.number_key(ref["number"])])
    return {"suggested_type": reference_type(source, target), "target_versions": count, "ambiguous": count > 1}


def _revision(left, right):
    if (left["kind"] == "other" or left["kind"] != right["kind"]
            or left["source_hash"] == right["source_hash"] or not left["numbers"] or not right["numbers"]
            or match.number_key(left["numbers"][0]) != match.number_key(right["numbers"][0])):
        return None
    for field in ("inn", "ogrn", "ogrnip"):
        a, b = left["fields"].get(field, []), right["fields"].get(field, [])
        if a and b and set(a).isdisjoint(b):
            return None
    if left["date"] and right["date"]:
        return "date" if left["date"] == right["date"] else None
    for field in ("inn", "ogrn", "ogrnip"):
        if set(left["fields"].get(field, ())).intersection(right["fields"].get(field, ())):
            return field
    return None


def _edges(docs, anchor, decisions, links, include_rejected):
    """Keep actual endpoints on the second hop, including their own review status."""
    aid = anchor["file_id"]
    targets = reference_targets(docs)
    for fid, other in docs.items():
        if fid == aid:
            continue
        link = links.get(fid)
        revision = _revision(anchor, other)
        identical = bool(anchor["source_hash"] and anchor["source_hash"] == other["source_hash"])
        if not link and not revision and not identical:
            continue
        status = relations._review(decisions, anchor, other)["status"]
        if status == "rejected" and not include_rejected:
            continue
        if identical:
            yield aid, fid, "exact_copy", status, {"kind": "source_hash"}, []
            continue
        if revision and match.conflicts(anchor, other):
            revision = None
        if revision:
            proof = [(aid, anchor["heading"]), (fid, other["heading"])]
            if revision != "date":
                value = min(set(anchor["fields"][revision]).intersection(other["fields"][revision]))
                proof.extend((i, docs[i]["mentions"].get((revision, value))) for i in (aid, fid))
            yield aid, fid, "possible_revision", status, {"same_number_and": revision}, proof
        if not link:
            continue
        reasons = link["reasons"]
        for reason in reasons:
            if reason["kind"] not in {"explicit_reference", "indirect_reference"}:
                continue
            src, dst = reason["source_file_id"], reason["target_file_id"]
            ref = reason.get("reference", reason)
            pair = relations._review(decisions, docs[src], docs[dst])
            proof = [(src, ref), (src, docs[src]["heading"]), (dst, docs[dst]["heading"])]
            basis = describe_reference(docs, targets, reason)
            kind = basis.pop("suggested_type")
            yield src, dst, kind, pair["status"], dict(basis, kind=reason["kind"], number=ref["number"]), proof
        if any(r["kind"] == "explicit_reference" for r in reasons) or revision:
            continue
        shared = next((r for r in reasons if r["kind"] == "shared_contract"), None)
        if shared:
            proof = [(i, refs[0] if refs else docs[i]["heading"]) for i, refs in
                     ((aid, shared["left_references"]), (fid, shared["right_references"]))]
            yield aid, fid, "shared_contract_number", status, {"number": shared["number"]}, proof
        elif not reasons or reasons[0]["kind"] == "shared_entity":
            if not reasons:
                yield aid, fid, "reviewed_pair", status, {"kind": "manual_review"}, []
                continue
            field = reasons[0]["field"]
            values = reasons[0]["values"][0], reasons[0]["right_values"][0]
            proof = [(i, docs[i]["mentions"].get((field, value))) for i, value in zip((aid, fid), values)]
            yield aid, fid, "shared_entity", status, {"field": field, "value": values[0]}, proof
    for (field, value), mention in anchor["mentions"].items():
        if field in {"parties", "persons"}:
            continue
        yield aid, (field, value), "mentions", "suggested", {"field": field}, [(aid, mention)]


def _project(db, docs, record):
    src, dst, kind, status, basis, proof = record
    nodes = {}
    for endpoint in (src, dst):
        if isinstance(endpoint, int):
            nodes[f"doc:{endpoint}"] = dict(type="document", **relations._identity(docs[endpoint]))
    if isinstance(dst, tuple):
        field, value = dst
        target = f"{field}:{value}"
        node_type = {"organizations": "organization", "contract_numbers": "contract_number"}.get(field, "identifier")
        nodes[target] = dict(type=node_type, field=field, value=value)
    else:
        target = f"doc:{dst}"
    edge = dict(source=f"doc:{src}", target=target, type=kind, status=status,
                directed=kind not in {"exact_copy", "possible_revision", "shared_contract_number",
                                      "shared_entity", "reviewed_pair"},
                basis=basis, evidence=[])
    if isinstance(dst, int):
        edge["conflicts"] = match.conflicts(docs[src], docs[dst])
    for fid, mention in proof:
        if not mention:
            continue
        cid = mention["chunk_id"]
        key = f"chunk:{fid}:{cid}"
        if key not in nodes:
            row = db.execute("SELECT section_title, source_locator_json FROM chunks WHERE file_id=? AND id=?",
                             (fid, cid)).fetchone()
            nodes[key] = dict(type="chunk", section_title=row["section_title"], file_id=fid, chunk_id=cid,
                              source_hash=docs[fid]["source_hash"], source_locator=json.loads(row["source_locator_json"]),
                              chunk_revision=core.chunk_revision(db, fid, cid))
        edge["evidence"].append({"node": key, "quote": mention["quote"]})
    return edge, nodes


def graph(root, file_id, decisions, include_rejected, depth, offset, limit):
    if depth not in (1, 2):
        raise core.DocIndexError("Expected graph depth 1 or 2", 2)
    with closing(core.connect_db(root, read_only=True)) as db:
        db.execute("BEGIN")
        docs, coverage = relations._scan(root, offset, limit, file_id,
                                         relations.reviews.peers(decisions, file_id), snapshot=db, capture_mentions=True)
        anchor = docs[file_id]
        links, _ = relations._linked_set(docs, decisions, file_id, include_rejected, depth)
        coverage["truncated_links"] = sum(bool(link["evidence_truncated"]) for link in links.values())
        coverage["incomplete"] |= bool(coverage["truncated_links"])
        records = list(_edges(docs, anchor, decisions, links, include_rejected))
        records.sort(key=lambda r: (r[3] == "rejected", r[3] != "confirmed",
                                    r[2] in {"shared_entity", "mentions"}, r[0]))
        nodes = {f"doc:{file_id}": dict(type="document", **relations._identity(anchor))}
        edges = []
        remaining = 56000 - len(core.json_dump(nodes))
        for record in records[offset:offset + limit]:
            edge, extra = _project(db, docs, record)
            fresh = {key: value for key, value in extra.items() if key not in nodes}
            size = len(core.json_dump([edge, fresh]))
            if size > remaining:
                if not edges:
                    raise core.DocIndexError("Graph edge too large. Inspect document_relations instead.", 2)
                break
            remaining -= size
            nodes.update(fresh)
            edges.append(edge)
        end = offset + len(edges)
        return dict(anchor=f"doc:{file_id}", nodes=nodes, edges=edges, coverage=coverage,
                    total=len(records), offset=offset, next_offset=end if end < len(records) else None,
                    depth=depth, types_inferred=True, evidence_source="index")
