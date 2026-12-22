"""Opt-in Docling/RapidOCR integration smoke test for the dedicated runtime."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


SCRIPT = Path(__file__).parents[1] / "scripts" / "doc_index.py"
SPEC = importlib.util.spec_from_file_location("doc_index_ocr_smoke", SCRIPT)
assert SPEC and SPEC.loader
doc_index = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = doc_index
SPEC.loader.exec_module(doc_index)


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="doc-index-ocr-") as temporary:
        root = Path(temporary)
        image = Image.new("RGB", (1800, 900), "white")
        drawing = ImageDraw.Draw(image)
        font = ImageFont.truetype(r"C:\Windows\Fonts\arial.ttf", 72)
        drawing.multiline_text(
            (100, 160),
            "ООО Абрис Торг\nДоговор 155 000 рублей",
            font=font,
            fill="black",
            spacing=40,
        )
        image.save(root / "scan.pdf", "PDF", resolution=200.0)
        image.save(root / "photo.jpg", quality=95)
        image.save(root / "image.png")
        second_page = Image.new("RGB", image.size, "white")
        ImageDraw.Draw(second_page).text((100, 160), "Накладная поставщика", font=font, fill="black")
        image.save(root / "pages.tiff", save_all=True, append_images=[second_page])

        initialized = doc_index.init_index(root)
        if initialized["parsed"] != 4:
            raise AssertionError((initialized, doc_index.list_errors(root)))
        search = doc_index.search_index(root, "Абрис Торг", 5)
        hits = {hit["relative_path"]: hit for hit in search["results"]}
        pdf = hits["scan.pdf"]
        assert pdf["source_locator"] == {"kind": "pdf_page", "page": 1, "method": "docling"}, pdf
        for name in ("photo.jpg", "image.png", "pages.tiff"):
            assert hits[name]["source_locator"] == {"kind": "image_frame", "frame": 1}, search
        page = doc_index.search_index(root, "поставщика", 5, mode="keyword")["results"][0]
        assert page["source_locator"] == {"kind": "image_frame", "frame": 2}, page
        first = doc_index.get_full_text(root, pdf["file_id"])
        second = doc_index.get_full_text(root, pdf["file_id"])
        assert "<!-- source_page: 1 -->" in first["text"]
        assert first["cached"] is False
        assert second["cached"] is True
        print(
            json.dumps(
                {
                    "parsed": initialized["parsed"],
                    "search_mode": search["mode"],
                    "locator": pdf["source_locator"],
                    "image_files": len(hits) - 1,
                    "cache_reused": second["cached"],
                },
                ensure_ascii=False,
            )
        )


if __name__ == "__main__":
    main()
