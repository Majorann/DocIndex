"""Local extraction, classification and revision-bound manual annotations."""
from __future__ import annotations

import contextlib
import hashlib
import json
import re
from pathlib import Path

if __package__:
    from . import classification, custom_fields, entity_extraction
    from . import doc_index as core
else:
    import classification
    import custom_fields
    import entity_extraction
    import doc_index as core


def prepare(config):
    settings = config.get("extraction", {})
    if not isinstance(settings, dict) or settings.keys() - {"enabled", "fields", "rules"}:
        raise core.DocIndexError("extraction accepts enabled, fields and rules", 3)
    if type(settings.get("enabled", False)) is not bool:
        raise core.DocIndexError("extraction.enabled must be boolean", 3)
    try:
        schema = custom_fields.compile_fields(settings.get("fields", {}))
        reserved = {*core.ENTITY_FIELDS, *entity_extraction.FIELDS, "tags", "category", "summary",
                    "document_type", "version", "custom_fields", "manual", "extracted"}
        if reserved.intersection(schema):
            raise ValueError("Custom field collides with a built-in name")
        rules = classification.compile_rules(settings.get("rules"))
    except ValueError as exc:
        raise core.DocIndexError(f"Invalid extraction configuration: {exc}", 3) from exc
    key = core.json_dump([2, settings.get("fields", {}), settings.get("rules")])
    return schema, rules, hashlib.sha256(key.encode()).hexdigest()


def _read(db, file_id):
    row = db.execute(
        """SELECT id, relative_path, source_hash, pipeline_fingerprint, metadata_json FROM files
           WHERE id=? AND lifecycle_status='active' AND parse_status='success'""", (file_id,)
    ).fetchone()
    if row is None:
        raise core.DocIndexError("Expected an active successfully parsed file", 4)
    return row


def extract_indexed(db, row, prepared):
    schema, rules, fingerprint = prepared
    chunks = []
    remaining = 1_000_000
    truncated = False
    for chunk in db.execute(
        """SELECT id, substr(text,1,1000001) AS text FROM chunks
           WHERE file_id=? ORDER BY chunk_index LIMIT 1001""", (row["id"],)
    ):
        if not remaining or len(chunks) == 1000:
            truncated = True
            break
        text = chunk["text"]
        if len(text) > remaining:
            truncated = True
            text = text[:remaining]
        chunks.append((chunk["id"], text))
        remaining -= len(text)
    category = classification.classify(row["relative_path"], chunks, rules)
    try:
        custom = custom_fields.extract_many([text for _, text in chunks], schema)
    except ValueError as exc:
        raise core.DocIndexError(f"Custom field extraction failed for file {row['id']}: {exc}", 2) from exc
    fields = {}
    seen = set()
    for (cid, text), extra in zip(chunks, custom, strict=True):
        for item in [*entity_extraction.extract(text), *extra]:
            name = item["field"]
            identity = (name, item["value"], item.get("currency"), item.get("role"))
            if identity in seen or (name in schema and not schema[name].multiple and name in fields):
                continue
            if len(seen) >= 500 or len(item["raw"]) > 4096:
                truncated = True
                continue
            seen.add(identity)
            fields.setdefault(name, []).append({
                "chunk_id": cid, "source": "rule", **{k: v for k, v in item.items() if k != "field"},
            })
        if len(seen) >= 500:
            truncated = True
            break
    return {"fingerprint": fingerprint, "path": row["relative_path"], "fields": fields,
            "truncated": truncated, **category}


def _write(db, file_id, metadata, *, during_scan=False):
    db.execute("UPDATE files SET metadata_json=?, updated_at=? WHERE id=?",
               (core.json_dump(metadata), core.utc_now(), file_id))
    if not during_scan:
        if __package__:
            from . import relation_index
        else:
            import relation_index
        relation_index.refresh(db, file_id)


def refresh(db, file_id, prepared):
    row = db.execute(
        "SELECT id, relative_path, metadata_json FROM files WHERE id=? AND parse_status='success'", (file_id,)
    ).fetchone()
    if row is None:
        return False
    data = json.loads(row["metadata_json"])
    old = data.get("extracted", {})
    if old.get("fingerprint") == prepared[2] and old.get("path") == row["relative_path"]:
        return False
    data["extracted"] = extract_indexed(db, row, prepared)
    _write(db, file_id, data, during_scan=True)
    return True


