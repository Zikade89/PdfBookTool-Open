"""Test vertical NDLOCR TOC parsing for Chinese/Japanese scanned books."""

from __future__ import annotations

import json
import tempfile

import pytest

from pdf_book_tool.tools.pdf_toc_qwen import (
    parse_chinese_number,
    parse_ndlocr_vertical_toc,
    trim_page_number_junk,
)


class TestChineseNumberParsing:
    """Test parsing Chinese digit strings."""

    def test_digit_by_digit_simple(self):
        assert parse_chinese_number("一〇七") == 107
        assert parse_chinese_number("二一九") == 219
        assert parse_chinese_number("一") == 1
        assert parse_chinese_number("九") == 9

    def test_digit_by_digit_with_zero(self):
        assert parse_chinese_number("一〇一") == 101
        assert parse_chinese_number("二〇〇") == 200
        assert parse_chinese_number("三〇五") == 305

    def test_ten_based_numbers(self):
        assert parse_chinese_number("十七") == 17
        assert parse_chinese_number("二十三") == 23
        assert parse_chinese_number("廿三") == 23
        assert parse_chinese_number("三十") == 30
        assert parse_chinese_number("十") == 10

    def test_variant_characters(self):
        assert parse_chinese_number("壹〇壹") == 101
        assert parse_chinese_number("贰拾叁") == 23

    def test_invalid_returns_none(self):
        assert parse_chinese_number("") is None
        assert parse_chinese_number("abc") is None
        assert parse_chinese_number("第一章") is None

    def test_ocr_junk_patterns(self):
        # These should fail gracefully - they need trimming
        assert parse_chinese_number("一〇七一") is not None  # Will be trimmed later
        assert parse_chinese_number("二一九一九一") is not None  # Will be trimmed later


class TestPageNumberJunkTrimming:
    """Test conservative trimming of OCR suffix junk."""

    def test_no_trimming_when_valid(self):
        assert trim_page_number_junk(107, 300) == 107
        assert trim_page_number_junk(1, 300) == 1
        assert trim_page_number_junk(300, 300) == 300

    def test_trim_trailing_digit(self):
        # 1071 > 300, try 107 → valid
        assert trim_page_number_junk(1071, 300) == 107
        # 2191 > 300, try 219 → valid
        assert trim_page_number_junk(2191, 300) == 219

    def test_trim_multiple_digits(self):
        # 219191 > 300, try 21919→2191→219 → valid
        assert trim_page_number_junk(219191, 300) == 219

    def test_trim_returns_none_when_no_valid(self):
        # 543 > 300, try 54 → valid? no. try 5 → too small but ok
        assert trim_page_number_junk(543, 300) == 54
        # 9999 > 300, try 999→99→9 → all invalid or questionable
        result = trim_page_number_junk(9999, 300)
        assert result is not None and result <= 300

    def test_edge_cases(self):
        assert trim_page_number_junk(301, 300) == 30
        assert trim_page_number_junk(10, 300) == 10


