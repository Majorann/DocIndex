"""Bounded, literal classification of document paths and indexed text."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import islice

_MAX_RULES = 32
_MAX_VALUES = 12
_MAX_VALUE_LENGTH = 100
_MAX_PATH_LENGTH = 4096
_MAX_CHUNKS = 256
_MAX_CHUNK_LENGTH = 16384
_MAX_TEXT_LENGTH = 65536
_FIELDS = {"category", "tags", "path_contains", "text_contains"}


@dataclass(frozen=True)
class Rule:
    category: str | None
    tags: tuple[str, ...]
    path: re.Pattern[str] | None
    text: re.Pattern[str] | None


_DEFAULTS = [
    {
        "category": "invoice",
        "tags": ["billing"],
        "path_contains": ["счёт", "счет", "invoice"],
        "text_contains": ["счёт на оплату", "счет на оплату", "счёт-фактура",
                          "счет-фактура", "invoice number", "tax invoice"],
    },
    {
        "category": "act",
        "tags": ["acceptance"],
        "path_contains": ["акт", "acceptance certificate"],
        "text_contains": ["акт выполненных работ", "акт оказанных услуг",
                          "акт приёма-передачи", "акт приема-передачи",
                          "acceptance certificate"],
    },
    {
        "category": "contract",
        "tags": ["agreement"],
        "path_contains": ["договор", "контракт", "contract", "agreement"],
        "text_contains": ["договор поставки", "договор оказания услуг", "договор аренды",
                          "заключили настоящий договор", "supply agreement",
                          "service agreement", "lease agreement"],
    },
    {
        "category": "delivery_note",
        "tags": ["shipping"],
        "path_contains": ["накладная", "delivery note"],
        "text_contains": ["товарная накладная", "транспортная накладная", "delivery note"],
    },
    {
        "category": "report",
        "tags": ["reporting"],
        "path_contains": ["отчёт", "отчет", "report"],
        "text_contains": ["годовой отчёт", "годовой отчет", "annual report"],
    },
]


def _validate_value(value: object, field: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= _MAX_VALUE_LENGTH:
        raise ValueError(f"{field} must be a string of 1–{_MAX_VALUE_LENGTH} characters")
    if not value.strip() or any(ord(char) < 32 for char in value):
        raise ValueError(f"{field} cannot be blank or contain control characters")
    return value


def _values(item: dict, key: str, field: str) -> tuple[str, ...]:
    values = item.get(key, [])
    if not isinstance(values, list) or len(values) > _MAX_VALUES:
        raise ValueError(f"{field} must be a list of at most {_MAX_VALUES} strings")
    return tuple(_validate_value(value, field) for value in values)


def _pattern(values: tuple[str, ...], *, built_in: bool) -> re.Pattern[str] | None:
    if not values:
        return None
    parts = [re.escape(value) for value in values]
    if built_in:
        # Built-in words also match beside filename separators and numbers.
        parts = [part.replace(r"\ ", r"[\s_-]+") for part in parts]
        expression = r"(?<![^\W\d_])(?:" + "|".join(parts) + r")(?![^\W\d_])"
    else:
        expression = "|".join(parts)
    return re.compile(expression, re.IGNORECASE)


def compile_rules(spec: list | None) -> tuple[Rule, ...]:
    """Validate JSON-shaped rules and compile their literal match conditions."""
    built_in = spec is None
    items = _DEFAULTS if built_in else spec
    if not isinstance(items, list) or len(items) > _MAX_RULES:
        raise ValueError(f"classification rules must be a list of at most {_MAX_RULES} objects")
    rules = []
    for index, item in enumerate(items, start=1):
        field = f"classification rule {index}"
        if not isinstance(item, dict) or item.keys() - _FIELDS:
            raise ValueError(f"{field} must be an object containing only supported fields")
        category = _validate_value(item["category"], f"{field}.category") if "category" in item else None
        tags = _values(item, "tags", f"{field}.tags")
        path_values = _values(item, "path_contains", f"{field}.path_contains")
        text_values = _values(item, "text_contains", f"{field}.text_contains")
        if category is None and not tags:
            raise ValueError(f"{field} needs a category or tags")
        if not path_values and not text_values:
            raise ValueError(f"{field} needs path_contains or text_contains")
        rules.append(Rule(category, tags, _pattern(path_values, built_in=built_in),
                          _pattern(text_values, built_in=built_in)))
    return tuple(rules)


def classify(
    relative_path: str, chunks: Iterable[tuple[int, str]], rules: tuple[Rule, ...]
) -> dict:
    """Match the path and one pass over the supplied chunks in index order."""
    path = relative_path[:_MAX_PATH_LENGTH]
    matches = {}
    pending = {}
    for index, rule in enumerate(rules):
        match = rule.path.search(path) if rule.path else None
        if match:
            matches[index] = {"source": "path", "match": match.group()}
        elif rule.text:
            pending[index] = rule.text

    if pending:
        remaining = _MAX_TEXT_LENGTH
        for chunk_id, chunk in islice(chunks, _MAX_CHUNKS):
            sample = chunk[:min(_MAX_CHUNK_LENGTH, remaining)]
            remaining -= len(sample)
            for index, pattern in list(pending.items()):
                match = pattern.search(sample)
                if match:
                    matches[index] = {"source": "text", "chunk_id": chunk_id, "match": match.group()}
                    del pending[index]
            if not pending or not remaining:
                break

    category = None
    tags = {}
    evidence = []
    for index in sorted(matches):
        rule = rules[index]
        if category is None:
            category = rule.category
        tags.update(dict.fromkeys(rule.tags))
        evidence.append({**matches[index], "category": rule.category, "tags": list(rule.tags)})
    return {"category": category, "tags": list(tags), "evidence": evidence}
