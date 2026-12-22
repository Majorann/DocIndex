# Custom fields

A custom field schema maps each field name to its settings.

```json
{
  "invoice_number": {"type": "string", "regex": "Invoice #([A-Z0-9-]+)"},
  "amount": {"type": "number", "regex": "Amount: ([0-9]+[.,][0-9]{2})", "multiple": true},
  "issue_date": {"type": "date", "regex": "Issued: ([0-9]{4}-[0-9]{2}-[0-9]{2})"},
  "department": {"type": "string"}
}
```

Field names start with a lowercase ASCII letter and use lowercase ASCII letters, digits and single underscores between segments. Each name may contain up to 64 characters. A schema may define up to 64 fields.

- `type` is required. `string` trims surrounding whitespace and requires a nonempty value. `number` accepts a signed decimal with a dot or comma separator and returns a canonical decimal string. Numeric strings with grouping separators or exponents are invalid. Manual and AI input may also supply a finite JSON number. `date` accepts a valid calendar date in `YYYY-MM-DD` form.
- `regex` is optional and uses Python regular expression syntax. With one capturing group, its text supplies the value and offsets. With zero capturing groups, the full match supplies both. Use noncapturing groups for structure. Empty matches, unmatched optional captures and values that fail normalization are skipped. Fields without a regex are available for manual or AI input.
- `multiple` is optional and defaults to `false`. A scalar field returns its first valid occurrence per input text. A multiple field returns one record per valid occurrence, including repeated values. For manual or AI input, call `normalize` for each entry.

`compile_fields(spec)` returns a read-only schema. Access `schema[name].multiple` to determine cardinality. `normalize(name, value, schema)` returns the normalized string for one value and raises `ValueError` on invalid input.

`extract(text, schema)` returns records ordered by their start position, using schema order to break ties. Each record contains `field`, `value`, `raw`, `start` and `end`. The offsets are Python character indices and `raw == text[start:end]`. `extract_many(texts, schema)` takes a list of strings and returns a list of record lists in the same order, with offsets relative to each input text.

Regex matching runs in a local subprocess with a three-second timeout per batch. A regex batch supports up to 10,000 texts, 1,000,000 characters in total and 10,000 examined matches. Expressions support up to 512 characters and individual values up to 4,096 characters. A batch that exceeds its limits or times out raises `ValueError` without returning partial results.
