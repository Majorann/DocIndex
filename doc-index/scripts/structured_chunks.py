"""Choose boundaries in a text block while retaining its original offsets."""

import re
from array import array
from bisect import bisect_left, bisect_right
from collections.abc import Iterator


_HEADING = re.compile(r" {0,3}#{1,6}(?:[ \t]|$)")
_LIST_ITEM = re.compile(r"[ \t]*(?:[-+*]|\d+[.)])[ \t]+")
_SENTENCE = re.compile(r"""(?<![.!?…])[.!?…]+["'”’»)\]]*(?:[ \t]+|$)""")
_SPACE = re.compile(r"[ \t]+")


def split_ranges(text: str, target: int, overlap: int) -> Iterator[tuple[int, int]]:
    """Yield half-open character ranges in the original text."""
    if target <= 0 or not 0 <= overlap < target:
        raise ValueError("Expected target > 0 and 0 <= overlap < target")

    if len(text) <= target:
        if text:
            yield 0, len(text)
        return
    # Packed character positions avoid a Python object per word in large files.
    code = "I" if len(text) <= 0xffffffff else "Q"
    paragraphs, items, sentences, lines, spaces, row_starts, row_ends = (array(code) for _ in range(7))
    for line in re.finditer(r"[^\r\n]*(?:\r\n?|\n|\Z)", text):
        offset, end = line.span()
        if offset == end:
            break
        body = line.group().rstrip("\r\n")
        stripped = body.strip()
        if not stripped:
            paragraphs.append(end)
        elif _HEADING.match(body):
            paragraphs.append(offset)
        elif _LIST_ITEM.match(body):
            items.append(offset)

        # Rendered Markdown tables use edge pipes. Also recognize tabular text.
        if (stripped.startswith("|") and stripped.count("|") >= 2) or "\t" in stripped:
            row_starts.append(offset)
            row_ends.append(end)
        else:
            sentences.extend(offset + match.end() for match in _SENTENCE.finditer(body))
            spaces.extend(offset + match.end() for match in _SPACE.finditer(body))
        lines.append(end)

    groups = (paragraphs, items, sentences, lines, spaces)
    start = previous_end = 0
    while start < len(text):
        ideal = start + target
        if ideal >= len(text):
            yield start, len(text)
            break
        minimum = max(start + target * 3 // 4, previous_end + 1)
        end = ideal
        for boundaries in groups:
            index = bisect_right(boundaries, ideal) - 1
            if index >= 0 and boundaries[index] >= minimum:
                end = boundaries[index]
                break

        row = bisect_left(row_starts, end) - 1
        if row >= 0 and row_starts[row] < end < row_ends[row]:
            end = row_ends[row]
        if text[end - 1:end + 1] == "\r\n":
            end += 1
        yield start, end
        if end == len(text):
            break

        previous_end = end
        next_start = max(start + 1, end - overlap)
        row = bisect_left(row_starts, next_start) - 1
        if row >= 0 and row_starts[row] < next_start < row_ends[row]:
            next_start = row_ends[row]
        if text[next_start - 1:next_start + 1] == "\r\n":
            next_start += 1
        # Prefer a complete unit within the available overlap.
        for boundaries in groups:
            index = bisect_left(boundaries, next_start)
            if index < len(boundaries) and boundaries[index] < end:
                next_start = boundaries[index]
                break
        start = next_start
