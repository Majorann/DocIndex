from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import hashlib
import importlib.metadata
import importlib.util
import json
import math
import os
import sys
import tempfile
import time
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any

VERSION = "1.1.0.dev0"
CONTRACT_VERSION = 1
SCHEMA_VERSION = 2
PARSER_VERSION = "doc-index-parser-v5"
EMBEDDING_PIPELINE_VERSION = "sentence-transformers-e5-windowed-v2"
STATE_DIR_NAME = ".doc-index"
CONFIG_NAME = "config.json"
DB_NAME = "index.db"
EXTRA_TYPES = {
    ".png": "image", ".jpg": "image", ".jpeg": "image", ".tif": "image", ".tiff": "image",
    ".doc": "legacy_word", ".rtf": "rich_text", ".pptx": "presentation",
    ".odt": "opendocument_text", ".ods": "opendocument_spreadsheet",
    ".eml": "email", ".msg": "outlook_message",
    ".html": "html", ".htm": "html", ".xml": "xml", ".zip": "archive",
}


DEFAULT_CONFIG: dict[str, Any] = {
    "version": 1,
    "root": ".",
    "exclude": [
        ".doc-index",
        ".git",
        "node_modules",
        "~$*",
        "*.tmp",
        "*.part",
        ".DS_Store",
        "Thumbs.db",
    ],
    "supported_extensions": [".pdf", ".docx", ".xlsx", ".xls", ".csv", ".txt", ".md", *EXTRA_TYPES],
    "chunk_tokens": 1200,
    "chunk_strategy": "classic",
    "chunk_overlap_tokens": 120,
    "max_text_bytes": 100_000_000,
    "text_encoding": "auto",
    "max_workbook_cells": 250_000,
    "max_source_bytes": 500_000_000,
    "max_pdf_pages": 2000,
    "update_batch_size": 25,
    "max_scan_entries": 250_000,
    "parser_timeout_seconds": 600,
    "parser_memory_bytes": 8 * 1024**3,
    "pipeline_version": 2,
    "pdf": {
        "parser": "docling",
        "document_timeout_seconds": 600,
        "ocr_enabled": True,
        "ocr_engine": "rapidocr",
        "ocr_languages": ["cyrillic"],
        "artifacts_path": None,
    },
    "embeddings": {
        "enabled": True,
        "model": "intfloat/multilingual-e5-small",
        "batch_size": 32,
        "device": "cpu",
        "cache_folder": None,
    },
}


class DocIndexError(Exception):
    def __init__(self, message: str, exit_code: int = 1):
        super().__init__(message)
        self.exit_code = exit_code


def error_payload(message: str, code: int) -> dict:
    kinds = {1: "failure", 2: "invalid_argument", 3: "index_error", 4: "not_found",
             5: "locked", 130: "interrupted"}
    return {"contract_version": CONTRACT_VERSION, "error": {
        "code": kinds.get(code, "failure"), "exit_code": code, "message": message,
    }}


class CommandParser(argparse.ArgumentParser):
    def error(self, message):
        raise DocIndexError(message, 2)


class ParserError(Exception):
    pass


class UnsupportedParser(ParserError):
    pass


@dataclasses.dataclass(frozen=True)
class Candidate:
    path: Path
    relative_path: str
    relative_path_key: str
    filename: str
    extension: str
    folder_key: str
    size: int
    modified_ns: int
    file_system_id: str


@dataclasses.dataclass(frozen=True)
class ParsedBlock:
    title: str
    text: str
    locator: dict[str, Any]


@dataclasses.dataclass(frozen=True)
class ParsedDocument:
    markdown: str
    blocks: list[ParsedBlock]
    page_count: int | None = None
    sheet_count: int | None = None


@dataclasses.dataclass(frozen=True)
class Chunk:
    index: int
    section_title: str
    text: str
    token_count: int
    locator: dict[str, Any]


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def path_key(relative_path: str) -> str:
    normalized = PurePosixPath(relative_path).as_posix()
    return normalized.lower() if os.name == "nt" else normalized


def storage_keys(paths, previous) -> dict[str, str]:
    """Reuse legacy casefold keys by original spelling, including inactive records."""
    existing = {path_key(row["relative_path"]): row["relative_path_key"] for row in previous}
    occupied = set(existing.values())
    result = {}
    for path in paths:
        key = path_key(path)
        if key in result:
            raise DocIndexError(f"Ambiguous index path: {path!r} (key {key!r})", 3)
        stored = existing.get(key)
        if stored is None:
            stored = key
            # A legacy key for straße may already occupy strasse.
            while stored in occupied:
                stored = ":" + stored
        occupied.add(stored)
        result[key] = stored
    return result


