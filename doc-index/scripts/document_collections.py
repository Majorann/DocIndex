"""Manage named archives in an explicit catalog and search their indexes."""
import contextlib
import json
import os
import re
import sqlite3
import tempfile
from pathlib import Path

if __package__:
    from . import doc_index as core
else:
    import doc_index as core


WINDOW = 500
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


def _check_name(name):
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise core.DocIndexError("Invalid collection name", 2)


def _within(path, root):
    return path == root or root in path.parents


def _redirected(path):
    return path.resolve() != path or path.is_symlink() or path.is_junction()


def _lock_dir(catalog):
    return catalog.with_name(catalog.name + ".lock")


def _catalog_path(catalog):
    path = Path(os.path.abspath(catalog))
    try:
        if _redirected(path):
            raise core.DocIndexError("Collection catalog path is redirected", 3)
    except (OSError, RuntimeError) as exc:
        raise core.DocIndexError("Cannot resolve collection catalog", 3) from exc
    return path


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _read(catalog):
    try:
        data = json.loads(catalog.read_text(encoding="utf-8"), object_pairs_hook=_unique_pairs)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError) as exc:
        raise core.DocIndexError("Cannot read collection catalog", 3) from exc
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
        raise core.DocIndexError("Unsupported collection catalog", 3)
    records = data.get("collections")
    if not isinstance(records, dict):
        raise core.DocIndexError("Invalid collection catalog entries", 3)
    roots = set()
    for name, record in records.items():
        _check_name(name)
        if (not isinstance(record, dict) or not isinstance(record.get("root"), str)
                or type(record.get("enabled")) is not bool):
            raise core.DocIndexError("Invalid collection record", 3)
        root = Path(record["root"])
        if (not root.is_absolute() or "\0" in record["root"] or root != Path(os.path.abspath(root))
                or _within(catalog, root) or _within(_lock_dir(catalog), root) or root in roots):
            raise core.DocIndexError("Invalid or duplicate collection root", 3)
        roots.add(root)
    return records


@contextlib.contextmanager
def _edit(catalog):
    if any((parent / core.STATE_DIR_NAME).is_dir() for parent in catalog.parents):
        raise core.DocIndexError("The collection catalog must be outside archive roots", 2)
    lock_dir = _catalog_path(_lock_dir(catalog))
    _catalog_path(lock_dir / "writer.lock")
    try:
        with core.index_lock(lock_dir):
            records = _read(_catalog_path(catalog))
            yield records
            temp = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=catalog.parent, delete=False
                ) as stream:
                    temp = Path(stream.name)
                    json.dump({"version": 1, "collections": records}, stream, indent=2, sort_keys=True)
                    stream.write("\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp, _catalog_path(catalog))
            finally:
                if temp is not None:
                    temp.unlink(missing_ok=True)
    except OSError as exc:
        raise core.DocIndexError("Cannot update collection catalog", 3) from exc


def register(catalog: Path, name: str, root: Path) -> dict:
    _check_name(name)
    catalog = _catalog_path(catalog)
    root = Path(os.path.abspath(root))
    try:
        if _redirected(root):
            raise core.DocIndexError("Collection root is redirected", 2)
    except (OSError, RuntimeError) as exc:
        raise core.DocIndexError("Cannot resolve collection root", 2) from exc
    if _within(catalog, root) or _within(_lock_dir(catalog), root):
        raise core.DocIndexError("The collection catalog must be outside archive roots", 2)
    with _edit(catalog) as records:
        if name in records:
            raise core.DocIndexError(f"Collection already registered: {name}", 2)
        if any(Path(record["root"]) == root for record in records.values()):
            raise core.DocIndexError("Collection root already registered", 2)
        record = {"root": str(root), "enabled": True}
        records[name] = record
    return {"name": name, **record}


def set_enabled(catalog: Path, name: str, enabled: bool) -> dict:
    _check_name(name)
    if type(enabled) is not bool:
        raise core.DocIndexError("Collection enabled flag must be a boolean", 2)
    with _edit(_catalog_path(catalog)) as records:
        record = _record(records, name)
        record["enabled"] = enabled
    return {"name": name, **record}


def _record(records, name):
    _check_name(name)
    if name not in records:
        raise core.DocIndexError(f"Unknown collection: {name}", 2)
    return records[name]


def inventory(catalog: Path) -> dict:
    records = _read(_catalog_path(catalog))
    return {"collections": [{"name": name, **records[name]} for name in sorted(records)]}


def select(catalog: Path, names=None) -> dict[str, Path]:
    path = _catalog_path(catalog)
    if not path.is_file():
        raise core.DocIndexError("Collection catalog not found", 3)
    records = _read(path)
    requested = sorted(records) if names is None else names
    roots = {}
    for name in requested:
        record = _record(records, name)
        if record["enabled"]:
            roots[name] = Path(record["root"])
    return roots


def search(roots: dict[str, Path], query: str, limit: int = 10, *, filters=None, **options) -> dict:
    offset = options.pop("offset", None)
    if offset is None:
        offset = 0
    if type(offset) is not int or not 0 <= offset < WINDOW:
        raise core.DocIndexError("offset must be between 0 and 499", 2)
    if type(limit) is not int or not 1 <= limit <= WINDOW:
        raise core.DocIndexError("limit must be between 1 and 500", 2)
    end = min(offset + limit, WINDOW)
    ranked = []
    statuses = []
    warnings = []
    for name, root in sorted(roots.items()):
        _check_name(name)
        status = {"name": name, "status": "unavailable"}
        statuses.append(status)
        try:
            state = root / core.STATE_DIR_NAME
            config = state / core.CONFIG_NAME
            db = state / core.DB_NAME
            archive_paths = (
                root, state, config, db, state / "parsed", state / "writer.lock",
                state / (core.DB_NAME + "-wal"), state / (core.DB_NAME + "-shm"),
                state / (core.DB_NAME + "-journal"),
            )
            if any(_redirected(path) for path in archive_paths):
                status["status"] = "redirected"
                continue
            if not config.is_file() or not db.is_file():
                continue
            result = core.search_index(root, query, min(end + 1, WINDOW), filters=filters, offset=0, **options)
        except core.DocIndexError as exc:
            if exc.exit_code != 3:
                raise
            continue
        except (OSError, RuntimeError, ValueError, sqlite3.DatabaseError):
            continue
        status.update(status="ok", mode=result["mode"])
        if result.get("warnings"):
            warnings.append(f"{name}: local search reported warnings")
        for key in ("fts_match", "ranking"):
            if key in result:
                status[key] = result[key]
        for rank, item in enumerate(result["results"], start=1):
            row = {**item, "collection": name, "document_id": f"{name}:{item['file_id']}"}
            ranked.append((rank, name, row))
    ranked.sort(key=lambda hit: hit[:2])
    return {
        "query": query,
        "mode": "collections",
        "results": [row for _, _, row in ranked[offset:end]],
        "warnings": warnings,
        "collections": statuses,
        "next_offset": end if end < min(WINDOW, len(ranked)) else None,
    }
