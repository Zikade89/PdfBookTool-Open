"""Regression checks for window geometry and TOC workbench editing."""

from __future__ import annotations

import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog, QSplitter

from pdf_book_tool.domain.toc import TocCandidate
from pdf_book_tool.services.app_settings import OcrSettings
from pdf_book_tool.ui.toc_editor import TocEditor
from pdf_book_tool.ui.window_geometry import configure_resizable_window, window_state_path


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _candidate(title: str, page: int, *, reviewed: bool = True) -> TocCandidate:
    return TocCandidate(title=title, level=1, page=page, confidence=None,
                        source="manual", reviewed=reviewed)


def test_ocr_auto_sort_setting_round_trip_and_old_default() -> None:
    assert OcrSettings.from_dict({}).auto_sort_by_page is True
    assert OcrSettings.from_dict({"auto_sort_by_page": False}).auto_sort_by_page is False
    assert OcrSettings(auto_sort_by_page=False).to_dict()["auto_sort_by_page"] is False


def test_geometry_isolated_and_restores_splitters(tmp_path, monkeypatch) -> None:
    _app()
    monkeypatch.delenv("PDFBOOKTOOL_APP_DIR", raising=False)
    window = QDialog()
    configure_resizable_window(window, key="batch1_guard", default_size=(500, 400))
    window.close()
    assert not window_state_path().exists() or "batch1_guard" not in window_state_path().read_text(encoding="utf-8")

    monkeypatch.setenv("PDFBOOKTOOL_APP_DIR", str(tmp_path))
    first = QDialog()
    splitter = QSplitter(first)
    configure_resizable_window(first, key="sample", default_size=(500, 400),
                               splitters={"content": splitter})
    first.resize(510, 390)
    first.close()
    saved = json.loads(window_state_path().read_text(encoding="utf-8"))
    assert saved["sample"]["width"] == 510
    assert saved["sample"]["height"] == 390
    second = QDialog()
    configure_resizable_window(second, key="sample", default_size=(400, 300))
    assert (second.width(), second.height()) == (510, 390)
    second.close()


def test_page_edit_auto_repositions_exact_row_and_undoes() -> None:
    _app()
    editor = TocEditor([_candidate("同名", 1), _candidate("同名", 2), _candidate("末", 3)])
    item = editor.tree.topLevelItem(0)
    item.setText(2, "3")
    assert [candidate.page for candidate in editor.candidates()] == [2, 3, 3]
    assert editor.tree.currentItem() is editor.tree.topLevelItem(1)
    assert "第 2 行" in editor.bulk_status_label.text()
    assert editor.undo()
    assert [candidate.page for candidate in editor.candidates()] == [1, 2, 3]


def test_problem_filter_hides_without_mutating_and_manual_move_stays_manual() -> None:
    _app()
    editor = TocEditor([_candidate("已校对", 1), _candidate("待校对", 2, reviewed=False)])
    editor.problems_only_check.setChecked(True)
    assert editor.tree.topLevelItem(0).isHidden()
    assert not editor.tree.topLevelItem(1).isHidden()
    assert len(editor.candidates()) == 2
    assert editor.reorder_block([1], 0)
    assert [candidate.title for candidate in editor.candidates()] == ["待校对", "已校对"]
    assert editor.undo()
    assert [candidate.title for candidate in editor.candidates()] == ["已校对", "待校对"]


def test_header_sort_and_undo_button() -> None:
    _app()
    editor = TocEditor([_candidate("后", 5), _candidate("前", 2)])
    editor.tree.header().sectionClicked.emit(2)
    assert [candidate.page for candidate in editor.candidates()] == [2, 5]
    editor.undo_button.click()
    assert [candidate.page for candidate in editor.candidates()] == [5, 2]
