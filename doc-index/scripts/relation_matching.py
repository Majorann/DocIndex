"""Compare document identities and evidence without querying the index."""
from __future__ import annotations

import json
import re
import unicodedata


_PARTY_FIELDS = ("organizations", "parties", "inn", "ogrn", "ogrnip", "persons")
_IDENTIFIER_FIELDS = ("inn", "ogrn", "ogrnip")
_DASHES = str.maketrans("‐‑‒–—−", "------")
_QUOTES = str.maketrans("", "", '«»"“”„')


def number_key(value: str) -> str:
    value = unicodedata.normalize("NFKC", value.replace("№", "")).casefold()
    return re.sub(r"\s+", "", value.translate(_DASHES))


def _field_keys(doc: dict, field: str) -> dict[str, str]:
    values = {}
    for raw in doc["fields"].get(field, []):
        key = unicodedata.normalize("NFKC", raw).casefold()
        if field in _IDENTIFIER_FIELDS:
            key = re.sub(r"\s+", "", key)
        else:
            key = " ".join(key.translate(_QUOTES).split()).replace("ё", "е")
        if key:
            values.setdefault(key, raw)
    return values


def matches_reference(ref: dict, doc: dict) -> bool:
    """Resolve a typed reference against the target's own document numbers."""
    number = number_key(ref["number"])
    return bool(number and ref["kind"] == doc["kind"] and
                any(number == number_key(value) for value in doc["numbers"]))


def _contracts(doc: dict) -> dict[str, list[dict]]:
    contracts: dict[str, list[dict]] = {}
    if doc["kind"] == "contract":
        for value in doc["numbers"]:
            number = number_key(value)
            if number:
                contracts.setdefault(number, [])
    for ref in doc["references"]:
        if ref["kind"] == "contract" and (number := number_key(ref["number"])):
            contracts.setdefault(number, []).append(ref)
    return contracts


def reasons(left: dict, right: dict) -> list[dict]:
    """Return explicit references, common contracts, and shared party evidence."""
    if left["file_id"] == right["file_id"]:
        return []
    result = []
    for source, target in ((left, right), (right, left)):
        for ref in source["references"]:
            if matches_reference(ref, target):
                result.append({
                    "kind": "explicit_reference",
                    "strength": "strong",
                    "source_file_id": source["file_id"],
                    "target_file_id": target["file_id"],
                    "reference_kind": ref["kind"],
                    "number": ref["number"],
                    "chunk_id": ref["chunk_id"],
                    "quote": ref["quote"],
                })

    left_contracts, right_contracts = _contracts(left), _contracts(right)
    for number in sorted(left_contracts.keys() & right_contracts.keys()):
        result.append({
            "kind": "shared_contract",
            "strength": "strong",
            "number": number,
            "numbers": [number],
            "left_references": left_contracts[number],
            "right_references": right_contracts[number],
        })

    for field in _PARTY_FIELDS:
        left_values, right_values = _field_keys(left, field), _field_keys(right, field)
        shared = sorted(left_values.keys() & right_values.keys())
        if shared:
            result.append({
                "kind": "shared_entity",
                "strength": "weak",
                "field": field,
                "values": [left_values[key] for key in shared],
                "right_values": [right_values[key] for key in shared],
            })
    return result


def evidence(left: dict, right: dict) -> tuple[list[dict], bool]:
    """Keep enough space for both saved and current evidence in an MCP reply."""
    proof = []
    budget = 16000
    all_reasons = reasons(left, right)
    for reason in all_reasons[:10]:
        item = {key: value[:3] if isinstance(value, list) else value for key, value in reason.items()}
        budget -= len(json.dumps(item, ensure_ascii=False))
        if budget < 0:
            break
        proof.append(item)
    return proof, proof != all_reasons


def conflicts(left: dict, right: dict) -> list[dict]:
    """Report differences in comparable, positively identified details."""
    if left["file_id"] == right["file_id"]:
        return []
    result = []
    left_contracts, right_contracts = _contracts(left), _contracts(right)
    if len(left_contracts) == len(right_contracts) == 1:
        if left_contracts.keys() != right_contracts.keys():
            result.append({
                "kind": "different_contract_number",
                "field": "contract_numbers",
                "left_values": list(left_contracts),
                "right_values": list(right_contracts),
            })
        elif (left["kind"] == right["kind"] == "contract" and left["date"] and
              right["date"] and left["date"] != right["date"]):
            result.append({
                "kind": "different_contract_date",
                "field": "dates",
                "left_values": [left["date"]],
                "right_values": [right["date"]],
            })

    left_orgs = _field_keys(left, "organizations")
    right_orgs = _field_keys(right, "organizations")
    if len(left_orgs) == len(right_orgs) == 1 and left_orgs.keys() == right_orgs.keys():
        for field in _IDENTIFIER_FIELDS:
            left_values, right_values = _field_keys(left, field), _field_keys(right, field)
            if len(left_values) == len(right_values) == 1 and left_values.keys() != right_values.keys():
                result.append({
                    "kind": "different_party_identifier",
                    "field": field,
                    "left_values": list(left_values.values()),
                    "right_values": list(right_values.values()),
                })
    return result
