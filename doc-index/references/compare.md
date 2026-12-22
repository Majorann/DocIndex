# Document comparison

Compare two active files by ID within the same index with
`compare(root, left_id, right_id, *, mode="lines", offset=0, limit=20, left_hash=None, right_hash=None)`.
The comparison uses a read-only index snapshot and verifies both source files against their
indexed revisions. Use the returned `left.source_hash` and `right.source_hash` on later pages
to detect revision changes. Each side also includes `file_id` and `relative_path`.

- `lines` compares the Markdown text in the matching parsed cache. It treats CRLF and CR as
  LF and ignores a single final line terminator. It groups a numbered or bulleted list item
  with immediately following nonblank indented continuation lines. Ranges include one-based,
  inclusive `line_start` and `line_end` in the cached text. A `source_locator` identifies those
  lines in plain text and Markdown sources. Other formats have a null source locator in
  this mode. If the matching parsed cache is missing or unreadable, the operation returns
  an error.
- `sections` compares consecutive chunks that share the same section title, in index
  order. The comparison uses the stored chunk text, including overlap, and joins chunks
  with blank lines. Ranges include one-based, inclusive `index_start` and `index_end`,
  chunk IDs, section titles, and source locators at both ends. For Markdown, structured
  chunking makes headings available as section boundaries.

The response contains `mode`, `offset`, `changes`, `total`, and `next_offset`.
Each adjacent run of unmatched units forms a single change with a `kind` of `added`,
`removed`, or `changed`. An addition has a null `left` range and a removal has a null
`right` range. Each range contains up to 360 characters of preview text and
`text_truncated` indicates whether more text exists. Section titles in ranges have a
120-character limit. A chunk locator exceeding 512 JSON characters is returned as null.

Offsets count changes from zero. The page size is 1–50, with a 44,000-character JSON
budget for the list of changes. The total counts all changes and a null `next_offset`
marks the last page. An offset beyond the final change returns an empty page.

Each document may contain up to 4 MiB of cached text and 20,000 lines in line mode, or
4 MiB of stored chunk text and 20,000 chunks in section mode. The comparison skips
identical prefixes and suffixes and can report fully disjoint regions as one replacement.
Otherwise the remaining alignment can use up to 2,000,000 cells. Exceeding any limit
returns an argument error.
