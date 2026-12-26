# Storage and invalidation

Schema version `2` uses SQLite with foreign keys and WAL mode. For version 1 databases, review [the upgrade preview](maintenance.md) before applying the migration explicitly.

## Core tables

- `folders`: normalized tree with active state, deterministic local summary, semantic summary, content hash, and enrichment fingerprint.
- `files`: source identity, lifecycle, independent processing statuses, summary, metadata, and full-text cache state.
- `chunks`: searchable text plus a format-neutral JSON source locator.
- `chunks_fts`: SQLite FTS5 projection of active chunks.
- `embeddings`: one local float32 vector per chunk, keyed by model and embedding pipeline fingerprints.
- `scan_runs`: scan outcome and counters for diagnostics.
- `schema_meta`: schema and pipeline metadata.

Paths are stored relative to the configured root. `relative_path_key` is normalized and case-folded on Windows to prevent duplicate records that differ only by case.

Updates checkpoint complete batches using the existing schema. `scan_runs.status` is `running`, `success`, `partial`, `failed`, or `interrupted`. While running, counters describe the latest committed batch. After writer loss, the next update marks the abandoned run `interrupted` and starts a fresh scan; existing successful file artifacts provide resumability. File deletion and missing-folder deactivation are deferred to finalization. Readers may observe intermediate committed batches.

## Derived relation index

The first `init`, `update` or `verify` with 1.1 creates an additive cache in schema 2.
`document_mentions` holds one compact projection per readable file, including reference evidence and coverage flags.
`document_edges` links files to owned and referenced (kind, normalized number) keys.
`document_entities` indexes normalized party identifiers and names.
The reverse indexes resolve candidates at query time so a new target does not invalidate every incoming reference.

Triggers remove invalid projections when chunks, file identity, parser status or metadata change.
A scan backfills missing rows at finalization and reports `relation_files_refreshed`. Manual edits refresh one file in the same transaction. A read-only client falls back to the bounded scan if the cache is absent or still filling. A complete SQLite backup includes the projections. Manual review decisions remain pinned to the two hashes outside these tables.

## State dimensions

`parse_status`: `pending | success | empty | failed | unsupported`

`enrichment_status`: `pending | success | failed | skipped`

`embedding_status`: `pending | success | failed | disabled`

`full_text_status`: `missing | valid | stale | failed`

`lifecycle_status`: `active | deleted`

These states are independent. A semantic enrichment failure must not hide technically parsed and searchable content.

## Cache validity

Parsed and full-text artifacts are valid only when both match:

```text
source_hash
+ pipeline_fingerprint
```

Indexing stages the full Markdown artifact using the existing full-text fields. `full_text_status='missing'` may therefore refer to a staged artifact awaiting its first `text` request; the request validates and promotes it to `valid` without repeating OCR. Failed cache writes leave successful chunks intact and are tracked separately from parser failures. Historical artifacts remain until explicit cleanup. Only active records protect cached Markdown from `cache-prune --apply`.

Within one update, a least-recently-used cache holds up to 128 successful parse results with an estimated 16 MiB budget. It is scoped to the current parser configuration. Entries require identical source hashes and extensions, plus matching stems for DOCX. Generated filename titles are rebound to the current file. Both fresh parses and cache hits recheck source stability. Oversized results bypass this cache. Installed package versions are memoized for the Python process lifetime. Restart a long-running process after changing installed dependencies.

Folder summaries are refreshed bottom-up for changed folders and their ancestors at each checkpoint. The final checkpoint handles removals. Reading `folder-pending` performs no summary updates.

From 1.0.1, the fingerprint includes readers for the file format and, for ZIP, all enabled member formats. On update, a compatible legacy cache is verified and staged under the new fingerprint. Legacy fingerprints omit some OCR dependencies, so update reparses OCR-capable sources. Other fingerprint changes also trigger a reparse. If chunk text, order, titles and locators are identical, IDs, embeddings and metadata survive. `schema_meta.last_chunk_id` tracks retired IDs. Restoring a backup can rewind that counter, so use the search hit's `chunk_revision` when reading a saved citation.

The pipeline fingerprint covers parser packages, behavior, normalization, and chunking configuration. Embeddings have a separate model/prompt fingerprint. Sub agent document and folder results store caller-supplied fingerprints and are invalidated only along affected document/folder branches.
