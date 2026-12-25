"""End-to-end: a PDG archive becomes a PDF, honestly."""

from __future__ import annotations

from pathlib import Path
import struct

import fitz
import pytest

from pdg_fixtures import (
    bmp_bytes,
    bookinfo_bytes,
    bookcontents_bytes,
    broken_html_bytes,
    encrypted_pdg_bytes,
    jpeg_bytes,
    make_zip,
    png_bytes,
    sample_book,
)

from pdf_book_tool.services.bw_pdf import shared_page_contents
from pdf_book_tool.services.pdg.converter import ConversionError, convert
from pdf_book_tool.services.pdg.pages import PageKind


def _page_names(report) -> list[str]:
    return [Path(page.name).name for page in report.pages]


def test_conversion_orders_pages_and_names_the_book(tmp_path: Path) -> None:
    source = sample_book(tmp_path / "14673739.zip", title="钢琴  考级曲集", ssid="14673739")
    report = convert(source, tmp_path / "out")

    assert report.page_count == 6
    assert _page_names(report) == [
        "cov001.pdg",
        "!00001.pdg",
        "000001.pdg",
        "000002.pdg",
        "000003.pdg",
        "cov002.pdg",
    ]
    assert report.output.name == "钢琴  考级曲集_14673739.pdf"
    assert report.output.parent == tmp_path / "out"
    assert report.skipped == ()
    assert report.first_body_page == 3

    with fitz.open(report.output) as document:
        assert document.page_count == 6
        assert document.metadata["title"] == "钢琴  考级曲集"
        assert document.metadata["author"] == "编委会"
        widths = {round(page.rect.width, 3) for page in document}
        assert len(widths) == 1, "全书页宽必须统一"
        # Acrobat「识别文本」会把共用内容流的书整本变白，这里必须没有共用对象。
        assert shared_page_contents(document) == {}


def test_directory_becomes_page_mapped_candidates_and_text(tmp_path: Path) -> None:
    source = sample_book(tmp_path / "book.zip")
    report = convert(source, tmp_path / "out")

    assert [entry.printed_page for entry in report.contents] == [1, 2]
    assert [candidate.page for candidate in report.candidates] == [3, 4]
    text = next(path for path in report.sidecars if path.name.endswith(".目录.txt"))
    body = text.read_text(encoding="utf-8")
    assert "第一章  起点\t3" in body
    assert "正文首页 = PDF 第 3 页" in body
    info = next(path for path in report.sidecars if path.name.endswith(".bookinfo.txt"))
    assert "书名=" in info.read_text(encoding="utf-8")


def test_encrypted_and_broken_pages_are_reported_not_hidden(tmp_path: Path) -> None:
    source = make_zip(
        tmp_path / "mixed.zip",
        {
            "cov001.pdg": jpeg_bytes(),
            "000001.pdg": encrypted_pdg_bytes(type_char="D"),
            "000002.pdg": broken_html_bytes(),
            "000003.pdg": encrypted_pdg_bytes(type_char="J", width=1793, height=2551),
            "bookinfo.dat": bookinfo_bytes("混合类型", "12345"),
        },
    )
    report = convert(source, tmp_path / "out")

    assert report.page_count == 1
    assert [page.kind.value for page in report.pages] == ["jpeg"]
    assert len(report.skipped) == 3
    assert len(report.needs_decoder) == 2
    assert "含 2 页受加密保护的页面已跳过" in report.summary()
    reasons = {Path(page.name).name: page.reason for page in report.skipped}
    assert "加密 PDG" in reasons["000001.pdg"]
    assert "1120×1568" in reasons["000001.pdg"]
    assert "坏页" in reasons["000002.pdg"]


def test_cbz_archive_imports_plain_pages(tmp_path: Path) -> None:
    source = make_zip(tmp_path / "plain.cbz", {"000001.pdg": jpeg_bytes()})
    report = convert(source, tmp_path / "out")
    assert report.page_count == 1
    assert report.skipped == ()


def test_hh_wrapped_jpeg_is_unwrapped_and_converted(tmp_path: Path) -> None:
    jpeg = jpeg_bytes(size=(600, 800))
    wrapped = bytearray(encrypted_pdg_bytes(width=600, height=800, type_char="J", payload=jpeg))
    struct.pack_into("<I", wrapped, 0x14, 24)
    source = make_zip(
        tmp_path / "wrapped.zip",
        {"000001.pdg": jpeg, "000002.pdg": bytes(wrapped)},
    )

    report = convert(source, tmp_path / "out")

    assert report.page_count == 2
    assert report.skipped == ()
    assert [page.kind for page in report.pages] == [PageKind.JPEG, PageKind.JPEG]
    with fitz.open(report.output) as document:
        assert document.page_count == 2
        assert document[1].get_pixmap(dpi=20).samples


def test_hh_wrapper_with_broken_jpeg_payload_is_still_skipped(tmp_path: Path) -> None:
    source = make_zip(
        tmp_path / "broken-wrapper.zip",
        {
            "000001.pdg": jpeg_bytes(),
            "000002.pdg": encrypted_pdg_bytes(
                width=600, height=800, type_char="J", payload=b"\xff\xd8\xffnot-a-jpeg"
            ),
        },
    )

    report = convert(source, tmp_path / "out")

    assert report.page_count == 1
    assert len(report.skipped) == 1
    assert report.skipped[0].name == "000002.pdg"


def test_nothing_convertible_raises_instead_of_writing_an_empty_pdf(tmp_path: Path) -> None:
    source = make_zip(
        tmp_path / "encrypted-only.zip",
        {"000001.pdg": encrypted_pdg_bytes(), "000002.pdg": encrypted_pdg_bytes()},
    )
    with pytest.raises(ConversionError) as error:
        convert(source, tmp_path / "out")
    assert "加密" in str(error.value)
    assert not list((tmp_path / "out").glob("*.pdf"))


def test_a_folder_without_pages_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_text("no pages here", encoding="utf-8")
    with pytest.raises(ConversionError):
        convert(tmp_path, tmp_path / "out")


def test_other_image_formats_are_transcoded_not_dropped(tmp_path: Path) -> None:
    source = make_zip(
        tmp_path / "pictures.zip",
        {"000001.pdg": png_bytes(), "000002.pdg": bmp_bytes()},
    )
    report = convert(source, tmp_path / "out")
    assert [page.kind.value for page in report.pages] == ["png", "bmp"]
    with fitz.open(report.output) as document:
        assert document.page_count == 2
        assert document[0].get_pixmap(dpi=20).samples, "页面必须真的渲染得出内容"


def test_progress_is_reported_while_reading_and_assembling(tmp_path: Path) -> None:
    source = sample_book(tmp_path / "book.zip", body_pages=4)
    updates = []
    convert(source, tmp_path / "out", progress=updates.append)

    assert [update.message for update in updates] == (
        ["读取压缩包"] + ["读取页面"] * 7 + ["组装 PDF"] * 7
    )
    assert updates[-1].total == 7 and updates[-1].done == 7


def test_a_book_without_metadata_is_named_after_the_archive(tmp_path: Path) -> None:
    source = make_zip(tmp_path / "11826698.zip", {"000001.pdg": jpeg_bytes()})
    report = convert(source, tmp_path / "out")
    assert report.output.name == "11826698.pdf"
    assert report.first_body_page == 1
