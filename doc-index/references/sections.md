# Document sections

The outline groups successive indexed chunks with the same `section_title` in document order. A title that reappears after a different title begins a new section. Untitled chunks follow the same rule and have an empty title.

A section uses its first chunk's `chunk_id` as its identifier in that index snapshot. The section reader also accepts any chunk ID in the same section, including a chunk returned by search. Use the returned `source_hash` with subsequent requests and refresh the outline after reindexing.

Both operations open the index read-only, require an active document with readable indexed content, and verify the source file against the index.

| Python operation | Pagination | Response |
|---|---|---|
| `outline(root, file_id, *, source_hash=None, offset=0, limit=20)` | Zero-based section offset. Limit 1–50. | `sections`, `offset`, `total`, `next_offset` |
| `section(root, file_id, chunk_id, *, source_hash=None, offset=0, limit=4000)` | Zero-based character offset. Limit 1–16,000. | Section fields, `text`, `offset`, `next_offset`, `locators` |

For a search hit, pass both `--source-hash` and `--chunk-revision` to `section`. In the response, `chunk_revision` belongs to `anchor_chunk_id` (the requested chunk). The section's first chunk can have a different ID. Keep the original anchor when paging.

Both responses include `file_id`, `relative_path` and `source_hash`. Section fields are `chunk_id`, `section_title`, `chunk_count`, `source_locator` for the first chunk and `end_source_locator` for the last chunk. The character page lists a `chunk_id` and `source_locator` for each chunk contributing text to the page. A null `next_offset` marks the last page.

Section text joins stored chunks with two newline characters. It preserves any overlap introduced when indexing. Offsets and limits count Unicode characters, including the separators. An offset at the end returns empty text. An offset past the end is an argument error.
