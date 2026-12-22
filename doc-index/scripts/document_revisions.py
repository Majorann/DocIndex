"""Read-only revision tools shared by CLI and MCP."""
from __future__ import annotations

import contextlib
import json
from pathlib import Path

if __package__:
    from . import doc_index as core
else:
    import doc_index as core


_GROUPS = """
    SELECT source_hash, COUNT(*) AS copies, MAX(size) AS bytes,
           COUNT(DISTINCT CASE WHEN file_system_id IS NULL OR file_system_id=''
                               OR file_system_id LIKE '%:0' THEN 'path-' || id
                               ELSE file_system_id END) AS distinct_files
    FROM files WHERE lifecycle_status='active' AND source_hash IS NOT NULL
    GROUP BY source_hash HAVING COUNT(*) > 1
"""


def _validate_page(offset, limit):
    if not 0 <= offset < 2**31 or not 1 <= limit <= 50:
        raise core.DocIndexError("Expected offset 0..2147483647 and limit 1..50", 2)


def duplicates(root: Path, offset=0, limit=10, *, similar=False, threshold=None):
    _validate_page(offset, limit)
    if similar:
        if __package__:
            from .document_similarity import similar_groups
        else:
            from document_similarity import similar_groups
        return similar_groups(root, threshold=0.8 if threshold is None else threshold,
                              offset=offset, limit=limit)
    if threshold is not None:
        raise core.DocIndexError("Use --similar with --threshold", 2)
    with contextlib.closing(core.connect_db(root, read_only=True)) as db:
        db.execute("BEGIN")
        totals = db.execute(
            f"""SELECT COUNT(*) AS groups, COALESCE(SUM(copies),0) AS total,
                       COALESCE(SUM(copies - distinct_files),0) AS additional_links,
                       COALESCE(SUM((distinct_files - 1) * bytes),0) AS redundant_bytes
                FROM ({_GROUPS})"""
        ).fetchone()
        rows = db.execute(
            f"""SELECT f.id AS file_id, f.relative_path, f.source_hash, f.size, d.copies, d.distinct_files
                FROM files f JOIN ({_GROUPS}) d ON d.source_hash=f.source_hash
                WHERE f.lifecycle_status='active'
                ORDER BY f.source_hash, f.relative_path LIMIT ? OFFSET ?""", (limit, offset)
        ).fetchall()
    end = offset + len(rows)
    return {"mode": "exact", **dict(totals), "files": [dict(row) for row in rows], "offset": offset,
            "next_offset": end if end < totals["total"] else None}


def _key(name, item):
    value = item["value"]
    if name in {"amounts", "vat_amount"}:
        number = core.amount_value(value)
        if number is not None:
            value = number
    elif name == "dates":
        value = core.entity_date(value) or value
    if isinstance(value, str):
        value = " ".join(value.split())
    return value, item.get("currency", "").upper(), item.get("role", "")


def _values(db, file_id):
    row = db.execute(
        "SELECT id, relative_path, source_hash, metadata_json FROM files WHERE id=?", (file_id,)
    ).fetchone()
    data = json.loads(row["metadata_json"])
    # Compare older indexes without running user regexes or writing new metadata.
    if "extracted" not in data:
        api = core.structured_api()
        data["extracted"] = api.extract_indexed(db, row, api.prepare({}))
    view = core.effective_metadata(data, row["source_hash"], row["relative_path"])
    values = {}
    for name, items in view["fields"].items():
        if name in {"keywords", "topics"}:
            continue
        for item in items:
            values.setdefault(name, {}).setdefault(_key(name, item), item)
    return values, view["truncated"]


def _compact(item):
    if item is None:
        return None
    result = {k: item[k] for k in ("value", "currency", "role", "chunk_id", "start", "end") if k in item}
    result["source"] = item.get("source", "agent")
    if isinstance(result["value"], str) and len(result["value"]) > 400:
        result["value"] = result["value"][:400]
        result["value_truncated"] = True
    return result


def _field_diff(db, left_id, right_id, offset, limit):
    left, left_cut = _values(db, left_id)
    right, right_cut = _values(db, right_id)
    changes = []
    for field in sorted(left.keys() | right.keys()):
        before, after = left.get(field, {}), right.get(field, {})
        removed = [item for key, item in before.items() if key not in after]
        added = [item for key, item in after.items() if key not in before]
        if len(removed) == len(added) == 1:
            changes.append({"field": field, "kind": "changed",
                            "left": _compact(removed[0]), "right": _compact(added[0])})
        else:
            for item in removed:
                changes.append({"field": field, "kind": "removed", "left": _compact(item), "right": None})
            for item in added:
                changes.append({"field": field, "kind": "added", "left": None, "right": _compact(item)})
    end = offset + limit
    return {"changes": changes[offset:end], "offset": offset, "total": len(changes),
            "next_offset": end if end < len(changes) else None,
            "extraction_truncated": {"left": left_cut, "right": right_cut}}


def compare(root: Path, left_id: int, right_id: int, *, mode="lines", offset=0, limit=10,
            left_hash=None, right_hash=None):
    _validate_page(offset, limit)
    if __package__:
        from . import document_compare
    else:
        import document_compare

    def enrichment(db, left, right):
        if mode == "fields":
            return _field_diff(db, left, right, offset, limit)
        return {"field_diff": _field_diff(db, left, right, 0, 10)}

    return document_compare.compare(root, left_id, right_id, mode=mode, offset=offset, limit=limit,
                                    left_hash=left_hash, right_hash=right_hash, enrich=enrichment)


def related(root, file_id, *, threshold=0.5, offset=0, limit=10):
    if __package__:
        from .document_similarity import related as find
    else:
        from document_similarity import related as find
    _validate_page(offset, limit)
    return find(root, file_id, threshold=threshold, offset=offset, limit=limit)


def versions(root, file_id, *, threshold=0.5, offset=0, limit=10):
    if __package__:
        from .document_versions import versions as find
    else:
        from document_versions import versions as find
    _validate_page(offset, limit)
    return find(root, file_id, threshold=threshold, offset=offset, limit=limit)