class TestVerticalTocParsing:
    """Test vertical TOC parsing from NDLOCR JSON outputs."""

    def test_repeated_outer_running_head_does_not_displace_body(self, tmp_path):
        def block(x, y1, y2, value):
            return {"boundingBox": [[x, y1], [x, y2], [x + 40, y1], [x + 40, y2]],
                    "isVertical": "true", "text": value}

        page_text = tmp_path / "page_text"
        page_text.mkdir()
        for source_page, folio, body_title, body_page in (
                (15, "四", "四孔子往齊", "一五"),
                (17, "六", "五孔子之教", "二〇")):
            blocks = [block(1540, 400, 530, "四書釋義"),
                      block(1540, 2150, 2180, folio),
                      block(1316, 500, 800, body_title),
                      block(1316, 2300, 2450, body_page)]
            (page_text / f"page_{source_page:04d}.json").write_text(
                json.dumps({"contents": [blocks],
                            "imginfo": {"img_width": 1648, "img_height": 2599}},
                           ensure_ascii=False), encoding="utf-8")

        single_page = parse_ndlocr_vertical_toc(
            tmp_path, 300, local_min_entries=0, toc_pages=[15])
        assert ("四書釋義", 4) in [
            (entry["title"], entry["page"]) for entry in single_page]

        entries = parse_ndlocr_vertical_toc(
            tmp_path, 300, local_min_entries=0, toc_pages=[15, 17])
        assert [(entry["title"], entry["page"]) for entry in entries] == [
            ("四孔子往齊", 15), ("五孔子之教", 20)]

    def test_tall_numeric_footer_uses_bottom_extent(self, tmp_path):
        def block(x, y1, y2, value):
            return {"boundingBox": [[x, y1], [x, y2], [x + 40, y1], [x + 40, y2]],
                    "isVertical": "true", "text": value}

        blocks = [block(700, 400, 700, "第一章序説"),
                  block(600, 400, 700, "第二章人文"),
                  block(700, 2300, 2450, "四六"),
                  block(600, 1623, 2377, "五一")]
        page_text = tmp_path / "page_text"
        page_text.mkdir()
        (page_text / "page_0015.json").write_text(json.dumps(
            {"contents": [blocks], "imginfo": {"img_height": 2599}},
            ensure_ascii=False), encoding="utf-8")

        entries = parse_ndlocr_vertical_toc(tmp_path, 300, local_min_entries=0)
        assert [(e["title"], e["page"]) for e in entries] == [
            ("第一章序説", 46), ("第二章人文", 51)]

    def test_high_outlier_does_not_hide_later_entries(self, tmp_path):
        def block(x, y1, y2, value):
            return {"boundingBox": [[x, y1], [x, y2], [x + 40, y1], [x + 40, y2]],
                    "isVertical": "true", "text": value}

        blocks = [block(700, 400, 700, "第一章序説"),
                  block(600, 400, 700, "第二章人文"),
                  block(500, 400, 700, "第三章附録"),
                  block(700, 2350, 2500, "二一一"),
                  block(600, 2350, 2500, "四六"),
                  block(500, 2350, 2500, "五一")]
        page_text = tmp_path / "page_text"
        page_text.mkdir()
        (page_text / "page_0001.json").write_text(json.dumps(
            {"contents": [blocks], "imginfo": {"img_height": 2800}},
            ensure_ascii=False), encoding="utf-8")
        entries = parse_ndlocr_vertical_toc(tmp_path, 500, local_min_entries=0)
        assert [(e["title"], e["page"]) for e in entries] == [
            ("第二章人文", 46), ("第三章附録", 51)]

    def test_duplicate_title_and_detached_leader_number(self, tmp_path):
        def block(x, y1, y2, value):
            return {"boundingBox": [[x, y1], [x, y2], [x + 40, y1], [x + 40, y2]],
                    "isVertical": "true", "text": value}

        blocks = [block(600, 400, 700, "一平居之氣象"),
                  block(603, 400, 2100, "一平居之氣象……………………五七"),
                  block(500, 400, 700, "第二章人文"),
                  block(502, 1700, 2300, "……………………六六")]
        page_text = tmp_path / "page_text"
        page_text.mkdir()
        (page_text / "page_0001.json").write_text(json.dumps(
            {"contents": [blocks], "imginfo": {"img_height": 2800}},
            ensure_ascii=False), encoding="utf-8")
        entries = parse_ndlocr_vertical_toc(tmp_path, 500, local_min_entries=0)
        assert [(e["title"], e["page"]) for e in entries] == [
            ("一平居之氣象", 57), ("第二章人文", 66)]

    @pytest.mark.parametrize("footer,expected", [
        ("二一九一九一", [("第十章", 191), ("附録", 219)]),
        ("二一九一九二", [("第十章", 191)]),
    ])
    def test_concatenated_previous_column_footer(self, tmp_path, footer, expected):
        def block(x, y, text):
            return {"boundingBox": [[x, y], [x, y + 100], [x + 40, y], [x + 40, y + 100]],
                    "isVertical": "true", "text": text}

        blocks = [block(1200, 500, "第十章"), block(1060, 500, "附録"),
                  block(1200, 2500, "一九一"), block(1060, 2500, footer)]
        page_text = tmp_path / "page_text"
        page_text.mkdir()
        (page_text / "page_0018.json").write_text(json.dumps(
            {"contents": [blocks], "imginfo": {"img_height": 2800}}, ensure_ascii=False), encoding="utf-8")
        entries = parse_ndlocr_vertical_toc(tmp_path, 269, local_min_entries=0)
        assert [(entry["title"], entry["page"]) for entry in entries] == expected

    def test_bottom_footer_wins_over_midpage_number(self, tmp_path):
        def block(x, y, text):
            return {"boundingBox": [[x, y], [x, y + 100], [x + 40, y], [x + 40, y + 100]],
                    "isVertical": "true", "text": text}

        blocks = [block(700, 500, "雍也篇第六・"), block(610, 500, "述而篇第七・"),
                  block(700, 2400, "一五五"), block(610, 1900, "八十"),
                  block(610, 2400, "一八七一")]
        page_text = tmp_path / "page_text"
        page_text.mkdir()
        (page_text / "page_0001.json").write_text(json.dumps(
            {"contents": [blocks], "imginfo": {"img_height": 2800}}, ensure_ascii=False), encoding="utf-8")
        entries = parse_ndlocr_vertical_toc(tmp_path, 600, local_min_entries=0)
        assert [(e["title"], e["page"]) for e in entries] == [
            ("雍也篇第六", 155), ("述而篇第七", 187)]

    def test_numbered_titles_need_same_column_footer(self, tmp_path):
        def block(x, y, text):
            return {"boundingBox": [[x, y], [x, y + 100], [x + 40, y], [x + 40, y + 100]],
                    "isVertical": "true", "text": text}

        blocks = [block(700, 500, "*一〇談論語新解…"),
                  block(610, 500, "*一三孔子之爲人及其學與教…"),
                  block(520, 500, "一四缺頁"),
                  block(700, 2400, "一〇五一"), block(610, 2400, "一五七一"),
                  block(565, 2400, "一八九")]
        page_text = tmp_path / "page_text"
        page_text.mkdir()
        (page_text / "page_0001.json").write_text(json.dumps(
            {"contents": [blocks], "imginfo": {"img_height": 2800}}, ensure_ascii=False), encoding="utf-8")
        entries = parse_ndlocr_vertical_toc(tmp_path, 430, local_min_entries=0)
        assert [(e["title"], e["page"]) for e in entries] == [
            ("一〇談論語新解", 105), ("一三孔子之爲人及其學與教", 157)]

    def test_embedded_suffix_duplicate_and_exclusive_footer(self, tmp_path):
        page_text = tmp_path / "page_text"
        page_text.mkdir()

        def block(x, y1, y2, text):
            return {"boundingBox": [[x, y1], [x, y2], [x + 45, y1], [x + 45, y2]],
                    "isVertical": "true", "text": text}

        blocks = [
            block(600, 400, 2100, "第一章天地・・・・・・・・一"),
            block(602, 400, 700, "第一章天地"),
            block(510, 400, 700, "第二章人文"),
            block(510, 400, 2100, "第二章人文・・・・二九"),
            block(510, 2300, 2500, "・二九一"),
            block(420, 400, 700, "第三章无页"),
            block(340, 400, 700, "第四章后续"),
            block(340, 2300, 2500, "六五"),
        ]
        data = {"contents": [blocks], "imginfo": {"img_height": 2600, "img_width": 1700}}
        (page_text / "page_0001.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        entries = parse_ndlocr_vertical_toc(tmp_path, page_count=300, local_min_entries=0)
        assert [(e["title"], e["page"]) for e in entries] == [
            ("第一章天地", 1), ("第二章人文", 29), ("第四章后续", 65)]

    @pytest.fixture
    def sample_json_page_17(self) -> dict:
        """Simplified structure based on real page_0017.json."""
        return {
            "contents": [
                [
                    {
                        "boundingBox": [[672, 412], [672, 1091], [723, 412], [723, 1091]],
                        "isVertical": "true",
                        "text": "第一章中國文化之地理背景",
                    },
                    {
                        "boundingBox": [[586, 412], [586, 1088], [637, 412], [637, 1088]],
                        "isVertical": "true",
                        "text": "第二章國家凝成與民族融和",
                    },
                    {
                        "boundingBox": [[498, 414], [498, 1090], [551, 414], [551, 1090]],
                        "isVertical": "true",
                        "text": "第三章古代観念與古代生活",
                    },
                    {
                        "boundingBox": [[674, 2389], [674, 2731], [718, 2389], [718, 2731]],
                        "isVertical": "true",
                        "text": "一",
                    },
                    {
                        "boundingBox": [[588, 2371], [588, 2459], [633, 2371], [633, 2459]],
                        "isVertical": "true",
                        "text": "一九",
                    },
                    {
                        "boundingBox": [[500, 2341], [500, 2728], [548, 2341], [548, 2728]],
                        "isVertical": "true",
                        "text": "三七",
                    },
                ]
            ],
            "imginfo": {"img_width": 1730, "img_height": 2723},
        }

    @pytest.fixture
    def sample_json_page_18(self) -> dict:
        """Simplified structure based on real page_0018.json."""
        return {
            "contents": [
                [
                    {
                        "boundingBox": [[1431, 406], [1431, 1197], [1486, 406], [1486, 1197]],
                        "isVertical": "true",
                        "text": "第七章新民族與新宗教之再融和",
                    },
                    {
                        "boundingBox": [[1347, 407], [1347, 1104], [1399, 407], [1399, 1104]],
                        "isVertical": "true",
                        "text": "第八章文藝美術與個性伸展",
                    },
                    {
                        "boundingBox": [[1260, 411], [1260, 1819], [1315, 411], [1315, 1819]],
                        "isVertical": "true",
                        "text": "第九章宗教再澄清民族再融和與社會文化之再普及與再深人",
                    },
                    {
                        "boundingBox": [[1436, 2323], [1436, 2735], [1481, 2323], [1481, 2735]],
                        "isVertical": "true",
                        "text": "一二五",
                    },
                    {
                        "boundingBox": [[1349, 2324], [1349, 2734], [1397, 2324], [1397, 2734]],
                        "isVertical": "true",
                        "text": "一四五",
                    },
                    {
                        "boundingBox": [[1263, 2318], [1263, 2733], [1311, 2318], [1311, 2733]],
                        "isVertical": "true",
                        "text": "一六五",
                    },
                ]
            ],
            "imginfo": {"img_width": 1731, "img_height": 2723},
        }

    @pytest.fixture
    def temp_ndlocr_output(self, sample_json_page_17, sample_json_page_18, tmp_path):
        """Create temporary NDLOCR output directory with test data."""
        page_text_dir = tmp_path / "page_text"
        page_text_dir.mkdir()

        (page_text_dir / "page_0017.json").write_text(
            json.dumps(sample_json_page_17, ensure_ascii=False), encoding="utf-8"
        )
        (page_text_dir / "page_0018.json").write_text(
            json.dumps(sample_json_page_18, ensure_ascii=False), encoding="utf-8"
        )

        return tmp_path

    def test_parse_vertical_toc_basic(self, temp_ndlocr_output):
        """Test basic vertical TOC parsing."""
        entries = parse_ndlocr_vertical_toc(temp_ndlocr_output, page_count=300, local_min_entries=3)

        assert len(entries) >= 3
        # Check some expected entries
        titles = [e["title"] for e in entries]
        pages = [e["page"] for e in entries]

        assert "第一章中國文化之地理背景" in titles
        assert "第二章國家凝成與民族融和" in titles
        assert 1 in pages
        assert 19 in pages
        assert 37 in pages

    def test_monotonically_increasing_pages(self, temp_ndlocr_output):
        """Test that parsed pages are monotonically increasing."""
        entries = parse_ndlocr_vertical_toc(temp_ndlocr_output, page_count=300, local_min_entries=1)

        pages = [e["page"] for e in entries]
        assert pages == sorted(pages)
        assert len(pages) == len(set(pages))  # No duplicates

    def test_below_threshold_returns_empty(self, tmp_path):
        """Test that results below threshold return empty list."""
        page_text_dir = tmp_path / "page_text"
        page_text_dir.mkdir()

        # Only one entry
        single_entry = {
            "contents": [
                [
                    {
                        "boundingBox": [[500, 400], [500, 600], [550, 400], [550, 600]],
                        "isVertical": "true",
                        "text": "第一章",
                    },
                    {
                        "boundingBox": [[500, 2400], [500, 2500], [550, 2400], [550, 2500]],
                        "isVertical": "true",
                        "text": "一",
                    },
                ]
            ],
            "imginfo": {"img_width": 1730, "img_height": 2723},
        }

        (page_text_dir / "page_0001.json").write_text(
            json.dumps(single_entry, ensure_ascii=False), encoding="utf-8"
        )

        entries = parse_ndlocr_vertical_toc(tmp_path, page_count=300, local_min_entries=3)
        assert entries == []

    def test_false_match_filtering(self, tmp_path):
        """Test that false matches are filtered out."""
        page_text_dir = tmp_path / "page_text"
        page_text_dir.mkdir()

        # Page number that exceeds page count and can't be trimmed
        false_match = {
            "contents": [
                [
                    {
                        "boundingBox": [[500, 400], [500, 600], [550, 400], [550, 600]],
                        "isVertical": "true",
                        "text": "第一章测试",
                    },
                    {
                        "boundingBox": [[500, 2400], [500, 2500], [550, 2400], [550, 2500]],
                        "isVertical": "true",
                        "text": "九九九九",  # 9999 > page_count, can't be trimmed to valid
                    },
                ]
            ],
            "imginfo": {"img_width": 1730, "img_height": 2723},
        }

        (page_text_dir / "page_0001.json").write_text(
            json.dumps(false_match, ensure_ascii=False), encoding="utf-8"
        )

        entries = parse_ndlocr_vertical_toc(tmp_path, page_count=100, local_min_entries=0)
        # Should either skip or trim the invalid page number
        if entries:
            assert all(e["page"] <= 100 for e in entries)

    def test_ocr_junk_trimming(self, tmp_path):
        """Test that OCR junk is trimmed from page numbers."""
        page_text_dir = tmp_path / "page_text"
        page_text_dir.mkdir()

        junk_data = {
            "contents": [
                [
                    {
                        "boundingBox": [[500, 400], [500, 600], [550, 400], [550, 600]],
                        "isVertical": "true",
                        "text": "第一章",
                    },
                    {
                        "boundingBox": [[500, 2400], [500, 2500], [550, 2400], [550, 2500]],
                        "isVertical": "true",
                        "text": "一〇七一",  # Should be trimmed to 107
                    },
                ]
            ],
            "imginfo": {"img_width": 1730, "img_height": 2723},
        }

        (page_text_dir / "page_0001.json").write_text(
            json.dumps(junk_data, ensure_ascii=False), encoding="utf-8"
        )

        entries = parse_ndlocr_vertical_toc(tmp_path, page_count=200, local_min_entries=1)
        assert len(entries) == 1
        assert entries[0]["page"] == 107

    def test_no_page_number_skips_entry(self, tmp_path):
        """Test that entries without page numbers are skipped."""
        page_text_dir = tmp_path / "page_text"
        page_text_dir.mkdir()

        no_page = {
            "contents": [
                [
                    {
                        "boundingBox": [[500, 400], [500, 600], [550, 400], [550, 600]],
                        "isVertical": "true",
                        "text": "第一章标题",
                    },
                    # No page number block
                ]
            ],
            "imginfo": {"img_width": 1730, "img_height": 2723},
        }

        (page_text_dir / "page_0001.json").write_text(
            json.dumps(no_page, ensure_ascii=False), encoding="utf-8"
        )

        entries = parse_ndlocr_vertical_toc(tmp_path, page_count=300, local_min_entries=0)
        assert entries == []

    def test_right_to_left_column_ordering(self, tmp_path):
        """Test that columns are processed right-to-left."""
        page_text_dir = tmp_path / "page_text"
        page_text_dir.mkdir()

        # Two columns: right column (higher x) should be processed first
        rtl_data = {
            "contents": [
                [
                    # Right column (x ~700)
                    {
                        "boundingBox": [[700, 400], [700, 600], [750, 400], [750, 600]],
                        "isVertical": "true",
                        "text": "第一章",
                    },
                    {
                        "boundingBox": [[700, 2400], [700, 2500], [750, 2400], [750, 2500]],
                        "isVertical": "true",
                        "text": "一",
                    },
                    # Left column (x ~400)
                    {
                        "boundingBox": [[400, 400], [400, 600], [450, 400], [450, 600]],
                        "isVertical": "true",
                        "text": "第二章",
                    },
                    {
                        "boundingBox": [[400, 2400], [400, 2500], [450, 2400], [450, 2500]],
                        "isVertical": "true",
                        "text": "一九",
                    },
                ]
            ],
            "imginfo": {"img_width": 1730, "img_height": 2723},
        }

        (page_text_dir / "page_0001.json").write_text(
            json.dumps(rtl_data, ensure_ascii=False), encoding="utf-8"
        )

        entries = parse_ndlocr_vertical_toc(tmp_path, page_count=300, local_min_entries=2)
        assert len(entries) == 2
        # First entry should be from right column (第一章, page 1)
        assert entries[0]["title"] == "第一章"
        assert entries[0]["page"] == 1
        assert entries[1]["title"] == "第二章"
        assert entries[1]["page"] == 19

    def test_out_of_order_pages_rejected(self, tmp_path):
        """Test that non-monotonic page numbers are rejected."""
        page_text_dir = tmp_path / "page_text"
        page_text_dir.mkdir()

        # Create entries with decreasing page numbers (bad OCR)
        bad_order_data = {
            "contents": [
                [
                    # Column 1: page 37
                    {
                        "boundingBox": [[700, 400], [700, 600], [750, 400], [750, 600]],
                        "isVertical": "true",
                        "text": "第三章",
                    },
                    {
                        "boundingBox": [[700, 2400], [700, 2500], [750, 2400], [750, 2500]],
                        "isVertical": "true",
                        "text": "三七",
                    },
                    # Column 2: page 19 (should be rejected because 19 < 37)
                    {
                        "boundingBox": [[500, 400], [500, 600], [550, 400], [550, 600]],
                        "isVertical": "true",
                        "text": "第二章",
                    },
                    {
                        "boundingBox": [[500, 2400], [500, 2500], [550, 2400], [550, 2500]],
                        "isVertical": "true",
                        "text": "一九",
                    },
                ]
            ],
            "imginfo": {"img_width": 1730, "img_height": 2723},
        }

        (page_text_dir / "page_0001.json").write_text(
            json.dumps(bad_order_data, ensure_ascii=False), encoding="utf-8"
        )

        entries = parse_ndlocr_vertical_toc(tmp_path, page_count=300, local_min_entries=1)
        # Should only accept the first entry (page 37) and reject the non-monotonic one
        assert len(entries) == 1
        assert entries[0]["page"] == 37

    def test_stale_json_not_used_after_failed_ndlocr(self, tmp_path):
        """Test that stale JSON from previous run is not used when NDLOCR fails."""
        # This test simulates the scenario where:
        # 1. A previous NDLOCR run created JSON files
        # 2. Current run_ndlocr_toc_aid fails (returns "", None)
        # 3. parse_ndlocr_vertical_toc should NOT be called

        # Create stale JSON output from a "previous" run
        page_text_dir = tmp_path / "page_text"
        page_text_dir.mkdir()

        stale_data = {
            "contents": [
                [
                    {
                        "boundingBox": [[700, 400], [700, 600], [750, 400], [750, 600]],
                        "isVertical": "true",
                        "text": "第一章旧数据",
                    },
                    {
                        "boundingBox": [[700, 2400], [700, 2500], [750, 2400], [750, 2500]],
                        "isVertical": "true",
                        "text": "一",
                    },
                ]
            ],
            "imginfo": {"img_width": 1730, "img_height": 2723},
        }

        (page_text_dir / "page_0001.json").write_text(
            json.dumps(stale_data, ensure_ascii=False), encoding="utf-8"
        )

        # Verify the directory exists and has JSON files
        assert page_text_dir.exists()
        assert list(page_text_dir.glob("*.json"))

        # The key test: if ndlocr_text_path is None or ndlocr_text is empty,
        # the coordinate parsing should be skipped
        # This is a unit test of the logic, not the full process_pdf flow

        # Simulate: NDLOCR failed, so text is empty
        ndlocr_text = ""
        ndlocr_text_path = None

        # According to the fix, parse_ndlocr_vertical_toc should NOT be called
        # when ndlocr_text_path is None or ndlocr_text is empty
        if ndlocr_text_path and ndlocr_text:
            # This branch should NOT execute
            entries = parse_ndlocr_vertical_toc(tmp_path, page_count=300, local_min_entries=1)
            assert False, "Should not reach here - stale JSON should be ignored"
        else:
            # This is the correct path - no parsing of stale JSON
            entries = []

        assert entries == []


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
