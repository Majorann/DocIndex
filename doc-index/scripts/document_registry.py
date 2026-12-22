"""Read-only registry over the indexed document metadata."""
from __future__ import annotations

import contextlib
import json
import re
from collections import defaultdict
from decimal import Decimal, localcontext

if __package__:
    from . import doc_index as core, entity_extraction
else:
    import doc_index as core
    import entity_extraction


_FILE_FIELDS = (
    "filename", "relative_path", "extension", "size", "modified_ns", "document_type",
    "page_count", "sheet_count", "parse_status", "enrichment_status", "embedding_status", "source_hash",
)
_AMOUNT_FIELDS = {"amounts", "vat_amount"}
_COUNT_FIELDS = {"size", "page_count", "sheet_count"}


def _items(document, name):
    if name in (*_FILE_FIELDS, "file_id", "category", "tags"):
        value = document[name]
        if name == "tags":
            return [{"value": tag} for tag in value]
        return [] if value is None or value == "" else [{"value": value}]
    return [item for item in document["fields"].get(name, [])
            if item.get("value") is not None and str(item["value"]).strip()]


def _purpose(item):
    currency = (item.get("currency") or "").strip().upper() or None
    role = (item.get("role") or "").strip().casefold() or None
    return currency, role


def _conflicting(items, numeric):
    by_purpose = defaultdict(set)
    for item in items:
        value = item["value"]
        number = core.amount_value(value) if numeric else None
        by_purpose[_purpose(item)].add(number if number is not None else " ".join(str(value).split()).casefold())
    return any(len(values) > 1 for values in by_purpose.values())


def _sum_values(document, field, totals):
    values = defaultdict(set)
    for item in _items(document, field):
        amount = core.amount_value(item["value"])
        # Bound noncanonical agent amounts before aligning their decimal places.
        if amount is not None and -4096 <= amount.as_tuple().exponent <= 4096:
            values[_purpose(item)].add(amount)
        else:
            totals["skipped_values"] += 1
    return values


def _add_sums(accumulator, values):
    for purpose, amounts in values.items():
        total, documents, count = accumulator.get(purpose, (Decimal(0), 0, 0))
        for amount in amounts:
            with localcontext() as context:
                places = min(total.as_tuple().exponent, amount.as_tuple().exponent)
                context.prec = max(total.adjusted(), amount.adjusted()) - places + 2
                total += amount
        accumulator[purpose] = total, documents + 1, count + len(amounts)


def _format_sums(field, accumulator):
    return [
        {"field": field, "currency": currency, "role": role, "sum": format(total, "f"),
         "documents": documents, "values": count}
        for (currency, role), (total, documents, count) in sorted(
            accumulator.items(), key=lambda entry: tuple(part or "" for part in entry[0])
        )
    ]


def registry(root, filters, *, fields=None, group_by=None, sum_field=None, missing=None,
             conflict=None, offset=0, limit=50):
    if (limit is not None and (type(limit) is not int or not 1 <= limit <= 500)
            or type(offset) is not int or offset < 0):
        raise core.DocIndexError("Expected limit 1..500 and non-negative offset", 2)
    missing = missing or ()
    conflict = conflict or ()
    names = [*(fields or ()), *missing, *conflict]
    names.extend(name for name in (group_by, sum_field) if name is not None)
    if any(not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", name) for name in names):
        raise core.DocIndexError("Expected registry field names", 2)

    custom = core.load_config(root).get("extraction", {}).get("fields", {}) if names else {}
    attributes = {*_FILE_FIELDS, "file_id", "category", "tags"}
    known = attributes | set(core.ENTITY_FIELDS) | set(entity_extraction.FIELDS) | custom.keys()
    if unknown := sorted(set(names) - known):
        raise core.DocIndexError("Unknown registry fields: " + ", ".join(unknown), 2)
    numeric = _AMOUNT_FIELDS | _COUNT_FIELDS | {
        name for name, spec in custom.items() if spec["type"] == "number" and name not in attributes
    }
    if sum_field is not None and sum_field not in numeric:
        raise core.DocIndexError("Expected a numeric registry sum field", 2)

    end_offset = offset + limit if limit is not None else None
    results = []
    groups = {}
    totals = {"documents": 0, "bytes": 0, "files_with_page_count": 0, "known_pages": None}
    if sum_field:
        totals["skipped_values"] = 0
    sums = {}
    with contextlib.closing(core.connect_db(root, read_only=True)) as db:
        db.execute("BEGIN")
        where, params = filters.sql(db)
        columns = ", ".join(f"f.{name}" for name in _FILE_FIELDS)
        rows = db.execute(
            f"""SELECT f.id AS file_id, {columns}, f.metadata_json
                FROM files f WHERE f.lifecycle_status='active' {where}
                ORDER BY fold(f.filename), f.relative_path, f.id""",
            params,
        )
        for row in rows:
            document = dict(row)
            view = core.effective_metadata(json.loads(document.pop("metadata_json")),
                                           document["source_hash"], document["relative_path"])
            document.update(fields=view["fields"], category=view["category"], tags=view["tags"])
            if any(_items(document, name) for name in missing):
                continue
            if any(not _conflicting(_items(document, name), name in numeric) for name in conflict):
                continue

            index = totals["documents"]
            totals["documents"] += 1
            totals["bytes"] += document["size"]
            if document["page_count"] is not None:
                totals["files_with_page_count"] += 1
                totals["known_pages"] = (totals["known_pages"] or 0) + document["page_count"]
            amounts = _sum_values(document, sum_field, totals) if sum_field is not None else {}
            _add_sums(sums, amounts)
            if group_by is not None:
                memberships = {item["value"] for item in _items(document, group_by)} or {None}
                for value in memberships:
                    group = groups.setdefault(value, {"value": value, "documents": 0, "sums": {}})
                    group["documents"] += 1
                    _add_sums(group["sums"], amounts)
            elif offset <= index and (end_offset is None or index < end_offset):
                if fields:
                    document["fields"] = {name: _items(document, name) for name in fields}
                document["values"] = {name: [item["value"] for item in items]
                                      for name, items in document["fields"].items()}
                results.append(document)

    total = totals["documents"]
    if group_by is not None:
        total = len(groups)
        ordered = sorted(groups.values(), key=lambda group: (
            -group["documents"], group["value"] is None, str(group["value"]).casefold(),
            str(group["value"]), type(group["value"]).__name__,
        ))
        results = ordered[offset:end_offset]
        for group in results:
            group["sums"] = _format_sums(sum_field, group["sums"])
    totals["sums"] = _format_sums(sum_field, sums)
    end = offset + len(results)
    return {"results": results, "total": total, "totals": totals, "offset": offset,
            "next_offset": end if end < total else None, "group_by": group_by, "sum_field": sum_field}
