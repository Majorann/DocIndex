from __future__ import annotations

import hashlib
import sqlite3
from pathlib import PurePosixPath
from typing import Sequence

if __package__:
    from .index_config import Chunk, json_dump, path_key, storage_keys, utc_now
else:
    from index_config import Chunk, json_dump, path_key, storage_keys, utc_now


class FolderUpdates:
    """Track only changed folders and their ancestors between checkpoints."""

    def __init__(self, connection: sqlite3.Connection, paths: Sequence[str], *, complete: bool):
        self.ids: dict[str, int] = {}
        self.parents: dict[int, int | None] = {}
        self.depth: dict[int, int] = {}
        self.dirty: set[int] = set()
        previous = {
            row["relative_path_key"]: row
            for row in connection.execute(
                "SELECT id, parent_id, relative_path, relative_path_key, active, content_hash FROM folders"
            )
        }
        keys = storage_keys(paths, previous.values())
        now = utc_now()
        # scan_tree emits parents before children, even on a partial scan.
        for rel in paths:
            key = path_key(rel)
            parent = None if rel == "." else self.ids[path_key(PurePosixPath(rel).parent.as_posix())]
            row = previous.pop(keys[key], None)
            changed = not row or not row["active"] or row["relative_path"] != rel
            if changed:
                name = "." if rel == "." else PurePosixPath(rel).name
                if row:
                    folder_id = row["id"]
                    connection.execute(
                        "UPDATE folders SET active=1, name=?, relative_path=?, parent_id=?, updated_at=? WHERE id=?",
                        (name, rel, parent, now, folder_id),
                    )
                else:
                    cursor = connection.execute(
                        """INSERT INTO folders(parent_id, name, relative_path, relative_path_key, created_at, updated_at)
                           VALUES(?, ?, ?, ?, ?, ?)""",
                        (parent, name, rel, keys[key], now, now),
                    )
                    folder_id = int(cursor.lastrowid)
            else:
                folder_id = row["id"]
            self.ids[key] = folder_id
            self.parents[folder_id] = parent
            self.depth[folder_id] = 0 if parent is None else self.depth[parent] + 1
            if changed or not row["content_hash"]:
                self.dirty.add(folder_id)

        missing = [row for row in previous.values() if row["active"]]
        self.removed = missing if complete else []
        # Missing folders remain visible to readers until the final checkpoint.
        for row in missing:
            self.parents[row["id"]] = row["parent_id"]
            self.depth[row["id"]] = len(PurePosixPath(row["relative_path"]).parts)

    def finish(self, connection: sqlite3.Connection) -> None:
        for row in self.removed:
            connection.execute("UPDATE folders SET active=0 WHERE id=?", (row["id"],))
            if row["parent_id"] is not None:
                self.dirty.add(row["parent_id"])

    def flush(self, connection: sqlite3.Connection) -> None:
        if not self.dirty:
            return
        for folder_id in tuple(self.dirty):
            parent = self.parents[folder_id]
            while parent is not None and parent not in self.dirty:
                self.dirty.add(parent)
                parent = self.parents[parent]
        now = utc_now()
        for folder_id in sorted(self.dirty, key=self.depth.__getitem__, reverse=True):
            refresh_folder_record(connection, folder_id, now)
        self.dirty.clear()


def delete_file_chunks(connection: sqlite3.Connection, file_id: int) -> None:
    # Preserve the high-water mark before deleting the highest SQLite rowid.
    # This covers schema-2 indexes created before explicit ID allocation.
    connection.execute(
        """INSERT INTO schema_meta(key, value)
           VALUES('last_chunk_id', (SELECT COALESCE(MAX(id), 0) FROM chunks))
           ON CONFLICT(key) DO UPDATE SET value=excluded.value
           WHERE CAST(excluded.value AS INTEGER)>CAST(schema_meta.value AS INTEGER)"""
    )
    connection.execute("DELETE FROM chunks_fts WHERE file_id = ?", (str(file_id),))
    connection.execute("DELETE FROM chunks WHERE file_id = ?", (file_id,))


def insert_file_chunks(
    connection: sqlite3.Connection, file_id: int, filename: str, chunks: Sequence[Chunk]
) -> None:
    # Existing rows were cleared before parsing. FTS file_id is unindexed.
    last_id = connection.execute(
        """SELECT max(COALESCE((SELECT max(id) FROM chunks), 0),
                      COALESCE((SELECT CAST(value AS INTEGER) FROM schema_meta
                                WHERE key='last_chunk_id'), 0))"""
    ).fetchone()[0]
    for chunk_id, chunk in enumerate(chunks, last_id + 1):
        connection.execute(
            """INSERT INTO chunks(id, file_id, chunk_index, section_title, text, token_count, source_locator_json)
               VALUES(?, ?, ?, ?, ?, ?, ?)""",
            (chunk_id, file_id, chunk.index, chunk.section_title, chunk.text, chunk.token_count, json_dump(chunk.locator)),
        )
        connection.execute(
            "INSERT INTO chunks_fts(text, filename, section_title, file_id, chunk_id) VALUES(?, ?, ?, ?, ?)",
            (chunk.text, filename, chunk.section_title, str(file_id), str(chunk_id)),
        )


def refresh_folder_record(
    connection: sqlite3.Connection, folder_id: int, now: str
) -> int | None:
    folder = connection.execute(
        """SELECT id, parent_id, name, relative_path, content_hash
           FROM folders WHERE id=? AND active=1""",
        (folder_id,),
    ).fetchone()
    if folder is None:
        return None
    files = connection.execute(
        """SELECT id, filename, summary FROM files
           WHERE folder_id = ? AND lifecycle_status = 'active' ORDER BY filename""",
        (folder_id,),
    ).fetchall()
    children = connection.execute(
        "SELECT id, name, summary FROM folders WHERE parent_id = ? AND active = 1 ORDER BY name",
        (folder_id,),
    ).fetchall()
    file_names = [row["filename"] for row in files[:10]]
    child_names = [row["name"] for row in children[:10]]
    parts: list[str] = []
    if file_names:
        suffix = ", …" if len(files) > 10 else ""
        parts.append(f"Direct documents: {', '.join(file_names)}{suffix}.")
    if child_names:
        suffix = ", …" if len(children) > 10 else ""
        parts.append(f"Child folders: {', '.join(child_names)}{suffix}.")
    local_summary = " ".join(parts) if parts else "Empty folder."
    content_payload = {
        "name": folder["name"],
        "files": [
            {"id": row["id"], "filename": row["filename"], "summary": row["summary"]}
            for row in files
        ],
        "children": [
            {"id": row["id"], "name": row["name"], "summary": row["summary"]}
            for row in children
        ],
    }
    content_hash = hashlib.sha256(json_dump(content_payload).encode("utf-8")).hexdigest()
    if folder["content_hash"] != content_hash:
        connection.execute(
            """UPDATE folders SET summary=?, local_summary=?, content_hash=?,
               enrichment_status='pending', enrichment_fingerprint=NULL, enriched_at=NULL,
               updated_at=? WHERE id=?""",
            (local_summary, local_summary, content_hash, now, folder_id),
        )
    return int(folder["parent_id"]) if folder["parent_id"] is not None else None


def refresh_folder_branch(connection: sqlite3.Connection, folder_id: int | None) -> None:
    now = utc_now()
    current = folder_id
    visited: set[int] = set()
    while current is not None and current not in visited:
        visited.add(current)
        current = refresh_folder_record(connection, current, now)
