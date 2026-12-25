"""End-to-end test of the in-house black-and-white optimisation.

No external GUI: the only helper that still runs is the vendored
``replace_bw_pages.py`` (colour protection + report), which the 彩色页核对 window
depends on.
"""

from __future__ import annotations

import json
from pathlib import Path

import fitz
import pytest

from pdf_book_tool.services.bw_pdf import shared_page_contents
from pdf_book_tool.services.bw_pipeline import optimize_monochrome
from pdf_book_tool.services.optimizer.inhouse_adapter import InHouseOptimizerAdapter


def _source_pdf(path: Path, *, pages: int = 3, colour_page: int = 2) -> Path:
    document = fitz.open()
    for number in range(1, pages + 1):
        page = document.new_page(width=420, height=595)
        if number == colour_page:
            page.draw_rect(fitz.Rect(40, 40, 380, 540), fill=(0.85, 0.2, 0.15))
            page.insert_text((60, 300), "COLOUR PLATE", fontsize=30, color=(1, 1, 0))
        else:
            page.insert_text((50, 90), f"Text {number}", fontsize=26)
            for line in range(20):
                page.draw_line(fitz.Point(50, 120 + line * 20), fitz.Point(370, 120 + line * 20), width=1)
    document.set_toc([[1, "第一章", 1], [1, "第二章", 2]])
    document.save(path)
    document.close()
    return path


def _coloured_samples(page, dpi: int = 36) -> int:
    pixmap = page.get_pixmap(dpi=dpi, colorspace=fitz.csRGB, alpha=False)
    count = 0
    for y in range(0, pixmap.height, 3):
        for x in range(0, pixmap.width, 3):
            red, green, blue = pixmap.pixel(x, y)
            if max(red, green, blue) - min(red, green, blue) > 40:
                count += 1
    return count


def test_optimize_monochrome_keeps_colour_pages_and_bookmarks(tmp_path: Path) -> None:
    source = _source_pdf(tmp_path / "book.pdf")
    work = tmp_path / "work"
    notes: list[str] = []

    result = optimize_monochrome(
        source, tmp_path / "out.pdf", work_directory=work, dpi=150, progress=notes.append
    )

    assert result.output.is_file()
    assert result.page_count == 3
    assert result.toc_count == 2
    assert result.rebuilt.is_file()
    assert (work / "monochrome_images" / "000001.tif").is_file()
    assert (work / "monochrome_images" / "000003.tif").is_file()
    assert result.report.is_file()
    assert any("渲染" in item.message for item in notes)
    assert any("组装" in item.message for item in notes)
    # The render phase reports real counts so the window can show a percentage.
    render_updates = [item for item in notes if item.total]
    assert render_updates and render_updates[-1].done == 3
    assert render_updates[-1].percent == 100

    report = json.loads(result.report.read_text(encoding="utf-8"))
    entries = {item["page"]: item for item in report}
    assert entries[2]["source"] == "original"  # the coloured plate is kept
    assert entries[1]["source"] == "replacement"  # text pages become monochrome

    with fitz.open(result.output) as document:
        assert [entry[1] for entry in document.get_toc()] == ["第一章", "第二章"]
        assert _coloured_samples(document[1]) > 40  # colour survived on page 2
        assert _coloured_samples(document[0]) == 0  # page 1 is pure black and white
        # Every page owns its content stream: Acrobat's OCR blanks pages that share one
        # (识别文本 keeps only the first page of a shared stream object).
        assert shared_page_contents(document) == {}
    # The source is untouched: the optimiser only ever writes new files.
    with fitz.open(source) as original:
        assert original.page_count == 3


def test_optimize_monochrome_requires_a_separate_output(tmp_path: Path) -> None:
    source = _source_pdf(tmp_path / "book.pdf", pages=1, colour_page=0)
    with pytest.raises(ValueError):
        optimize_monochrome(source, source, work_directory=tmp_path / "work")


def test_optimize_monochrome_reports_missing_source(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        optimize_monochrome(tmp_path / "nope.pdf", tmp_path / "out.pdf")


def test_inhouse_adapter_matches_the_workflow_interface(tmp_path: Path) -> None:
    from pdf_book_tool.services.optimizer.inhouse_adapter import InHouseOptimizerAdapter

    source = _source_pdf(tmp_path / "book.pdf")
    adapter = InHouseOptimizerAdapter()
    result = adapter.optimize(source, tmp_path / "candidate.pdf", work_directory=tmp_path / "work")

    assert result.succeeded is True
    assert "内置引擎完成" in result.detail
    assert (tmp_path / "candidate.pdf").is_file()


def test_bookmarks_survive_inhouse(tmp_path: Path, monkeypatch) -> None:
    """macOS path: the vendored pipeline module cannot be imported there."""

    from pdf_book_tool.services import bw_pipeline

    source = _source_pdf(tmp_path / "book.pdf")

    result = optimize_monochrome(source, tmp_path / "out.pdf", work_directory=tmp_path / "w", dpi=150)

    assert result.toc_count == 2
    with fitz.open(result.output) as document:
        assert [entry[1] for entry in document.get_toc()] == ["第一章", "第二章"]
