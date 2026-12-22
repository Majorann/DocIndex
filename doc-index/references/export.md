# Report export

Tabular registry exports start with file ID and relative path. Each selected field has a column with currency and role alongside it when present. Multiple values share one JSON array cell. Grouped sums use one row per group, currency and role. A totals-only export repeats the document totals on each subtotal row. Tabular `extract` output uses one row per extracted item. For reports with extra sections such as `stats --overview`, select JSON to include all sections.

DocIndex supports `json`, `jsonl`, `csv`, `markdown`, and `xlsx`. Text formats use standard output when the output path is omitted or set to `-`. File exports use a new path and fail if it already exists. XLSX requires an output path and the optional `openpyxl` package.

JSON includes the full report envelope and pagination fields. Row formats take the first array among `results`, `groups`, `changes`, `files`, `rows`, and `errors`, in that order. If none is present, the report object becomes a single row. JSONL preserves the types and structure of individual records. CSV, Markdown, and XLSX use the union of record keys as columns, wrap scalar records in a `value` column, and serialize nested values as JSON in cells. Missing and null values appear as blank cells.

CSV prefixes formula-like text with an apostrophe to protect spreadsheet readers. XLSX stores text as literal strings, including decimal values and integers beyond Excel's exact decimal precision. It rejects reports exceeding Excel worksheet dimensions or cell text limits and cells that contain invalid XML characters. Markdown escapes table delimiters and markup characters and renders line breaks within cells.