def relative_posix(path: Path, root: Path) -> str:
    rel = path.relative_to(root)
    value = PurePosixPath(*rel.parts).as_posix()
    return value or "."


def redirected_path(path: Path) -> bool:
    if path.is_symlink() or path.is_junction():
        return True
    if path.resolve() == path:
        return False
    if os.name != "nt":
        return True
    # Windows resolves 8.3 aliases in ordinary directories too. Inspect every
    # existing component without following reparse points, even above the root.
    if ".." in path.parts:
        return True
    for component in (*reversed(path.parents), path):
        try:
            attributes = component.lstat().st_file_attributes
        except FileNotFoundError:
            break
        if attributes & 0x400:  # FILE_ATTRIBUTE_REPARSE_POINT
            return True
    return False


def validate_state(state: Path) -> None:
    state = state.absolute()
    names = (CONFIG_NAME, DB_NAME, "writer.lock", "parsed", DB_NAME + "-wal",
             DB_NAME + "-shm", DB_NAME + "-journal")
    try:
        for path in (state, *(state / name for name in names)):
            if redirected_path(path):
                raise DocIndexError(f"Refusing redirected index path: {path}", 3)
            if path.is_file() and path.stat().st_nlink > 1:
                raise DocIndexError(f"Refusing hard-linked index file: {path}", 3)
    except (OSError, RuntimeError) as exc:
        raise DocIndexError(f"Cannot validate index paths: {exc}", 3) from exc


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                         dir=path.parent, delete=False, suffix=".tmp") as handle:
            temp = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def load_config(root: Path) -> dict[str, Any]:
    validate_state(root / STATE_DIR_NAME)
    config_path = root / STATE_DIR_NAME / CONFIG_NAME
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise DocIndexError(f"DocIndex is not initialized at {root}", 3) from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise DocIndexError(f"Invalid DocIndex configuration: {config_path}: {exc}", 3) from exc
    if not isinstance(raw, dict) or raw.get("version") != 1 or raw.get("root") != ".":
        raise DocIndexError(f"Unsupported or unsafe DocIndex configuration: {config_path}", 3)
    merged = dict(DEFAULT_CONFIG)
    merged.update(raw)
    for nested_key in ("pdf", "embeddings"):
        nested = dict(DEFAULT_CONFIG[nested_key])
        supplied = raw.get(nested_key, {})
        if not isinstance(supplied, dict):
            raise DocIndexError(f"Invalid {nested_key} configuration in {config_path}", 3)
        nested.update(supplied)
        merged[nested_key] = nested
    if not isinstance(merged.get("exclude"), list) or not isinstance(merged.get("supported_extensions"), list):
        raise DocIndexError(f"Invalid list fields in {config_path}", 3)
    for key in ("exclude", "supported_extensions"):
        if any(not isinstance(item, str) or not item for item in merged[key]):
            raise DocIndexError(f"{key} must contain non-empty strings", 3)
    if any(not item.startswith(".") for item in merged["supported_extensions"]):
        raise DocIndexError("supported_extensions entries must start with a dot", 3)
    for key in ("chunk_tokens", "max_text_bytes", "max_workbook_cells", "max_source_bytes", "max_pdf_pages", "pipeline_version", "update_batch_size", "max_scan_entries", "parser_memory_bytes"):
        if type(merged[key]) is not int or merged[key] < 1:
            raise DocIndexError(f"{key} must be a positive integer", 3)
    if type(merged["chunk_overlap_tokens"]) is not int or not 0 <= merged["chunk_overlap_tokens"] < merged["chunk_tokens"]:
        raise DocIndexError("chunk_overlap_tokens must be non-negative and less than chunk_tokens", 3)
    if merged["chunk_strategy"] not in ("classic", "structured"):
        raise DocIndexError("chunk_strategy must be classic or structured", 3)
    parser_timeout = merged["parser_timeout_seconds"]
    if type(parser_timeout) not in (int, float) or not math.isfinite(parser_timeout) or parser_timeout <= 0:
        raise DocIndexError("parser_timeout_seconds must be finite and positive", 3)
    if merged["parser_memory_bytes"] > sys.maxsize:
        raise DocIndexError("parser_memory_bytes exceeds the platform address range", 3)
    encoding = merged["text_encoding"]
    if not isinstance(encoding, str) or not encoding:
        raise DocIndexError("text_encoding must be auto or a codec name", 3)
    if encoding != "auto":
        import codecs
        try:
            codecs.lookup(encoding)
        except LookupError as exc:
            raise DocIndexError(f"Unknown text_encoding: {encoding}", 3) from exc
    pdf, embeddings = merged["pdf"], merged["embeddings"]
    if not isinstance(pdf["parser"], str) or pdf["parser"].casefold() not in {"docling", "pypdf"}:
        raise DocIndexError("pdf.parser must be docling or pypdf", 3)
    if pdf["ocr_engine"] != "rapidocr" or type(pdf["ocr_enabled"]) is not bool:
        raise DocIndexError("pdf requires a boolean ocr_enabled and rapidocr ocr_engine", 3)
    if type(pdf.get("selective_ocr", False)) is not bool:
        raise DocIndexError("pdf.selective_ocr must be boolean", 3)
    if pdf.get("selective_ocr") and (pdf["parser"].casefold() != "pypdf" or not pdf["ocr_enabled"]):
        raise DocIndexError("pdf.selective_ocr requires pypdf and ocr_enabled=true", 3)
    timeout = pdf["document_timeout_seconds"]
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise DocIndexError("pdf.document_timeout_seconds must be finite and positive", 3)
    if not isinstance(pdf["ocr_languages"], list) or not pdf["ocr_languages"] or any(not isinstance(item, str) or not item for item in pdf["ocr_languages"]):
        raise DocIndexError("pdf.ocr_languages must be a non-empty list of language names", 3)
    if type(embeddings["enabled"]) is not bool:
        raise DocIndexError("embeddings.enabled must be boolean", 3)
    if type(embeddings["batch_size"]) is not int or embeddings["batch_size"] < 1:
        raise DocIndexError("embeddings.batch_size must be a positive integer", 3)
    for key in ("model", "device"):
        if not isinstance(embeddings[key], str) or not embeddings[key].strip():
            raise DocIndexError(f"embeddings.{key} must be a non-empty string", 3)
    for settings, key in ((pdf, "artifacts_path"), (embeddings, "cache_folder")):
        if settings[key] is not None and (not isinstance(settings[key], str) or not settings[key].strip()):
            raise DocIndexError(f"{key} must be null or a non-empty path", 3)
    return merged


