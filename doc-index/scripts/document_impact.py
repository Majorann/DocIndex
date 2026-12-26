"""Find changed values in the earlier revision's linked set, without writes."""
from __future__ import annotations

from contextlib import closing
from collections import defaultdict
import json
import re

if __package__:
    from . import doc_index as core, document_compare as compare, document_graph as graph
    from . import document_relations as relations, entity_extraction
    from .document_explore import _summary
else:
    import doc_index as core
    import document_compare as compare
    import document_graph as graph
    import document_relations as relations
    import entity_extraction
    from document_explore import _summary


FIELDS = {"amounts", "dates", "payment_term", "contract_term", "contract_subject", "vat_rate"}
CHANGE_PAGE = 10
_DATE_LABEL = re.compile(
    r"\bсрок[ \t]+(?:(?P<payment>оплаты)|(?P<delivery>поставки)|(?P<performance>исполнения)|"
    r"(?P<work>выполнения работ)|(?P<validity>действия (?:договора|контракта)))"
    r"[ \t]*[:=][ \t]*(?:до[ \t]+)?$", re.I,
)


def _fields(body):
    items = entity_extraction.extract(body)
    dates = {item["start"]: item["end"] for item in items if item["field"] == "dates"}
    for item in items:
        if item["field"] not in FIELDS:
            continue
        if item["field"] == "dates":
            label = _DATE_LABEL.search(body[max(0, item["start"] - 100):item["start"]])
            if label:
                item["role"] = label.lastgroup
        if item["field"] in {"contract_term", "payment_term", "contract_subject"}:
            end = dates.get(item["start"])
            if end and not body[end:item["end"]].strip(" .;,"):
                # The date alone also matches documents without the term label.
                continue
        yield item


def _values(db, fid, literals, coverage, wanted=None):
    """Keep the first indexed occurrence, including the offset within its chunk."""
    values = {}
    remaining = min(100_000, coverage["remaining_chars"])
    rows = db.execute("SELECT id, substr(text,1,?) AS body FROM chunks WHERE file_id=? "
                      "ORDER BY chunk_index LIMIT 1001", (remaining + 1, fid))
    for index, row in enumerate(rows):
        body = row["body"]
        if index == 1000 or len(body) > remaining:
            coverage["partial_values"] += 1
            if index == 1000 or not remaining:
                break
            # Do not interpret a cut-off amount, date or term as a complete field.
            body = body[:remaining].rpartition("\n")[0]
            remaining = 0
        else:
            remaining -= len(body)
        coverage["remaining_chars"] -= len(body)
        if literals:
            items = (dict(field="clause", value=value, start=start, end=start + len(value))
                     for value in literals if (start := body.find(value)) >= 0)
        else:
            items = _fields(body)
        for item in items:
            field, value = item["field"], item["value"]
            if field == "amounts":
                normalized = core.amount_value(value)
            elif field in {"payment_term", "contract_term", "contract_subject"}:
                normalized = value.casefold().rstrip(" .;,")
            else:
                normalized = value
            key = field, normalized, item.get("currency")
            # Compare roles within revisions, but accept a different role on
            # dependent invoices (contract total versus amount due).
            if field == "dates" or (field == "amounts" and wanted is None):
                key += (item.get("role"),)
            if key in values or (wanted is not None and key[:3] not in wanted):
                continue
            if len(values) >= 500:
                coverage["partial_values"] += 1
                return values
            values[key] = dict(file_id=fid, chunk_id=row["id"],
                               **{k: item[k] for k in ("field", "value", "currency", "role", "start", "end")
                                  if k in item})
        if not remaining:
            if next(rows, None) is not None:
                coverage["partial_values"] += 1
            break
    return values


def _proof(db, fact, digest):
    fid, cid = fact["file_id"], fact["chunk_id"]
    start = max(0, fact["start"] - 70)
    row = db.execute("SELECT substr(text,?,?) AS excerpt,source_locator_json FROM chunks "
                     "WHERE file_id=? AND id=?", (start + 1, fact["end"] - start + 70, fid, cid)).fetchone()
    locator = row["source_locator_json"]
    return dict(fact, source_hash=digest, chunk_revision=core.chunk_revision(db, fid, cid),
                source_locator=json.loads(locator) if len(locator) <= 1024 else None,
                excerpt=row["excerpt"], excerpt_offset=start)


def _link_summary(link, docs, targets, decisions, anchor):
    for reason in link["reasons"][:3]:
        if reason["kind"] in {"explicit_reference", "indirect_reference"}:
            reason.update(graph.describe_reference(docs, targets, reason))
    result = _summary(link)
    for reason in result["reasons"]:
        if "via_file_id" in reason:
            via = docs[reason["via_file_id"]]
            reason["via_source_hash"] = via["source_hash"]
            reason["anchor_hop_status"] = relations._review(decisions, anchor, via)["status"]
            reason["hop_status"] = relations._review(decisions, via, docs[link["file_id"]])["status"]
    return result


