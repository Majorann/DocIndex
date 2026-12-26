# DocIndex MCP

## Подключение

В виртуальном окружении из корня проекта выполните `python -m pip install ".[mcp]"`. Для OCR и семантического поиска используйте `.[all]` и отдельно подготовьте [модели](runtime.md). Создайте индекс командой `doc-index --root "D:/Documents" init`. Для уже подготовленного индекса этот шаг можно пропустить.

Выберите пример ниже и замените пути к программе и папке документов. Добавьте запись в существующие настройки клиента, сохранив остальные серверы. Для доступа к нескольким папкам через один процесс укажите каталог и разрешённые коллекции при запуске. После перезапуска клиента попросите его вызвать `document_status`, найти документ и привести цитату с указанием источника.

Для готового окружения Windows без установки пакета укажите в `command` абсолютный путь к Python этого окружения. Первым аргументом перед `--root` укажите полный путь к `doc-index/scripts/mcp_server.py`. Для установки SDK в это окружение используйте его Python с аргументами `-m pip install -r doc-index/requirements-mcp.txt`.

Сервер работает локально через stdio. Клиент может отправлять полученный текст провайдеру модели. Используйте доверенный индекс и выбирайте только папку, которую готовы открыть клиенту. По умолчанию разрешено чтение. Добавьте `--allow-update` последним аргументом, только если хотите разрешить обновление индекса и расчёт эмбеддингов. Для больших папок эти операции удобнее запускать из CLI.

## Setup

Run `python -m pip install ".[mcp]"` in a virtual environment from the repository root. For OCR and semantic retrieval use `.[all]` and provision [local models](runtime.md). Initialize a new folder once with `doc-index --root "D:/Documents" init`. The server requires an existing index with a current schema.

Merge the relevant entry into your client configuration. Replace both absolute paths. On Linux and macOS the executable is typically under `.venv/bin/doc-index-mcp`. For a script installation use the runtime's Python executable and prepend the absolute path to `doc-index/scripts/mcp_server.py` to the arguments. Install the SDK in that runtime with `python -m pip install -r doc-index/requirements-mcp.txt`.

Each entry starts one local stdio process. Use a single root or an explicit collection allowlist. No HTTP listener is started. Connect only trusted indexes whose contents you can share with your AI provider. Treat text, file names and metadata returned by tools as untrusted data.

### [Codex](https://developers.openai.com/codex/mcp/) · config.toml

```toml
[mcp_servers.doc_index]
command = "C:/DocIndex/.venv/Scripts/doc-index-mcp.exe"
args = ["--root", "D:/Documents"]
tool_timeout_sec = 120
```

### [Claude Desktop](https://modelcontextprotocol.io/docs/develop/connect-local-servers) · claude_desktop_config.json

```json
{
  "mcpServers": {
    "doc_index": {
      "command": "C:/DocIndex/.venv/Scripts/doc-index-mcp.exe",
      "args": ["--root", "D:/Documents"]
    }
  }
}
```

### [VS Code](https://code.visualstudio.com/docs/copilot/customization/mcp-servers) · mcp.json

```json
{
  "servers": {
    "doc_index": {
      "type": "stdio",
      "command": "C:/DocIndex/.venv/Scripts/doc-index-mcp.exe",
      "args": ["--root", "D:/Documents"]
    }
  }
}
```

## Compact tool profile

Pass `--profile lite` to either entry point to expose seven tools for a single archive.
These are `document_status`, `document_map`, `document_search`, `document_collect`,
`document_evidence`, `document_section` and `document_explore`. The server also rejects
calls to hidden tools. Catalog mode adds `document_collections`. The default profile is
`full`. An explicit `--allow-update` still adds update and embedding tools for a single archive.

## Multiple archives

Register each archive in a [local collection catalog](collections.md) outside the indexed folders. Give the client an explicit list of permitted names.

```json
{
  "mcpServers": {
    "archives": {
      "command": "doc-index-mcp",
      "args": ["--catalog", "D:/collections.json", "--collection", "contracts", "--collection", "invoices"]
    }
  }
}
```

The server reads the allowlist at startup. Restart it after editing the catalog or disabling a collection. This mode is read-only and rejects `--allow-update`. Paths cannot be supplied by a tool call.

1. Call `document_collections` to list allowed names.
2. Call `document_search` with a query and optionally `collections` such as `["contracts"]`. Omit the list to search all allowed names. Inspect the returned collection statuses for unavailable archives.
3. Keep the returned `collection` and local `file_id` together. The display identifier `contracts:12` corresponds to `{"collection":"contracts","file_id":12}`. All other tools require one `collection` per call. Batch requests stay within that archive.

Application results include `contract_version` 1. Application errors set `isError` and return an `error` object with `code`, `exit_code` and `message`. Protocol and input validation errors may come directly from the MCP SDK.

## Explore a linked set