def resolve_root(root_arg: str | None, *, initializing: bool = False) -> Path:
    if root_arg:
        root = Path(root_arg).expanduser().resolve()
        if not root.is_dir():
            raise DocIndexError(f"Root is not a directory: {root}", 2)
        if not initializing and not (root / STATE_DIR_NAME / CONFIG_NAME).is_file():
            raise DocIndexError(f"DocIndex is not initialized at {root}", 3)
        return root

    current = Path.cwd().resolve()
    if initializing:
        return current
    for candidate in (current, *current.parents):
        if (candidate / STATE_DIR_NAME / CONFIG_NAME).is_file():
            return candidate
    raise DocIndexError("No .doc-index/config.json found in the current directory or its ancestors", 3)


def pipeline_fingerprint(config: dict[str, Any], extension: str = "") -> str:
    """Track only inputs used by the selected format and enabled ZIP members."""
    extension = extension.casefold()
    extensions = {s.casefold() for s in config["supported_extensions"]}
    formats = extensions if extension in ("", ".zip") else {extension}
    relevant = {key: config[key] for key in (
        "pipeline_version", "chunk_tokens", "chunk_overlap_tokens", "max_text_bytes",
        "max_source_bytes", "parser_timeout_seconds", "parser_memory_bytes",
    )}
    relevant.update(parser=PARSER_VERSION, format=extension, strategy=config["chunk_strategy"])
    if formats & {".txt", ".md", ".csv", ".html", ".htm", ".doc"}:
        relevant["encoding"] = config["text_encoding"]
    if formats & {".csv", ".xlsx", ".xls", ".ods"}:
        relevant["cells"] = config["max_workbook_cells"]
    readers = set()
    for ext, packages in {
        ".xlsx": ("openpyxl",), ".xls": ("xlrd",), ".rtf": ("striprtf",),
        ".doc": ("olefile", "striprtf"), ".msg": ("python-oxmsg", "olefile"),
    }.items():
        if ext in formats:
            readers.update(packages)
    images = any(EXTRA_TYPES.get(ext) == "image" for ext in formats)
    pdf = config["pdf"]
    if ".pdf" in formats or images:
        relevant["max_pages"] = config["max_pdf_pages"]
        relevant["document_timeout"] = pdf["document_timeout_seconds"]
    parser = pdf["parser"].casefold()
    if ".pdf" in formats:
        relevant["pdf_parser"] = parser
        readers.add(parser)
        if parser == "pypdf" and pdf.get("selective_ocr"):
            relevant["selective_ocr"] = True
            readers.add("pypdfium2")
    if images:
        readers.add("pillow")
    if images or (".pdf" in formats and (parser == "docling" or pdf.get("selective_ocr"))):
        readers.add("docling")
        relevant["ocr_enabled"] = pdf["ocr_enabled"]
        relevant["artifacts"] = pdf["artifacts_path"]
        if pdf["ocr_enabled"]:
            readers.update(("rapidocr", "onnxruntime"))
            relevant.update(engine=pdf["ocr_engine"], languages=pdf["ocr_languages"])
    relevant["readers"] = {name: package_version(name) for name in sorted(readers)}
    if extension in ("", ".zip"):
        relevant.update(archive_line_locations=2, archive_extensions=sorted(extensions),
                        archive_exclude=config["exclude"], archive_limit=config["max_scan_entries"])
    return hashlib.sha256(json_dump(relevant).encode("utf-8")).hexdigest()


