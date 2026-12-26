# CLI contract

Single-archive commands normally discover `.doc-index/config.json` in the current directory or its ancestors. Use an explicit `--root` for restore and single-archive MCP. Collection commands use `--catalog` instead. Place the root or catalog before the command.

## Version and diagnostics

`--version` prints the application version. CLI `--json`, JSON exports, watch JSON events and MCP responses include integer `contract_version` 1. This is separate from the SQLite schema and the revision token `version` in enrichment payloads. Consumers should accept additional fields. Tabular and JSONL exports retain their record layout.

With `--json`, CLI exceptions produce a diagnostic on stderr such as `{"contract_version":1,"error":{"code":"invalid_argument","exit_code":2,"message":"..."}}`. Successful reports and diagnostic results go to stdout. Check exit status even when a report is present. A failed integrity check or blocked upgrade returns 3. Interruption returns 130.

## Commands

```text
doc_index.py --catalog PATH collections add NAME ROOT [--json]
doc_index.py --catalog PATH collections list [--json]
doc_index.py --catalog PATH collections enable|disable NAME [--json]
doc_index.py --catalog PATH search QUERY [--collection NAME]... [search options] [--json]
doc_index.py --catalog PATH mcp --collection NAME [--collection NAME]...
doc_index.py --root ROOT check [--json]
doc_index.py --root ROOT backup NEW_DIRECTORY [--json]
doc_index.py --root ROOT restore SNAPSHOT [--apply] [--json]
doc_index.py --root ROOT upgrade [--apply] [--json]
doc_index.py --root ROOT repair FILE_ID [--apply] [--json]
doc_index.py [--root <root>] doctor [--json]
doc_index.py --root <root> duplicates [--similar [--threshold N]] [--offset N] [--limit N] [--json]
doc_index.py --root <root> related <file_id> [--threshold N] [--offset N] [--limit N] [--json]
doc_index.py --root <root> related [--inn INN] [--organization NAME] [--offset N] [--limit N] [--json]
doc_index.py --root <root> map [--folder PATH] [--offset N] [--limit N] [--json]
doc_index.py --root <root> graph <file_id> [--depth 1..5] [--include-rejected] [--offset N] [--limit N] [--json]
doc_index.py --root <root> relations <file_id> [--include-rejected] [--offset N] [--limit N] [--json]
doc_index.py --root <root> timeline <file_id> [--offset N] [--limit N] [--json]
doc_index.py --root <root> missing <file_id> [--strict] [--require KIND[:COUNT]]... [--offset N] [--limit N] [--json]
doc_index.py --root <root> relation LEFT_ID RIGHT_ID confirmed|rejected|reset --left-hash HASH --right-hash HASH [--note TEXT] [--json]
doc_index.py --root <root> versions <file_id> [--threshold N] [--offset N] [--limit N] [--json]
doc_index.py --root <root> compare <left_id> <right_id> [--mode lines|sections|fields] [--left-hash HASH] [--right-hash HASH] [--offset N] [--limit N] [--json]
doc_index.py --root <root> impact <left_id> <right_id> [--before TEXT --after TEXT] [--depth 1|2] [--left-hash HASH] [--right-hash HASH] [--change-offset N] [--offset N] [--limit N] [--json]
doc_index.py --root <root> errors [--kind parse|cache|scan] [--ext pdf] [--limit N] [--offset N] [--json]
doc_index.py --root <root> quality [filters] [--file-id ID] [--pages] [--issues-only] [--offset N] [--limit N] [--json]
doc_index.py --root <root> pdf-review <file_id> <page> [--ocr] [--source-hash HASH] [--json]
doc_index.py --root <root> tables <file_id> [--table-id N] [--column N --contains TEXT] [--source-hash HASH] [--offset N] [--limit N] [--json|--csv]
doc_index.py --root <root> init [--chunk-strategy classic|structured] [--strict] [--json]
doc_index.py --root <root> watch [--interval SECONDS] [--settle SECONDS] [--embed-limit N] [--once] [--strict] [--json]
doc_index.py --root <root> scans [--since YYYY-MM-DD] [--before ID] [--limit N] [--json]
doc_index.py --root <root> update [--add-format EXT] [--verify] [--extract] [--strict] [--json]
doc_index.py --root <root> extract <file_id> [--save] [--source-hash HASH] [--json]
doc_index.py --root <root> annotate <file_id> --source-hash HASH --input <json|-> [--json]
doc_index.py --root <root> verify [--strict] [--json]
doc_index.py --root <root> status [--json]
doc_index.py --root <root> cache-prune [--apply] [--json]
doc_index.py --root <root> search <query> [filters] [--limit N] [--json]
doc_index.py --root <root> list [filters] [--sort name|size|modified|pages] [--desc] [--limit N] [--offset N] [--json]
doc_index.py --root <root> stats [filters] [--group-by extension|document_type|parse_status|enrichment_status|embedding_status|year|category|folder] [--overview] [--limit N] [--offset N] [--json]
doc_index.py --root <root> registry [filters] [--fields NAME,...] [--group-by NAME] [--sum NAME] [--missing NAME] [--conflict NAME] [--offset N] [--limit N|--all|--totals-only] [--json]
doc_index.py --root <root> queries [--json]
doc_index.py --root <root> query NAME [--offset N] [--json]
doc_index.py --root <root> collect <query> [search options] [--max-tokens N] [--per-file N] [--json]
doc_index.py --root <root> outline <file_id> [--source-hash HASH] [--offset N] [--limit N] [--json]
doc_index.py --root <root> section <file_id> <chunk_id> [--source-hash HASH] [--chunk-revision REVISION] [--offset N] [--limit N] [--json]
doc_index.py --root <root> get <file_id> [--json]
doc_index.py --root <root> text <file_id> [--json]
doc_index.py --root <root> embedding-status [--file-id ID] [--json]
doc_index.py --root <root> embed [--file-id ID] [--force] [--limit N] [--json]
doc_index.py --root <root> enrichment-pending [--limit N] [--json]
doc_index.py --root <root> enrichment-payload <file_id> [--max-tokens N] [--offset-chunk N] [--json]
doc_index.py --root <root> apply-metadata <file_id> --input <json|-> --fingerprint <id> [--json]
doc_index.py --root <root> folder-pending [--limit N] [--json]
doc_index.py --root <root> folder-payload <folder_id> [--max-items N] [--offset N] [--json]
doc_index.py --root <root> apply-folder-summary <folder_id> --input <json|-> --fingerprint <id> [--json]
```

