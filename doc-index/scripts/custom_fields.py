"""Compile and apply local custom-field extraction schemas."""

import json
import re
import subprocess
import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType


_NAME = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*")
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:[.,][0-9]+)?|[.,][0-9]+)")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_MAX_VALUE_LENGTH = 4096
_MAX_TEXT_LENGTH = 1_000_000
_MAX_MATCHES = 10_000
_WORKER_TIMEOUT = 3


@dataclass(frozen=True)
class _Field:
    type: str
    pattern: re.Pattern | None
    multiple: bool


def compile_fields(spec: dict) -> Mapping[str, _Field]:
    """Validate a JSON-compatible field specification and compile its patterns."""
    if not isinstance(spec, dict) or len(spec) > 64:
        raise ValueError("custom fields must be an object with at most 64 fields")
    fields = {}
    for name, settings in spec.items():
        if not isinstance(name, str) or len(name) > 64 or not _NAME.fullmatch(name):
            raise ValueError("custom field names must be snake_case and at most 64 characters")
        if not isinstance(settings, dict) or settings.keys() - {"type", "regex", "multiple"}:
            raise ValueError(f"{name}: expected settings type, regex and multiple")
        kind = settings.get("type")
        multiple = settings.get("multiple", False)
        if kind not in ("string", "number", "date"):
            raise ValueError(f"{name}: type must be string, number or date")
        if not isinstance(multiple, bool):
            raise ValueError(f"{name}: multiple must be a boolean")
        pattern = None
        if "regex" in settings:
            expression = settings["regex"]
            if not isinstance(expression, str) or not 1 <= len(expression) <= 512:
                raise ValueError(f"{name}: regex must have 1–512 characters")
            try:
                pattern = re.compile(expression)
            except (re.error, OverflowError, RecursionError, ValueError) as exc:
                raise ValueError(f"{name}: invalid regex: {exc}") from exc
            if pattern.groups > 1:
                raise ValueError(f"{name}: regex must have at most one capturing group")
        fields[name] = _Field(kind, pattern, multiple)
    return MappingProxyType(fields)


def normalize(name: str, value, schema: Mapping[str, _Field]) -> str:
    """Normalize one manual, AI, or extracted field value."""
    if not isinstance(name, str) or name not in schema:
        raise ValueError("unknown custom field")
    kind = schema[name].type
    if kind == "number" and type(value) in (int, float):
        if abs(value) >= 10 ** _MAX_VALUE_LENGTH:
            raise ValueError(f"{name}: number is too large")
        value = format(Decimal(str(value)), "f")
    if not isinstance(value, str) or len(value) > _MAX_VALUE_LENGTH:
        raise ValueError(f"{name}: expected a value of at most {_MAX_VALUE_LENGTH} characters")
    value = value.strip()
    if kind == "string" and value:
        return value
    if kind == "number" and _NUMBER.fullmatch(value):
        number = Decimal(value.replace(",", "."))
        if number.is_zero():
            return "0"
        result = format(number, "f")
        return result.rstrip("0").rstrip(".") if "." in result else result
    if kind == "date" and _DATE.fullmatch(value):
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    raise ValueError(f"{name}: invalid {kind} value")


def extract(text: str, schema: Mapping[str, _Field]) -> list[dict]:
    """Return custom fields with exact source slices and character offsets."""
    return extract_many([text], schema)[0]


def extract_many(texts: list[str], schema: Mapping[str, _Field]) -> list[list[dict]]:
    """Extract separately from each text using a single isolated worker."""
    if not isinstance(texts, list) or any(not isinstance(text, str) for text in texts):
        raise ValueError("extraction expects a list of strings")
    patterns = {
        name: {"type": field.type, "multiple": field.multiple, "regex": field.pattern.pattern}
        for name, field in schema.items()
        if field.pattern is not None
    }
    if not patterns or not any(texts):
        return [[] for text in texts]
    if len(texts) > _MAX_MATCHES or sum(map(len, texts)) > _MAX_TEXT_LENGTH:
        raise ValueError(f"extraction batch exceeds {_MAX_MATCHES} texts or {_MAX_TEXT_LENGTH} characters")
    try:
        process = subprocess.run(
            [sys.executable, "-I", str(Path(__file__).resolve())],
            input=json.dumps([texts, patterns]).encode("ascii"),
            capture_output=True,
            timeout=_WORKER_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("custom field regex extraction timed out") from exc
    except OSError as exc:
        raise ValueError("could not start custom field regex worker") from exc
    if process.returncode:
        raise ValueError(process.stderr.decode("ascii", errors="replace").strip()
                         or "custom field regex worker failed")
    batches = json.loads(process.stdout)
    return [
        [
            {
                "field": name,
                "value": normalize(name, text[start:end], schema),
                "raw": text[start:end],
                "start": start,
                "end": end,
            }
            for name, start, end in spans
        ]
        for text, spans in zip(texts, batches, strict=True)
    ]


def _find_spans(
    text: str, schema: Mapping[str, _Field], budget: Iterator[int]
) -> list[tuple[str, int, int]]:
    spans = []
    for name, field in schema.items():
        pattern = field.pattern
        if pattern is None:
            continue
        for match in pattern.finditer(text):
            if next(budget, None) is None:
                raise ValueError(f"custom field regexes exceeded {_MAX_MATCHES} matches")
            start, end = match.span(pattern.groups)
            if start == end or end - start > _MAX_VALUE_LENGTH:
                continue
            try:
                normalize(name, text[start:end], schema)
            except ValueError:
                continue
            spans.append((name, start, end))
            if not field.multiple:
                break
    return sorted(spans, key=lambda span: span[1])


if __name__ == "__main__":
    try:
        texts, settings = json.load(sys.stdin)
        schema = compile_fields(settings)
        budget = iter(range(_MAX_MATCHES))
        print(json.dumps([_find_spans(text, schema, budget) for text in texts]))
    except ValueError as exc:
        sys.exit(str(exc))
