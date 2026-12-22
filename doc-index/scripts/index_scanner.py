from __future__ import annotations

import fnmatch
import hashlib
import os
import re
from pathlib import Path, PurePosixPath
from typing import Any, Sequence

if __package__:
    from .index_config import STATE_DIR_NAME, Candidate, DocIndexError, ParserError, path_key, relative_posix
else:
    from index_config import STATE_DIR_NAME, Candidate, DocIndexError, ParserError, path_key, relative_posix


def file_system_id(stat: os.stat_result) -> str:
    return f"{getattr(stat, 'st_dev', 0)}:{getattr(stat, 'st_ino', 0)}"


def is_reparse_or_link(entry: os.DirEntry[str]) -> bool:
    if entry.is_symlink():
        return True
    try:
        attributes = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
    except OSError:
        return True
    return bool(attributes & 0x400)


def excluded(relative_path: str, patterns: Sequence[str]) -> bool:
    parts = PurePosixPath(relative_path).parts
    for part in parts:
        if any(fnmatch.fnmatchcase(part.casefold(), pattern.casefold()) for pattern in patterns):
            return True
    return False


def scan_tree(root: Path, config: dict[str, Any]) -> tuple[list[str], list[Candidate], list[str]]:
    extensions = {str(item).casefold() for item in config["supported_extensions"]}
    patterns = [str(item) for item in config["exclude"]]
    folders: list[str] = ["."]
    candidates: list[Candidate] = []
    errors: list[str] = []

    # Keep the recursive depth-first order without risking Python's recursion limit
    # on a deeply nested source tree.  Entry tasks are pushed in reverse order so
    # directories are fully processed before their following siblings.
    tasks: list[tuple[str, Any]] = [("directory", root)]
    scanned_entries = 0
    while tasks:
        task_kind, value = tasks.pop()
        if task_kind == "directory":
            directory = value
            try:
                with os.scandir(directory) as iterator:
                    entries = []
                    for entry in iterator:
                        scanned_entries += 1
                        if scanned_entries > config["max_scan_entries"]:
                            raise DocIndexError(
                                f"Scan exceeds max_scan_entries={config['max_scan_entries']}; "
                                "increase the limit or exclude unrelated directories", 1
                            )
                        entries.append(entry)
                    entries.sort(key=lambda item: item.name.casefold())
            except OSError as exc:
                errors.append(f"{relative_posix(directory, root)}: {exc}")
                continue
            tasks.extend(("entry", entry) for entry in reversed(entries))
            continue

        entry = value
        path = Path(entry.path)
        rel = relative_posix(path, root)
        if (entry.name.casefold() == STATE_DIR_NAME
                or (path.parent == root and re.fullmatch(r"\.doc-index-restore-[a-z0-9_]+\.tmp", entry.name, re.I))
                or excluded(rel, patterns) or is_reparse_or_link(entry)):
            continue
        try:
            if entry.is_dir(follow_symlinks=False):
                folders.append(rel)
                tasks.append(("directory", path))
                continue
            if not entry.is_file(follow_symlinks=False):
                continue
            extension = path.suffix.casefold()
            if extension not in extensions:
                continue
            # Windows DirEntry.stat reports zero file IDs, even for hard links.
            stat = (path.stat(follow_symlinks=False) if os.name == "nt"
                    else entry.stat(follow_symlinks=False))
        except OSError as exc:
            errors.append(f"{rel}: {exc}")
            continue
        parent_rel = relative_posix(path.parent, root)
        candidates.append(
            Candidate(
                path=path,
                relative_path=rel,
                relative_path_key=path_key(rel),
                filename=path.name,
                extension=extension,
                folder_key=path_key(parent_rel),
                size=stat.st_size,
                modified_ns=stat.st_mtime_ns,
                file_system_id=file_system_id(stat),
            )
        )

    return folders, candidates, errors


def hash_stable_file(path: Path, attempts: int = 2) -> tuple[str, os.stat_result]:
    for attempt in range(attempts):
        before = path.stat()
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        after = path.stat()
        if (
            before.st_size == after.st_size
            and before.st_mtime_ns == after.st_mtime_ns
            and file_system_id(before) == file_system_id(after)
        ):
            return digest.hexdigest(), after
        if attempt + 1 < attempts:
            continue
    raise ParserError("file changed while it was being hashed")
