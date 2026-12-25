"""TOC page detection, first-page estimation and text-layer entry parsing."""

from __future__ import annotations

from pathlib import Path

import fitz
import pytest

from pdf_book_tool.services.toc_pages import (
    detect_toc_pages,
    estimate_level,
    extract_page_lines,
    parse_entry_line,
    parse_page_number,
    read_text_layer_entries,
    scan_pages,
)
from pdf_book_tool.ui.toc_workbench_dialog import _parse_pages

TOC_TEXT = """目　录

第一章　导论 …………………………………… 1
第一节　问题的提出 …………………………… 3
第二章　文献综述 ……………………………… 12
第三章　研究方法 ……………………………… 25
"""


def _book(path: Path, *, with_text_layer: bool = True) -> Path:
    """Cover, TOC, then 30 numbered body pages so printed pages up to 25 fit."""

    with fitz.open() as document:
        document.new_page()  # cover (page 1)
        toc = document.new_page()  # page 2
        if with_text_layer:
            toc.insert_textbox(
                fitz.Rect(60, 60, 500, 500), TOC_TEXT, fontsize=11, fontname="china-s"
            )
        for printed in range(1, 31):
            page = document.new_page()
            if with_text_layer:
                page.insert_text((72, 90), "正文内容", fontsize=12, fontname="china-s")
                page.insert_text((300, 760), str(printed), fontsize=10)
        document.save(path)
    return path


def test_detects_the_toc_page_from_a_text_layer(tmp_path: Path) -> None:
    pdf = _book(tmp_path / "book.pdf")

    detection = detect_toc_pages(pdf)

    assert detection.toc_pages == (2,)
    assert detection.has_text_layer is True
    assert "已找到目录页 2" in detection.notes


def test_first_page_is_estimated_from_the_footer_number(tmp_path: Path) -> None:
    pdf = _book(tmp_path / "book.pdf")

    detection = detect_toc_pages(pdf)

    # Body page carrying printed page 1 is the PDF page right after the TOC.
    assert detection.first_page == 3
    assert "正文第一页" in detection.notes


def test_scanned_pdf_yields_no_pages_and_says_so(tmp_path: Path) -> None:
    pdf = _book(tmp_path / "scan.pdf", with_text_layer=False)

    detection = detect_toc_pages(pdf)

    assert detection.toc_pages == ()
    assert detection.has_text_layer is False
    assert "没有文本层" in detection.notes
    assert detection.first_page == 1


def test_scan_pages_reads_every_requested_page(tmp_path: Path) -> None:
    pdf = _book(tmp_path / "book.pdf")

    scans = scan_pages(pdf, limit=3)

    assert [scan.page for scan in scans] == [1, 2, 3]
    assert scans[1].toc_lines >= 4 and scans[1].heading is True
    assert scans[0].has_text is False


@pytest.mark.parametrize(
    "line,expected",
    [
        ("第一章　导论 ……………………………… 1", ("第一章　导论", 1)),
        ("后记 ................. 288", ("后记", 288)),
        ("参考文献/300", ("参考文献", 300)),
        ("目　录", None),
        ("目录", None),
        ("正文内容", None),
        ("第一章　导论 12", ("第一章　导论", 12)),
    ],
)
def test_entry_line_parsing(line: str, expected: tuple[str, int] | None) -> None:
    assert parse_entry_line(line) == expected


def test_levels_follow_chapter_and_section_numbering() -> None:
    assert estimate_level("第一章 导论", 1) == 1
    assert estimate_level("第一节 问题的提出", 1) == 2
    assert estimate_level("1.1 背景", 2) == 2
    assert estimate_level("普通条目", 2) == 2
    assert estimate_level("普通条目", 1) == 1


def test_text_layer_entries_map_printed_pages_to_pdf_pages(tmp_path: Path) -> None:
    pdf = _book(tmp_path / "book.pdf")

    candidates = read_text_layer_entries(pdf, (2,), first_page=3)

    assert [(item.title, item.page) for item in candidates] == [
        ("第一章　导论", 3),
        ("第一节　问题的提出", 5),
        ("第二章　文献综述", 14),
        ("第三章　研究方法", 27),
    ]
    assert [item.level for item in candidates] == [1, 2, 1, 1]
    assert all(item.source == "text-layer" for item in candidates)


