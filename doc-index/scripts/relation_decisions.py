"""Persist manual decisions for verified pairs of document revisions."""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile

if __package__:
    from . import doc_index as core, document_mentions, relation_matching
else:
    import doc_index as core
    import document_mentions
    import relation_matching


STORE_NAME = "relation-decisions.json"
STATUSES = {"confirmed", "rejected"}
SHA256 = re.compile(r"[0-9a-f]{64}")


def _check_path(path: Path, *, directory: bool = False) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if reparse or not expected_type(info.st_mode) or (not directory and info.st_nlink != 1):
        raise core.DocIndexError(f"Invalid or redirected DocIndex path: {path.name}", 3)


def _pair_key(left_id: int, right_id: int, left_hash: str, right_hash: str) -> str:
    return core.json_dump(sorted(((left_id, left_hash), (right_id, right_hash))))


def load(root: Path) -> dict:
    state_dir = root.resolve() / core.STATE_DIR_NAME
    path = state_dir / STORE_NAME
    try:
        _check_path(state_dir, directory=True)
        _check_path(path)
        decisions = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise core.DocIndexError("Cannot read document relation decisions", 3) from exc
    if not isinstance(decisions, dict) or any(
        not isinstance(record, dict)
        or record.get("status") not in ("confirmed", "rejected")
        or not isinstance(record.get("note"), str)
        for record in decisions.values()
    ):
        raise core.DocIndexError("Invalid document relation decisions", 3)
    return decisions


def lookup(
    decisions: dict, left_id: int, right_id: int, left_hash: str, right_hash: str
) -> dict | None:
    record = decisions.get(_pair_key(left_id, right_id, left_hash, right_hash))
    if record is None:
        return None
    return {key: record[key] for key in ("status", "note", "review_evidence",
            "review_evidence_truncated", "review_left_id") if key in record}


def peers(decisions: dict, file_id: int, include_rejected=False) -> set[int]:
    result = set()
    for key, record in decisions.items():
        if record["status"] != "confirmed" and not include_rejected:
            continue
        try:
            (left_id, _), (right_id, _) = json.loads(key)
        except (TypeError, ValueError):
            continue
        if type(left_id) is int and type(right_id) is int:
            if left_id == file_id:
                result.add(right_id)
            elif right_id == file_id:
                result.add(left_id)
    return result


def _save(path: Path, decisions: dict) -> None:
    pending = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as handle:
            pending = Path(handle.name)
            handle.write(core.json_dump(decisions) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        _check_path(path.parent, directory=True)
        _check_path(path)
        os.replace(pending, path)
        pending = None
    except OSError as exc:
        raise core.DocIndexError("Cannot save document relation decisions", 3) from exc
    finally:
        if pending is not None:
            with contextlib.suppress(OSError):
                pending.unlink(missing_ok=True)


def decide(
    root: Path, left_id: int, right_id: int, status: str, *,
    left_hash: str, right_hash: str, note: str = "",
) -> dict:
    if any(type(file_id) is not int or not 0 < file_id < 2**63 for file_id in (left_id, right_id)):
        raise core.DocIndexError("Positive document IDs are required", 2)
    if left_id == right_id:
        raise core.DocIndexError("Two different document IDs are required", 2)
    if status not in ("confirmed", "rejected", "reset"):
        raise core.DocIndexError("Expected confirmed, rejected or reset", 2)
    if any(not isinstance(value, str) or not SHA256.fullmatch(value) for value in (left_hash, right_hash)):
        raise core.DocIndexError("Both indexed SHA-256 source hashes are required", 2)
    if not isinstance(note, str) or len(note) > 2000:
        raise core.DocIndexError("Expected a note of at most 2000 characters", 2)

    root = root.resolve()
    state_dir = root / core.STATE_DIR_NAME
    path = state_dir / STORE_NAME
    _check_path(state_dir, directory=True)
    _check_path(state_dir / "writer.lock")
    key = _pair_key(left_id, right_id, left_hash, right_hash)
    result = {
        "left_id": left_id, "right_id": right_id, "status": status,
        "left_hash": left_hash, "right_hash": right_hash,
        "note": note if status in STATUSES else "",
    }
    with core.index_lock(state_dir):
        decisions = load(root)
        for name in (core.DB_NAME, core.CONFIG_NAME):
            _check_path(state_dir / name)
        config = core.load_config(root)
        with contextlib.closing(core.connect_db(root, read_only=True)) as db:
            db.execute("BEGIN")
            documents = []
            for file_id, expected_hash in ((left_id, left_hash), (right_id, right_hash)):
                row = db.execute(
                    "SELECT * FROM files "
                    "WHERE id=? AND lifecycle_status='active'",
                    (file_id,),
                ).fetchone()
                if row is None:
                    raise core.DocIndexError(f"Active file id {file_id} does not exist", 4)
                if row["source_hash"] != expected_hash:
                    raise core.DocIndexError(f"The indexed revision changed for file id {file_id}", 3)
                core.checked_source(root, row, config)
                if status != "reset":
                    documents.append(dict(document_mentions.inspect_document(db, row), file_id=file_id))
        if status == "reset":
            if decisions.pop(key, None) is None:
                return result
        else:
            evidence, truncated = relation_matching.evidence(*documents)
            decisions[key] = {"status": status, "note": note, "review_evidence": evidence,
                              "review_evidence_truncated": truncated, "review_left_id": left_id}
        _save(path, decisions)
    return result
