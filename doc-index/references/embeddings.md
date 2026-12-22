# Local embeddings

The index identifies current embeddings by the configured model ID and embedding
fingerprint. The fingerprint includes the encoder settings used to produce compatible
vectors. Changing those settings can leave stored embeddings stale until the next run.

`embedding_status(root, file_id=None)` reads coverage for chunks of active,
successfully parsed files. Provide a file ID to inspect one such file. The result
includes the configured model and fingerprint, whether embeddings are enabled, and
counts for `total`, `current`, `stale`, and `missing`. A stale chunk has a stored
embedding from a different model or fingerprint. A missing chunk has no stored
embedding. `remaining` is the sum of stale and missing chunks. Coverage can be
inspected when embedding generation is disabled.

`embed_index(root, limit=None, file_id=None, force=False)` processes missing and stale
chunks. With a file ID, both processing and the reported `remaining` are scoped to
that file. Repeat bounded runs until `remaining` is zero. Ordinary runs commit each
completed batch so the next run can resume after an interruption.

Use `force=True` with a file ID to refresh every chunk in the file, including current
embeddings. The refresh is atomic across the file. If encoding or storage fails, the
previous embeddings are preserved. Omit the limit or set it at least as high as the
file's total chunk count.
