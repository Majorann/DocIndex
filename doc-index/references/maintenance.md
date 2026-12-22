# Index maintenance

Use `doc-index --root ARCHIVE check --json` to inspect SQLite integrity, foreign keys, the stored schema version, required tables and columns, and the FTS projection of active chunks. The command also checks the location, revision metadata and UTF-8 readability of referenced full-text artifacts for active files. A clean result has `ok: true` and an empty `issues` list. When an issue belongs to a file, the result includes its `file_id`. The integrity check reads the SQLite database and referenced cache artifacts and can take time on large indexes.

Each new cache path stored in SQLite includes the SHA-256 digest of the exact UTF-8 Markdown bytes. Read operations validate those bytes, including when returning just one MCP page. This detects corruption when the index database is trusted. It does not authenticate the database. `verify --strict` reports a partial scan for damaged or unverified referenced artifacts. Use `text FILE_ID` or `repair FILE_ID --apply` to regenerate the affected artifact from its verified source, including for older cache paths without a checksum. The read-only MCP server cannot rebuild it.

Cache checks use the indexed revision. They do not rehash original documents or compare the Markdown with freshly parsed text. A stale historical artifact or a missing cache with no staged artifact can be normal. Use `cache-prune` to preview cleanup of unreferenced generated Markdown. Only `cache-prune --apply` removes those artifacts.

## Schema upgrade

Run `doc-index --root ARCHIVE upgrade --json` for a read-only preview. It reports `current` for the supported schema, `ready` for a supported older schema, or `blocked` with diagnostics. The supported upgrade is schema 1 to schema 2.

Run `doc-index --root ARCHIVE upgrade --apply --json` to take a backup and run the existing migration. The backup is a new sibling directory of the archive and the result includes its path. DocIndex holds its writer lock across backup and migration. A backup failure stops the upgrade before migration. If migration fails after the backup, retain that directory for recovery.

## Repair one indexed file

Run `doc-index --root ARCHIVE repair FILE_ID --json` to preview the repair of an active file. Review `actions`, then use `repair FILE_ID --apply` to perform them.

- `rebuild_fts` replaces that file's search entries with entries derived from its stored chunks. Chunk IDs and metadata annotations are preserved.
- `rebuild_cache` verifies the original document against its indexed hash and current parser fingerprint, reparses it and replaces the full-text artifact. If the document or pipeline changed, index the new revision through the normal update workflow.

The preview inspects the index and cache without parsing the source. An intact file returns `healthy`. Loss of stored chunks or physical damage to the SQLite database requires recovery from a backup. Repair does not run an archive scan or remove orphaned cache artifacts.
