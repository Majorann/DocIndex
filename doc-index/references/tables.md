# Indexed tables

```sh
doc-index tables 7 --json
doc-index tables 7 --table-id 1 --column 2 --contains London --json
doc-index tables 7 --table-id 1 --csv
```

CSV streams the header and every matching row to standard output. Omit limit and offset. Formula-like values starting with =, +, - or @ after whitespace are prefixed with an apostrophe, except ordinary signed decimal numbers. Use JSON for the unprefixed indexed values.

Newly parsed spreadsheets can include up to 64 contiguous runs of nonempty row positions. More fragmented sheets omit physical row locators. The sheet locator can also include `merged_ranges`. A merged value stays in its anchor cell. Other cells remain blank. Merge metadata is bounded to 64 ranges and a 16 MiB worksheet XML scan for XLSX. The flag `merged_ranges_incomplete` indicates that the available metadata is incomplete. Older indexes may have neither field.

`tables(root, file_id, *, source_hash=None, table_id=None, offset=0, limit=20, column=None, contains=None)` reads tables from revision-matched indexed Markdown. It verifies the active source revision and opens the index read-only. Missing cached Markdown is reported as an error. This operation never reparses a source file or rebuilds the cache.

Without `table_id`, the result lists `tables` in document order. Each entry has a one-based `table_id`, `column_count`, `row_count` excluding the header, and `source_locator`. With `table_id`, the result includes those fields, `headers`, `rows` as arrays of cell strings, and `row_locators` where row-level addresses are available. For successive calls, pass the returned `source_hash`.

Both results include `file_id`, `relative_path`, `source_hash`, `offset`, `total`, and `next_offset`. Offset is zero-based, limit is 1–100, and a null next offset marks the last page. A row page can stop early at its response budget. To filter rows, pass both a one-based `column` and `contains` of 1–1,024 characters. Filtering uses case-insensitive substring matching on that column. Pagination and `total` count matching data rows. `row_count` still reports all data rows in the selected table.

- CSV produces one table with the first record as the header. Each row locator identifies its original CSV record number, including the header in the numbering.
- XLSX and XLS produce one table per nonempty sheet. The first nonempty row supplies the headers, and the locator carries the sheet and indexed range when available. When the index stores physical row positions, `header_locator` and `row_locators` include worksheet row numbers and cell ranges. Older indexes and sheets without stored row positions provide the sheet locator only.
- Markdown recognizes top-level pipe tables with a header divider, outside fenced and indented code blocks. Locators use inclusive Markdown line numbers. Missing cells are padded and surplus cells on a data row are omitted according to the header width. Cell strings retain inline Markdown markup, with escaped pipes decoded.
- PDF recognizes pipe tables in cached Markdown after `<!-- source_page: N -->` markers. A table at the end of one page continues into the next numbered page when only blank lines surround the page marker and the next table repeats the same headers. The repeated header is omitted. Each data row retains its page number and cached Markdown line. The table locator includes the first and last pages by `page` and `page_end`. PDF text without explicit table syntax and page markers yields no tables.

Results reflect the source parser's rendering, including its normalization of multiline cells and workbook values. Table scans use the configured indexed-text size limit and accept up to 16,384 columns. Headers or rows that cannot fit in a response page produce an error.
