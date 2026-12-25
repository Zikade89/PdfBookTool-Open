"""Regression cases for narrow TOC titles and pending page numbers."""

import json

from pdf_book_tool.services.ocr.skill_toc import parse_dry_run
from pdf_book_tool.tools.pdf_toc_qwen import (
    build_candidates, parse_paddle_vl_entry_line, parse_paddle_vl_markdown,
    parse_title_page_pair,
)


REAL_OCR = """目 录

一 / 1

二 / 11

三 / 21

四 / 33

五 / 49

六 / 61

七 / 75

八 / 117

结语 / 135

人名索引 / 142

“主人的语言”与“他者的语言”——论德里达《示例文献，或起源的补缀》(代译后记) / 144
"""


def _parse(text):
    return parse_paddle_vl_markdown([{"page": 11, "blocks": [text]}], page_count=300)[0]


def test_real_ocr_single_character_chapters():
    entries = parse_paddle_vl_markdown([{"page": 11, "blocks": [REAL_OCR]}], page_count=211)[0]
    assert len(entries) == 11
    assert [entry["title"] for entry in entries] == [
        "一", "二", "三", "四", "五", "六", "七", "八", "结语", "人名索引",
        "“主人的语言”与“他者的语言”——论德里达《示例文献，或起源的补缀》(代译后记)",
    ]
    assert [entry["page"] for entry in entries] == [1, 11, 21, 33, 49, 61, 75, 117, 135, 142, 144]
    assert not any(entry.get("status") == "page_missing" for entry in entries)


def test_short_title_prefers_trailing_page():
    assert parse_paddle_vl_entry_line("一 / 1", 300) == {"title": "一", "page": 1, "level": 2}
    assert parse_paddle_vl_entry_line("二 / 11", 300) == {"title": "二", "page": 11, "level": 2}
    assert parse_title_page_pair("二 / 11", None, allow_leading=True) == ("二", 11)


def test_structural_heading_without_page_is_preserved():
    entries = _parse("第一章 前言 / 1\n第一辑 吞噬一切的怪兽或劳动者\n卡特琳娜·莱斯科的位置 / 37")
    assert {"title": "第一辑 吞噬一切的怪兽或劳动者", "page": None,
            "level": 1, "status": "page_missing"} in entries
    assert any(entry["title"] == "卡特琳娜·莱斯科的位置" and entry["page"] == 37 for entry in entries)


def test_prose_and_copyright_are_not_entries():
    entries = _parse("的方式精读原典，摒弃各类文艺理论的中介，珍视阅读文学作品时的最初感受。\n"
                     "保护版权，人人有责，请勿传播或售卖！\n第一章 方法 / 1")
    assert [entry["title"] for entry in entries] == ["第一章 方法"]


def test_wrapped_title_merges_only_nonstructural_line():
    entries = _parse("“主人的语言”与“他者的语言”——论德里达《示例文献，或\n"
                     "起源的补缀》(代译后记) / 144")
    assert len(entries) == 1
    assert entries[0]["title"] == "“主人的语言”与“他者的语言”——论德里达《示例文献，或起源的补缀》(代译后记)"
    assert entries[0]["page"] == 144


def test_structural_heading_never_merges_into_next_title():
    entries = _parse("第一辑 吞噬一切的怪兽或劳动者\n卡特琳娜·莱斯科的位置 / 37")
    assert any(entry["title"] == "第一辑 吞噬一切的怪兽或劳动者" and entry["page"] is None for entry in entries)
    assert any(entry["title"] == "卡特琳娜·莱斯科的位置" and entry["page"] == 37 for entry in entries)


def test_pending_titles_capped_at_forty():
    entries = _parse("\n".join(f"第{i}章 无页码标题" for i in range(1, 61)))
    assert sum(entry.get("status") == "page_missing" for entry in entries) == 40


def test_pending_candidate_survives_json_and_dry_run(tmp_path):
    entries = _parse("第一章 前言 / 1\n第一辑 吞噬一切的怪兽或劳动者")
    candidates = build_candidates(entries, first_page=1, page_count=300)
    pending = next(item for item in candidates if item["title"].startswith("第一辑"))
    assert pending["status"] == "page_missing"
    output = tmp_path / "candidates.json"
    output.write_text(json.dumps({"source": "local-paddleocr-vl", "candidates": candidates}, ensure_ascii=False), encoding="utf-8")
    parsed = parse_dry_run(json.loads(output.read_text(encoding="utf-8")), route="local-paddleocr-vl")
    assert next(item for item in parsed.candidates if item.title.startswith("第一辑")).page is None
