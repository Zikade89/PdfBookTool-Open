"""Archive metadata: ``bookinfo.dat`` naming and ``BookContents.dat`` directory."""

from __future__ import annotations

import pytest

from pdg_fixtures import bookcontents_bytes, bookinfo_bytes, bookinfo_txt_bytes

from pdf_book_tool.services.pdg.bookcontents import (
    ContentsFormatError,
    find_book_contents,
    level_from_code,
    parse_book_contents,
    pdf_page,
    to_candidates,
    to_text,
)
from pdf_book_tool.services.pdg.bookinfo import (
    BookInfo,
    decode_book_info,
    parse_book_info,
    read_book_info,
    sanitize_filename,
)


def test_bookinfo_is_read_as_gbk_and_named_after_the_book() -> None:
    info = read_book_info({"14673739/bookinfo.dat": bookinfo_bytes("钢琴  考级曲集", "14673739")})
    assert info.title == "钢琴  考级曲集"
    assert info.ssid == "14673739"
    assert info.author == "编委会"
    assert info.has_metadata
    assert info.output_stem("14673739") == "钢琴  考级曲集_14673739"


def test_bookinfo_dat_wins_over_bookinfo_txt_but_txt_can_add_the_ssid() -> None:
    info = read_book_info(
        {
            "bookInfo.txt": bookinfo_txt_bytes("99999999"),
            "bookinfo.dat": bookinfo_bytes("只有书名", ""),
        }
    )
    assert info.title == "只有书名"
    assert info.ssid == "99999999"


def test_missing_metadata_falls_back_to_the_archive_name() -> None:
    info = read_book_info({"000001.pdg": b"x"})
    assert info.has_metadata is False
    assert info.output_stem("14673739") == "14673739"


def test_filenames_lose_the_characters_windows_rejects() -> None:
    assert sanitize_filename("书名:带*非法?字符") == "书名#带#非法#字符"
    # 结尾的点与空格必须去掉（Windows 会静默截断），中文句号是合法字符。
    assert sanitize_filename("尾巴有点。 ") == "尾巴有点。"
    assert sanitize_filename("trailing.dot.") == "trailing.dot"
    assert BookInfo(title="A/B", ssid="1").output_stem("x") == "A#B_1"


def test_bookinfo_decoding_falls_back_instead_of_crashing() -> None:
    assert "书名" in decode_book_info("书名=测试".encode("gbk"))
    payload = "[General Information]\r\nbad line\r\n书名=有\r\n".encode("gbk")
    assert parse_book_info(payload)["title"] == "有"


def test_directory_entries_are_decompressed_and_levelled() -> None:
    data = bookcontents_bytes([("第一章  起点", "00", 1), ("第一节  细节", "0001", 1), ("第二章  终点", "01", 24)])
    entries = parse_book_contents(data)
    assert [entry.title for entry in entries] == ["第一章  起点", "第一节  细节", "第二章  终点"]
    assert [entry.level for entry in entries] == [1, 2, 1]
    assert [entry.printed_page for entry in entries] == [1, 1, 24]


def test_directory_level_comes_from_the_code_length() -> None:
    assert level_from_code("") == 1
    assert level_from_code("00") == 1
    assert level_from_code("0001") == 2
    assert level_from_code("000001") == 3


def test_directory_parser_is_strict_about_junk() -> None:
    with pytest.raises(ContentsFormatError):
        parse_book_contents(b"")
    with pytest.raises(ContentsFormatError):
        parse_book_contents(b"not a directory at all")
    with pytest.raises(ContentsFormatError):
        parse_book_contents(b"SSCNTS\x01" + b"\x00" * 32)  # 有头但没有 zlib 流


def test_directory_file_is_found_case_insensitively() -> None:
    data = bookcontents_bytes([("章", "00", 1)])
    assert find_book_contents({"a/BookContents.dat": data}) == data
    assert find_book_contents({"a/bookcontents.dat": data}) == data
    assert find_book_contents({"a/bookinfo.dat": b"x"}) is None


def test_printed_pages_map_onto_pdf_pages_through_the_body_offset() -> None:
    entries = parse_book_contents(
        bookcontents_bytes([("第一章", "00", 1), ("第二章", "01", 30), ("附录", "02", 200)])
    )
    assert pdf_page(entries[0], 9) == 9
    assert pdf_page(entries[1], 9) == 38
    candidates = to_candidates(entries, first_body_page=9, page_count=50)
    # 200 页超出全书（只有 50 页）→ 丢掉而不是钳到边界。
    assert [candidate.title for candidate in candidates] == ["第一章", "第二章"]
    assert [candidate.page for candidate in candidates] == [9, 38]
    assert all(candidate.source == "pdg-contents" for candidate in candidates)


def test_text_output_uses_pdf_pages_when_the_offset_is_known() -> None:
    entries = parse_book_contents(bookcontents_bytes([("第一章", "00", 1), ("小节", "0001", 2)]))
    assert to_text(entries, first_body_page=6) == "第一章\t6\n\t小节\t7\n"
    assert to_text(entries) == "第一章\t1\n\t小节\t2\n"
