# Watch

Run `watch` in the foreground for an already initialized DocIndex.

```powershell
doc-index --root C:\Documents watch --interval 10 --settle 2
doc-index --root C:\Documents watch --once --json
```

- `--interval SECONDS` sets the polling interval and defaults to 10.
- `--settle SECONDS` sets how long consecutive snapshots must agree before the index is updated. It defaults to 2. Use 0 to update on the first observation of a changed snapshot.
- `--once` waits for a stable snapshot, runs one update, and exits.
- Both timing options have a maximum of 86,400 seconds. The interval must be positive.
- `--embed-limit N` permits up to N embeddings per polling cycle when embeddings are enabled. It defaults to 0. Continuous mode works through remaining batches on subsequent stable cycles. One-shot mode processes at most one batch.
- `--strict` stops on the first partial update with exit code 1 before embedding. Ctrl+C exits with code 130.
- `--json` prints one result in one-shot mode. Continuous mode prints one JSON object per line for each update, embedding result if enabled, and shutdown. An update event includes the core counters and any scan errors.

The watcher scans the configured document extensions and directories, honors exclusions, and ignores `.doc-index`, symlinks, and Windows reparse points. It compares paths, file sizes, modification times, and file identities. The regular incremental updater handles renames and deletions. It also runs at least once on startup and periodically after that, using an interval of at least five minutes when no changes are observed. Press Ctrl+C to stop.

A stable snapshot reduces the chance of reading an active copy. A file can still change after the snapshot, and a writer can pause longer than the settle period. Use a temporary filename and rename it into place after writing when producers need to publish complete files atomically. For changes that preserve both file size and modification time, run `update --verify`.
