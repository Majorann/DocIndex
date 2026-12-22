# PDF page review

```sh
doc-index pdf-review 7 2 --json
doc-index pdf-review 7 2 --ocr --json
```

Use the file ID from search, list or errors. The review checks the source hash and parser configuration before and after the isolated operation. A PDF with no indexed chunks can still be reviewed if its revision was recorded. Pass `--source-hash` to pin a specific revision.

Page review reads the text layer of one PDF page through pypdf. Page numbers start at 1. The source file and index remain unchanged. The review returns full extracted text up to the configured per-result `max_text_bytes` limit.

The response contains `page`, `page_count`, `text_layer`, `ocr`, `score_delta`, and `recommended_source`. Each available source includes `text` and `quality`. Quality includes a score from 0 to 100, a language estimate, issue codes, and measurements. Without OCR, `ocr` and `score_delta` are null and the recommendation is `text_layer`.

When explicitly requested and enabled by `pdf.ocr_enabled`, OCR renders the selected page at 216 dpi and runs RapidOCR on the result. The score delta is the OCR score minus the text-layer score. The recommendation is `ocr` if OCR returns nonblank text and either the text layer is blank or the OCR score is strictly higher. Equal scores retain the text layer. These heuristics estimate text quality and do not verify transcription accuracy against the page image.

OCR uses the locally installed PDFium and Docling RapidOCR runtime. The OCR models must already be under the `RapidOcr` subdirectory of the resolved Docling artifact directory. Recognition uses only the first entry in `pdf.ocr_languages`, which must be supported by Docling RapidOCR. The standard setup fetches models for `cyrillic`. Missing models or runtimes produce an error. Review uses no network services or model downloads.

The parser worker applies its timeout and memory limits. Review also checks the configured source size and PDF page-count limits, rejects encrypted input that requires a password, and limits the rendered page to 50 megapixels.

## Optional selective OCR while indexing

For the pypdf parser only, set `parser` to `"pypdf"`, `ocr_enabled` to true and `selective_ocr` to true inside the existing `pdf` configuration object. This opt-in setting is separate from the default Docling pipeline. It changes the PDF and ZIP pipeline fingerprints. The next update reparses affected files and their embeddings and enriched metadata will need refreshing. A missing OCR runtime or failed OCR pass can cause a parse failure. Try a read-only review first.

Selective processing recognizes only pages flagged by the text heuristics. It keeps the original text layer unless a nonblank OCR result improves the score or the layer is empty. A page with a plausible text layer and additional scanned regions can therefore be missed. PDF chunk locators record the extraction method on newly parsed files. For Docling, `method=docling` identifies the pipeline without claiming any particular region came from OCR. Older locators can lack the method.
