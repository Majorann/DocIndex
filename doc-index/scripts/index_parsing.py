from __future__ import annotations

import dataclasses
import os
import sys
from collections import OrderedDict
from pathlib import Path
from typing import Any

if __package__:
    from .index_config import ParsedDocument, ParserError
    from .index_parsers import check_source_size, parse_document
    from .index_scanner import file_system_id, hash_stable_file
else:
    from index_config import ParsedDocument, ParserError
    from index_parsers import check_source_size, parse_document
    from index_scanner import file_system_id, hash_stable_file


class ParseCache:
    """Bounded per-scan cache. The parser configuration is fixed for the scan."""

    def __init__(self, budget: int = 16 * 1024 * 1024):
        self.budget = budget
        self.used = 0
        self.hits = 0
        self.entries: OrderedDict[tuple[str, str, str], tuple[ParsedDocument, int]] = OrderedDict()

    @staticmethod
    def key(path: Path, extension: str, digest: str) -> tuple[str, str, str]:
        # A DOCX heading may be indistinguishable from a generated filename title.
        return extension, digest, path.stem if extension in {".doc", ".docx"} else ""

    def get(self, path: Path, extension: str, digest: str) -> ParsedDocument | None:
        key = self.key(path, extension, digest)
        if key not in self.entries:
            return None
        self.entries.move_to_end(key)
        document, _ = self.entries[key]
        if extension in {".txt", ".md", ".csv", ".pdf"}:
            blocks = [
                dataclasses.replace(block, title=path.stem)
                if block.locator["kind"] in {"text_lines", "csv_rows", "pdf_document"} else block
                for block in document.blocks
            ]
            return dataclasses.replace(document, blocks=blocks)
        return document

    def put(self, path: Path, extension: str, digest: str, document: ParsedDocument) -> None:
        # Estimate retained memory conservatively, counting shared strings twice.
        size = sys.getsizeof(document.markdown) + 1024
        for block in document.blocks:
            size += sys.getsizeof(block.text) + sys.getsizeof(block.title) + 1024
            if size > self.budget:
                return
        if size > self.budget:
            return
        key = self.key(path, extension, digest)
        if key in self.entries:
            return
        while self.used + size > self.budget or len(self.entries) >= 128:
            _, (_, evicted) = self.entries.popitem(last=False)
            self.used -= evicted
        self.entries[key] = (document, size)
        self.used += size


def parse_stable_document(
    path: Path,
    extension: str,
    config: dict[str, Any],
    *,
    source_hash: str | None = None,
    source_stat: os.stat_result | None = None,
    cache: ParseCache | None = None,
    attempts: int = 2,
) -> tuple[ParsedDocument, str, os.stat_result]:
    """Parse a source only when its bytes remain unchanged through the parse."""
    current_hash = source_hash
    current_stat = source_stat
    for attempt in range(attempts):
        check_source_size(path, config)
        if current_hash is None or current_stat is None:
            current_hash, current_stat = hash_stable_file(path)
        cached = cache.get(path, extension, current_hash) if cache else None
        parsed = cached if cached is not None else parse_document(path, extension, config)
        check_source_size(path, config)
        after_hash, after_stat = hash_stable_file(path)
        if (
            current_hash == after_hash
            and current_stat.st_size == after_stat.st_size
            and current_stat.st_mtime_ns == after_stat.st_mtime_ns
            and file_system_id(current_stat) == file_system_id(after_stat)
        ):
            if cache is not None:
                if cached is None:
                    cache.put(path, extension, after_hash, parsed)
                else:
                    cache.hits += 1
            return parsed, after_hash, after_stat
        current_hash, current_stat = after_hash, after_stat
        if attempt + 1 < attempts:
            continue
    raise ParserError("file changed while it was being parsed")
