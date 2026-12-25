# -*- coding: utf-8 -*-
"""Tests for parenthesized page number TOC parsing.

Real-world horizontal TOC format: title, optional author/editor, page in parens.
"""

import json
import subprocess

import fitz
import pytest
from pdf_book_tool.tools.pdf_toc_qwen import (
    local_ocr_parse_directory,
    parse_explicit_page_label,
    parse_paddle_vl_entry_line,
    parse_paddle_vl_markdown,
    parse_toc_line,
    parse_page_only_line,
)


@pytest.mark.parametrize("label,page", [("一", 1), ("二九", 29), ("一〇五", 105), ("廿三", 23)])
def test_shared_chinese_page_labels(label, page):
    line = f"孔子之学・・・・{label}"
    assert parse_paddle_vl_entry_line(line, 300)["page"] == page
    assert parse_toc_line(line, 300) == ("孔子之学", page)


def test_markdown_shared_by_local_and_cloud_routes():
    raw = [{"page": 2, "blocks": ["第一章 孔子・・・・一\n第二章 孟子・・・・二九"]}]
    entries, _ = parse_paddle_vl_markdown(raw, page_count=100)
    assert [(e["title"], e["page"]) for e in entries] == [("第一章 孔子", 1), ("第二章 孟子", 29)]


def test_vertical_markdown_pairs_adjacent_structural_titles():
    raw = [{"page": 18, "blocks": [
        "中國文化史導論\n二\n第七章 新民族與新宗教之再融和\n一三五\n"
        "第八章 文藝美術與個性伸展\n一四五\n附錄 中國文化傳統之演進\n二一九\n補跋\n二四三"
    ]}]
    entries, _ = parse_paddle_vl_markdown(raw, page_count=300)
    assert [(entry["title"], entry["page"]) for entry in entries] == [
        ("第七章 新民族與新宗教之再融和", 135),
        ("第八章 文藝美術與個性伸展", 145),
        ("附錄 中國文化傳統之演進", 219),
        ("補跋", 243),
    ]


def test_adjacent_pair_rejects_heading_and_cross_page_label():
    raw = [
        {"page": 18, "blocks": ["目錄\n二\n第七章 新民族與新宗教之再融和"]},
        {"page": 19, "blocks": ["一三五"]},
    ]
    entries, _ = parse_paddle_vl_markdown(raw, page_count=300)
    # 跨页的独立页码行不许挪用；标题留待人工补页码。
    assert entries == [{"title": "第七章 新民族與新宗教之再融和", "page": None,
                        "level": 2, "status": "page_missing"}]
    assert entries[0]["page"] is None


def test_inline_parenthesized_page_preferred_to_following_label():
    raw = [{"page": 6, "blocks": ["第一章 概论 (001)\n二"]}]
    entries, _ = parse_paddle_vl_markdown(raw, page_count=100)
    assert [(entry["title"], entry["page"]) for entry in entries] == [("第一章 概论", 1)]


def test_chapter_number_is_not_page():
    assert parse_paddle_vl_entry_line("第一章 孔子") is None
    assert parse_toc_line("第一章 孔子") is None


def test_in_range_trailing_one_is_not_trimmed():
    assert parse_paddle_vl_entry_line("论语・・・・一八七一", 3000)["page"] == 1871


def test_pymupdf_text_helpers_validate_page_range():
    assert parse_page_only_line("廿三", 100) == 23
    assert parse_toc_line("孔子之学……一〇五", 100) is None
    assert parse_toc_line("孔子之学105", 100) is None
    assert parse_toc_line("孔子之学99", 100) == ("孔子之学", 99)
    assert parse_page_only_line("・・・廿三...", 100) == 23


def test_explicit_label_only_corrects_one_trailing_ocr_one():
    assert parse_explicit_page_label("一〇七一", 300) == 107
    assert parse_explicit_page_label("二一九一九一", 300) is None