def compatible_legacy(config: dict[str, Any], extension: str, digest: str) -> bool:
    # 1.0.0 did not record the OCR runtime or the selective PDF renderer.
    formats = {ext.casefold() for ext in config["supported_extensions"]} if extension == ".zip" else {extension}
    pdf = config["pdf"]
    if pdf["ocr_enabled"] and (
        any(EXTRA_TYPES.get(ext) == "image" for ext in formats)
        or (".pdf" in formats and (pdf["parser"].casefold() == "docling" or pdf.get("selective_ocr")))
    ):
        return False
    return digest == legacy_fingerprint(config, extension)


def legacy_fingerprint(config: dict[str, Any], extension: str) -> str:
    """Reproduce v1.0.0 fingerprints for archives opened in the original runtime."""
    relevant = {
        "parser": PARSER_VERSION,
        "pipeline_version": config["pipeline_version"],
        "chunk_tokens": config["chunk_tokens"],
        "chunk_overlap_tokens": config["chunk_overlap_tokens"],
        "max_text_bytes": config["max_text_bytes"],
        "text_encoding": config.get("text_encoding", "auto"),
        "max_workbook_cells": config["max_workbook_cells"],
        "max_source_bytes": config["max_source_bytes"],
        "max_pdf_pages": config["max_pdf_pages"],
        "parser_timeout_seconds": config["parser_timeout_seconds"],
        "parser_memory_bytes": config["parser_memory_bytes"],
        "pdf": {k: v for k, v in config["pdf"].items() if k != "selective_ocr"},
        "docling": package_version("docling"),
        "openpyxl": package_version("openpyxl"),
        "pypdf": package_version("pypdf"),
        "xlrd": package_version("xlrd"),
    }
    if config.get("chunk_strategy") == "structured":
        relevant["structured_chunks"] = 1
    if config["pdf"].get("selective_ocr") and extension in ("", ".pdf", ".zip"):
        relevant["selective_ocr"] = 1
    extensions = {ext.casefold() for ext in config["supported_extensions"]}
    if extension in EXTRA_TYPES:
        relevant["extra_formats"] = 1
        relevant["readers"] = {name: package_version(name) for name in ("pillow", "olefile", "python-oxmsg", "striprtf")}
        if extension == ".zip":
            relevant["archive_line_locations"] = 2
            relevant["archive_extensions"] = sorted(extensions)
            relevant["archive_exclude"] = config["exclude"]
            relevant["archive_limit"] = config["max_scan_entries"]
    return hashlib.sha256(json_dump(relevant).encode("utf-8")).hexdigest()


@lru_cache(maxsize=32)
def package_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def embedding_fingerprint(config: dict[str, Any]) -> str:
    relevant = {
        "pipeline": EMBEDDING_PIPELINE_VERSION,
        "model": config["embeddings"]["model"],
        "sentence_transformers": package_version("sentence-transformers"),
        "passage_prompt": "passage: ",
        "query_prompt": "query: ",
        "normalized": True,
    }
    return hashlib.sha256(json_dump(relevant).encode("utf-8")).hexdigest()


class Progress:
    """Rate-limited stderr output for interactive sessions and redirected logs."""

    def __init__(self, phase: str, total: int):
        self.phase = phase
        self.total = total
        self.started = time.monotonic()
        self.last = self.started - 1

    def show(self, done: int, path: str = "", failures: int = 0, *, finished: bool = False) -> None:
        now = time.monotonic()
        if not finished and now - self.last < 0.4:
            return
        self.last = now
        rate = done / max(now - self.started, 0.001)
        eta = f"{(self.total - done) / rate:.0f}s" if rate else "?"
        percent = 100 * done / self.total if self.total else 100
        label = " ".join(path.splitlines())
        print(f"{self.phase} {done}/{self.total} ({percent:.0f}%) {rate:.1f}/s "
              f"ETA {eta} errors={failures} {label}".rstrip(), file=sys.stderr, flush=True)
ENTITY_FIELDS = (
    "topics",
    "organizations",
    "persons",
    "dates",
    "document_numbers",
    "contract_numbers",
    "amounts",
    "keywords",
)