def extract(root: Path, file_id: int, *, save=False, source_hash=None):
    guard = core.index_lock(root / core.STATE_DIR_NAME) if save else contextlib.nullcontext()
    with guard, contextlib.closing(core.connect_db(root, read_only=not save)) as db, db:
        db.execute("BEGIN")
        row = _read(db, file_id)
        if source_hash is not None and row["source_hash"] != source_hash:
            raise core.DocIndexError("The indexed revision changed. Search again.", 3)
        config = core.load_config(root)
        result = extract_indexed(db, row, prepare(config))
        core.checked_source(root, row, config)
        if save:
            data = json.loads(row["metadata_json"])
            data["extracted"] = result
            _write(db, file_id, data)
        return {"file_id": file_id, "relative_path": row["relative_path"], "source_hash": row["source_hash"],
                "saved": save, **result}


def _label(value, limit=100):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise core.DocIndexError(f"Expected a nonempty string up to {limit} characters", 2)
    return value.strip()


_DIGITS = {
    "inn": (10, 12), "kpp": (9,), "ogrn": (13,), "ogrnip": (15,), "bik": (9,),
    "settlement_account": (20,), "correspondent_account": (20,),
}


def _manual_fields(fields, schema):
    if not isinstance(fields, dict) or len(fields) > 100:
        raise core.DocIndexError("fields must be an object with up to 100 names", 2)
    result = {}
    for name, values in fields.items():
        if name not in {*core.ENTITY_FIELDS, *entity_extraction.FIELDS, *schema}:
            raise core.DocIndexError(f"Unknown field: {name}", 2)
        if not isinstance(values, list):
            values = [values]
        if len(values) > 100 or (name in schema and not schema[name].multiple and len(values) > 1):
            raise core.DocIndexError(f"Too many values for {name}", 2)
        items = []
        for value in values:
            item = {"source": "manual"}
            if name in schema:
                try:
                    value = custom_fields.normalize(name, value, schema)
                except ValueError as exc:
                    raise core.DocIndexError(str(exc), 2) from exc
            elif name in {"amounts", "vat_amount"}:
                if isinstance(value, dict) and "value" in value and set(value) <= {"value", "currency", "role"}:
                    if "currency" in value:
                        item["currency"] = _label(value["currency"], 20).upper()
                    if "role" in value:
                        item["role"] = _label(value["role"], 64).casefold()
                    value = value["value"]
                number = core.amount_value(value)
                if number is None:
                    raise core.DocIndexError("Expected a finite amount", 2)
                value = str(number)
            else:
                value = _label(value, 500)
                if name in _DIGITS and (not re.fullmatch("[0-9]+", value) or len(value) not in _DIGITS[name]):
                    raise core.DocIndexError(f"Invalid numeric identifier for {name}", 2)
                if name == "dates":
                    day = core.entity_date(value)
                    if day is None:
                        raise core.DocIndexError("Expected a valid date", 2)
                    value = day.isoformat()
            items.append({**item, "value": value})
        result[name] = items
    return result


def annotate(root: Path, file_id: int, source_hash: str, payload):
    if not isinstance(payload, dict) or not payload or payload.keys() - {"fields", "category", "tags"}:
        raise core.DocIndexError("Expected an object with fields, category or tags", 2)
    with core.index_lock(root / core.STATE_DIR_NAME), contextlib.closing(core.connect_db(root)) as db, db:
        row = _read(db, file_id)
        if row["source_hash"] != source_hash:
            raise core.DocIndexError("Revision changed. Review the current file before editing.", 3)
        config = core.load_config(root)
        schema, _, _ = prepare(config)
        data = json.loads(row["metadata_json"])
        manual = data.setdefault("manual", {}).setdefault(source_hash, {})
        if "category" in payload:
            manual["category"] = _label(payload["category"])
        if "tags" in payload:
            tags = payload["tags"]
            if not isinstance(tags, list) or len(tags) > 100:
                raise core.DocIndexError("tags must be an array of up to 100 strings", 2)
            manual["tags"] = list(dict.fromkeys(_label(tag) for tag in tags))
        if "fields" in payload:
            manual.setdefault("fields", {}).update(_manual_fields(payload["fields"], schema))
        if len(core.json_dump(manual).encode()) > 262144:
            raise core.DocIndexError("Manual annotations exceed 256 KiB for this revision", 2)
        core.checked_source(root, row, config)
        _write(db, file_id, data)
        return {"file_id": file_id, "source_hash": source_hash, "manual": manual}