`verify` is equivalent to `update --verify`: it hashes every supported file and catches changes that preserve both size and modification time.

Use [structured chunking](chunking.md) for heading-aware Markdown sections. The default classic strategy keeps existing fingerprints. [Watch](watch.md) polls a folder in the foreground. The `scans` command returns scan IDs, status, timestamps and aggregate counters, newest first. It includes running and interrupted scans, whose counters may be incomplete. Use `--since` for the first UTC start day and `--before` with `next_before` for older pages (default limit 20, maximum 50). Historical file names are not recorded by this log.

Use `doc-index --root <folder> mcp [--profile lite] [--allow-update]` or `doc-index-mcp --root <folder> [--profile lite] [--allow-update]` to start the [MCP server](mcp.md). It requires the optional SDK and an initialized folder. Standard output carries protocol messages only.

## Registries and exports

The [registry](registry.md) uses saved metadata from the index. Use `update --extract` to populate local fields. Repeat `--missing` or `--conflict` to require all conditions. Use `--sum amounts --totals-only` for totals across all matches or `--group-by organizations --sum amounts` for groups. The default page size is 50. Use `--all` to hold all rows in memory. [Archive statistics](archive-stats.md) include coverage, storage and scan durations with `stats --overview`.

Add `--save-query NAME` to registry, search, list, quality or stats. Each new name stores command parameters in a local `.doc-index/query-*.json` file. Names are case-sensitive. Root paths, output options and results are excluded. Search with an external synonyms file cannot be saved. List definitions with `queries`. Run against the current index with `query NAME`, optionally overriding `--offset`.