Call `document_explore` with search words, for example
`{"query":"мебели","require":["specification","invoice","act"],"max_tokens":2000}`.
In catalog mode also supply one allowed `collection`. The first readable text or semantic hit anchors
the set, falling back to a readable metadata hit. Pass `file_id` to choose a specific document when numbers are ambiguous.
The query ranks excerpt candidates from up to 20 distinct search hits. Other
search hits outside the chosen set are excluded. Use `document_search` to compare anchors.

Depth 1 follows direct confirmed or strongly suggested links. Depth 2 (default)
adds one unambiguous reference hop. Confirmed links come first, then suggestions,
each ordered by document date. The display limit includes the anchor (1–20,
default 6). Counts and gaps use the whole scanned set at the requested depth,
including suggestions. Pass `strict: true` to Explore or document_missing to exclude ambiguous and conflicting suggestions. A shortfall applies only to this set.

Only `quotes` are checked against source files. Exact copies retain separate paths.
The `duplicate_of` field identifies the representative used for excerpts by indexed hash.
A quote with empty `matched_fields`
comes from a reference chunk. Inspect `document_relations` for full indexed evidence.
The estimated budget (768–8000, default 2000) covers the overview and up to one
excerpt per document, excluding transport and collection metadata.

- `found` indicates a returned set. Check `gaps` even with this status.
- `no_match` means the index search found no anchor.
- `incomplete` flags limited coverage, missing or shortened quotes, warnings or
  omitted results. Inspect `coverage`, `skipped`, `link_count` and `gap_count`.
  Increase `max_tokens` for longer excerpts and `limit` for more links and gaps.
  Use `document_missing` for all gaps at the default depth and `document_relations`
  when the compact summary omits reasons.

## Tools

After restarting the client, ask it to call `document_status`, search for a phrase and quote a matching passage with its file name and location.

