from __future__ import annotations

import os
from dataclasses import replace

import fitz
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication  # noqa: E402

from pdf_book_tool.domain.toc import TocCandidate
from pdf_book_tool.services.bookmarks import write_bookmarks
from pdf_book_tool.services.ocr.skill_toc import TocOcrError, parse_dry_run
from pdf_book_tool.ui.toc_editor import TocEditor
from pdf_book_tool.ui.toc_text_editor import format_entries, parse_entries
from pdf_book_tool.ui.toc_workbench_dialog import TocWorkbenchDialog


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_new_and_old_payloads_keep_pending_pages():
    payload = {"source": "test", "raw_text": "扫描原文", "candidates": [
        {"level": 1, "title": "甲", "pdf_page": 2, "status": "ok"},
        {"level": 1, "title": "乙", "pdf_page": None, "status": "page_missing"},
        {"level": 1, "title": "丙", "pdf_page": 500, "status": "out_of_range"},
    ]}
    result = parse_dry_run(payload, route="auto")
    assert [c.page for c in result.candidates] == [2, None, 500]
    assert result.candidates[1].page_pending
    assert result.raw_text == "扫描原文"
    assert parse_dry_run({"toc": [[1, "甲", 2]]}, route="auto").candidates[0].page == 2
    assert parse_dry_run({"entries": [{"title": "甲", "level": 1}]}, route="auto").candidates[0].page is None
    with pytest.raises(TocOcrError):
        parse_dry_run({"candidates": []}, route="auto")


def test_write_pending_guard_and_reviewed_success(tmp_path):
    source, output = tmp_path / "input.pdf", tmp_path / "output.pdf"
    with fitz.open() as document:
        document.new_page()
        document.new_page()
        document.save(source)
    row = TocCandidate("绪论", 1, None, None, "test", reviewed=True)
    with pytest.raises(ValueError, match="第 1 条「绪论」的页码还没确定"):
        write_bookmarks(source, output, [row])
    assert not output.exists()
    write_bookmarks(source, output, [replace(row, page=2)])
    with fitz.open(output) as document:
        assert document.get_toc() == [[1, "绪论", 2]]


def test_editor_and_text_roundtrip(app):
    editor = TocEditor([TocCandidate("绪论", 1, None, None, "test", reviewed=True)])
    assert editor.tree.topLevelItem(0).text(2) == "待确认"
    assert not editor.can_write_bookmarks
    editor.set_entry(0, page=20)
    assert editor.can_write_bookmarks is False  # edit invalidates review
    editor.set_entry(0, reviewed=True)
    assert editor.can_write_bookmarks
    editor.set_first_page(18)
    assert editor.tree.topLevelItem(0).text(3) == "3"
    item = editor.tree.topLevelItem(0)
    item.setText(3, "5")
    assert editor.candidates()[0].page == 22
    pending = [TocCandidate("待补", 1, None, None, "test")]
    parsed = parse_entries(format_entries(pending))
    assert len(parsed) == 1 and parsed[0].page is None
    editor.close()


def test_workbench_text_tab_keeps_pending_row(app, tmp_path):
    source = tmp_path / "book.pdf"
    with fitz.open() as document:
        document.new_page()
        document.save(source)
    dialog = TocWorkbenchDialog("pending", source, object())
    dialog.editor.set_candidates([TocCandidate("待补", 1, None, None, "test")])
    dialog.tabs.setCurrentIndex(1)
    assert "\t?" in dialog.text_editor.text.toPlainText()
    dialog.tabs.setCurrentIndex(0)
    assert len(dialog.editor.candidates()) == 1
    assert dialog.editor.candidates()[0].page_pending
    dialog.close()


def test_editor_pending_page_can_be_reset_and_shift_skips(app):
    editor = TocEditor([TocCandidate("甲", 1, 2, None, "test", True),
                        TocCandidate("乙", 1, None, None, "test", True)])
    assert editor.shift_pages(1) == 1
    assert [row.page for row in editor.candidates()] == [3, None]
    assert editor.nudge_pages(1, rows=[1]) == 0
    editor.tree.topLevelItem(0).setText(2, "?")
    assert editor.candidates()[0].page is None
    editor.close()
