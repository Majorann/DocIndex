"""Portable snapshots of a DocIndex store."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
from pathlib import Path, PurePosixPath

if __package__:
    from . import doc_index as core
else:
    import doc_index as core


MANIFEST = "manifest.json"
REQUIRED = {core.CONFIG_NAME, core.DB_NAME}
SQLITE_SIDECARS = ("index.db-wal", "index.db-shm", "index.db-journal")


def _fail(message):
    raise core.DocIndexError(message, 3)


def _check(path, *, directory=False, missing=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        if missing:
            return False
        raise
    correct = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    redirected = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if not correct or redirected or (not directory and info.st_nlink != 1):
        _fail(f"Invalid or redirected snapshot path: {path}")
    return True


def _absolute(path):
    path = Path(path)
    if ".." in path.parts:
        _fail(f"Parent traversal is not allowed in snapshot paths: {path}")
    path = path.absolute()
    if os.name == "nt" and (
        path.drive.startswith(("\\\\.\\", "\\\\?\\"))
        or path.is_reserved()
        or any(part.endswith((" ", ".")) or ":" in part for part in path.parts[1:])
    ):
        _fail(f"Unsafe Windows snapshot path: {path}")
    for parent in reversed(path.parents):
        _check(parent, directory=True)
    return path.parent.resolve(strict=True) / path.name if path.name else path


def _paths(root, external):
    root, external = _absolute(root), _absolute(external)
    _check(root, directory=True)
    root = root.resolve(strict=True)
    if external.is_relative_to(root) or root.is_relative_to(external):
        _fail("The snapshot must be separate from the document archive")
    return root, external


def _allowed(name):
    return (
        name in REQUIRED
        or name == "relation-decisions.json"
        or re.fullmatch(r"query-[0-9a-f]{64}\.json", name)
        or re.fullmatch("parsed/" + core.CACHE_NAME, name)
    )


def _files(directory, *, snapshot=False):
    names = set()
    for path in directory.iterdir():
        if path.name == "parsed":
            _check(path, directory=True)
            candidates = path.iterdir()
        else:
            candidates = (path,)
        for candidate in candidates:
            name = candidate.relative_to(directory).as_posix()
            if _allowed(name):
                _check(candidate)
                names.add(name)
            elif snapshot and name != MANIFEST:
                _fail(f"Unexpected file in snapshot: {candidate}")
    if not REQUIRED.issubset(names):
        _fail("The snapshot requires a configuration and a SQLite index")
    return names


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _open_db(path, *, immutable=False):
    options = "&immutable=1" if immutable else ""
    return contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=ro" + options, uri=True))


def _validate_db(path):
    with _open_db(path, immutable=True) as db:
        db.execute("PRAGMA trusted_schema = OFF")
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            _fail("SQLite integrity check failed for the snapshot")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"schema_meta", "files", "folders", "chunks", "scan_runs"}.issubset(tables):
            _fail("The snapshot does not contain a DocIndex database")
        row = db.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
        if row is None or row[0] not in {str(version) for version in range(1, core.SCHEMA_VERSION + 1)}:
            _fail("Unsupported DocIndex database schema in snapshot")
        return int(row[0])


def _copy_file(source, destination, name):
    origin = source / PurePosixPath(name)
    if origin.parent != source:
        _check(origin.parent, directory=True)
    _check(origin)
    target = destination / PurePosixPath(name)
    target.parent.mkdir(exist_ok=True)
    with origin.open("rb") as incoming, target.open("xb") as outgoing:
        shutil.copyfileobj(incoming, outgoing)


def backup(root: Path, destination: Path, *, already_locked: bool = False) -> dict:
    try:
        root, destination = _paths(root, destination)
        state = root / core.STATE_DIR_NAME
        _check(state, directory=True)
        _check(state / "writer.lock", missing=True)
        guard = contextlib.nullcontext() if already_locked else core.index_lock(state)
        with guard:
            names = _files(state)
            for name in SQLITE_SIDECARS:
                _check(state / name, missing=True)
            core.load_config(root)
            destination.mkdir()
            try:
                with _open_db(state / core.DB_NAME) as source, contextlib.closing(
                    sqlite3.connect(destination / core.DB_NAME)
                ) as target:
                    source.backup(target)
                    target.execute("PRAGMA journal_mode = DELETE")
                schema = _validate_db(destination / core.DB_NAME)
                for name in sorted(names - {core.DB_NAME}):
                    _copy_file(state, destination, name)
                manifest = {
                    "version": 1,
                    "files": {name: _digest(destination / name) for name in sorted(names)},
                }
                with (destination / MANIFEST).open("x", encoding="utf-8") as stream:
                    json.dump(manifest, stream, indent=2)
                    stream.write("\n")
            except Exception:
                shutil.rmtree(destination)
                raise
        return _result(root, destination, names, schema)
    except (OSError, sqlite3.Error, ValueError) as exc:
        _fail(f"Cannot back up DocIndex: {exc}")


def _result(root, path, names, schema):
    return {"root": str(root), "path": str(path), "files": sorted(names), "schema_version": schema}


def _verify_files(directory, hashes):
    for name, digest in hashes.items():
        path = directory / PurePosixPath(name)
        if path.parent != directory:
            _check(path.parent, directory=True)
        _check(path)
        if digest != _digest(path):
            _fail(f"Snapshot checksum mismatch: {name}")


def _manifest(source):
    _check(source, directory=True)
    manifest_path = source / MANIFEST
    _check(manifest_path)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or type(manifest.get("version")) is not int or manifest["version"] != 1:
        _fail("Unsupported DocIndex snapshot manifest")
    hashes = manifest.get("files")
    if not isinstance(hashes, dict) or hashes.keys() != _files(source, snapshot=True):
        _fail("Snapshot contents do not match the manifest")
    _verify_files(source, hashes)
    return hashes


def restore(root: Path, source: Path, *, apply: bool = False) -> dict:
    try:
        root, source = _paths(root, source)
        state = root / core.STATE_DIR_NAME
        replacing = _check(state, directory=True, missing=True)
        hashes = _manifest(source)
        schema = _validate_db(source / core.DB_NAME)
        result = _result(root, source, hashes, schema)
        result.update(applied=False, replacing_existing=replacing, previous_index=None)
        if not apply:
            with tempfile.TemporaryDirectory() as temporary:
                stage_root = Path(temporary)
                stage = stage_root / core.STATE_DIR_NAME
                stage.mkdir()
                _copy_file(source, stage, core.CONFIG_NAME)
                _verify_files(stage, {core.CONFIG_NAME: hashes[core.CONFIG_NAME]})
                core.load_config(stage_root)
            return result
        _install(root, source, state, hashes, replacing, result)
        return result
    except (OSError, sqlite3.Error, ValueError) as exc:
        _fail(f"Cannot restore DocIndex: {exc}")


def _install(root, source, state, hashes, replacing, result):
    stage_root = Path(tempfile.mkdtemp(prefix=".doc-index-restore-", suffix=".tmp", dir=root))
    staged = stage_root / core.STATE_DIR_NAME
    previous = stage_root / "previous"
    try:
        staged.mkdir()
        for name in hashes:
            _copy_file(source, staged, name)
        _verify_files(staged, hashes)
        core.load_config(stage_root)
        if _check(state, directory=True, missing=True) != replacing:
            _fail("The target index changed during restore")
        if replacing:
            _check(state / "writer.lock", missing=True)
            # Windows cannot rename the old directory with its lock file open.
            with core.index_lock(state, timeout=0):
                pass
            state.rename(previous)
        try:
            staged.rename(state)
        except OSError:
            if replacing:
                try:
                    previous.rename(state)
                except OSError as exc:
                    _fail(f"Rollback failed. The previous index is preserved at {previous}: {exc}")
            raise
        result.update(applied=True, previous_index=str(previous) if replacing else None)
    finally:
        if not previous.exists():
            shutil.rmtree(stage_root)