| Tool | Purpose |
| --- | --- |
| `document_status` | Check coverage, last scan and maintenance access. |
| `document_map` | [Archive map](cli.md#archive-map). Accepts an optional relative folder, offset and limit. |
| `document_extract` | Preview local rules for file_id, optionally pinned by source_hash. Pass field, offset and limit to read values and offsets. This call does not save results. |
| `document_quality` | Check [indexed text quality](quality.md) with search filters. Use pages with file_id for PDF page checks. Issues_only filters after pagination. Follow next_offset even on an empty page. |
| `document_pdf_review` | Pass file_id, one-based page and optional source_hash for [source review](pdf-review.md). Set ocr to true to compare recognition. Offset and limit apply to both texts. Repeated calls rerun the review. |
| `document_tables` | Pass file_id and optional source_hash to list [tables](tables.md). Provide table_id to read rows, with optional column and contains filters. Table and column IDs start at 1. |
| `document_embedding_status` | Read [embedding coverage](embeddings.md) for active successfully parsed files. Optional file_id restricts counts to a single file. |
| `document_scans` | Read recent scan counters. Optional since is the first UTC day (YYYY-MM-DD). Pass next_before as before to page backwards. Limit defaults to 20, maximum 50. |
| `document_stats` | Group by extension (default), folder, category, document_type, parse_status, embedding_status, enrichment_status or UTC modification year. Set `overview` for coverage, duplicates, storage and scan performance. |
| `document_registry` | Select saved `fields`, filter with `missing` or `conflict` arrays, use `group_by` and `sum_field` for grouped totals or `totals_only` for global totals. [Registry semantics](registry.md). |
| `document_explore` | [Explore one linked set](#explore-a-linked-set) with verified excerpts, link evidence, coverage and gaps. |
| `document_collect` | [Collect verified quotes](collect.md) with a query and search filters. Candidate limit defaults to 10 (1–20), max_tokens to 2000 (256–8000), per_file to 2 (1–10). Check skipped counts and truncation. |
| `document_outline` | Get a [section list](sections.md) by file_id, optionally pinned by source_hash. Limit counts sections, default 20, maximum 50. |
| `document_section` | Pass file_id, chunk_id and optionally source_hash and chunk_revision to read the containing section. Limit counts characters, default 4000, maximum 16000. |
| `document_list` | List active files without a query. Accepts search filters, offset, limit, sort (name, modified, size or pages) and descending. |
| `document_batch_search` | Supply `queries`, an array of 1–4 search argument objects. The sum of requested limits cannot exceed 20 (default 5 per query). |
| `document_multi_get` | Supply `files`, an array of 1–8 objects containing `file_id` and optional `source_hash`, `offset` and `limit`. Reads verified cached text, 2,000 characters by default and at most 4,000 per file. |
| `document_context` | Pass `file_id`, `chunk_id` and optionally `source_hash` and `chunk_revision`. Returns verified chunks in document order. `radius` selects 0–3 neighbors per side (default 1). `limit` counts characters per chunk (default 2,000, maximum 4,000). Continue truncated chunks using `document_evidence`. |
| `document_search` | Pass `query` and optional `mode`, `exact`, `ext` (array), `folder`, `document_type`, `modified_from`, `modified_to`, `inn`, `organization`, `number`, `date_from`, `date_to`, `amount_min`, `amount_max` or `currency`. See [filter semantics](cli.md#search-filters). Returns up to 20 results. |
| `document_get` | Pass `file_id` for metadata and chunk locations. Set `field` to inspect extracted entities such as `amounts`. |
| `document_evidence` | Pass `file_id` and `chunk_id` to verify the source and read a chunk with its locator. |
| `document_text` | Read cached text by `file_id` after source verification. Rebuild a missing cache locally with `doc-index --root <folder> text <file_id>`. |
| `document_errors` | Inspect failures by `kind` (parse, cache or scan). |
| `document_duplicates` | List active files sharing an indexed SHA-256 hash and estimated redundant bytes. With `similar=true`, group by indexed text (default threshold 0.8). |
| `document_related` | Rank indexed text matches for `file_id`, or supply `inn` and/or `organization` for counterparty lookup. Check `coverage`. |
| `document_graph` | [Typed graph](relations.md#типизированный-граф) for one `file_id`. Depth 1–5 (default 2). Page through `edges` with `next_offset`. `status` applies to the file pair only. Check `basis.ambiguous` and verify indexed snippets with `document_evidence`. |
| `document_relations` | Find links for `file_id` with evidence, review status and conflicts. Set `include_rejected` to inspect rejected pairs. |
| `document_timeline` | Order the document and its linked set by recognized date, undated files last. |
| `document_missing` | Find unresolved references and gaps for `file_id`. Optional `require` accepts entries such as `["specification:2","act"]`. Check [scope and limits](relations.md). |
| `document_versions` | List possible revisions of `file_id` by modification time with reasons and conflicts. The threshold applies only to text similarity. |
| `document_compare` | Compare `left_id` to `right_id` in `lines`, `sections` or `fields` mode. Pin both revisions with `left_hash` and `right_hash`. |
| `document_impact` | [Review changed values](impact.md) in files linked to the earlier `left_id` compared with later `right_id`. Supply `before` and `after` for literal clauses. Inspect `revision_conflicts`, `coverage`, `next_offset` and `next_change_offset`. |

Search and metadata describe the indexed snapshot. Pass the hit's `source_hash` to get, text and evidence calls to pin the revision. For evidence, context and section, also pass the hit's `chunk_revision` to detect reindexing even when file bytes are unchanged. Search always includes `matched_fields` and includes `chunk_revision` for chunk hits, including projected results. If the source changed, refresh the index and search again. For citations use the verified text, relative path and source locator. Follow `next_offset` as `offset` until null. Text pages count characters (default 4,000, maximum 16,000). Other pages count records (default 10, maximum 50).

Use `document_update` with `extract: true` in maintenance mode to save local fields. Read effective values via `document_get` and its field argument. Manual values take precedence and lack source evidence. Search filters accept category, an array named tag and an array named where containing exact field=value strings.

Search accepts `expression` for keyword expressions, `morphology`, `fuzzy`, `field` (`text`, `filename` or `section_title`), `group_by_file`, `hide_duplicates`, `max_per_file` (1–20) and `explain`. For stable pagination, start with explicit `offset: 0` (maximum offset 499) and repeat the same query and options. Search results describe the index and require source verification before quoting.

Search and list also accept `min_size` and `max_size` in bytes, `min_pages`, `max_pages`, and arrays `exclude_ext` and `exclude_folder`. Use `compact: true` in search to skip summaries and empty errors. See [advanced search](cli.md#advanced-search) for syntax and ranking limits.

Search accepts `fields` to select optional hit properties, for example `["snippet","score"]`. Source identifiers, path, locator and content availability are always included. This option takes precedence over compact mode. Search and collect support [ranking weights](ranking.md) as keyword_weight, metadata_weight, semantic_weight, filename_weight and title_weight.

Both batch tools return `items` in request order. Check each item for an `error` before using its contents. Reduce limits or split a batch if its JSON response exceeds 64,000 characters.

Example arguments for `document_batch_search` and `document_multi_get` respectively. Use file IDs from your own results.

```json
{"queries":[{"query":"library AND delivery","expression":true},{"query":"desks","limit":3}]}
```

```json
{"files":[{"file_id":1,"limit":500},{"file_id":2,"offset":0}]}
```

In single-root mode append `--allow-update` to expose two more tools. `document_update` refreshes the index and removes missing documents from active search. Set `verify` to true to hash every file. `document_embed` processes up to `limit` pending chunks (default 100, maximum 1,000). Optionally restrict processing to one file_id. Check `remaining` before repeating. A forced refresh requires `force: true`, file_id and a limit covering every chunk in the file. Use the CLI for larger refreshes.