Use `--export json|jsonl|csv|markdown|xlsx` and optionally `--output PATH` on those commands, query, extract, compare, relations, timeline, missing, related, duplicates and versions. Use a new destination outside the indexed folder to avoid indexing the report. Export applies to the returned page. Use JSON for the complete response, including overview, totals and pagination. See [format details](export.md).

## Archive map

`map` groups direct files in the requested folder into a single row (`direct=true`). Other rows summarize immediate subtrees. Pass a returned relative folder to `--folder` to drill down. Counts include active files with read errors, shown under `unreadable`. The sampled file ID is a starting point for reading. When `kinds_available=false`, run `update` for a complete breakdown by inferred kind. Pages have 1–50 groups and default to 10.

## Linked documents

Use [impact](impact.md) to review changed values in files linked to the earlier revision.

Review `relations` evidence and conflicts before using `relation` to save a decision. Both current hashes are required. The CLI writes decisions under `.doc-index`. Use `related` with an INN or part of an organization name for counterparty lookup. File ID and threshold are exclusive to text similarity.

`timeline` and `missing` include confirmed and strongly suggested links, including one extra unambiguous reference hop. Undated files sort last. Repeat `--require` for different kinds (contract, addendum, specification, appendix, invoice, act, payment, other). Counts default to one per required kind. Matching kind and number count once, with hash fallback for unnumbered files.

Use `missing --strict` to exclude ambiguous or conflicting suggestions. A human confirmation still takes precedence. The exit code is 1 on a shortfall, an unresolved reference or incomplete coverage. The usual exit code for a successful non-strict report stays 0. Graph accepts depths 1–5, default 2. Explore and Impact accept 1 or 2.

Run `update` to index references for all readable files. Indexed reports load up to 10,000 candidates and 32 million characters of evidence. A legacy or unfinished index falls back to scanning up to 2,000 files and 8 million characters. Both paths inspect up to 100,000 characters per document. Inspect `coverage` before interpreting gaps. Pages contain up to 50 results. See [examples and limitations](relations.md).

## Duplicates and revisions

These read-only commands accept page sizes of 1–50 (default 10). Pass `next_offset` as `--offset` until it is null. Refresh the index before reviewing copies.

- `duplicates` pages through active paths with matching indexed SHA-256. Totals cover all groups. `redundant_bytes` estimates logical bytes beyond one file per group, excluding recognized hard links. Missing file IDs count as distinct files. Physical savings depend on storage and other links.
- `duplicates --similar` finds equal normalized text and near matches (default threshold 0.8). `related` ranks matches for one file (default 0.5). Thresholds must be positive and at most 1. [Similarity](similarity.md) scans up to 2,000 candidates and 8 million characters. Inspect `coverage` and `partial_text`.
- [Versions](versions.md) uses the same text threshold as `related`. Matching names, numbers or hashes can independently qualify. Modification times do not establish signing order. Overwritten content is not retained.
- [Compare](compare.md) verifies both sources. Pin the hashes returned by search when paging. Lines (default) and sections include the first ten field changes in `field_diff`. Use `--mode fields` to page through distinct values including amounts, dates and terms. A single removal and addition within one field appear as a change. Multiple differences are listed separately. Corrections and agent metadata can affect results. If extraction was never saved, comparison runs built-in field rules on indexed text in memory.

## Diagnostics and progress

[Quality](quality.md) checks indexed text without reprocessing originals. The default batch size is 20 (1–50). Use the same filters as `list`. With `--issues-only`, follow `next_offset` even if a batch returns no results. For an indexed PDF use `quality --file-id ID --pages`. To inspect the original page, use [pdf-review](pdf-review.md). Only `--ocr` requests a new OCR pass during review.

[Tables](tables.md) lists cached tables. Choose a table with `--table-id`, then optionally filter by one column. Both numbers start at 1. JSON defaults to 20 results (1–100). The CSV option streams all matching data rows and a header to stdout without pagination.

