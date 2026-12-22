# Backup and restore

Run the following examples from the skill directory. Use an existing archive root
and a backup directory outside the archive. The backup directory must be new.

```powershell
powershell -File scripts/doc-index.ps1 --root C:/archives/current backup C:/backups/snapshot --json
powershell -File scripts/doc-index.ps1 --root C:/archives/restored restore C:/backups/snapshot --json
powershell -File scripts/doc-index.ps1 --root C:/archives/restored restore C:/backups/snapshot --apply --json
```

Backup uses SQLite's online backup API to include committed data in the WAL.
The snapshot also contains the configuration, parsed Markdown cache, named queries,
and relation decisions. The manifest lists the files and their SHA-256 checksums.
A snapshot can contain document text and other sensitive index data. Keep it
in a location with access appropriate for the archive.

Copy the original documents separately, preserving their paths relative to the
archive root. Keep the entire snapshot directory intact. External model caches and
local dependencies are configured on the destination machine as needed.

Restore requires an explicit archive root. The root directory must exist and
may already have a DocIndex store. The preview checks the manifest, file paths,
checksums, SQLite integrity and schema version, and the configuration. Use
snapshots from a trusted source. The manifest detects corruption and does not
authenticate the creator.

Before applying, stop CLI, watcher, and MCP activity for the destination index.
Restore stages and checks the files before installing the store. When replacing
an index, the command retains the previous store at the path reported in
`previous_index`. If installation fails, restore attempts to move the previous
store back. If that rollback also fails, the error reports where it was preserved.
An unplanned interruption during the directory swap can leave the previous
store in a `.doc-index-restore-*.tmp/previous` directory under the archive root.

After applying, run `check --json` on the destination. If the restored index has an
older supported schema, run `upgrade` to preview its upgrade before applying it.
Run `update --json` to reconcile the restored index with the destination documents.
