# Runtime

DocIndex itself is deterministic and local. Optional document and semantic features use the direct dependencies pinned in `requirements.txt`.

## Python selection

On Windows, prefer `scripts/doc-index.ps1`. It resolves Python in this order:

1. `DOC_INDEX_PYTHON` environment variable;
2. `%USERPROFILE%\.doc-index-runtime\Scripts\python.exe`;
3. `python` from `PATH`.

On other platforms, run `doc_index.py` with an environment that contains the pinned requirements.

Keep the complete `scripts` directory together when copying the tool. Indexing and full-text rebuilds launch the worker with the same Python executable. The worker enforces a timeout and a memory limit before importing parser libraries. If the operating system refuses the resource boundary, parsing fails explicitly. Each worker loads its own parser/OCR dependencies. A bounded in-memory cache can reuse successful results for identical files during the same scan.

The full environment adds Pillow for raster images, olefile for binary Word documents, python-oxmsg for Outlook mail and striprtf for Rich Text Format. The image reader also needs the Docling and RapidOCR models used by the PDF pipeline. The image reader can operate when the PDF parser is set to pypdf. Set `pdf.ocr_enabled` to true to use it. The CLI does not launch Word, Outlook, LibreOffice or a browser.

On Windows, `scripts/setup-runtime.ps1` creates the dedicated runtime, installs exact direct dependencies, and prefetches Docling/RapidOCR and embedding models. It requires network access only during setup.

For the [MCP server](mcp.md), pass `-WithMcp` to the Windows setup script or install `doc-index/requirements-mcp.txt` into an existing runtime. Keep `mcp_server.py` beside `doc_index.py` for direct script use.

## Model storage

Model artifacts are dependencies, not document-index data. Resolution order is:

1. `DOC_INDEX_DOCLING_ARTIFACTS` or `DOC_INDEX_MODEL_CACHE`;
2. the `models` directory inside the selected Python environment;
3. the provider's normal local cache.

The setup script downloads model artifacts. Normal indexing and search use only local artifacts: Docling is configured with `enable_remote_services=False`, and SentenceTransformers uses `local_files_only=True`. Document contents are not sent to remote services.

Set `DOC_INDEX_DOCLING_ARTIFACTS` to override Docling model storage, or `DOC_INDEX_MODEL_CACHE` as the common model root. Set `embeddings.cache_folder` in `.doc-index/config.json` for an index-specific embedding cache override.

The recommended local retrieval model is `intfloat/multilingual-e5-small`; it supports multilingual retrieval and requires asymmetric `query:` and `passage:` prompts.
