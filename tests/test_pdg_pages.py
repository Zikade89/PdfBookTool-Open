"""PDG page handling: real type sniffing, 超星 page order, size normalisation."""

from __future__ import annotations

import pytest

from pdg_fixtures import bmp_bytes, broken_html_bytes, encrypted_pdg_bytes, jpeg_bytes, png_bytes

from pdf_book_tool.services.pdg.pages import (
    PageKind,
    group_pages,
    is_page_file,
    page_box,
    page_sort_key,
    parse_pdg_header,
    sniff,
)


def test_sniff_reads_the_real_bytes_not_the_extension() -> None:
    assert sniff(jpeg_bytes()) is PageKind.JPEG
    assert sniff(png_bytes()) is PageKind.PNG
    assert sniff(bmp_bytes()) is PageKind.BMP
    assert sniff(encrypted_pdg_bytes()) is PageKind.PDG_ENCRYPTED
    assert sniff(broken_html_bytes()) is PageKind.BROKEN
    assert sniff(b"") is PageKind.BROKEN
    assert sniff(b"just some text") is PageKind.PDG_UNKNOWN


def test_only_real_page_suffixes_are_pages() -> None:
    assert is_page_file("000001.pdg")
    assert is_page_file("cov001.JPG")
    assert is_page_file("000040.001")  # T3 分层页
    assert not is_page_file("BookContents.dat")
    assert not is_page_file("bookinfo.txt")
    assert not is_page_file("meta.xml")


def test_page_order_follows_the_archive_layout() -> None:
    names = [
        "cov002.pdg",
        "000002.pdg",
        "!00001.pdg",
        "fow001.pdg",
        "cov001.pdg",
        "bok001.pdg",
        "000010.pdg",
        "leg001.pdg",
        "000001.pdg",
    ]
    ordered = sorted(names, key=page_sort_key)
    assert ordered == [
        "cov001.pdg",  # 封面
        "bok001.pdg",  # 书名页
        "leg001.pdg",  # 版权页
        "fow001.pdg",  # 前言
        "!00001.pdg",  # 目录页
        "000001.pdg",
        "000002.pdg",
        "000010.pdg",  # 正文按数字排（不是字典序）
        "cov002.pdg",  # 封底永远最后
    ]


def test_body_pages_sort_numerically_not_lexically() -> None:
    ordered = sorted(["000100.pdg", "000020.pdg", "000003.pdg"], key=page_sort_key)
    assert ordered == ["000003.pdg", "000020.pdg", "000100.pdg"]


def test_layered_pages_prefer_the_flattened_composite() -> None:
    names = ["000040.000", "000040.001", "000040.002", "000040.png", "000041.pdg"]
    groups = group_pages(names)
    by_stem = {group.stem: group for group in groups}
    assert by_stem["000040"].name == "000040.png"
    assert by_stem["000040"].layered is True
    assert by_stem["000041"].layered is False


def test_layers_without_a_composite_fall_back_to_the_first_layer() -> None:
    groups = group_pages(["000040.000", "000040.001"])
    assert len(groups) == 1
    assert groups[0].name == "000040.000"
    assert groups[0].layered is True


def test_page_box_uses_the_dpi_and_a_unified_width() -> None:
    # 1120 px @300dpi = 3.733in = 268.8pt
    width, height = page_box(1120, 1568, dpi=300)
    assert width == pytest.approx(268.8, abs=0.1)
    assert height == pytest.approx(376.32, abs=0.1)

    # 统一宽度时按比例缩放，长宽比不变。
    scaled_w, scaled_h = page_box(560, 784, dpi=300, target_width_pt=268.8)
    assert scaled_w == pytest.approx(268.8, abs=0.1)
    assert scaled_h == pytest.approx(376.32, abs=0.1)


def test_page_box_rejects_impossible_sizes() -> None:
    with pytest.raises(ValueError):
        page_box(0, 100)


def test_pdg_header_is_parsed_from_the_real_field_offsets() -> None:
    data = encrypted_pdg_bytes(width=1120, height=1568, type_char="D")
    header = parse_pdg_header(data)
    assert header is not None
    assert (header.type_char, header.width, header.height) == ("D", 1120, 1568)
    assert header.data_offset == 140
    assert header.signature.startswith(b"SUPERSTAR")
    assert header.spans(len(data)) is True


def test_pdg_header_reports_impossible_ranges_instead_of_guessing() -> None:
    data = bytearray(encrypted_pdg_bytes())
    data[0x1C:0x20] = (10_000_000).to_bytes(4, "little")  # 长度超过文件
    assert parse_pdg_header(bytes(data)).spans(len(data)) is False
    assert parse_pdg_header(b"not a pdg file at all") is None
