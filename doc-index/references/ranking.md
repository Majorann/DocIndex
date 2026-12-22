# Search ranking

Hybrid search combines keyword, metadata and semantic ranks using weighted reciprocal rank fusion. Each channel contributes its weight divided by 60 plus its one-based rank. The result score is the sum of those contributions. Channels contribute only when they return the result.

| Search option | Default | Effect |
| --- | ---: | --- |
| `--keyword-weight` | 1.0 | Keyword contribution to the result score |
| `--metadata-weight` | 1.0 | Metadata contribution to the result score |
| `--semantic-weight` | 1.0 | Semantic contribution to the result score |
| `--filename-weight` | 0.4 | Filename column weight in FTS5 BM25 |
| `--title-weight` | 0.6 | Section title column weight in FTS5 BM25 |

Weights accept finite numbers from 0.01 to 100 inclusive. The BM25 text weight stays at 1.0. BM25 orders keyword candidates before fusion, so the two BM25 options apply whenever the keyword channel runs. In a single-channel search, adjusting that channel's fusion weight scales its scores while preserving their order. Keep the weights fixed when paging through a query.

With `--explain`, the output includes `fts_match` and `ranking`, which records `rrf_k`, `channel_weights` and `bm25_weights`. Each result includes `channel_ranks` and `channel_contributions`. The contributions are unrounded, while the result score is rounded to eight decimal places.
