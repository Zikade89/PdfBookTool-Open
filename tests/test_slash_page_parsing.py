"""Regression coverage for TOC titles with a trailing slash page."""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pdf_book_tool.domain.toc import TocCandidate, split_trailing_page_slash  # noqa: E402
from pdf_book_tool.services.ocr.skill_toc import parse_dry_run  # noqa: E402
from pdf_book_tool.services.ocr.vertical_toc import candidate_from_row  # noqa: E402
from pdf_book_tool.services.toc_pages import parse_entry_line  # noqa: E402
from pdf_book_tool.tools.pdf_toc_qwen import parse_paddle_vl_entry_line  # noqa: E402
from pdf_book_tool.ui.toc_text_editor import (  # noqa: E402
    TocTextEditor,
    format_entries,
    parse_entries,
)


@pytest.fixture(scope="module")
def application() -> QApplication:
    return QApplication.instance() or QApplication([])


@pytest.mark.parametrize(
    ("line", "title", "page"),
    [
        ("《文心雕龙》演绎语体序文 冯大舍/210", "《文心雕龙》演绎语体序文 冯大舍", 210),
        ("刘彦和论文 陈翔冰 / 215", "刘彦和论文 陈翔冰", 215),
        ("《文心雕龙》之我见 周烨/220", "《文心雕龙》之我见 周烨", 220),
        ("《文心雕龙》绪论 朱荣泉/230", "《文心雕龙》绪论 朱荣泉", 230),
    ],
)
def test_text_mode_parses_real_slash_rows(line: str, title: str, page: int) -> None:
    assert [(entry.title, entry.page) for entry in parse_entries(line)] == [(title, page)]


def test_fullwidth_slash_and_tab_level() -> None:
    assert split_trailing_page_slash("题目 作者／35") == ("题目 作者", 35)
    assert [(entry.title, entry.page) for entry in parse_entries("题目 作者／35")] == [
        ("题目 作者", 35)
    ]
    assert parse_entries("\t题目 作者/210") == (
        parse_entries("\t题目 作者\t210")[0],
    )
    assert parse_entries("\t题目 作者/210")[0].level == 2


def test_dangling_slash_and_missing_page() -> None:
    assert [(entry.title, entry.page) for entry in parse_entries("题目 作者/\n题目 作者")] == [
        ("题目 作者", None),
        ("题目 作者", None),
    ]


def test_internal_slash_is_preserved() -> None:
    assert [(entry.title, entry.page) for entry in parse_entries("阿Q/狂人日记研究 张三/88")] == [
        ("阿Q/狂人日记研究 张三", 88)
    ]


def test_existing_page_wins_over_title_suffix() -> None:
    assert split_trailing_page_slash("题目 作者/210", 35) == ("题目 作者", 35)


def test_pending_marker_does_not_promote_title_page() -> None:
    assert [(entry.title, entry.page) for entry in parse_entries("题目 作者/210\t?")] == [
        ("题目 作者", None)
    ]


def test_text_mode_round_trip_removes_slash() -> None:
    entries = parse_entries("《文心雕龙》演绎语体序文 冯大舍/210\n刘彦和论文 陈翔冰 / 215")
    rendered = format_entries(
        TocCandidate(entry.title, entry.level, entry.page, None, "text-mode") for entry in entries
    )
    assert "/" not in rendered and "／" not in rendered
    assert parse_entries(rendered) == entries


def test_page_shift_updates_slash_line_in_place(application: QApplication) -> None:
    editor = TocTextEditor()
    try:
        editor.text.setPlainText("题目 作者/210")
        editor.shift_pages(1)
        assert editor.text.toPlainText() == "题目 作者/211"
    finally:
        editor.close()


def test_vertical_candidate_recovers_slash_page() -> None:
    candidate = candidate_from_row(
        {"title": "《文心雕龙》绪论 朱荣泉/230"},
        source="vertical", first_page=5, page_count=579,
    )
    assert candidate is not None
    assert (candidate.title, candidate.page) == ("《文心雕龙》绪论 朱荣泉", 234)


def test_vertical_row_page_takes_priority() -> None:
    candidate = candidate_from_row(
        {"title": "题目 作者/230", "page": 35},
        source="vertical", first_page=5, page_count=579,
    )
    assert candidate is not None
    assert (candidate.title, candidate.page) == ("题目 作者", 39)


def test_dry_run_recovers_slash_page_and_respects_page_missing() -> None:
    extraction = parse_dry_run(
        {"entries": [
            {"title": "题目 作者/210", "level": 1},
            {"title": "待确认 作者/220", "level": 1, "status": "page_missing"},
            [2, "列表条目/88", None],
        ]},
        route="vision-api",
    )
    assert [(candidate.title, candidate.page) for candidate in extraction.candidates] == [
        ("题目 作者", 210),
        ("待确认 作者", None),
        ("列表条目", 88),
    ]


def test_existing_parsers_keep_their_slash_behavior() -> None:
    line = "《文心雕龙》演绎语体序文 冯大舍/210"
    title = "《文心雕龙》演绎语体序文 冯大舍"
    assert parse_paddle_vl_entry_line(line, 579) == {"title": title, "page": 210, "level": 2}
    assert parse_entry_line(line) == (title, 210)
