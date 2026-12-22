# Optional keyword expansion

Ordinary keyword queries use the original terms. Add any combination of the following options to include alternatives in the FTS5 OR query. They require no new packages or reindexing.

```sh
doc-index search "договор поставки" --morphology
doc-index search "догвоор" --fuzzy
doc-index search "ндс" --synonyms synonyms.json
```

- `--morphology` compares Russian and English words using common endings and treats е and ё as equivalent. For example, договор can match договором and поставки can match поставок. This is heuristic stemming. It can miss irregular forms or include unrelated words sharing a stem.
- `--fuzzy` looks for one insertion, deletion, substitution or adjacent transposition in words of at least five letters. The first two letters must match after е/ё normalization. The original term remains in the query.
- `--synonyms PATH` reads a UTF-8 JSON object with case-insensitive, one-way mappings. Each key is a single query term. Each alternative is matched as a literal FTS phrase. To support reverse lookup, add a separate key. Expansion runs once on the original terms.

```json
{
  "ндс": ["налог на добавленную стоимость"],
  "договор": ["контракт", "соглашение"]
}
```

The dictionary accepts up to 5,000 keys and 1–16 alternatives per key. Keys and phrases are limited to 128 characters each. Phrases must contain words and cannot contain double quotes or NUL.

## Coverage and cost

Automatic expansion uses a connection-local temporary FTS5 vocabulary over the existing chunk index. The vocabulary spans the whole index, including file names and headings. Search filters still apply to returned results. Automatic expansion skips numbers, compound terms, mixed alphabets and terms longer than 64 characters.

For each query term, the lookup scans at most 1,024 vocabulary entries per prefix variant. The prefix uses up to four letters for stemming or two for typo matching, with separate variants for е and ё. Frequent prefixes can exhaust this budget before a relevant word is reached. The lookup keeps up to 12 candidates per term, preferring normalized spellings, then stems, then typo matches. Within each group, more frequent candidates come first. The query accepts up to 20 original terms and adds at most 60 alternatives across all terms, including synonyms.
