from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import heapq
import json
import math
import re
import sqlite3
import uuid
from array import array
from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath
from typing import Any, Sequence

if __package__:
    from . import index_embeddings
    from .index_config import ENTITY_FIELDS, DocIndexError, embedding_fingerprint, load_config
    from .index_database import connect_db
    from .index_sources import chunk_revision
else:
    import index_embeddings
    from index_config import ENTITY_FIELDS, DocIndexError, embedding_fingerprint, load_config
    from index_database import connect_db
    from index_sources import chunk_revision


def query_terms(query: str) -> list[str]:
    terms = re.findall(r"[^\W_]+(?:[-'][^\W_]+)*", query, flags=re.UNICODE)
    unique: list[str] = []
    for term in terms:
        value = term.replace('"', '""')
        if value.casefold() not in {item.casefold() for item in unique}:
            unique.append(value)
            if len(unique) == 20:
                break
    return unique


def fts_query(query: str) -> str:
    return " OR ".join(f'"{term}"' for term in query_terms(query))


def snippet(text: str, query: str, limit: int = 500, *, span=None) -> str:
    if span:
        # FTS offsets are in the original text, before whitespace normalization.
        start = min(max(0, span[0] - limit // 3, min(span[0], span[1] - limit)), max(0, len(text) - limit))
        end = start + limit
        value = re.sub(r"\s+", " ", text[start:end]).strip()
        return ("…" if start else "") + value + ("…" if end < len(text) else "")
    flat = re.sub(r"\s+", " ", text).strip()
    terms = re.findall(r"[^\W_]+", query, flags=re.UNICODE)
    position = min(
        (flat.casefold().find(term.casefold()) for term in terms if flat.casefold().find(term.casefold()) >= 0),
        default=0,
    )
    start = max(0, position - limit // 3)
    end = min(len(flat), start + limit)
    value = flat[start:end]
    return ("…" if start else "") + value + ("…" if end < len(flat) else "")


def result_from_row(row: sqlite3.Row, query: str, score: float, channel: str, *, span=None) -> dict[str, Any]:
    return {
        "file_id": row["file_id"],
        "relative_path": row["relative_path"],
        "document_type": row["document_type"],
        "summary": row["summary"],
        "chunk_id": row["chunk_id"],
        "section_title": row["section_title"] or "",
        "parse_status": row["parse_status"],
        "content_available": row["chunk_id"] is not None,
        "error_message": row["error_message"],
        "source_hash": row["source_hash"],
        "snippet": snippet(row["text"] or row["summary"], query, span=span),
        **({"match_span": span} if span else {}),
        "source_locator": json.loads(row["source_locator_json"])
        if row["source_locator_json"]
        else {"kind": "file"},
        "score": score,
        "channels": [channel],
        "matched_fields": ["semantic"] if channel == "semantic" else [],
    }


def extension_key(value: str) -> str:
    value = value.strip().casefold().removeprefix(".")
    if not re.fullmatch(r"[a-z0-9]+", value):
        raise DocIndexError("Expected an extension such as pdf or .txt", 2)
    return "." + value


def parse_day(value: str) -> dt.date:
    try:
        day = dt.date.fromisoformat(value)
        if day.isoformat() != value:
            raise ValueError
        return day
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected YYYY-MM-DD") from exc


def amount_value(value: Any) -> Decimal | None:
    try:
        number = Decimal("".join(str(value).split()).replace(",", "."))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def entity_date(value: Any) -> dt.date | None:
    for pattern in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return dt.datetime.strptime(str(value), pattern).date()
        except ValueError:
            continue
    return None


def effective_metadata(data, source_hash, relative_path):
    """Keep automatic, agent and revision-specific manual inputs independently inspectable."""
    extracted = data.get("extracted", {})
    manual = data.get("manual", {}).get(source_hash, {})
    fields = dict(extracted.get("fields", {}))
    for name in ENTITY_FIELDS:
        if data.get(name):
            fields[name] = data[name]
    fields.update(data.get("custom_fields", {}))
    fields.update(manual.get("fields", {}))
    classification = extracted if extracted.get("path") == relative_path else {}
    return {
        "fields": fields,
        "category": manual.get("category", classification.get("category")),
        "tags": manual.get("tags", classification.get("tags", [])),
        "manual_fields": list(manual.get("fields", {})),
        "manual_review_required": bool(data.get("manual")) and not manual,
        "truncated": extracted.get("truncated", False),
    }


@dataclasses.dataclass(frozen=True)
class SearchFilters:
    ext: Sequence[str] = ()
    folder: str | None = None
    document_type: str | None = None
    modified_from: dt.date | None = None
    modified_to: dt.date | None = None
    date_from: dt.date | None = None
    date_to: dt.date | None = None
    organization: str | None = None
    number: str | None = None
    inn: str | None = None
    amount_min: Decimal | None = None
    amount_max: Decimal | None = None
    currency: str | None = None

    min_size: int | None = None
    max_size: int | None = None
    min_pages: int | None = None
    max_pages: int | None = None
    exclude_ext: Sequence[str] = ()
    exclude_folder: Sequence[str] = ()
    category: str | None = None
    tag: Sequence[str] = ()
    where: Sequence[str] = ()

    def matches_metadata(self, raw: str, source_hash=None, relative_path=None) -> bool:
        view = effective_metadata(json.loads(raw), source_hash, relative_path)
        data = view["fields"]
        if self.category and (view["category"] or "").casefold() != self.category.casefold():
            return False
        tags = {tag.casefold() for tag in view["tags"]}
        if any(tag.casefold() not in tags for tag in self.tag):
            return False
        for condition in self.where:
            name, _, expected = condition.partition("=")
            if not any(str(item["value"]).casefold() == expected.casefold() for item in data.get(name, [])):
                return False
        if self.organization and not any(
            self.organization.casefold() in str(item["value"]).casefold()
            for item in data.get("organizations", [])
        ):
            return False
        if self.number and not any(
            self.number.casefold() == str(item["value"]).casefold()
            for field in ("document_numbers", "contract_numbers") for item in data.get(field, [])
        ):
            return False
        if self.date_from or self.date_to:
            if not any(
                day is not None and (not self.date_from or day >= self.date_from)
                and (not self.date_to or day <= self.date_to)
                for day in (entity_date(item["value"]) for item in data.get("dates", []))
            ):
                return False
        if self.amount_min is not None or self.amount_max is not None or self.currency:
            for item in data.get("amounts", []):
                if self.currency and item.get("currency", "").casefold() != self.currency.casefold():
                    continue
                value = amount_value(item["value"])
                if value is not None and (self.amount_min is None or value >= self.amount_min) and (
                    self.amount_max is None or value <= self.amount_max
                ):
                    return True
            return False
        return True

    def sql(self, connection: sqlite3.Connection) -> tuple[str, list[Any]]:
        for value in (self.folder, self.document_type, self.organization, self.number, self.currency):
            if value is not None and not value.strip():
                raise DocIndexError("Filter values cannot be blank", 2)
        for lower, upper in ((self.modified_from, self.modified_to), (self.date_from, self.date_to),
                             (self.amount_min, self.amount_max)):
            if lower is not None and upper is not None and lower > upper:
                raise DocIndexError("Lower filter bound exceeds upper bound", 2)
        clauses: list[str] = []
        params: list[Any] = []
        connection.create_function("fold", 1, str.casefold, deterministic=True)
        for column, lower, upper in (("size", self.min_size, self.max_size),
                                     ("page_count", self.min_pages, self.max_pages)):
            if lower is not None and upper is not None and lower > upper:
                raise DocIndexError("Lower filter bound exceeds upper bound", 2)
            for operator, value in ((">=", lower), ("<=", upper)):
                if value is not None:
                    if not 0 <= value < 2**63:
                        raise DocIndexError("Size and page bounds must be nonnegative SQLite integers", 2)
                    clauses.append(f"f.{column} {operator} ?")
                    params.append(value)
        for extension in self.exclude_ext:
            clauses.append("f.extension != ?")
            params.append(extension_key(extension))
        if self.ext:
            clauses.append("f.extension IN (" + ",".join("?" for _ in self.ext) + ")")
            params.extend(extension_key(value) for value in self.ext)
        for path in self.exclude_folder:
            folder = PurePosixPath(path.replace("\\", "/"))
            if not path.strip() or not folder.parts or folder.is_absolute() or ".." in folder.parts or re.match(r"^[A-Za-z]:", str(folder)):
                raise DocIndexError("--exclude-folder requires a relative subfolder", 2)
            clauses.append("instr(fold(f.relative_path), ?) != 1")
            params.append(folder.as_posix().casefold() + "/")
        if self.folder:
            folder = PurePosixPath(self.folder.replace("\\", "/"))
            if folder.is_absolute() or ".." in folder.parts or re.match(r"^[A-Za-z]:", str(folder)):
                raise DocIndexError("--folder must be relative to the document root", 2)
            if folder.parts:
                clauses.append("instr(fold(f.relative_path), ?) = 1")
                params.append(folder.as_posix().casefold() + "/")
        if self.document_type:
            clauses.append("fold(f.document_type) = ?")
            params.append(self.document_type.casefold())
        if self.modified_from or self.modified_to:
            # UTC calendar dates, including the final nanosecond of the upper day.
            epoch = dt.date(1970, 1, 1)
            if self.modified_from:
                clauses.append("f.modified_ns >= ?")
                params.append((self.modified_from - epoch).days * 86400_000_000_000)
            if self.modified_to:
                clauses.append("f.modified_ns < ?")
                params.append(((self.modified_to - epoch).days + 1) * 86400_000_000_000)
            # Python dates can exceed the range of SQLite signed nanosecond timestamps.
            params = [float(p) if isinstance(p, int) and not -(2**63) <= p < 2**63 else p for p in params]
        if self.inn is not None:
            if not re.fullmatch(r"[0-9]{10}(?:[0-9]{2})?", self.inn):
                raise DocIndexError("--inn expects 10 or 12 digits", 2)
            pattern = re.compile(r"(?<!\d)" + self.inn + r"(?!\d)")
            connection.create_function("matches_inn", 1, lambda text: bool(pattern.search(text)))
            clauses.append("EXISTS (SELECT 1 FROM chunks x WHERE x.file_id=f.id AND matches_inn(x.text))")
        if any(not re.fullmatch(r"[a-z][a-z0-9_]{0,63}=.+", term, re.S) for term in self.where):
            raise DocIndexError("--where expects field_name=value", 2)
        if any(not tag.strip() for tag in self.tag) or (self.category is not None and not self.category.strip()):
            raise DocIndexError("Tag and category must not be blank", 2)
        if self.tag or self.where or any(value is not None for value in (
            self.organization, self.number, self.date_from, self.date_to, self.amount_min, self.amount_max,
            self.currency, self.category,
        )):
            connection.create_function("matches_metadata", 3, self.matches_metadata)
            clauses.append("matches_metadata(f.metadata_json, f.source_hash, f.relative_path)")
        return "".join(" AND " + clause for clause in clauses), params


def semantic_ranked_rows(
    connection: sqlite3.Connection, query: str, config: dict[str, Any], limit: int,
    filter_sql: str = "", filter_params: Sequence[Any] = (),
) -> list[sqlite3.Row]:
    if not config["embeddings"]["enabled"]:
        return []
    model_id = str(config["embeddings"]["model"])
    fingerprint = embedding_fingerprint(config)
    available = connection.execute(
        "SELECT 1 FROM embeddings WHERE model_id=? AND embedding_fingerprint=? LIMIT 1",
        (model_id, fingerprint),
    ).fetchone()
    if not available:
        return []
    model = index_embeddings.load_embedding_model(config)
    query_vector = index_embeddings.encode_vectors(model, [query], config, query=True)[0]
    cursor = connection.execute(
        f"""SELECT c.id AS chunk_id, e.dimension, e.vector
           FROM embeddings e JOIN chunks c ON c.id=e.chunk_id
           JOIN files f ON f.id=c.file_id
           WHERE e.model_id=? AND e.embedding_fingerprint=? AND f.lifecycle_status='active'
             AND f.parse_status='success' {filter_sql}""",
        (model_id, fingerprint, *filter_params),
    )
    try:
        import numpy as np
    except ImportError:
        np = None
    best: list[tuple[float, int]] = []
    dimension = len(query_vector)
    vector_bytes = dimension * array("f").itemsize
    if np is not None:
        query_array = np.asarray(query_vector, dtype=np.float32)
    while rows := cursor.fetchmany(256):
        if any(row["dimension"] != dimension or len(row["vector"]) != vector_bytes for row in rows):
            raise DocIndexError("Invalid stored embedding dimension; recompute embeddings", 3)
        if np is not None:
            # One contiguous batch instead of a Python array and NumPy conversion per row.
            buffer = b"".join(row["vector"] for row in rows)
            matrix = np.frombuffer(buffer, dtype=np.float32).reshape(len(rows), dimension)
            scores = matrix @ query_array
        else:
            scores = [sum(a * b for a, b in zip(query_vector, memoryview(row["vector"]).cast("f"), strict=True))
                      for row in rows]
        for row, score in zip(rows, scores, strict=True):
            similarity = float(score)
            if not math.isfinite(similarity):
                raise DocIndexError("Invalid stored embedding values; recompute embeddings", 3)
            item = (similarity, -int(row["chunk_id"]))
            if len(best) < limit:
                heapq.heappush(best, item)
            elif item > best[0]:
                heapq.heapreplace(best, item)
    if not best:
        return []
    ids = [-item[1] for item in sorted(best, reverse=True)]
    placeholders = ",".join("?" for _ in ids)
    selected = connection.execute(
        f"""SELECT c.id AS chunk_id, c.file_id, c.section_title, c.text, c.source_locator_json,
                   f.relative_path, f.document_type, f.summary, f.parse_status, f.error_message, f.source_hash
            FROM chunks c JOIN files f ON f.id=c.file_id WHERE c.id IN ({placeholders})""",
        ids,
    ).fetchall()
    by_id = {int(row["chunk_id"]): row for row in selected}
    return [by_id[chunk_id] for chunk_id in ids if chunk_id in by_id]


def search_index(
    root: Path, query: str, limit: int, *, filters: SearchFilters | None = None,
    mode: str = "hybrid", exact: bool = False,
    expression: bool = False, field: str | None = None, offset: int | None = None,
    group_by_file: bool = False, hide_duplicates: bool = False, max_per_file: int | None = None,
    morphology: bool = False, fuzzy: bool = False, synonyms: Path | None = None,
    explain: bool = False,
    keyword_weight: float = 1.0, metadata_weight: float = 1.0, semantic_weight: float = 1.0,
    filename_weight: float = 0.4, title_weight: float = 0.6,
) -> dict[str, Any]:
    channel_weights = {"keyword": keyword_weight, "metadata": metadata_weight, "semantic": semantic_weight}
    for name, weight in (*channel_weights.items(), ("filename", filename_weight), ("title", title_weight)):
        if not isinstance(weight, (int, float)) or not 0.01 <= weight <= 100:
            raise DocIndexError(f"--{name}-weight must be a finite number between 0.01 and 100", 2)
    rrf_k = 60
    ranking = {
        "rrf_k": rrf_k,
        "channel_weights": channel_weights,
        "bm25_weights": {"text": 1.0, "filename": filename_weight, "section_title": title_weight},
    }
    if limit < 1:
        raise DocIndexError("search limit must be positive", 2)
    if exact and mode not in {"hybrid", "keyword"}:
        raise DocIndexError("--exact requires keyword or hybrid mode", 2)
    if offset is not None and not 0 <= offset < 500:
        raise DocIndexError("offset must be between 0 and 499", 2)
    if max_per_file is not None and (max_per_file < 1 or group_by_file):
        raise DocIndexError("Use either --group-by-file or a positive --max-per-file", 2)
    if field not in (None, "text", "filename", "section_title"):
        raise DocIndexError("Unknown search field", 2)
    expand = morphology or fuzzy or synonyms is not None
    if sum((exact, expression, expand)) > 1:
        raise DocIndexError("Choose exact, expression, or word expansion", 2)
    if exact or expression or field or expand:
        if mode not in {"hybrid", "keyword"}:
            raise DocIndexError("Field and advanced searches require keyword or hybrid mode", 2)
        mode = "keyword"
    match = fts_query(query) if mode in {"hybrid", "keyword"} else ""
    if expression:
        if __package__:
            from .search_expression import compile_expression
        else:
            from search_expression import compile_expression
        try:
            match = compile_expression(query)
        except ValueError as exc:
            raise DocIndexError(str(exc), 2) from exc
    if exact and match:
        match = '"' + query.replace('"', '""') + '"'
        field = field or "text"
    if not query.strip():
        payload = {"query": query, "mode": "none", "results": [], "warnings": []}
        if explain:
            payload.update(fts_match=match, ranking=ranking)
        return payload
    candidates: dict[int, dict[str, Any]] = {}
    warnings: list[str] = []
    channels_used: set[str] = set()
    # Keep a fixed ranking pool across explicit pages, including page zero.
    pool = 500 if offset is not None or group_by_file or hide_duplicates or max_per_file else None
    ranks: dict[int, dict[str, int]] = {}
    config = load_config(root)
    with contextlib.closing(connect_db(root, read_only=True)) as connection:
        connection.execute("BEGIN")
        filter_sql, filter_params = (filters or SearchFilters()).sql(connection)
        if expand:
            if __package__:
                from .search_expansion import expand_terms
            else:
                from search_expansion import expand_terms
            try:
                mapping = {}
                if synonyms is not None:
                    with synonyms.open("rb") as stream:
                        data = stream.read(1048577)
                    if len(data) > 1048576:
                        raise ValueError("Synonym file exceeds 1 MiB")
                    mapping = json.loads(data.decode("utf-8-sig"))
                    if not isinstance(mapping, dict):
                        raise ValueError("Expected a JSON object for synonyms")
                expanded = expand_terms(connection, query_terms(query), morphology=morphology,
                                        fuzzy=fuzzy, synonyms=mapping)
            except (OSError, ValueError, RecursionError) as exc:
                raise DocIndexError(str(exc), 2) from exc
            match = " OR ".join('"' + word.replace('"', '""') + '"' for word in expanded)
        if match and field:
            match = f"{field} : ({match})"
        if match:
            # Use a fresh delimiter: brackets, punctuation and control characters can be source text.
            marker = uuid.uuid4().hex
            rows = connection.execute(
                f"""
                SELECT c.id AS chunk_id, c.file_id, c.section_title, c.text, c.source_locator_json,
                       f.relative_path, f.document_type, f.summary, f.parse_status, f.error_message, f.source_hash,
                       highlight(chunks_fts, 0, ?, ?) AS highlighted,
                       highlight(chunks_fts, 1, '[', ']') != chunks_fts.filename AS matched_filename,
                       highlight(chunks_fts, 2, '[', ']') != chunks_fts.section_title AS matched_section_title,
                       bm25(chunks_fts, 1.0, ?, ?) AS rank
                FROM chunks_fts
                JOIN chunks c ON c.id = CAST(chunks_fts.chunk_id AS INTEGER)
                JOIN files f ON f.id = c.file_id
                WHERE chunks_fts MATCH ? AND f.lifecycle_status='active' {filter_sql}
                ORDER BY rank, c.id
                LIMIT ?
                """,
                (marker, marker, filename_weight, title_weight, match, *filter_params, pool or max(limit * 4, 20)),
            ).fetchall()
            for rank, row in enumerate(rows, start=1):
                if explain:
                    ranks[int(row["chunk_id"])] = {"keyword": rank}
                marked = row["highlighted"]
                start = marked.find(marker)
                end = marked.find(marker, start + len(marker)) - len(marker) if start >= 0 else -1
                span = [start, end] if end > start else None
                candidates[int(row["chunk_id"])] = result_from_row(
                    row, query, keyword_weight / (rrf_k + rank), "keyword", span=span
                )
                candidates[int(row["chunk_id"])]["matched_fields"] = [
                    *(["text"] if span else []),
                    *(name for name in ("filename", "section_title") if row["matched_" + name]),
                ]
            if rows:
                channels_used.add("keyword")

        terms = re.findall(r"[^\W_]+", query, flags=re.UNICODE)[:10]
        if terms and mode in {"hybrid", "metadata"}:
            conditions = " OR ".join(["instr(fold(f.relative_path), ?) OR instr(fold(f.summary), ?)"] * len(terms))
            params = [term.casefold() for term in terms for _ in range(2)]
            params.extend(filter_params)
            params.append(pool or max(limit * 2, 10))
            path_rows = connection.execute(
                f"""SELECT f.id AS file_id, f.relative_path, f.document_type, f.summary, f.parse_status, f.error_message, f.source_hash,
                           c.id AS chunk_id, c.section_title, c.text, c.source_locator_json
                    FROM files f LEFT JOIN chunks c ON c.file_id=f.id AND c.chunk_index=0
                    WHERE f.lifecycle_status='active' AND ({conditions}) {filter_sql}
                    ORDER BY f.relative_path LIMIT ?""",
                params,
            ).fetchall()
            for rank, row in enumerate(path_rows, start=1):
                key = int(row["chunk_id"]) if row["chunk_id"] is not None else -int(row["file_id"])
                if explain:
                    ranks.setdefault(key, {})["metadata"] = rank
                contribution = metadata_weight / (rrf_k + rank)
                if key in candidates:
                    candidates[key]["score"] += contribution
                    candidates[key]["channels"].append("metadata")
                else:
                    candidates[key] = result_from_row(row, query, contribution, "metadata")
                for name in ("relative_path", "summary"):
                    if any(term.casefold() in (row[name] or "").casefold() for term in terms):
                        candidates[key]["matched_fields"].append(name)
            if path_rows:
                channels_used.add("metadata")
        semantic_rows = []
        if mode in {"hybrid", "semantic"}:
            try:
                semantic_rows = semantic_ranked_rows(
                    connection, query, config, pool or max(limit * 4, 20), filter_sql, filter_params
                )
            except DocIndexError as exc:
                warnings.append(str(exc))
            if mode == "semantic" and not semantic_rows and not warnings:
                warnings.append("No matching vectors. Check filters and embedding status, then run embed if needed.")
        for rank, row in enumerate(semantic_rows, start=1):
            key = int(row["chunk_id"])
            if explain:
                ranks.setdefault(key, {})["semantic"] = rank
            contribution = semantic_weight / (rrf_k + rank)
            if key in candidates:
                candidates[key]["score"] += contribution
                candidates[key]["channels"].append("semantic")
                candidates[key]["matched_fields"].append("semantic")
            else:
                candidates[key] = result_from_row(row, query, contribution, "semantic")
        if semantic_rows:
            channels_used.add("semantic")
        ordered = sorted(candidates.values(), key=lambda item: (-item["score"], item["relative_path"]))
        counts: dict[int, int] = {}
        representatives: dict[str, int] = {}
        cap = 1 if group_by_file else max_per_file
        # Reserve each file's quota for citable chunks, keeping metadata-only files discoverable.
        content = {"text", "semantic"}
        remaining = Counter(r["file_id"] for r in ordered if content.intersection(r["matched_fields"])) if cap else None
        selected = []
        for item in ordered:
            file_id = item["file_id"]
            digest = item["source_hash"]
            if hide_duplicates and digest and representatives.setdefault(digest, file_id) != file_id:
                continue
            if cap:
                reserve = 0
                if content.intersection(item["matched_fields"]):
                    remaining[file_id] -= 1
                else:
                    reserve = remaining[file_id]
                if counts.get(file_id, 0) + reserve >= cap:
                    continue
            counts[file_id] = counts.get(file_id, 0) + 1
            if explain:
                item["channel_ranks"] = ranks[item["chunk_id"] or -file_id]
                item["channel_contributions"] = {
                    channel: channel_weights[channel] / (rrf_k + rank)
                    for channel, rank in item["channel_ranks"].items()
                }
            selected.append(item)
        start = offset or 0
        end = start + limit if offset is None else min(500, start + limit)
        results = selected[start:end]
        for item in results:
            if item["chunk_id"] is not None:
                item["chunk_revision"] = chunk_revision(connection, item["file_id"], item["chunk_id"])
    for item in results:
        item["score"] = round(item["score"], 8)
    for item in results:
        if not item["content_available"]:
            reason = item["error_message"] or "No text extracted"
            warnings.append(f"{item['relative_path']} ({item['parse_status']}): {reason}")
    mode = "hybrid" if len(channels_used) > 1 else (next(iter(channels_used)) if channels_used else "none")
    payload = {"query": query, "mode": mode, "results": results, "warnings": warnings}
    if offset is not None:
        payload["next_offset"] = end if end < min(500, len(selected)) else None
    if explain:
        payload["fts_match"] = match
        payload["ranking"] = ranking
    return payload
