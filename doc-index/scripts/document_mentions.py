"""Identify documents and their numbered references from indexed evidence."""
from __future__ import annotations

import json
import re
import unicodedata
from pathlib import PurePath

if __package__:
    from . import doc_index as core, entity_extraction
else:
    import doc_index as core
    import entity_extraction


_KINDS = {
    # OCR may mix scripts in a numbered heading. Keep the original quote and
    # identifier intact and require a number marker for the confusable form.
    "contract": (r"(?:договор|контракт)(?:ами|ах|ов|ом|ам|а|у|е|ы)?|contracts?|agreements?|"
                 r"[кk][оo][нh][тt][рp][аa][кk][тt](?=[ \t]*(?:№|#|No?\.?)[ \t]*[0-9])"),
    "addendum": r"(?:дополнительн(?:ое|ого|ому|ым|ом|ые|ых)|доп\.?)[ \t]*соглашени[еяюий]|допсоглашени[еяюий]|addend(?:um|a)",
    "specification": r"спецификаци(?:я|и|ю|ей|й|ями|ях)|specifications?",
    "appendix": r"приложени(?:е|я|ю|ем|и|й|ях|ями)|appendix|appendices|annex(?:es)?",
    "invoice": r"сч[её]т(?:ами|ов|ом|ам|а|у|е|ы)?(?:[- ]фактур(?:а|ы|е|у|ой)?)?|invoices?",
    "act": r"акт(?:ами|ах|ов|ом|ам|а|у|е|ы)?|acts?",
    "payment": r"плат[её]жн(?:ое|ого|ому|ым|ом|ые|ых)[ \t]+поручени[еяюий]|payment[ \t]+orders?",
}
_DESCRIPTORS = (
    r"поставки|аренды|подряда|оказания услуг|купли-продажи|на оплату|"
    r"выполненных работ|оказанных услуг|при[её]ма[- ]передачи|сверки"
)
_LABEL = rf"(?<!\w)(?:{'|'.join(f'(?P<{kind}>{pattern})' for kind, pattern in _KINDS.items())})(?!\w)"
_NUMBER = r"[\w]{1,48}(?:[./\-–—‑][\w]{1,48}){0,6}(?![\w/\-–—‑])"
_MARK = r"(?:№|#|N(?:o\.?|(?=\d)|\b)|номер\b)"
_TYPED = re.compile(
    rf"{_LABEL}(?:[ \t]+(?:{_DESCRIPTORS}))?[ \t]*(?:\r?\n[ \t]*)?"
    rf"{_MARK}[ \t]*(?:\r?\n[ \t]*)?(?P<number>{_NUMBER})",
    re.IGNORECASE,
)
_TITLE = re.compile(
    rf"^[ \t]*{_LABEL}(?:[ \t]+(?:{_DESCRIPTORS}))?"
    rf"(?:[ \t]*{_MARK}[ \t]*(?P<marked>{_NUMBER})|"
    rf"[ \t]+(?P<bare>(?=[^\s]*[0-9]){_NUMBER}))?",
    re.IGNORECASE,
)
# Other documents can have a numbered heading even when their type is unknown.
_OTHER_TITLE = re.compile(rf"^[ \t]*[\w -]{{1,80}}?[ \t]+{_MARK}[ \t]*(?P<number>{_NUMBER})", re.I)
_AFTER_NUMBER = re.compile(r"^[ \t,]*(?:от|dated)[ \t]+", re.I)
_DASHES = str.maketrans("–—‑", "---")
_MAX_CHUNKS = 1000
_MAX_REFERENCES = 500
_MAX_FIELD_VALUES = 500
_HAS_MARK = re.compile(_MARK, re.I)


def _reference_date(trailing):
    prefix = _AFTER_NUMBER.match(trailing)
    if prefix:
        for date in entity_extraction.extract(trailing[prefix.end():prefix.end() + 64], fields={"dates"}):
            if date["start"] == 0:
                return date["value"], prefix.end() + date["end"]
    return None, 0


def _kind(match):
    return next(kind for kind in _KINDS if match[kind] is not None)


def _number(value):
    return unicodedata.normalize("NFKC", value).translate(_DASHES)


def _heading(text):
    text = re.sub(r"^\s*#{1,6}\s+", "", text)
    match = _TITLE.match(text)
    if match is None:
        return "other", None, None
    number = match["marked"] or match["bare"]
    trailing = text[match.end():]
    date_prefix = _AFTER_NUMBER.match(trailing)
    # A date following a related document number belongs to that document.
    date_text = trailing[date_prefix.end():] if date_prefix else trailing.lstrip()
    date = next(
        (item["value"] for item in entity_extraction.extract(date_text[:100], fields={"dates"})
         if item["field"] == "dates" and item["start"] == 0),
        None,
    )
    embedded_date = core.entity_date(number) if number and not match["marked"] else None
    if embedded_date:
        date, number = embedded_date.isoformat(), None
    return _kind(match), _number(number) if number else None, date


