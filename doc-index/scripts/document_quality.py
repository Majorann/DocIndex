"""Read-only diagnostics for indexed text and individual source PDF pages."""
from __future__ import annotations

import contextlib
import json
from pathlib import Path

if __package__:
    from . import doc_index as core
    from .text_quality import analyze_text
else:
    import doc_index as core
    from text_quality import analyze_text


SAMPLE = 32768


def _identity(row):
    return {name: row[name] for name in ("file_id", "relative_path", "source_hash", "parse_status")}


def _file_report(db, row):
    item = _identity(row)
    if row["parse_status"] not in ("success", "empty"):
        return {**item, "score": None, "language": "unknown", "issues": ["parse_" + row["parse_status"]]}
    parts = []
    remaining = SAMPLE
    pages = set()
    pdf = row["extension"] == ".pdf" and row["page_count"]
    # Read the page map separately so oversized texts need not be materialized.
    if pdf:
        for loc, in db.execute("SELECT source_locator_json FROM chunks WHERE file_id=?", (row["file_id"],)):
            locator = json.loads(loc)
            if locator.get("kind") == "pdf_page":
                pages.add(locator["page"])
    for text, in db.execute("SELECT substr(text,1,?) FROM chunks WHERE file_id=? ORDER BY chunk_index",
                            (SAMPLE + 1, row["file_id"])):
        if parts:
            remaining -= 1
        parts.append(text[:max(0, remaining)])
        remaining -= len(text)
        if remaining < 0:
            break
    item.update(analyze_text("\n".join(parts)[:SAMPLE]), sampled=remaining < 0)
    if pdf:
        item.update(page_count=row["page_count"], pages_with_text=len(pages))
        if len(pages) < row["page_count"]:
            item["issues"].append("missing_page_text")
    if row["full_text_status"] == "failed":
        item["issues"].append("cache_failed")
    return item


def _page_reports(db, row, offset, limit):
    if row["extension"] != ".pdf" or not row["page_count"] or row["parse_status"] != "success":
        raise core.DocIndexError("Page diagnostics require an indexed PDF with a known page count", 2)
    end = min(row["page_count"], offset + limit)
    samples = {}
    for chunk in db.execute(
        """SELECT id, source_locator_json, substr(text,1,?) AS body FROM chunks
           WHERE file_id=? AND json_extract(source_locator_json,'$.kind')='pdf_page'
           AND json_extract(source_locator_json,'$.page') BETWEEN ? AND ? ORDER BY chunk_index""",
        (SAMPLE + 1, row["file_id"], offset + 1, end),
    ):
        locator = json.loads(chunk["source_locator_json"])
        sample = samples.setdefault(locator["page"], {"chunk_id": chunk["id"], "body": "",
                                                       "method": locator.get("method", "unknown")})
        if len(sample["body"]) <= SAMPLE:
            prefix = "\n" if sample["body"] else ""
            sample["body"] = (sample["body"] + prefix + chunk["body"])[:SAMPLE + 1]
    for page in range(offset + 1, end + 1):
        sample = samples.get(page)
        if sample is None:
            yield {**_identity(row), "page": page, "score": None, "language": "unknown",
                   "issues": ["missing_page_text"], "method": "unknown"}
        else:
            body = sample.pop("body")
            yield {**_identity(row), "page": page, **sample, **analyze_text(body[:SAMPLE]),
                   "sampled": len(body) > SAMPLE}


def quality(root: Path, filters, *, file_id=None, pages=False, issues_only=False, offset=0, limit=20):
    if not 1 <= limit <= 50 or not 0 <= offset < 2**31 or (pages and not file_id):
        raise core.DocIndexError("Expected limit 1..50, nonnegative offset and --file-id for --pages", 2)
    with contextlib.closing(core.connect_db(root, read_only=True)) as db:
        db.execute("BEGIN")
        where, params = filters.sql(db)
        if file_id is not None:
            where += " AND f.id=?"
            params.append(file_id)
        rows = db.execute(
            f"""SELECT f.id AS file_id, f.relative_path, f.extension, f.source_hash, f.parse_status,
                       f.page_count, f.full_text_status FROM files f
                WHERE f.lifecycle_status='active' {where} ORDER BY f.id LIMIT ? OFFSET ?""",
            (*params, limit + 1, 0 if pages else offset),
        ).fetchall()
        if pages:
            if not rows:
                raise core.DocIndexError("No matching active PDF", 4)
            reports = list(_page_reports(db, rows[0], offset, limit))
            more = offset + limit < rows[0]["page_count"]
        else:
            reports = [_file_report(db, row) for row in rows[:limit]]
            more = len(rows) > limit
    flagged = [item for item in reports if item["issues"]]
    return {"scope": "pages" if pages else "files", "checked": len(reports), "flagged": len(flagged),
            "results": flagged if issues_only else reports, "offset": offset,
            "next_offset": offset + limit if more else None}


def review_pdf(root: Path, file_id: int, page: int, *, source_hash=None, ocr=False):
    config = core.load_config(root)
    if not 1 <= page <= config["max_pdf_pages"]:
        raise core.DocIndexError("Page must be positive and within max_pdf_pages", 2)
    with contextlib.closing(core.connect_db(root, read_only=True)) as db:
        row = db.execute(
            """SELECT id AS file_id, relative_path, parse_status, source_hash, pipeline_fingerprint
               FROM files WHERE id=? AND lifecycle_status='active' AND extension='.pdf'""", (file_id,)
        ).fetchone()
    if row is None:
        raise core.DocIndexError("No active PDF with this file ID", 4)
    if source_hash is not None and row["source_hash"] != source_hash:
        raise core.DocIndexError("The indexed revision changed. Search again.", 3)
    source, _ = core.checked_source(root, row, config)
    try:
        result = core.worker_request(source, ".pdf", config, review={"page": page, "ocr": ocr})
    except core.ParserError as exc:
        raise core.DocIndexError(str(exc), 3) from exc
    core.checked_source(root, row, config)
    return {**_identity(row), **result["review"]}
