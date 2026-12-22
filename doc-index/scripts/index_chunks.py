from __future__ import annotations

import re
from typing import Any, Iterator

if __package__:
    from .index_config import EXTRA_TYPES, Chunk, ParsedBlock, ParsedDocument
else:
    from index_config import EXTRA_TYPES, Chunk, ParsedBlock, ParsedDocument


def split_text(text: str, target_chars: int, overlap_chars: int) -> Iterator[tuple[int, str]]:
    normalized = text.strip()
    if not normalized:
        return
    base = len(text) - len(text.lstrip())
    start = 0
    length = len(normalized)
    while start < length:
        end = min(start + target_chars, length)
        if end < length:
            candidates = [normalized.rfind("\n\n", start, end), normalized.rfind("\n", start, end), normalized.rfind(" ", start, end)]
            boundary = max(candidates)
            if boundary > start + target_chars // 2:
                end = boundary
        piece = normalized[start:end].strip()
        if piece:
            yield base + normalized.index(piece, start, end), piece
        if end >= length:
            break
        next_start = max(end - overlap_chars, start + 1)
        whitespace = normalized.find(" ", next_start, min(end + 1, length))
        start = whitespace + 1 if whitespace != -1 else next_start


def markdown_sections(block: ParsedBlock) -> Iterator[ParsedBlock]:
    """Keep ATX headings and their parent titles, ignoring fenced code."""
    titles: list[tuple[int, str]] = []
    title = block.title
    start = 0
    first_line = block.locator.get("line_start", 1)
    section_line = first_line
    fence = ""
    for line, match in enumerate(re.finditer(r"(?m)^[^\n]*", block.text), first_line):
        value = match.group().rstrip()
        marker = re.match(r" {0,3}(`{3,}|~{3,})", value)
        if fence:
            if marker and marker[1].startswith(fence) and marker.end() == len(value):
                fence = ""
            continue
        if marker:
            fence = marker[1]
            continue
        heading = re.match(r" {0,3}(#{1,6})[ \t]+(.+)", value)
        if not heading:
            continue
        if match.start() > start:
            yield ParsedBlock(title, block.text[start:match.start()], {**block.locator, "line_start": section_line})
        level = len(heading[1])
        while titles and titles[-1][0] >= level:
            titles.pop()
        titles.append((level, re.sub(r"[ \t]+#+$", "", heading[2][:256])))
        title = " / ".join(name for _, name in titles)
        start, section_line = match.start(), line
    yield ParsedBlock(title, block.text[start:], {**block.locator, "line_start": section_line})


def structured_pieces(text: str, target: int, overlap: int) -> Iterator[tuple[int, str]]:
    if __package__:
        from .structured_chunks import split_ranges
    else:
        from structured_chunks import split_ranges
    for start, end in split_ranges(text, target, overlap):
        piece = text[start:end]
        if piece.strip():
            yield start, piece


def make_chunks(document: ParsedDocument, config: dict[str, Any], *, extension: str = "") -> list[Chunk]:
    target = max(200, int(config["chunk_tokens"])) * 4
    overlap = max(0, min(int(config["chunk_overlap_tokens"]) * 4, target // 3))
    chunks: list[Chunk] = []
    structured = config.get("chunk_strategy") == "structured"
    split = structured_pieces if structured else split_text
    blocks = document.blocks
    if structured and extension == ".md":
        blocks = (section for source in document.blocks for section in markdown_sections(source))
    for block in blocks:
        previous_start = 0
        line = block.locator.get("line_start", 1)
        for start, piece in split(block.text, target, overlap):
            locator = block.locator
            if locator["kind"] == "text_lines":
                line += block.text.count("\n", previous_start, start)
                previous_start = start
                end_line = line + piece.count("\n") - int(piece.endswith("\n"))
                locator = {**locator, "line_start": line, "line_end": end_line}
            chunks.append(
                Chunk(
                    index=len(chunks),
                    section_title=block.title,
                    text=piece,
                    token_count=(len(piece.encode("utf-8")) + 3) // 4,
                    locator=locator,
                )
            )
    return chunks


def summarize(markdown: str, limit: int = 500) -> str:
    text = re.sub(r"<!--.*?-->", " ", markdown, flags=re.DOTALL)
    text = re.sub(r"[#|`*_>]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    boundary = text.rfind(" ", 0, limit)
    return text[: boundary if boundary > limit // 2 else limit].rstrip() + "…"


def document_type(extension: str) -> str:
    if extension in EXTRA_TYPES:
        return EXTRA_TYPES[extension]
    return {
        ".pdf": "pdf",
        ".docx": "word_document",
        ".xlsx": "workbook",
        ".xls": "legacy_workbook",
        ".csv": "tabular_text",
        ".txt": "plain_text",
        ".md": "markdown",
    }.get(extension, extension.lstrip("."))