`doctor` checks Python, the parser worker, SQLite FTS5, write access, package versions and model files. It works before initialization and checks the configuration and schema of an existing index without migrating it. Without `--root`, it looks for the nearest ancestor with a `.doc-index` directory and otherwise checks the current directory. The checks inspect local paths and permissions without downloading or running models. They cannot guarantee inference or a successful write. Optional dependencies may produce warnings in a basic installation. A failed required check returns 1.

`errors` lists active parse failures (including unsupported files), cache failures and errors from the most recent completed scan. Use `--kind` to select one category. `--ext` (alias `--format`) selects file errors only. Scan errors have no extension. Page through `next_offset` with `--offset`; the default limit is 50, maximum 500. Fix the cause and run `update` to retry failed files. Empty documents are counted in `status`.

`init`, `update`, `verify` and `embed` accept `--progress` and `--no-progress`. Progress defaults to interactive stderr for human output. Explicit `--progress --json` keeps JSON on stdout and progress on stderr. Rates and ETA are estimates. Indexing counts files, embedding counts chunks within the requested batch limit. Progress can include private paths.

## Advanced search

Ordinary searches keep their original behavior. These examples assume an initialized folder.

```sh
doc-index search "(library OR school) AND deliver* NOT cancelled" --expression --field text
doc-index search "library NEAR/5 desks" --expression --explain
doc-index search "договор" --morphology --group-by-file --hide-duplicates --offset 0 --json
doc-index list --ext pdf --exclude-folder drafts --min-pages 2 --sort modified --desc --json
```

- Choose one of `--exact`, `--expression` or [word expansion](expansion.md). These and `--field text|filename|section_title` select keyword search. Explicit metadata and semantic modes cannot be combined with them. Synonym files are limited to 1 MiB.
- Expressions use explicit operators within one chunk. In descending precedence, use `NEAR/N` between two words or quoted phrases (any order, 0–1000 intervening tokens, default 10), binary `NOT` or `AND NOT`, `AND`, then `OR`. Use parentheses to override precedence, double quotes for phrases and a trailing star for prefixes. Limits are 4,096 characters, 64 operands and 16 nested groups. Exclusion applies to the matching chunk, not every chunk in the file.
- `--group-by-file` keeps the top hit per file. Alternatively use `--max-per-file N`. With `--hide-duplicates`, the highest-ranked file represents each source hash. Additional hits from that file remain eligible.
- For stable pages on an unchanged index pass `--offset 0 --json` on the first request. Repeat with the returned `next_offset` until null. Paging and grouping consider the top 500 candidates per channel before filtering copies and repeated files. Paging exposes at most 500 hits. Use narrower filters or `list` for exhaustive inventory.
- `--explain` returns the compiled FTS match, channel ranks, weights and contributions. See [ranking](ranking.md) for all five options. Each matching channel contributes weight / (60 + rank).
- `list` returns active file metadata without a query, including parse failures. Page size is 1–500 (default 50). Follow `next_offset` until null. Unknown page counts sort last.

## Verified reading and archive statistics

- [Collect](collect.md) accepts search options except `--explain`. The search limit controls candidate hits (default 10), then `--per-file` caps quotes from each file (default 2). Use `--offset 0` to obtain the next search page offset. Check skipped counts before continuing. The output is compact JSON. The budget of 256–8000 estimated tokens defaults to 2000.
- [Outline and section](sections.md) verify the indexed source. Pass the hash from search to pin the revision. Follow `next_offset` in sections for outline and in characters for section. A section consists of consecutive chunks sharing a title.
- `stats` accepts the same document filters as `list`. Groups sort by descending file count. Page size defaults to 50 (1–500). Totals cover all matching active files, including copies. Year means UTC modification year. Sizes are source bytes. The parsed count includes only successful parses. Unknown page counts are excluded from known_pages, which is null if all counts are unknown.

## Search filters

Filters apply to each channel before ranking limits. Combine options with AND. Repeat `--ext` for alternative extensions. All range endpoints are inclusive.

