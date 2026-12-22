"""Read and compare the text layer and optional local OCR for one PDF page."""
from __future__ import annotations

import math
from functools import lru_cache
from pathlib import Path
from typing import Any
from unittest.mock import patch

if __package__:
    from . import doc_index as core
    from .text_quality import analyze_text
else:
    import doc_index as core
    from text_quality import analyze_text


@lru_cache(maxsize=1)
def _ocr_reader(artifacts: Path, languages: tuple[str, ...]) -> Any:
    from docling.datamodel.accelerator_options import AcceleratorOptions
    from docling.datamodel.pipeline_options import RapidOcrOptions
    from docling.models.stages.ocr.rapid_ocr_model import RapidOcrModel
    from rapidocr.utils.download_file import DownloadFile

    # A recognition checkpoint without an embedded dictionary can trigger
    # RapidOCR's own download fallback even with local model paths.
    missing = core.UnsupportedParser("RapidOCR requires a complete local model and dictionary")
    with patch.object(DownloadFile, "run", side_effect=missing):
        return RapidOcrModel(
            enabled=True,
            artifacts_path=artifacts,
            options=RapidOcrOptions(backend="onnxruntime", lang=list(languages)),
            accelerator_options=AcceleratorOptions(device="cpu"),
        ).reader


def _check_page(page: int, count: int, config: dict[str, Any]) -> None:
    if count > config["max_pdf_pages"]:
        raise core.ParserError(f"PDF exceeds max_pdf_pages ({count})")
    if type(page) is not int or not 1 <= page <= count:
        raise core.ParserError(f"PDF page must be a one-based integer within the document ({count} pages)")


def ocr_text(path: Path, config: dict[str, Any], page: int) -> str:
    """Render and recognize only the requested one-based page using local models."""
    pdf_config = config["pdf"]
    if not pdf_config["ocr_enabled"]:
        raise core.UnsupportedParser("PDF page OCR requires pdf.ocr_enabled=true")
    artifacts = core.resolve_model_path(
        pdf_config.get("artifacts_path"), "DOC_INDEX_DOCLING_ARTIFACTS", "docling"
    )
    if artifacts is None or not (artifacts / "RapidOcr").is_dir():
        raise core.UnsupportedParser("Local RapidOCR model artifacts are unavailable")
    core.check_source_size(path, config)
    try:
        import pypdfium2 as pdfium

        with pdfium.PdfDocument(path) as document:
            _check_page(page, len(document), config)
            source_page = document[page - 1]
            scale = 3
            width, height = source_page.get_size()
            if (
                not all(math.isfinite(side) and 0 < side <= 50_000_000 for side in (width, height))
                or math.ceil(width * scale) * math.ceil(height * scale) > 50_000_000
            ):
                raise core.ParserError("Rendered PDF page exceeds the 50 megapixel limit or has invalid dimensions")
            bitmap = source_page.render(scale=scale, prefer_bgrx=False)
            reader = _ocr_reader(artifacts, tuple(pdf_config["ocr_languages"]))
            result = reader(bitmap.to_numpy())
            text = "\n".join(result.txts or ()) if result is not None else ""
        core.check_text_size(text, config, subject="PDF page OCR text")
        return text
    except core.ParserError:
        raise
    except ImportError as exc:
        raise core.UnsupportedParser("PDF page OCR requires the local PDFium and RapidOCR runtime") from exc
    except Exception as exc:
        raise core.ParserError(f"PDF page {page} OCR failed: {exc}") from exc


def review_page(
    path: Path, config: dict[str, Any], reader: Any, page: int, *, ocr: bool = False
) -> dict[str, Any]:
    """Review one page of an already opened pypdf reader for the given source."""
    try:
        if reader.is_encrypted:
            raise core.ParserError("encrypted PDF requires a password")
        count = len(reader.pages)
        _check_page(page, count, config)
        text = reader.pages[page - 1].extract_text() or ""
        core.check_text_size(text, config, subject="PDF page text layer")
        layer = {"text": text, "quality": analyze_text(text)}
        recognized = None
        score_delta = None
        recommended_source = "text_layer"
        if ocr:
            recognized_text = ocr_text(path, config, page)
            recognized = {"text": recognized_text, "quality": analyze_text(recognized_text)}
            score_delta = recognized["quality"]["score"] - layer["quality"]["score"]
            if recognized_text.strip() and (not text.strip() or score_delta > 0):
                recommended_source = "ocr"
        return {
            "page": page,
            "page_count": count,
            "text_layer": layer,
            "ocr": recognized,
            "score_delta": score_delta,
            "recommended_source": recommended_source,
        }
    except core.ParserError:
        raise
    except Exception as exc:
        raise core.ParserError(f"PDF page {page} review failed: {exc}") from exc


def review(path: Path, config: dict[str, Any], page: int, *, ocr: bool = False) -> dict[str, Any]:
    """Open a PDF and diagnose a single one-based page."""
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise core.UnsupportedParser("PDF page review requires pypdf") from exc
    try:
        core.check_source_size(path, config)
        with path.open("rb") as stream:
            return review_page(path, config, PdfReader(stream), page, ocr=ocr)
    except core.ParserError:
        raise
    except Exception as exc:
        raise core.ParserError(f"PDF page {page} review failed: {exc}") from exc