def _fields(row):
    data = json.loads(row["metadata_json"])
    view = core.effective_metadata(data, row["source_hash"], row["relative_path"])
    return {
        name: list(dict.fromkeys(str(item["value"]) for item in values))
        for name, values in view["fields"].items() if values
    }, view


def inspect_document(db, row, *, max_chars=100_000, capture_mentions=False, pdf_pages=None):
    """Return bounded document identity, references and effective field values."""
    fields, view = _fields(row)
    filename = PurePath(row["filename"]).stem
    filename_kind, filename_number, filename_date = _heading(filename)
    if filename_kind == "other":
        filename_kind, filename_number, filename_date = _heading(filename.replace("_", " "))
    kind, number, date = "other", None, None
    references = {}
    mentions, heading = {}, None
    seen_pages = set()
    extracted = set()
    remaining = max_chars
    truncated = view["truncated"]
    for index, chunk in enumerate(db.execute(
        """SELECT id, substr(text, 1, ?) AS text,
                  CASE WHEN ? THEN json_extract(source_locator_json, '$.page') END AS pdf_page FROM chunks
           WHERE file_id=? ORDER BY chunk_index LIMIT ?""",
        (max_chars + 1, bool(pdf_pages), row["id"], _MAX_CHUNKS + 1),
    )):
        if index == _MAX_CHUNKS or not remaining:
            truncated = True
            break
        text = chunk["text"]
        if pdf_pages and chunk["pdf_page"] and text.strip():
            seen_pages.add(chunk["pdf_page"])
        if len(text) > remaining:
            truncated = True
            # Avoid extracting a partial identifier at the end of the prefix.
            if text[remaining - 1].isalnum() and text[remaining] not in " \t\r\n,;:()":
                text = re.sub(r"[\w./\-–—‑]+$", "", text[:remaining])
                remaining = len(text)
            text = text[:remaining]
        remaining -= len(text)
        if index == 0:
            lines = text[:4096].splitlines()[:13]
            for position, line in enumerate(lines[:12]):
                next_line = lines[position + 1] if position + 1 < len(lines) else ""
                kind, number, date = _heading(line)
                if kind != "other":
                    heading = {"chunk_id": chunk["id"], "quote": line[:512]}
                    if not number and (line.rstrip().endswith("№") or next_line.lstrip().startswith("№")):
                        kind, number, date = _heading(line + " " + next_line.lstrip())
                    break
            if kind == "other":
                kind, number, date = filename_kind, filename_number, filename_date
            elif kind == filename_kind:
                number = number or filename_number
                date = date or filename_date
        if len(extracted) == _MAX_FIELD_VALUES:
            truncated = True
        else:
            for item in entity_extraction.extract(text, fields=entity_extraction.PARTY_FIELDS):
                name, value = item["field"], item["value"]
                if capture_mentions:
                    mentions.setdefault((name, value), {"chunk_id": chunk["id"], "quote": item["raw"]})
                if name in view["fields"] or (name, value) in extracted:
                    continue
                if len(extracted) == _MAX_FIELD_VALUES:
                    truncated = True
                    break
                extracted.add((name, value))
                fields.setdefault(name, []).append(value)
        if not _HAS_MARK.search(text):
            continue
        for match in _TYPED.finditer(text):
            ref_kind, ref_number = _kind(match), _number(match["number"])
            if capture_mentions and ref_kind == "contract":
                mentions.setdefault(("contract_numbers", ref_number),
                                    {"chunk_id": chunk["id"], "quote": match[0][:512]})
            if number and (ref_kind, ref_number.casefold()) == (kind, number.casefold()):
                continue
            ref_date, extra = _reference_date(text[match.end():match.end() + 96])
            key = (ref_kind, ref_number.casefold(), ref_date)
            if key in references:
                continue
            if len(references) == _MAX_REFERENCES:
                truncated = True
                break
            quote = text[match.start():match.end() + extra]
            references[key] = {"kind": ref_kind, "number": ref_number,
                               "chunk_id": chunk["id"], "quote": quote[:512]}
            if ref_date:
                references[key]["date"] = ref_date
            if len(quote) > 512:
                references[key]["quote_truncated"] = True
    if remaining == max_chars:
        kind, number, date = filename_kind, filename_number, filename_date
    if kind == "other" and (match := _OTHER_TITLE.match(filename)):
        number = _number(match["number"])
    if date is None and "dates" in view["manual_fields"] and len(fields.get("dates", [])) == 1:
        manual_date = core.entity_date(fields["dates"][0])
        date = manual_date.isoformat() if manual_date else None
    return {"heading": heading, "partial_pdf": bool(pdf_pages and len(seen_pages) < pdf_pages),
            **({"mentions": mentions} if capture_mentions else {}),
            "kind": kind, "numbers": [number] if number else [], "references": list(references.values()),
            "fields": fields, "date": date, "truncated": truncated,
            "scanned_chars": max_chars - remaining}