| Option | Meaning |
| --- | --- |
| `--min-size`, `--max-size` | File size in bytes. |
| `--min-pages`, `--max-pages` | Page count, excluding files with unknown counts. |
| `--exclude-ext`, `--exclude-folder` | Repeat to exclude extensions or relative subfolders and their descendants. |
| `--mode hybrid\|keyword\|metadata\|semantic` | Default hybrid combines available channels. Metadata searches paths and summaries. Semantic needs indexed embeddings. |
| `--exact` | FTS5 phrase within a text chunk, in token order. Case and punctuation follow FTS5 tokenization. Uses keyword search only and cannot be combined with metadata-only or semantic-only mode. |
| `--ext pdf`, `--format .md` | File extension, with or without a dot. |
| `--folder "Contracts/2026"` | Relative path including subfolders. Matching ignores case and respects directory boundaries. |
| `--type contract` | Exact indexed document type, e.g. `plain_text`, `markdown`, `pdf` or an enriched type. |
| `--modified-from`, `--modified-to` | File modification day in UTC, YYYY-MM-DD. |
| `--inn 0123456789` | A standalone sequence of 10 or 12 digits anywhere in the file's indexed chunks. No checksum or ownership check. |
| `--organization`, `--org` | Substring of an extracted organization name. |
| `--number` | Exact extracted document or contract number. |
| `--date-from`, `--date-to` | YYYY-MM-DD bounds on any one extracted date, stored as YYYY-MM-DD or DD.MM.YYYY. |
| `--amount-min`, `--amount-max`, `--currency` | One extracted amount must meet all the specified conditions. Decimal comma or point accepted. No currency conversion. |

Entity filters use saved values from [local extraction and manual corrections](entities.md) or agent enrichment. Use `--category NAME`, repeated `--tag NAME` and repeated `--where field=value` for exact case-insensitive matches. All conditions must match. Use normalized values. The existing `--inn` filter checks source text, while `--where inn=...` checks metadata. Filters select whole documents. Use `get` to inspect evidence.

## Update result

Machine-readable update output contains these counters:

```json
{
  "discovered": 10,
  "new": 1,
  "changed": 1,
  "moved": 0,
  "metadata_only": 0,
  "unchanged": 8,
  "deleted": 0,
  "parsed": 2,
  "reused": 0,
  "failed": 0,
  "hashed": 2
}
```

`parsed` counts successfully processed files, including copies. `reused` counts validated parser cache hits during this scan. A hit saves a worker invocation, but every file retains its own record, chunks, title and full-text cache path. No hit is counted for an unchanged file skipped by the fast path.

An unchanged normal update of successfully parsed files reports `parsed = 0` and `hashed = 0`. Failed and unsupported files are retried once per update. A verify run hashes every discovered file and reparses changed, restored, or previously failed files. Restored documents rebuild their searchable chunks.

`update_batch_size` (default 25) controls checkpoint frequency. Each checkpoint commits complete file records, chunks, folder summaries, and progress counters. An interrupted run retains completed batches; rerun `update` to scan current sources and reuse those results. The current unfinished batch rolls back. Deletion and folder deactivation happen only after processing all candidates; scan errors prevent file deletion. Prior abandoned `running` scans become `interrupted` when the next update acquires the writer lock. Readers can see completed batches while an update is still running; the whole scan is no longer one atomic snapshot.

Updates also return `status` (`success` or `partial`) and `unresolved_failed`, the total active failed/unsupported files including records in temporarily inaccessible folders. `failed` counts parser failures in this run. `--strict` prints the normal result and exits with code 1 for a partial result; without it, the existing exit-code contract is preserved.

`cache_failed` counts cache staging failures in this run; `unresolved_cache_failed` counts persistent cache failures for successfully parsed active files. Both parse and cache failures affect `status`. Cache failures do not discard searchable chunks and are retried on later updates.

