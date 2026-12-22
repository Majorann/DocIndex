# Chunking

Use `doc-index --root ./documents init --chunk-strategy structured` for a new index. Repeating init with a different strategy is rejected. Before switching an existing index, plan for a full update, refreshed chunk IDs, renewed metadata enrichment and new embeddings. Keep classic to avoid this reprocessing.

In structured mode, Markdown headings with one to six leading hashes begin separate sections. Nested headings retain their parent titles, such as `Archive / Library / Fees`. The heading line is part of the text. Headings inside backtick and tilde fences are ignored. This is a line-based heuristic with a 256-character title limit per heading. Other formats retain the parser's block titles.

`chunk_strategy` in `.doc-index/config.json` selects the chunking strategy. The default `classic` uses the existing splitter. Set `chunk_strategy` to `structured` to prefer boundaries in the parsed text. Changing the strategy changes the pipeline fingerprint, so the next update can regenerate affected chunks.

The structured splitter uses the same character budget and overlap estimate derived from `chunk_tokens` and `chunk_overlap_tokens`. It selects the latest boundary between three quarters of the target length and the target, in this order.

1. Blank lines and Markdown ATX headings
2. Markdown list items
3. Sentence endings marked with punctuation
4. Line endings
5. Spaces and tabs

When that window has no suitable boundary, the splitter cuts at the target. An oversized table row can extend a chunk past the target. The splitter keeps Markdown rows with edge pipes and tab-delimited rows intact, and keeps CRLF pairs together. It can shorten the requested overlap to start at a structural boundary or after a protected row.

`split_ranges(text, target, overlap)` yields half-open Unicode character ranges in the input block. Slicing the original block with each range preserves spaces and line endings, and the ranges cover the entire block. The splitter uses punctuation and Markdown markers as heuristics, so a sentence boundary can also be found at an abbreviation.
