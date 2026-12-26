# Changelog

## Unreleased · 1.1.0.dev0

- Run `update` once on a schema 2 archive. It builds a versioned relation index from existing chunks without invalidating the parser cache. Read-only clients can use an older index with bounded scans until then. Check `coverage.strategy`.
- Added the archive map, optional lite MCP profile, Explore, typed graph traversal up to five hops and Impact. Date roles distinguish swapped deadlines. Strict completeness checks exclude unresolved ambiguities and conflicts.
- Search reports the first text match span. Grouping prioritizes citable chunks. Excerpts follow exact phrases and expanded words even when earlier query words occur elsewhere.
- Repaired the synthetic embedding and in-process preparation benchmarks after the module split. Added reproducible link and quote workloads.

## 1.0.1

- Search and collect return `chunk_revision`. CLI section and MCP evidence, context and section reads can verify it alongside `source_hash`. Retired chunk IDs stay retired within an index.
- Search reports `matched_fields`. Collect skips hits based solely on paths, filenames, headings or summaries.
- Track parser settings and dependencies per format, including enabled ZIP member types. Run `update` with the archive's readers available. Compatible 1.0.0 caches transfer on first update. OCR may run again. Identical chunks keep their IDs, metadata and embeddings. Database schema 2 and JSON contract 1 are unchanged.
- Restored file-based Python imports outside the checkout. Updated the GitHub Actions artifact upload step.

## 1.0.0

- Fixed index access and cache cleanup through Windows short directory names.
- Split CLI dispatch, database access, readers, indexing, search, embeddings and maintenance into separate modules. Existing entry points are unchanged.
- Added optional office, pdf, ocr and semantic installation groups and automated distribution builds.

- Reject redirected index state paths before opening the database or taking a writer lock. Preserve distinct Windows filenames such as `straße.txt` and `strasse.txt`.
- Run `update` to reprocess ZIP members with corrected line locations. Other parser fingerprints are unchanged.
- Verify cached Markdown against SHA-256 before use. Run `check --json` to identify legacy or damaged artifacts and `text FILE_ID` to rebuild each from its source. Existing indexes retain schema 2.

- Added named collections, federated search and a read-only multi-archive MCP allowlist.
- Added index integrity checks, verified backup and restore, single-file repair and explicit schema upgrades. Review `upgrade` before using older indexes. Ordinary CLI commands no longer migrate them automatically.
- Added JSON contract version 1 and structured application errors. Database schema remains at 2.

- Added metadata registries, grouped totals by currency and purpose, missing and conflicting field filters, saved queries and archive coverage reports. CLI reports can be exported to JSON, JSONL, CSV, Markdown or XLSX.

- Added evidence-backed document links, timelines, counterparty lookup and completeness rules to CLI and MCP. The CLI can save or reset revision-specific link decisions.

- Added read-only duplicate reports, text similarity, possible revisions and verified comparisons by line, section or field to CLI and MCP. Windows scans now preserve file IDs for hard-link accounting.

- Added optional local field extraction, configurable classification, typed agent fields and manual corrections scoped to a file revision. CLI and MCP filters can select category, tags and saved field values.

- Added indexed text diagnostics, verified PDF page review with optional local OCR and indexed table retrieval via CLI and MCP. CLI can stream filtered table rows to CSV.
- Added opt-in selective OCR for pypdf. Newly parsed PDFs identify the extraction method. Newly parsed spreadsheets can include physical row positions and merged ranges. No schema change is required.

- Added foreground folder monitoring, scan history and optional embedding batches via `watch`. Index state directories are always excluded from scans.
- Added optional structured splitting with nested Markdown titles. Existing indexes retain classic splitting by default.
- Added coverage reporting, file-scoped embeddings and atomic forced refresh via CLI and MCP.

- Added verified quote collection, section navigation and filtered archive statistics to CLI and MCP. Search supports adjustable ranking weights and MCP hit field selection.

- Added opt-in Boolean and proximity search, field selection, word expansion, grouping, ranking details and paged search. Added filtered file inventory via `list` and `document_list`.
- Added MCP batch search, batch text reading, adjacent chunk context and compact search results.

- Added a local [MCP server](doc-index/references/mcp.md) for one existing index. Reads are enabled by default. Index updates and embedding batches require `--allow-update`.
- Search now includes `source_hash` for revision checks. Status, error listing and search open SQLite in read-only mode.
- Added the optional `mcp` extra, included it in `all`, and added real client/server integration tests.

## 0.5.0 (unreleased)

- Added OCR for standalone images and multipage TIFF, binary Word 97–2003, RTF, PPTX, ODT, ODS, EML, MSG, HTML, XML and ZIP readers.
- Added format-specific source locations and optional reader diagnostics.
- New indexes include the new extensions. Existing indexes can opt in with `update --add-format EXT` or `update --add-format all`. Existing source formats retain their parsing fingerprints.

## 0.4.0 (unreleased)

- Refresh only affected folder branches at checkpoints and read pending folder summaries without rebuilding them.
- Reuse stable duplicate parses within an update, with bounded memory and per-file source checks.
- Encode repeated text once per embedding batch, resume by chunk ID and score contiguous vector batches.
- Add a [reproducible local benchmark](BENCHMARKS.md). No schema migration or reindexing is required for these changes.

## 0.3.0 (unreleased)

- Added offline `doctor` checks and a paginated `errors` report with recovery hints.
- Added optional stderr progress for indexing, verification and embedding.
- Added search modes, exact phrases, file and metadata filters, and Unicode case-insensitive path and summary matching.
- Existing indexes need no schema migration for these features. Previously recorded cache errors may lack a message until the next update.

## 0.2.0 (unreleased)

### Added

- Installable `doc-index` command, bilingual quick start and sample documents.
- Per-result parse status, extraction errors and warnings for filename-only matches.
- Inclusive line ranges for plain text and Markdown chunks.

### Fixed

- Renames refresh the full-text index and extension changes select the correct parser.
- Cached text and document metadata are checked against the current source.
- Empty documents skip enrichment. Deleted documents no longer prevent explicit cleanup of their cached Markdown.

### Upgrading an existing local index

- Run `update` before searching. Parser v5 invalidates previous parsing fingerprints. Plan for reprocessing, including OCR, and regenerate embeddings and document summaries as needed.
- Include the original top-level `version` from `enrichment-payload` in every `apply-metadata` request. Older payloads must be exported again.
- Token estimates use UTF-8 bytes. Page boundaries may change.