Indexing stages full Markdown for reuse. Every `text` call verifies the current source hash and parser fingerprint, including cache hits. Run `verify` after a stale-source error. For API compatibility, the first `text` request validates and promotes it with `cached=false`; subsequent requests return `cached=true`. Corrupt UTF-8 cache artifacts are rebuilt from a stable source. Historical cache artifacts are retained until explicitly cleaned.

`cache-prune` previews orphaned generated Markdown artifacts under `.doc-index/parsed`, reporting count, bytes, and up to 20 example paths. `--apply` deletes those artifacts under the writer lock. After an update marks a file deleted, its generated Markdown is eligible for cleanup. Database records and summaries are retained. Files referenced by an active database record, unknown filenames, links, and other cache directories are preserved. No automatic cleanup runs during indexing. Reported filesystem errors cause exit code 1, including partial cleanup.

## Search result

Search uses reciprocal-rank fusion across SQLite FTS5, path/summary metadata, and available local embeddings. It returns a bounded list. Each item includes:

```json
{
  "file_id": 12,
  "source_hash": "…",
  "relative_path": "contracts/contract.pdf",
  "document_type": "pdf",
  "parse_status": "success",
  "content_available": true,
  "error_message": null,
  "summary": "...",
  "chunk_id": 91,
  "chunk_revision": "...",
  "matched_fields": ["text"],
  "section_title": "3. Cost",
  "snippet": "...",
  "source_locator": {"kind": "pdf_page", "page": 14},
  "score": 0.03252,
  "channels": ["keyword", "semantic"]
}
```

TXT and Markdown locators give inclusive, one-based `line_start` and `line_end` for the whole chunk. Filename matches without chunks include a warning and `content_available=false`. A successful parse with no usable chunks sets `parse_status=empty` and skips document enrichment.

The top-level `mode` is `none`, `keyword`, `metadata`, `semantic`, or `hybrid`. Scores are local ranking values and are meaningful only within the same response. A failed semantic provider is reported in `warnings`; lexical/metadata retrieval still runs.

## Semantic stages

By default `embed` computes missing or stale embeddings and reports `embedded` and `remaining`. The CLI defaults to 1000 chunks per run. Repeat while `remaining` is nonzero. [Embedding coverage](embeddings.md) is available through `embedding-status`. Both commands accept `--file-id ID`. Use `embed --file-id ID --force` to replace all vectors for one file in a single transaction. Set the limit high enough to cover that file.

Embedding input is split into tokenizer-bounded windows, including the prompt and special-token budget. Long chunks use an overlap of up to 32 tokens and a normalized weighted mean of window vectors. This preserves one vector per chunk without silently dropping the tail; it does not provide independent ranking of each window. Embedding writes are committed in bounded batches. Identical texts in one batch share a single encoding. Each chunk keeps its own vector row and source locator. Search scans vectors in batches, retains only top candidates, and then fetches their text. It remains an exact linear vector scan rather than an approximate vector index.

Parser and embedding behavior changes invalidate their respective fingerprints on the next requested update/embed. The database schema remains version 2. Updating an existing index may therefore require reparsing and recomputing embeddings.

## Formats introduced in 0.5

New indexes enable the following extensions by default. Existing configurations retain their allowlist. Repeat `update --add-format doc --add-format rtf` as needed, or use `update --add-format all` for every built-in format. The command saves the expanded list in `.doc-index/config.json` before scanning. To disable a format, remove it from `supported_extensions` and update. The archive reader also follows that list and the configured exclusions.