def impact(root, left_id, right_id, *, left_hash=None, right_hash=None, before=None, after=None,
           depth=2, offset=0, limit=10, change_offset=0):
    if left_id == right_id or any(type(i) is not int or not 1 <= i < 2**63 for i in (left_id, right_id)):
        raise core.DocIndexError("Choose two distinct active files, earlier revision first.", 2)
    if depth not in (1, 2) or not 0 <= change_offset < 2**31 or not 0 <= offset < 2**31 or not 1 <= limit <= 50:
        raise core.DocIndexError("Expected depth 1..2, nonnegative offsets and limit 1..50.", 2)
    literals = None
    if before is not None or after is not None:
        literals = before, after
        if before == after or any(not v or not v.strip() or len(v) > 400 for v in literals):
            raise core.DocIndexError("Supply distinct before and after clauses of 1..400 characters.", 2)
    config = core.load_config(root)
    decisions = relations.reviews.load(root)
    with closing(core.connect_db(root, read_only=True)) as db:
        db.execute("BEGIN")
        left = compare._revision(db, root, config, left_id, left_hash)
        right = compare._revision(db, root, config, right_id, right_hash)
        coverage = dict(remaining_chars=relations.MAX_CHARS, partial_values=0, unverified=0)
        old = _values(db, left_id, literals, coverage)
        new = _values(db, right_id, literals, coverage)
        if literals and (("clause", before, None) not in old or ("clause", after, None) not in new):
            raise core.DocIndexError("Expected clauses were not found in the selected revision excerpts.", 4)
        if literals and (len(old) != 1 or len(new) != 1):
            raise core.DocIndexError("A clause occurs in both revisions. Supply more specific excerpts.", 2)
        # Set differences avoid inventing a one-to-one pairing of unrelated sums.
        delta = [(key, "removed", item, left) for key, item in old.items() if key not in new]
        delta.extend((key, "added", item, right) for key, item in new.items() if key not in old)
        selected = delta[change_offset:change_offset + CHANGE_PAGE]
        changes = [dict(change_id=i, kind=kind, **_proof(db, fact, row["source_hash"]))
                   for i, (_, kind, fact, row) in enumerate(selected, change_offset)]
        wanted = defaultdict(list)
        for entry, change in zip(selected, changes):
            wanted[entry[0][:3]].append(change)
        priority = relations.reviews.peers(decisions, left_id) | {right_id}
        docs, scan = relations._scan(root, offset, limit, left_id, priority, snapshot=db, depth=depth,
                                     linked_only=True)
        targets = relations.match.reference_targets(docs)
        # Never route a dependency through the replacement itself.
        replacement = docs.pop(right_id, None)
        anchor = docs[left_id]
        conflicts = relations.match.conflicts(anchor, replacement) if replacement else []
        if replacement and anchor["kind"] != replacement["kind"]:
            conflicts.append({"kind": "different_document_kind"})
        links, members = relations._linked_set(docs, decisions, left_id, False, depth)
        candidates = [d for d in members[1:] if d["source_hash"] not in (left["source_hash"], right["source_hash"])]
        candidates.sort(key=lambda d: (links[d["file_id"]]["status"] != "confirmed", d["file_id"]))
        matches = []
        checked = 0
        if wanted:
            for doc in candidates:
                if not coverage["remaining_chars"]:
                    break
                fid = doc["file_id"]
                facts = _values(db, fid, literals, coverage, wanted)
                checked += 1
                for key, fact in facts.items():
                    for change in wanted[key[:3]]:
                        # A plain date is still useful evidence, but an explicitly different
                        # deadline must not be presented as the same obligation.
                        if (fact["field"] == "dates" and fact.get("role") and change.get("role")
                                and fact["role"] != change["role"]):
                            continue
                        matches.append((change, fact))
        matches.sort(key=lambda pair: pair[0]["kind"] != "removed")
        results, verified = [], {}
        remaining = 54000 - len(core.json_dump(changes))
        end = offset
        for change, fact in matches[offset:offset + limit]:
            fid = fact["file_id"]
            digest = docs[fid]["source_hash"]
            link = links[fid]
            sources = [fid] + [r["via_file_id"] for r in link["reasons"] if "via_file_id" in r]
            for source in sources:
                if source in verified:
                    continue
                try:
                    compare._revision(db, root, config, source, docs[source]["source_hash"])
                except (core.DocIndexError, OSError):
                    verified[source] = False
                    coverage["unverified"] += 1
                else:
                    verified[source] = True
            if not all(verified[source] for source in sources):
                end += 1
                continue
            result = dict(change_id=change["change_id"], match=change["kind"],
                          action="review_old_value" if change["kind"] == "removed" else "check_new_value",
                          link=_link_summary(link, docs, targets, decisions, anchor), evidence=_proof(db, fact, digest))
            size = len(core.json_dump(result))
            if size > remaining:
                if not results:
                    raise core.DocIndexError("Impact evidence exceeds the response limit.", 2)
                break
            results.append(result)
            remaining -= size
            end += 1
        coverage.update(scan, candidates=len(candidates), checked=checked,
                        value_chars=relations.MAX_CHARS - coverage.pop("remaining_chars"),
                        unverified_ids=[fid for fid, ok in verified.items() if not ok])
        coverage["incomplete"] |= bool(coverage["partial_values"] or coverage["unverified"]
                                       or (wanted and checked < len(candidates)))
        next_change = change_offset + len(changes)
        return dict(left=compare._identity(left), right=compare._identity(right), depth=depth,
                    revision_conflicts=conflicts,
                    mode="literal" if literals else "fields", review_only=True, coverage=coverage,
                    changes=changes, change_total=len(delta), change_offset=change_offset,
                    next_change_offset=next_change if next_change < len(delta) else None,
                    results=results, total=len(matches), offset=offset, next_offset=end if end < len(matches) else None)
