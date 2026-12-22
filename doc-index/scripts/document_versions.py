"""Find possible versions of an active file from indexed evidence."""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import re
import sys
import unicodedata
from pathlib import Path
from typing import Any

if __package__:
    from . import doc_index as core, document_similarity
else:
    import doc_index as core
    import document_similarity


_NUMBER_FIELDS = ("document_numbers", "contract_numbers")
_PARTY_FIELDS = ("inn", "ogrn", "ogrnip", "organizations")
_DETAIL_FIELDS = (*_NUMBER_FIELDS, *_PARTY_FIELDS, "dates")
_VERSION_SUFFIX = re.compile(
    r"(?:^| )(?:v(?:er(?:sion)?)?\s*\d+(?: \d+)*|"
    r"(?:версия|редакция|ред|rev|revision)\s*\d+(?: \d+)*|"
    r"(?:копия|copy|черновик|draft|финал|final)(?: \d+)?)$"
)


def _normalized(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")


def _name_key(filename: str) -> str:
    stem = _normalized(Path(filename).stem)
    name = " ".join(re.findall(r"[^\W_]+", stem))
    while shortened := _VERSION_SUFFIX.sub("", name).strip():
        if shortened == name:
            break
        name = shortened
    return name


def _details(row) -> dict[str, set[str]]:
    fields = core.effective_metadata(
        json.loads(row["metadata_json"]), row["source_hash"], row["relative_path"],
    )["fields"]
    details = {}
    for field in _DETAIL_FIELDS:
        values = set()
        for item in fields.get(field, []):
            value = str(item["value"])
            if field == "dates":
                date = core.entity_date(value)
                normalized = date.isoformat() if date else ""
            elif field in _NUMBER_FIELDS:
                normalized = re.sub(r"\s+", "", _normalized(value.strip().removeprefix("№")))
                normalized = normalized.replace("–", "-").replace("—", "-")
            else:
                normalized = " ".join(re.findall(r"[^\W_]+", _normalized(value)))
            if normalized:
                values.add(normalized)
        details[field] = values
    return details


def _shown_values(values: set[str]) -> tuple[list[str], bool]:
    displayed = sorted(values)[:5]
    return [value[:160] for value in displayed], (
        len(values) > len(displayed) or any(len(value) > 160 for value in displayed)
    )


def _identity(row) -> dict:
    modified = row["modified_ns"]
    seconds, nanos = divmod(modified, 1_000_000_000)
    timestamp = dt.datetime.fromtimestamp(seconds, dt.timezone.utc)
    return {
        "file_id": row["id"],
        "relative_path": row["relative_path"],
        "source_hash": row["source_hash"],
        "modified_ns": modified,
        "modified_at": f"{timestamp:%Y-%m-%dT%H:%M:%S}.{nanos:09d}Z",
    }


def _compare(anchor, candidate, name, details, similarity):
    bases = []
    conflicts = []
    exact = bool(anchor["source_hash"] and anchor["source_hash"] == candidate["source_hash"])
    matching_name = bool(name and name == _name_key(candidate["filename"]))
    if exact:
        bases.append({"kind": "exact_copy"})
    if matching_name:
        bases.append({"kind": "filename", "value": name})
    if similarity is not None:
        bases.append({"kind": "text_similarity", "value": similarity})

    other_details = _details(candidate)
    matches = set()
    for field, values in details.items():
        other_values = other_details[field]
        shared = values & other_values
        if shared:
            matches.add(field)
            displayed, truncated = _shown_values(shared)
            bases.append({"kind": "metadata", "field": field, "values": displayed,
                          "truncated": truncated})
        elif values and other_values:
            anchor_values, anchor_truncated = _shown_values(values)
            candidate_values, candidate_truncated = _shown_values(other_values)
            conflicts.append({"field": field, "anchor_values": anchor_values,
                              "candidate_values": candidate_values,
                              "truncated": anchor_truncated or candidate_truncated})
    matching_number = bool(matches.intersection(_NUMBER_FIELDS))
    matching_context = bool(matches.intersection((*_PARTY_FIELDS, "dates")))
    if not (exact or matching_name or similarity is not None or matching_number):
        return None

    if exact:
        confidence = "high"
    elif conflicts:
        confidence = "low"
    elif matching_number and (matching_context or matching_name or similarity is not None):
        confidence = "high"
    elif similarity is not None:
        confidence = "medium"
    else:
        confidence = "low"
    return {
        **_identity(candidate),
        "relationship": "exact_copy" if exact else "possible_version",
        "confidence": confidence,
        "similarity": similarity,
        "reasons": bases,
        "conflicts": conflicts,
    }


def versions(root: Path, file_id: int, *, threshold: float = 0.5,
             offset: int = 0, limit: int = 20) -> dict[str, Any]:
    if type(threshold) not in (int, float) or not 0 < threshold <= 1 or (
        type(limit) is not int or type(offset) is not int or
        not 1 <= limit <= 500 or not 0 <= offset <= sys.maxsize
    ):
        raise core.DocIndexError("Expected threshold in (0, 1], limit 1..500 and non-negative offset", 2)
    if type(file_id) is not int or not 1 <= file_id <= 2**63 - 1:
        raise core.DocIndexError("Expected a positive file ID", 2)

    with contextlib.closing(core.connect_db(root, read_only=True)) as db:
        db.execute("BEGIN")
        query = """SELECT id, filename, relative_path, source_hash, modified_ns, parse_status,
                          metadata_json FROM files WHERE lifecycle_status='active'"""
        anchor = db.execute(query + " AND id=?", (file_id,)).fetchone()
        if anchor is None:
            raise core.DocIndexError("Expected an active file", 4)

        similarities, coverage = {}, None
        if anchor["parse_status"] == "success":
            try:
                related = document_similarity.related_snapshot(db, file_id, threshold)
            except core.DocIndexError as exc:
                if exc.exit_code != 4:
                    raise
            else:
                coverage = related["coverage"]
                similarities = {item["file_id"]: item["similarity"] for item in related["results"]}

        name, details = _name_key(anchor["filename"]), _details(anchor)
        results, total, end = [], 0, offset + limit
        for candidate in db.execute(query + """ AND id<>?
                ORDER BY modified_ns, relative_path, id""", (file_id,)):
            similarity = similarities.get(candidate["id"])
            result = _compare(anchor, candidate, name, details, similarity)
            if result is not None:
                if offset <= total < end:
                    results.append(result)
                total += 1

    return {"anchor": _identity(anchor), "coverage": coverage, "results": results, "total": total,
            "offset": offset, "next_offset": end if end < total else None}