def test_text_layer_entries_skip_pages_outside_the_document(tmp_path: Path) -> None:
    pdf = _book(tmp_path / "book.pdf")

    candidates = read_text_layer_entries(pdf, (2,), first_page=200)

    assert candidates == ()


@pytest.mark.parametrize(
    "text,expected",
    [
        ("5,6", {5, 6}),
        ("5-7", {5, 6, 7}),
        ("10，11-12", {10, 11, 12}),
        ("", set()),
    ],
)
def test_page_range_parsing(text: str, expected: set[int]) -> None:
    assert _parse_pages(text, 100) == expected


def test_page_range_parsing_rejects_garbage() -> None:
    with pytest.raises(ValueError, match="无法识别"):
        _parse_pages("abc", 100)
    with pytest.raises(ValueError, match="范围写反了"):
        _parse_pages("9-3", 100)


@pytest.mark.parametrize("token,value", [
    ("123", 123), ("二八", 28), ("一〇三", 103), ("一零三", 103),
    ("一O三", 103), ("二七〇", 270), ("五七九", 579),
    ("十", 10), ("十一", 11), ("二十", 20), ("二十八", 28),
    ("一百零三", 103), ("一百〇三", 103), ("三百二十一", 321),
    ("", None), ("正文", None), ("〇", None), ("10000", None),
])
def test_parse_page_number(token: str, value: int | None) -> None:
    assert parse_page_number(token) == value


def test_traditional_heading_and_entries(tmp_path: Path) -> None:
    path = tmp_path / "traditional.pdf"
    with fitz.open() as document:
        page = document.new_page()
        page.insert_text((60, 60), "目錄", fontname="china-s")
        page.insert_text((60, 90), "卷第一 …… 二八", fontname="china-s")
        page.insert_text((60, 120), "附錄 一百零三", fontname="china-s")
        for _ in range(110):
            document.new_page()
        document.save(path)
    assert detect_toc_pages(path).toc_pages == (1,)
    assert parse_entry_line("卷第一 …… 二八") == ("卷第一", 28)
    assert [(item.title, item.page) for item in read_text_layer_entries(path, (1,), first_page=1)] == [
        ("卷第一", 28), ("附錄", 103),
    ]


@pytest.mark.parametrize("two_bands", [False, True])
def test_vertical_ocr_column_order_and_entries(tmp_path: Path, two_bands: bool) -> None:
    path = tmp_path / "vertical.pdf"
    columns = [("目錄", 540, 60), ("卷第一⋯⋯二八", 500, 60)]
    if two_bands:
        columns += [("附錄⋯⋯三十", 540, 540), ("後記⋯⋯四十", 500, 540)]
    else:
        columns += [("附錄⋯⋯三十", 460, 60)]
    with fitz.open() as document:
        page = document.new_page(width=595, height=842)
        for content, x, start_y in columns:
            for index, char in enumerate(content):
                page.insert_text((x, start_y + index * 19), char, fontsize=12, fontname="china-s")
        for _ in range(45):
            document.new_page()
        document.save(path)
    with fitz.open(path) as document:
        lines = extract_page_lines(document[0])
    assert lines == [content for content, _, _ in columns]
    expected = [("卷第一", 28), ("附錄", 30)]
    if two_bands:
        expected.append(("後記", 40))
    assert [(item.title, item.page) for item in read_text_layer_entries(path, (1,), first_page=1)] == expected


def test_vertical_ocr_uses_widest_eligible_band_gap(tmp_path: Path) -> None:
    path = tmp_path / "narrow_band_gap.pdf"
    upper = "甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳"
    lower = "天地玄黃宇宙洪荒"
    with fitz.open() as document:
        page = document.new_page(width=420, height=595.4)
        for content, start_y in ((upper[:8], 235), (upper[8:], 293), (lower, 366)):
            for index, char in enumerate(content):
                page.insert_text((350, start_y + index * 5), char, fontsize=12, fontname="china-s")
        document.save(path)
    with fitz.open(path) as document:
        assert extract_page_lines(document[0]) == [upper, lower]
