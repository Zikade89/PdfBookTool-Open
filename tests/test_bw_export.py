"""Tests for the in-house monochrome export (built-in exporter's 单色TIFF, reproduced)."""

from __future__ import annotations

from pathlib import Path

import fitz
import pytest
from PIL import Image

from pdf_book_tool.services.bw_export import (
    DEFAULT_DPI,
    export_monochrome_tiffs,
    monochrome,
    otsu_threshold,
)

PAGE = fitz.paper_rect("a5")


def _text_page_pdf(path: Path, pages: int = 2) -> Path:
    document = fitz.open()
    for number in range(1, pages + 1):
        page = document.new_page(width=PAGE.width, height=PAGE.height)
        page.insert_text((60, 120), f"Chapter {number}", fontsize=28)
        for line in range(12):
            page.draw_line(
                fitz.Point(60, 160 + line * 18), fitz.Point(360, 160 + line * 18), width=1.5
            )
    document.save(path)
    document.close()
    return path


def test_export_writes_group4_tiff_named_by_page_number(tmp_path: Path) -> None:
    source = _text_page_pdf(tmp_path / "book.pdf", pages=2)
    rendered = export_monochrome_tiffs(source, tmp_path / "images", dpi=DEFAULT_DPI)

    assert [item.path.name for item in rendered] == ["000001.tif", "000002.tif"]
    with Image.open(rendered[0].path) as image:
        assert image.mode == "1"
        assert image.tag_v2[259] == 4  # CCITT G4, the format built-in exporter writes
        assert image.info["dpi"][0] == pytest.approx(DEFAULT_DPI, abs=1)
        # Page size x dpi, exactly like built-in exporter (595 pt -> 2479 px at 300 dpi).
        assert image.width == pytest.approx(PAGE.width / 72 * DEFAULT_DPI, abs=2)
        assert image.height == pytest.approx(PAGE.height / 72 * DEFAULT_DPI, abs=2)
        colours = {value: count for count, value in image.getcolors(maxcolors=2) or []}
        assert 0 in colours and 255 in colours  # both ink and paper present
        ink = colours[0] / (image.width * image.height)
        assert 0.005 < ink < 0.6


def test_page_subset_uses_page_numbers(tmp_path: Path) -> None:
    source = _text_page_pdf(tmp_path / "book.pdf", pages=4)
    rendered = export_monochrome_tiffs(source, tmp_path / "images", pages=[3], dpi=150)
    assert [item.path.name for item in rendered] == ["000003.tif"]


def test_otsu_splits_a_bimodal_histogram() -> None:
    histogram = [0] * 256
    histogram[40] = 500
    histogram[220] = 800
    threshold = otsu_threshold(histogram)
    assert 40 <= threshold < 220


def test_monochrome_reports_the_threshold_it_used(tmp_path: Path) -> None:
    document = fitz.open()
    page = document.new_page(width=PAGE.width, height=PAGE.height)
    page.draw_rect(fitz.Rect(40, 40, PAGE.width - 40, PAGE.height - 40), fill=(0.9, 0.9, 0.9))
    binary, threshold = monochrome(page, dpi=100)
    assert 0 <= threshold <= 255
    assert binary.mode == "1"
    # A 90% grey fill must stay paper-white: binarisation is not allowed to dither.
    colours = {value: count for count, value in binary.getcolors(maxcolors=2) or []}
    assert colours.get(0, 0) < 0.05 * binary.width * binary.height
    document.close()


def test_no_dithering_is_used(tmp_path: Path) -> None:
    """built-in exporter's output is a clean threshold, so mid-grey must not turn into noise."""
    document = fitz.open()
    page = document.new_page(width=200, height=200)
    page.draw_rect(fitz.Rect(0, 0, 200, 200), fill=(0.5, 0.5, 0.5))
    binary, _ = monochrome(page, dpi=72)
    document.close()
    colours = {value: count for count, value in binary.getcolors(maxcolors=2) or []}
    assert colours.get(0, 0) < 0.02 * 200 * 200 or colours.get(255, 0) < 0.02 * 200 * 200