def test_local_ocr_uses_shared_markdown_parser_and_pdf_page_count(tmp_path, monkeypatch):
    pdf_path = tmp_path / "toc.pdf"
    with fitz.open() as doc:
        for _ in range(100):
            doc.new_page(width=20, height=20)
        doc.save(pdf_path)
    python_path = tmp_path / "legacy-python.exe"
    python_path.touch()

    def fake_run(command, **kwargs):
        script = open(command[1], encoding="utf-8").read()
        assert "pages.append({'page': page_num" in script
        assert "entries.append({'title':" not in script
        payload = [{"page": 1, "blocks": [
            "第一章 孔子・・・・二九\n第三章 荀子・・・99\n第二章 孟子・・・一〇五"
        ]}]
        return subprocess.CompletedProcess(command, 0, json.dumps(payload, ensure_ascii=False), "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    entries = local_ocr_parse_directory(str(pdf_path), [1], python_path=str(python_path))
    assert [(entry["title"], entry["page"]) for entry in entries] == [
        ("第一章 孔子", 29), ("第三章 荀子", 99)
    ]


@pytest.mark.parametrize("label,page", [("29", 29), ("二九", 29)])
def test_legacy_ocr_pairs_separate_blocks_on_same_page(tmp_path, monkeypatch, label, page):
    pdf_path = tmp_path / "toc.pdf"
    with fitz.open() as doc:
        for _ in range(100):
            doc.new_page()
        doc.save(pdf_path)
    python_path = tmp_path / "legacy-python.exe"
    python_path.touch()

    def fake_run(command, **kwargs):
        script = open(command[1], encoding="utf-8").read()
        assert "'blocks': texts" in script
        payload = [
            {"page": 1, "blocks": ["第一章 孔子", label]},
            {"page": 2, "blocks": ["第二章 孟子"]},
            {"page": 3, "blocks": ["三十"]},
        ]
        return subprocess.CompletedProcess(command, 0, json.dumps(payload, ensure_ascii=False), "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    entries = local_ocr_parse_directory(str(pdf_path), [1, 2, 3], python_path=str(python_path))
    assert [(entry["title"], entry["page"]) for entry in entries] == [("第一章 孔子", page)]


def test_legacy_ocr_does_not_use_ordinal_or_ambiguous_title(tmp_path, monkeypatch):
    pdf_path = tmp_path / "toc.pdf"
    with fitz.open() as doc:
        for _ in range(50):
            doc.new_page()
        doc.save(pdf_path)
    python_path = tmp_path / "legacy-python.exe"
    python_path.touch()

    def fake_run(command, **kwargs):
        payload = [{"page": 1, "blocks": [
            "绪论", "第一章", "孔子之学", "孟子之学", "29",
        ]}]
        return subprocess.CompletedProcess(command, 0, json.dumps(payload, ensure_ascii=False), "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert local_ocr_parse_directory(str(pdf_path), [1], python_path=str(python_path)) == []


class TestParenthesizedPageNumbers:
    """Test parsing of page numbers in parentheses like (001), (336)."""

    def test_simple_title_with_parenthesized_page(self):
        """Simple title followed by page in parentheses."""
        result = parse_paddle_vl_entry_line("卷头语 (001)")
        assert result is not None
        assert result["title"] == "卷头语"
        assert result["page"] == 1
        assert result["level"] == 2

    def test_title_with_author_and_parenthesized_page(self):
        """Title with author name before parenthesized page."""
        result = parse_paddle_vl_entry_line("《青山夕照——示例作者先生最后三十年》序言 陈思和(002)")
        assert result is not None
        assert result["title"] == "《青山夕照——示例作者先生最后三十年》序言"
        assert result["page"] == 2

    def test_simple_title_parenthesized_page_no_space(self):
        """Title directly followed by parenthesized page, no space."""
        result = parse_paddle_vl_entry_line("示例作者先生书信 (025)")
        assert result is not None
        assert result["title"] == "示例作者先生书信"
        assert result["page"] == 25

    def test_title_with_internal_parentheses_and_author(self):
        """Title with internal parentheses (year range) plus author and page."""
        result = parse_paddle_vl_entry_line("唐湜年谱(1957—1979) 徐兆正(336)")
        assert result is not None
        assert result["title"] == "唐湜年谱(1957—1979)"
        assert result["page"] == 336

    def test_title_with_multiple_editors_and_page(self):
        """Title with multiple names and role word before page."""
        result = parse_paddle_vl_entry_line("方宇晨作品辑录 刘青、易彬 整理(285)")
        assert result is not None
        assert result["title"] == "方宇晨作品辑录"
        assert result["page"] == 285

    def test_title_with_single_editor_and_page(self):
        """Title with single name before page."""
        result = parse_paddle_vl_entry_line("方宇晨作品年表 易彬(317)")
        assert result is not None
        assert result["title"] == "方宇晨作品年表"
        assert result["page"] == 317

    def test_three_digit_parenthesized_page(self):
        """Three-digit page in parentheses."""
        result = parse_paddle_vl_entry_line("胡风集外文(一) 吴宝林 整理(070)")
        assert result is not None
        assert result["title"] == "胡风集外文(一)"
        assert result["page"] == 70

    def test_four_digit_parenthesized_page(self):
        """Four-digit page in parentheses."""
        result = parse_paddle_vl_entry_line("大型著作索引 (1234)")
        assert result is not None
        assert result["title"] == "大型著作索引"
        assert result["page"] == 1234

    def test_preserve_internal_year_parentheses(self):
        """Internal parentheses with years should be preserved."""
        result = parse_paddle_vl_entry_line("胡先骕国立中正大学年谱(1943) 高传峰(379)")
        assert result is not None
        assert result["title"] == "胡先骕国立中正大学年谱(1943)"
        assert result["page"] == 379

    def test_preserve_internal_subtitle_parentheses(self):
        """Internal parentheses in subtitles should be preserved."""
        result = parse_paddle_vl_entry_line("《路翎全集》出版座谈会实录 (204)")
        assert result is not None
        assert result["title"] == "《路翎全集》出版座谈会实录"
        assert result["page"] == 204


class TestAuthorStripping:
    """Test that author/editor names are correctly stripped."""

    def test_strip_single_author(self):
        """Single Chinese name before page should be stripped."""
        result = parse_paddle_vl_entry_line("序言 陈思和(002)")
        assert result is not None
        assert result["title"] == "序言"
        assert "陈思和" not in result["title"]

    def test_strip_author_with_role_word(self):
        """Author name with role word (整理, 编, etc.) should be stripped."""
        result = parse_paddle_vl_entry_line("作品辑录 刘青 整理(285)")
        assert result is not None
        assert result["title"] == "作品辑录"
        assert "刘青" not in result["title"]
        assert "整理" not in result["title"]

    def test_strip_multiple_authors(self):
        """Multiple authors separated by 、 should be stripped."""
        result = parse_paddle_vl_entry_line("研究资料 张三、李四 编(100)")
        assert result is not None
        assert result["title"] == "研究资料"
        assert "张三" not in result["title"]
        assert "李四" not in result["title"]

    def test_dont_strip_short_title_words(self):
        """Short words that look like names in title context should be kept."""
        # If entire content before page is short, don't strip aggressively
        result = parse_paddle_vl_entry_line("导论 (010)")
        assert result is not None
        assert result["title"] == "导论"

    def test_preserve_internal_names_in_title(self):
        """Names that are part of the title should not be stripped."""
        result = parse_paddle_vl_entry_line("示例作者先生书信 (025)")
        assert result is not None
        assert "示例作者" in result["title"]


class TestBackwardCompatibility:
    """Ensure original parsing patterns still work."""

    def test_bare_trailing_digits_still_work(self):
        """Original format: title followed by bare digits with separator."""
        result = parse_paddle_vl_entry_line("第一章 导论 ......... 001")
        assert result is not None
        assert result["title"] == "第一章 导论"
        assert result["page"] == 1

    def test_bare_leading_digits_still_work(self):
        """Original format: digits followed by title."""
        result = parse_paddle_vl_entry_line("123 --- 第二章 方法")
        assert result is not None
        assert result["title"] == "第二章 方法"
        assert result["page"] == 123

    def test_dots_separator_still_works(self):
        """Dots as separator still work."""
        result = parse_paddle_vl_entry_line("附录A ··· 456")
        assert result is not None
        assert result["title"] == "附录A"
        assert result["page"] == 456


class TestFalsePositives:
    """Test cases that should NOT parse as entries."""

    def test_heading_without_page_rejected(self):
        """Heading without page number should return None."""
        result = parse_paddle_vl_entry_line("【专辑·示例作者先生诞辰110周年纪念】")
        assert result is None

    def test_section_marker_without_page_rejected(self):
        """Section marker without page should return None."""
        result = parse_paddle_vl_entry_line("【年谱】")
        assert result is None

    def test_toc_title_rejected(self):
        """TOC title line should return None."""
        result = parse_paddle_vl_entry_line("目录")
        assert result is None

    def test_noise_line_rejected(self):
        """Noise lines should return None."""
        result = parse_paddle_vl_entry_line("保护版权，人人有责，请勿传播或售卖！")
        assert result is None

    def test_page_footer_rejected(self):
        """Bare page numbers (footers) should return None."""
        result = parse_paddle_vl_entry_line("002")
        assert result is None

    def test_very_short_title_rejected(self):
        """Single-character titles can be real TOC entries."""
        # 单字标题（序/跋/一/二）是真条目，不是噪声。
        result = parse_paddle_vl_entry_line("序 (001)")
        assert result == {"title": "序", "page": 1, "level": 2}


class TestCrossLineTitles:
    """Test handling of titles that span multiple lines."""

    def test_subtitle_line_with_page_merges_with_previous(self):
        """Subtitle line starting with em-dash should merge with previous entry."""
        raw_pages = [
            {
                "page": 6,
                "blocks": [
                    "谁愿意向美告别呢\n——谈彭燕郊艺术观赏诗 徐炼(231)"
                ]
            }
        ]
        entries, _ = parse_paddle_vl_markdown(raw_pages)

        # Should produce one entry with merged title
        assert len(entries) == 1
        assert "谁愿意向美告别呢" in entries[0]["title"]
        assert "谈彭燕郊艺术观赏诗" in entries[0]["title"]
        assert entries[0]["page"] == 231

    def test_subtitle_without_page_appends_to_previous(self):
        """Subtitle without page should append to previous entry."""
        raw_pages = [
            {
                "page": 1,
                "blocks": [
                    "第一章 概论 (001)\n——基础理论"
                ]
            }
        ]
        entries, _ = parse_paddle_vl_markdown(raw_pages)

        assert len(entries) == 1
        assert "第一章 概论" in entries[0]["title"]
        assert "基础理论" in entries[0]["title"]
        assert entries[0]["page"] == 1

    def test_subtitle_does_not_merge_across_different_entries(self):
        """Subtitle line should not incorrectly merge with wrong entry."""
        raw_pages = [
            {
                "page": 1,
                "blocks": [
                    "第一章 (001)\n第二章 (002)"
                ]
            }
        ]
        entries, _ = parse_paddle_vl_markdown(raw_pages)

        # Should produce two separate entries
        assert len(entries) == 2
        assert entries[0]["page"] == 1
        assert entries[1]["page"] == 2


class TestRealOCROutput:
    """Test with actual OCR output from the diagnostic files."""

    def test_page_6_real_ocr_block(self):
        """Parse real OCR output from page 6."""
        ocr_text = """保护版权，人人有责，请勿传播或售卖！

目录

卷头语 (001)

【专辑·示例作者先生诞辰110周年纪念】

《青山夕照——示例作者先生最后三十年》序言 陈思和(002)

示例作者先生佚文辑录 刘璎莹 整理(004)

示例作者先生书信 (025)

示例作者先生晚年年表(1978—2008) 李海欣(041)"""

        raw_pages = [{"page": 6, "blocks": [ocr_text]}]
        entries, ignored = parse_paddle_vl_markdown(raw_pages)

        # Should extract the numbered entries
        assert len(entries) >= 5

        # Check specific entries
        titles = [e["title"] for e in entries]
        pages = [e["page"] for e in entries]

        assert "卷头语" in titles
        assert 1 in pages

        # Check that author was stripped from序言
        序言_entries = [e for e in entries if "序言" in e["title"]]
        assert len(序言_entries) == 1
        assert "陈思和" not in 序言_entries[0]["title"]
        assert 序言_entries[0]["page"] == 2

        # Check 书信 entry
        书信_entries = [e for e in entries if "书信" in e["title"]]
        assert len(书信_entries) == 1
        assert 书信_entries[0]["page"] == 25

    def test_page_7_real_ocr_block(self):
        """Parse real OCR output from page 7."""
        ocr_text = """保护版权，人人有责，请勿传播或售卖！

【年谱】

唐湜年谱(1957—1979) 徐兆正(336)

胡先骕国立中正大学年谱(1943) 高传峰(379)

【论述】

再探杨华小说《一个劳动者的死》《薄命》及相关问题 许俊雅(396)

萧军与《文化报》事件的由来始末 秋 石(414)

烽火中的立达学园 秦玉兰(458)

经文互融与人格教化：唐文治文学教育思想的现代因应与调适 王 丹(468)

002"""

        raw_pages = [{"page": 7, "blocks": [ocr_text]}]
        entries, ignored = parse_paddle_vl_markdown(raw_pages)

        # Should extract multiple entries with internal parentheses
        assert len(entries) >= 4

        # Check that internal year parentheses are preserved
        年谱_entries = [e for e in entries if "唐湜年谱" in e["title"]]
        assert len(年谱_entries) == 1
        assert "(1957—1979)" in 年谱_entries[0]["title"]
        assert 年谱_entries[0]["page"] == 336

        # Check other entry with internal year
        胡先骕_entries = [e for e in entries if "胡先骕" in e["title"]]
        assert len(胡先骕_entries) == 1
        assert "(1943)" in 胡先骕_entries[0]["title"]
        assert 胡先骕_entries[0]["page"] == 379

    def test_cross_line_title_from_page_6(self):
        """Test the cross-line title case from page 6."""
        ocr_text = """谁愿意向美告别呢
——谈彭燕郊艺术观赏诗 徐炼(231)

方宇晨作品辑录 刘青、易彬 整理(285)"""

        raw_pages = [{"page": 6, "blocks": [ocr_text]}]
        entries, ignored = parse_paddle_vl_markdown(raw_pages)

        assert len(entries) == 2

        # First entry should merge the two lines
        assert "谁愿意向美告别呢" in entries[0]["title"]
        assert "谈彭燕郊艺术观赏诗" in entries[0]["title"]
        assert entries[0]["page"] == 231

        # Second entry should be separate
        assert "方宇晨作品辑录" in entries[1]["title"]
        assert entries[1]["page"] == 285


class TestEdgeCases:
    """Test edge cases and boundary conditions."""

    def test_title_ending_with_chinese_punctuation(self):
        """Title ending with Chinese punctuation before page."""
        result = parse_paddle_vl_entry_line("引言： (005)")
        assert result is not None
        assert result["title"] == "引言："
        assert result["page"] == 5

    def test_extra_whitespace_handled(self):
        """Extra whitespace should be normalized."""
        result = parse_paddle_vl_entry_line("章节标题   (  123  )")
        # Should still fail because page regex requires no space inside parens
        # This is correct - we want strict matching
        assert result is None

    def test_leading_zeros_in_page_number(self):
        """Leading zeros should be parsed correctly."""
        result = parse_paddle_vl_entry_line("序章 (007)")
        assert result is not None
        assert result["page"] == 7  # int() strips leading zeros

    def test_title_with_guillemets(self):
        """Title with Chinese quotation marks."""
        result = parse_paddle_vl_entry_line("《论语》注释 (100)")
        assert result is not None
        assert "《论语》" in result["title"]
        assert result["page"] == 100

    def test_title_with_mixed_punctuation(self):
        """Title with various punctuation marks."""
        result = parse_paddle_vl_entry_line("问题、方法与展望 (200)")
        assert result is not None
        assert "问题、方法与展望" in result["title"]
        assert result["page"] == 200
