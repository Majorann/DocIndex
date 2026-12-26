<h1>
  <img src="./assets/logo.png" width="96" height="96" align="absmiddle" alt="">
  DocIndex
</h1>

[RU](README.ru.md) · [CLI reference](doc-index/references/cli.md) · [Changes](CHANGELOG.md)

Search a folder of documents from the command line or Codex. DocIndex builds a local SQLite FTS5 index and returns matching excerpts with paths and source locations. You can add OCR for scanned PDFs and local embeddings for semantic search.

**Language support.** DocIndex is optimized for Russian and English documents. Keyword indexing accepts Unicode text, including other languages, but languages without word separators (such as Chinese and Japanese) have limited word-level search. Morphological expansion is designed for Russian and English; text-quality language labels distinguish scripts rather than specific languages. The default OCR setup uses Cyrillic models, while optional semantic search uses a multilingual E5 model.

Download the wheel and SHA256SUMS from [GitHub Releases](https://github.com/Majorann/DocIndex/releases). Verify the checksum, then run `python -m pip install ./doc_index-1.0.1-py3-none-any.whl` in a virtual environment. The examples below use the repository checkout.

**Upgrading from 1.0.0.** Run `doc-index --root ./documents update` with the readers and OCR models used for that archive available. Schema 2 stays in place. The first update may repeat OCR and stage new cache files. Review `cache-prune` before using `--apply`. Repeat saved searches to obtain fresh citation IDs.

**Development version 1.1.0.dev0.** The archive map, indexed links, strict checks, Explore, Graph and Impact require this checkout. The 1.0.1 release predates these commands. Run `doc-index --root ./documents update` once to build the link index from existing chunks. Back up important indexes before testing a development version.

## Try it on two sample files

Use Python 3.12 with SQLite FTS5. Run these commands from the repository root. The basic CLI works without installing third-party runtime packages or downloading models.

```sh
python doc-index/scripts/doc_index.py --root examples/documents init --strict
python doc-index/scripts/doc_index.py --root examples/documents search "library" --json
```

Look for `delivery.md` in `results`. Its `source_locator` identifies the chunk's line range. The second sample is in Russian. Try searching for `библиотеку`.

To install the shorter command in a virtual environment, run the following from the checkout.

```sh
python -m venv .venv
# PowerShell
.venv\Scripts\Activate.ps1
# Linux or macOS shell
# source .venv/bin/activate
python -m pip install .
doc-index --root examples/documents search "library"
```

Installation may download build tools. Use the local checkout as the package source. No package registry release is required.

## Work with your own folder

Replace `./documents` with an existing folder. Initialization scans supported files recursively and creates `.doc-index/` inside that folder. Avoid initializing a home directory by accident.

```sh
doc-index --root ./documents init --strict
doc-index --root ./documents update --strict
doc-index --root ./documents search "invoice" --limit 5 --json
doc-index --root ./documents status --json
```

- Use `get FILE_ID` for metadata and `text FILE_ID` for full text. Use an ID returned by search.
- Run `update` after edits. Use `verify` to detect replacements that preserve size and modification time.
- A partial scan can leave searchable files alongside failures. Check `status`, search warnings and `content_available`. With `--strict`, partial updates return a nonzero exit code.
- Upgrading an existing index? Read the [reindexing notes](CHANGELOG.md) first.

DocIndex rejects redirected index paths, including a junction at `.doc-index`. After upgrading, run `update` to refresh ZIP line numbers, then `check --json`. For a damaged Markdown cache or an older artifact without a checksum, run `text FILE_ID` to rebuild it from the verified original before reading it over MCP. This may repeat OCR. See [maintenance](doc-index/references/maintenance.md).

## Automatic updates and scan history

Run [watch](doc-index/references/watch.md) in the foreground on an initialized folder. Press Ctrl+C to stop. With a local model installed, add `--embed-limit 32` to process up to 32 pending chunks per cycle.

```sh
doc-index --root ./documents watch --once --strict
doc-index --root ./documents scans --limit 5
doc-index --root ./documents embedding-status
doc-index --root ./documents watch
```

Use [embedding controls](doc-index/references/embeddings.md) to refresh a single file. For new indexes, `init --chunk-strategy structured` enables [heading-aware Markdown sections](doc-index/references/chunking.md) and paragraph-aware splitting. The default remains classic. Changing an existing index's strategy requires reprocessing its documents.

## Multiple archives and index maintenance

Register indexed folders with `doc-index --catalog ./collections.json collections add contracts ./contracts`. Keep the catalog outside the archives. Repeat for other folders and run `doc-index --catalog ./collections.json search "delivery" --json`. A read-only MCP process can serve multiple [collections](doc-index/references/collections.md) explicitly allowed with repeated `--collection NAME` arguments.

DocIndex 1.0 retains SQLite schema 2. Run `doc-index --root ./documents check` and preview `upgrade` before opening an older archive. Schema 1 requires an explicit `upgrade --apply`, which takes a backup first. See [maintenance](doc-index/references/maintenance.md) and [backup and restore](doc-index/references/backup.md). Keep original documents separately.

## Registries and reports

Use `update --extract` to populate saved metadata and refresh amount labels. For a full register, run `doc-index --root ./documents registry --fields organizations,inn,amounts --all --export xlsx --output ./register.xlsx`. Use `stats --overview` to inspect coverage, storage and scan durations. See [registries and exports](doc-index/references/cli.md#registries-and-exports) for saved queries, grouping and output formats.

## Navigate an archive

Run `doc-index --root ./documents map --json` for direct files and a summary of each immediate subfolder. Drill down with `map --folder Contracts`. The MCP server accepts `--profile lite` for seven read tools including `document_map` and `document_explore`.

## Linked documents

Use `missing 12 --require act --strict` to exclude ambiguous and conflicting suggestions. The command exits with code 1 on gaps or incomplete coverage. A dated reference can distinguish two contracts with the same number. `graph 12 --depth 3` follows numbered links up to three hops. The default is two, the maximum five.

Use [`document_explore`](doc-index/references/mcp.md#explore-a-linked-set) over MCP for a linked set with verified excerpts and missing references. Run [`graph 12`](doc-index/references/relations.md#типизированный-граф) to inspect inferred edge types. With two indexed revisions, [`impact 12 19`](doc-index/references/impact.md) finds changed values in files linked to the earlier revision. Review the evidence before drawing conclusions.

Use `relations 12` to review evidence and conflicts for file 12, `timeline 12` to order linked files by document date, and `missing 12 --require specification:2 --require act` to check for two specifications and an acceptance certificate. Search by counterparty with `related --inn 1234567890`. Check the [CLI reference](doc-index/references/cli.md#linked-documents) for coverage limits and review commands.

## Copies, revisions and comparison

Use file IDs from search results. The example compares file 12 with file 19.

```bash
doc-index --root ./documents duplicates
doc-index --root ./documents duplicates --similar --threshold 0.8
doc-index --root ./documents related 12
doc-index --root ./documents versions 12
doc-index --root ./documents compare 12 19 --mode fields --json
```

`duplicates` groups indexed SHA-256 matches and estimates redundant bytes. Run `update` on older Windows indexes to identify hard links. Use `--similar` for cross-format text matches and check `coverage` for scan limits.

`versions` orders possible revisions among active files by modification time. Compare by `lines`, `sections` or `fields` to review the differences. Comparison verifies both originals and leaves them unchanged. See the [CLI reference](doc-index/references/cli.md#duplicates-and-revisions).

## Structured metadata

Preview [local extraction](doc-index/references/entities.md) with `extract FILE_ID`. Add `--save` to store the result or run `update --extract` for the whole folder. Use `list --category contract --tag agreement` to filter saved results. See [field schemas](doc-index/references/custom-fields.md) and [classification rules](doc-index/references/classification.md).

## Text quality, OCR and tables

Check [indexed text quality](doc-index/references/quality.md), then [review one PDF page](doc-index/references/pdf-review.md) against local OCR without writing to the index. Use [tables](doc-index/references/tables.md) for CSV, Excel, Markdown and PDFs with explicit table markup. Replace the sample IDs with your own. Page, table and column numbers start at 1.

```sh
doc-index --root ./documents quality --issues-only --json
doc-index --root ./documents quality --file-id 7 --pages --json
doc-index --root ./documents pdf-review 7 2 --ocr --json
doc-index --root ./documents tables 8 --json
doc-index --root ./documents tables 8 --table-id 1 --column 2 --contains London --csv
```

Follow `next_offset` even if an issues-only batch is empty. Quality scores estimate text defects. For automatic selective OCR during pypdf indexing see the optional `pdf.selective_ocr` setting in the page review guide.

## Diagnostics, progress and filters

Use [collect](doc-index/references/collect.md) for verified excerpts under an estimated token budget. Read [sections](doc-index/references/sections.md) with file and chunk IDs from search. Replace the sample IDs with your own.

Check `matched_fields` in JSON results. A filename can help find a document, but `collect` requires a text or semantic match. When quoting, pass both `source_hash` and `chunk_revision` to MCP evidence reads. The CLI accepts `section FILE_ID CHUNK_ID --source-hash HASH --chunk-revision REVISION`. If verification fails, refresh the index and search again.

```sh
doc-index --root ./documents collect "library" --max-tokens 1500 --per-file 2
doc-index --root ./documents outline 1
doc-index --root ./documents section 1 3 --limit 1200
doc-index --root ./documents stats --group-by year --ext pdf
```

Use [advanced search](doc-index/references/cli.md#advanced-search) for Boolean expressions, proximity, word expansion and grouping. Use `list` to browse files by filters without a query.

```sh
doc-index --root ./documents search "(library OR school) AND deliver*" --expression --group-by-file
doc-index --root ./documents list --ext pdf --sort modified --desc
```

```sh
doc-index doctor
doc-index --root ./documents doctor
doc-index --root ./documents errors --format pdf
doc-index --root ./documents update --progress --strict
doc-index --root ./documents search "delivery agreement" --exact --ext pdf --folder "Contracts"
doc-index --root ./documents search "payment" --modified-from 2026-01-01 --inn 0123456789
```

`doctor` checks the runtime and index without downloading models. Optional package warnings are expected for a basic installation. Inspect `errors` for current file failures and the latest scan errors. Fix the cause and run `update` to retry.

Progress appears automatically in an interactive terminal. Use `--progress` for logs or JSON and `--no-progress` to suppress it. The path, count, rate, estimated time remaining and error count go to stderr for `init`, `update`, `verify` and `embed`.

Repeat `--ext` for multiple formats. Choose `--mode hybrid` (default), `keyword`, `metadata` or `semantic`. Use `--exact` for a phrase in one text chunk. The `--inn` filter checks the file for a 10- or 12-digit identifier.

After metadata enrichment you can filter by organization, number, extracted date and amount. Try `doc-index --root ./documents search "payment" --org "North" --amount-min 50000 --currency RUB`. See [all search filters](doc-index/references/cli.md#search-filters).

## Formats and setup

| Feature | Requirements |
| --- | --- |
| TXT, Markdown, CSV, DOCX body text and tables | Basic CLI |
| HTML, HTM, XML, EML | Basic CLI |
| PPTX, ODT, ODS | Basic CLI |
| ZIP | Readers required by the files inside |
| DOC (Word 97–2003), RTF | olefile and striprtf |
| MSG (Outlook) | python-oxmsg |
| PNG, JPG, JPEG, TIF, TIFF | Pillow, Docling, RapidOCR and local models |
| XLSX and XLS | openpyxl and xlrd |
| PDF with OCR, the default PDF parser | Docling, RapidOCR and local models |
| Text PDF without OCR | pypdf and `pdf.parser` set to `pypdf` in `.doc-index/config.json` |
| Semantic search | sentence-transformers and a cached multilingual E5 model |

**Existing indexes** keep their configured extensions. Enable individual formats or all built-in formats. This saves the selection to `.doc-index/config.json` and updates the index.

```sh
doc-index --root ./documents update --add-format doc --add-format rtf
doc-index --root ./documents update --add-format all --progress
```

New indexes include all formats by default, including mail and documents in ZIP archives. Binary Word support covers the main text of unencrypted Word 97–2003 documents. Mail search covers headers and body. Attachments and nested ZIP files are skipped. Results identify the inner archive path, TIFF frame, presentation slide or spreadsheet row when available. See [format coverage](doc-index/references/cli.md#formats-introduced-in-05).

**Full Windows setup** downloads Python packages and models into a dedicated environment. Use the launcher below consistently so indexing and search use that environment.

```powershell
powershell -File doc-index/scripts/setup-runtime.ps1
powershell -File doc-index/scripts/doc-index.ps1 --root ./documents init --strict
powershell -File doc-index/scripts/doc-index.ps1 --root ./documents embed --limit 1000 --json
powershell -File doc-index/scripts/doc-index.ps1 --root ./documents search "invoice" --json
```

Repeat `embed` until `remaining` is zero. Check for `semantic` in each result's `channels` to confirm semantic retrieval. Large indexes take longer because vector search scans all eligible vectors.

Install only the features you need from the checkout. For example, `python -m pip install ".[office,pdf]"` adds Office readers and text PDF support. Use `.[ocr]` for OCR, `.[semantic]` for embeddings, `.[mcp]` for the server or `.[all]` for everything. The extras accept compatible patch releases. For the tested direct versions, install both [reader requirements](doc-index/requirements.txt) and [MCP requirements](doc-index/requirements-mcp.txt). Model files must be provisioned separately. See [runtime paths and setup](doc-index/references/runtime.md).

## Connect an AI client over MCP

From the repository root, install the server in a virtual environment and prepare the sample folder.

```sh
python -m pip install ".[mcp]"
doc-index --root examples/documents init
```

Choose a [configuration for Codex, Claude Desktop or VS Code](doc-index/references/mcp.md) and replace both paths with absolute paths. The client starts `doc-index-mcp --root <folder>` over stdio. Ask it to find “library” and quote the passage with its filename and line numbers.

The default tools cover search, reading, diagnostics and duplicate detection. Add `--allow-update` to enable index updates and embedding batches. Clients may send results to their AI provider. Only connect folders you can share with that provider.

## Codex and privacy

The [Codex skill](doc-index/SKILL.md) lives in the self-contained `doc-index/` directory. Copy that entire directory into your Codex skills directory. A CLI-only installation leaves the skill in the checkout.

Source documents are read-only. The index contains extracted text, filenames, metadata and potentially embeddings. Protect it like the originals. Deleting a source does not erase every stored copy. Run `update`, preview `cache-prune`, then use `cache-prune --apply` only if you intend to remove the listed orphaned Markdown artifacts. Database records and summaries can remain.

Local parsing and search require no cloud LLM. If you ask an agent to summarize or rerank, its provider may receive excerpts. Check your data policy before using confidential files. Parser resource limits do not provide a security sandbox.

## Development

[Performance measurements and benchmark instructions](BENCHMARKS.md)

Run `python -m unittest discover -s doc-index/tests -v`. XLSX, DOC, RTF and MSG checks need their optional readers. The separate Windows OCR check uses the full runtime and Arial. See [contributing](CONTRIBUTING.md) for build and verification steps.

[MIT](LICENSE) covers DocIndex code. Third-party packages and models have their own terms.