| Extensions | Scope | Source location |
| --- | --- | --- |
| PNG, JPG, JPEG, TIF, TIFF | OCR on each frame, up to 50 megapixels per frame and `max_pdf_pages` frames per image | `image_frame`, 1-based frame |
| DOC | [Word 97–2003 main text](https://learn.microsoft.com/en-us/openspecs/office_file_formats/ms-doc/01d5d8c4-cf9c-4ef9-80fd-439e763cfe01), including text in tables. Password-protected and older binary layouts are unsupported. Recognizes RTF, HTML and DOCX saved as DOC. | `doc_body` or the underlying format |
| RTF | Plain text with RTF code page and Unicode escapes | `rtf` |
| PPTX | Slide text and tables in presentation order. Excludes speaker notes and OCR of embedded images. | `pptx_slide`, slide |
| ODT | Headings, paragraphs and paragraphs in tables | `odt_paragraph`, paragraph |
| ODS | Nonempty cells and stored values, no formula evaluation. Repeats use ranges. | `ods_rows`, sheet and inclusive row range |
| EML, MSG | Selected headers and plain or HTML body. No attachment indexing. | `email`, headers or body |
| HTML, HTM | Static text without scripts and styles. No network fetches. | `html` |
| XML | Element text and attributes. DTDs are unsupported. | `xml` |
| ZIP | One file record per archive. Filters such as `--ext zip` apply to the outer file. | Inner locator with `archive_member` and 1-based `entry` |

ZIP processing skips nested ZIPs, links, excluded paths and unsupported extensions. It rejects unsafe paths, encrypted selected entries and corrupt selected documents. A failed member fails the archive and is reported in `errors`. A ZIP may contain at most 1,000 entries or `max_scan_entries`, whichever is smaller. Selected entries share the `max_source_bytes` decompression budget and the combined output shares `max_text_bytes`. Temporary copies use generated names inside the isolated worker's scratch directory. The timeout covers the whole archive.

## Parsing configuration

`text_encoding` defaults to `auto`: BOM-aware UTF-8/UTF-16/UTF-32, conservative no-BOM UTF-16 detection, then UTF-8 and CP1251. Set an explicit Python codec name for known legacy encodings or ambiguous no-BOM files. Encoding inference is inherently ambiguous for some byte sequences.

`max_source_bytes` limits input size across formats. `max_text_bytes` also bounds extracted UTF-8 text; plain text/CSV reads are bounded before decoding. `max_workbook_cells` applies to CSV cells and rectangular output as well as spreadsheets. `max_pdf_pages` applies to both PDF parsers.

Each cache miss is parsed in a separate process using the current Python runtime. `parser_timeout_seconds` (default 600) bounds the worker lifetime; PDF uses the smaller of that value and `pdf.document_timeout_seconds`. `parser_memory_bytes` defaults to 8 GiB. Windows uses a Job Object; POSIX uses an address-space limit. A resource-limit failure becomes a per-file parser failure and does not terminate the index writer. Workers reload parser libraries and OCR models for each document, trading throughput for failure isolation. These limits apply to parsing workers, not the main process holding chunks or the embedding model.

Configuration types and ranges are validated before processing. Scanning is iterative and performed under the writer lock; parsing verifies source stability before committing content.

`max_scan_entries` (default 250000) bounds the number of directory entries inspected, including excluded entries encountered in scanned directories. Exceeding it aborts before applying the source snapshot. Candidate and folder snapshots are still held in memory within this bound; this is not a constant-memory traversal.

`enrichment-payload` reads chunk metadata incrementally and fetches text only for chunks that fit `--max-tokens`. If the first chunk exceeds the budget, it returns exit code 2 with the minimum required budget, instead of silently exceeding it or dropping text. Continue with `--offset-chunk <next_offset_chunk>` until `next_offset_chunk` is null. Tokens here are the stored estimate (one per four UTF-8 bytes, rounded up per chunk), not an exact tokenizer count or the size of the entire JSON response. Copy the top-level `version` object from the original export into the JSON input for `apply-metadata`. All pages must have the same version. Missing versions return exit code 2. Stale versions return 3 and require a fresh export. `apply-metadata` validates every extracted entity against a quote and chunk belonging to that file.

`folder-pending` emits only folders whose active children are already summarized. `folder-payload` is paginated: continue with `--offset <next_offset>` until `next_offset` is null. `apply-folder-summary` requires the exact current `content_hash`.

## Exit codes

- `0`: success, including an update with per-file parser failures represented in the result.
- `2`: invalid command or arguments.
- `3`: index is missing or invalid.
- `4`: requested record is absent.
- `5`: index is locked by another writer.
- `1`: failure, or a partial update requested with `--strict`.
