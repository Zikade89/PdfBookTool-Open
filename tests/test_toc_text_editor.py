"""文本模式（仿 PdgCntEditor）与表格的就地编辑/可拉伸布局（离屏 Qt）。"""

from __future__ import annotations

import os
from pathlib import Path

import fitz
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QSplitter  # noqa: E402
from PySide6.QtCore import QPoint  # noqa: E402
from PySide6.QtGui import QTextCursor  # noqa: E402

from pdf_book_tool.domain.toc import TocCandidate  # noqa: E402
from pdf_book_tool.services.app_settings import AppSettings, OcrSettings  # noqa: E402
from pdf_book_tool.services.job_manager import JobManager  # noqa: E402
from pdf_book_tool.services.job_store import JobStore  # noqa: E402
from pdf_book_tool.services.workflow import PdfWorkflow  # noqa: E402
from pdf_book_tool.ui.toc_text_editor import (  # noqa: E402
    TocTextEditor,
    format_entries,
    pages_of,
    parse_entries,
)
from pdf_book_tool.ui.toc_workbench_dialog import TocWorkbenchDialog  # noqa: E402


@pytest.fixture(autouse=True)
def _no_real_modal_boxes(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("information", "warning", "critical", "question"):
        monkeypatch.setattr(
            f"pdf_book_tool.ui.toc_workbench_dialog.QMessageBox.{name}", lambda *_a, **_k: None
        )


@pytest.fixture(scope="module")
def application() -> QApplication:
    return QApplication.instance() or QApplication([])


def _candidates(count: int = 3) -> tuple[TocCandidate, ...]:
    return tuple(
        TocCandidate(
            title=f"第{index + 1}章　标题{index + 1}",
            level=1,
            page=10 + index,
            confidence=None,
            source="text-layer",
        )
        for index in range(count)
    )


def _book(path: Path, pages: int = 40) -> Path:
    with fitz.open() as document:
        document.new_page()
        toc = document.new_page()
        toc.insert_textbox(
            fitz.Rect(60, 60, 500, 500),
            "目　录\n\n第一章　导论 ……………… 1\n第二章　综述 ……………… 12\n",
            fontsize=11,
            fontname="china-s",
        )
        for _ in range(pages):
            document.new_page().insert_text((72, 90), "正文", fontsize=12, fontname="china-s")
        document.save(path)
    return path


def _dialog(tmp_path: Path, candidates: tuple[TocCandidate, ...] | None = None):
    manager = JobManager(JobStore(tmp_path / "jobs"))
    source = _book(tmp_path / "book.pdf")
    job_id = manager.create(source).id
    workflow = PdfWorkflow(manager, optimizer=None)
    settings = AppSettings(ocr=OcrSettings(engine="local-text"))
    dialog = TocWorkbenchDialog(job_id, source, workflow, settings=settings)
    dialog.editor.set_candidates(candidates if candidates is not None else _candidates())
    return dialog


# ------------------------------------------------------------------ 文本模式


def test_text_lines_round_trip_levels_pages_and_titles() -> None:
    text = format_entries(_candidates(2))

    assert text.splitlines()[0] == "第1章　标题1\t10"
    parsed = parse_entries("\t第1章　标题1\t10\n\t\t一、小节\t12")
    assert [(item.level, item.title, item.page) for item in parsed] == [
        (2, "第1章　标题1", 10),
        (3, "一、小节", 12),
    ]


def test_text_parsing_tolerates_dot_leaders_and_junk_lines(application: QApplication) -> None:
    parsed = parse_entries("第一章　导论 ……………… 25\n没有页码的一行\n\n\t第二章\t30")

    assert [(item.title, item.page) for item in parsed] == [("第一章　导论", 25), ("没有页码的一行", None), ("第二章", 30)]


def test_text_editor_shifts_pages_and_levels_over_the_whole_text(
    application: QApplication,
) -> None:
    editor = TocTextEditor()
    editor.set_entries(_candidates(3))

    editor.page_spin.setValue(2)
    editor.shift_pages(1)

    assert [item.page for item in editor.entries()] == [12, 13, 14]

    editor.indent_selection(1)

    assert [entry.level for entry in parse_entries(editor.text.toPlainText())] == [2, 2, 2]

    editor.indent_selection(-1)

    assert [entry.level for entry in parse_entries(editor.text.toPlainText())] == [1, 1, 1]


def test_text_editor_moves_the_current_line(application: QApplication) -> None:
    editor = TocTextEditor()
    editor.set_entries(_candidates(3))
    cursor = editor.text.textCursor()
    cursor.movePosition(cursor.MoveOperation.Start)
    cursor.movePosition(cursor.MoveOperation.NextBlock)  # 光标移到第 2 行
    editor.text.setTextCursor(cursor)

    editor.move_current_line(1)  # 第 2 行下移一行 → 1、3、2

    titles = [entry.title for entry in parse_entries(editor.text.toPlainText())]
    assert titles == ["第1章　标题1", "第3章　标题3", "第2章　标题2"]


def test_batch_indent_keeps_the_caret_on_the_changed_line(application: QApplication) -> None:
    # 用户症状：左移一栏后文本被重写，光标回到首行，预览也跳走。
    editor = TocTextEditor()
    editor.text.setPlainText("\t一\t1\n\t二\t2\n\t三\t3\n\t四\t4\n\t五\t5\n\t六\t6")
    cursor = editor.text.textCursor()
    cursor.movePosition(cursor.MoveOperation.Start)
    cursor.movePosition(cursor.MoveOperation.NextBlock, n=3)
    editor.text.setTextCursor(cursor)

    editor.indent_selection(-1)

    assert editor.text.textCursor().blockNumber() == 3
    assert [line for line in editor.text.toPlainText().splitlines()] == [
        "一\t1", "二\t2", "三\t3", "四\t4", "五\t5", "六\t6"
    ]
    assert "停在第 4 行" in editor.status_label.text()


def test_text_edits_flow_back_into_the_table(application: QApplication, tmp_path: Path) -> None:
    dialog = _dialog(tmp_path)
    try:
        dialog.tabs.setCurrentIndex(1)
        assert "第1章　标题1" in dialog.text_editor.text.toPlainText()

        dialog.text_editor.text.setPlainText("第一章　改过的标题\t25\n第二章\t30")
        dialog.tabs.setCurrentIndex(0)

        titles = [item.title for item in dialog.editor.candidates()]
        assert titles == ["第一章　改过的标题", "第二章"]
        assert [item.page for item in dialog.editor.candidates()] == [25, 30]
        assert "已应用文本修改" in dialog.status_label.text()
    finally:
        dialog.close()


def test_text_mode_keeps_review_flags_when_only_some_lines_change(
    application: QApplication, tmp_path: Path
) -> None:
    dialog = _dialog(tmp_path)
    try:
        dialog.editor.mark_all_reviewed()
        dialog.tabs.setCurrentIndex(1)
        text = dialog.text_editor.text.toPlainText().splitlines()
        text[0] = "第一章　新标题\t10"
        dialog.text_editor.text.setPlainText("\n".join(text))
        dialog.tabs.setCurrentIndex(0)

        candidates = dialog.editor.candidates()
        assert len(candidates) == 3
        assert candidates[0].reviewed is False, "改过的那行要重新校对"
        assert candidates[1].reviewed is True and candidates[2].reviewed is True
    finally:
        dialog.close()


def test_writing_bookmarks_uses_the_text_tab_first(
    application: QApplication, tmp_path: Path
) -> None:
    manager = JobManager(JobStore(tmp_path / "jobs"))
    source = _book(tmp_path / "book.pdf")
    job_id = manager.create(source).id
    workflow = PdfWorkflow(manager, optimizer=None)
    dialog = TocWorkbenchDialog(
        job_id, source, workflow, settings=AppSettings(ocr=OcrSettings(engine="local-text"))
    )
    messages: list[str] = []
    try:
        assert workflow.begin_toc_review(job_id) is not None
        dialog.editor.set_candidates(_candidates(2))
        dialog.tabs.setCurrentIndex(1)
        dialog.text_editor.text.setPlainText("文本模式改的标题\t15\n第二条\t16")
        dialog.tabs.setCurrentIndex(0)  # 文本修改已应用到表格
        assert [item.title for item in dialog.editor.candidates()] == [
            "文本模式改的标题",
            "第二条",
        ]
        dialog.editor.mark_all_reviewed()
        # 再切回文本页：模拟“停在文本页直接点写入书签”。
        dialog.tabs.setCurrentIndex(1)
        import pdf_book_tool.ui.toc_workbench_dialog as module

        module.QMessageBox.information = lambda _p, _t, text: messages.append(text)
        dialog._write_reviewed()

        written = manager.get(job_id).artifacts["bookmarked_pdf"]
        with fitz.open(written) as document:
            assert [entry[1] for entry in document.get_toc()] == ["文本模式改的标题", "第二条"]
    finally:
        dialog.close()


# ------------------------------------------------------- 布局与就地编辑


def test_the_window_and_inner_areas_can_be_resized(
    application: QApplication, tmp_path: Path
) -> None:
    dialog = _dialog(tmp_path)
    try:
        assert dialog.isSizeGripEnabled() is True
        assert dialog.page_splitter.count() == 2, "左列与预览之间要能拖动"
        assert len(dialog.findChildren(QSplitter)) == 2, "左列内部上下也要能拖动"
        assert dialog.tabs.count() == 2
        assert dialog.goto_spin.minimumWidth() >= 100, "页码输入框不能太窄"
        assert dialog.editor.tree.columnWidth(2) >= 120, "PDF 页列要够宽"
        # 预览换成可缩放查看器：默认整页适应窗口，且自带缩放按钮
        assert dialog.viewer.is_fit_mode() is True
        for name in ("zoom_in_button", "zoom_out_button", "fit_button", "actual_button"):
            assert hasattr(dialog.viewer, name), name
        # 布局要真正算一遍（offscreen 下也要 show 才有尺寸）
        dialog.resize(1440, 940)
        dialog.show()
        application.processEvents()
        sizes = dialog.page_splitter.sizes()
        assert sizes[1] >= 0.35 * sum(sizes), f"预览栏占比过小：{sizes}"
        assert dialog.left_splitter.count() == 2, "左列上下也要能拖"
        # 预览现在独占右列：纵向要长、宽度也要够
        assert dialog.viewer.width() > 350, f"预览区太窄：{dialog.viewer.width()}"
        assert dialog.viewer.height() > 350, f"预览区太矮：{dialog.viewer.height()}"
    finally:
        dialog.close()


def test_editing_a_level_keeps_scroll_position_and_selection(
    application: QApplication, tmp_path: Path
) -> None:
    candidates = tuple(
        TocCandidate(
            title=f"第{index + 1}条", level=1, page=index + 1, confidence=None, source="text-layer"
        )
        for index in range(60)
    )
    dialog = _dialog(tmp_path, candidates)
    try:
        tree = dialog.editor.tree
        dialog.editor.select_row(40)
        scroll = tree.verticalScrollBar()
        scroll.setValue(25)
        before = scroll.value()

        dialog.editor.set_entry(40, level=2)

        assert dialog.editor.candidates()[40].level == 2
        assert dialog.editor._current_row() == 40, "改完还应该停在原行"
        assert 40 in dialog.editor.selected_rows
        assert scroll.value() == before, "不该被弹回列表顶部"
    finally:
        dialog.close()


def test_inline_level_edit_refreshes_only_that_row(
    application: QApplication, tmp_path: Path
) -> None:
    dialog = _dialog(tmp_path, _candidates(5))
    try:
        item = dialog.editor.tree.topLevelItem(2)
        dialog.editor.select_row(2)
        item.setText(1, "3")  # 模拟单元格里手输层级

        assert dialog.editor.candidates()[2].level == 3
        assert dialog.editor.tree.topLevelItem(2).text(1) == "3"
        assert dialog.editor._current_row() == 2
        assert dialog.editor.candidates()[2].reviewed is False
    finally:
        dialog.close()


def test_nudge_and_move_act_on_the_selection_and_keep_it(
    application: QApplication, tmp_path: Path
) -> None:
    dialog = _dialog(tmp_path, _candidates(4))
    editor = dialog.editor
    try:
        editor.select_row(1)

        assert editor.nudge_level(1) == 1
        assert editor.candidates()[1].level == 2
        assert editor.nudge_pages(1) == 1
        assert editor.candidates()[1].page == 12

        assert editor.move_rows(-1) is True
        assert [item.title for item in editor.candidates()][:2] == ["第2章　标题2", "第1章　标题1"]
        assert editor._current_row() == 0 and 0 in editor.selected_rows

        assert editor.move_rows(-1) is False, "已在顶部"
    finally:
        dialog.close()


def test_batch_indent_edits_in_place_without_losing_the_view(application: QApplication) -> None:
    editor = TocTextEditor(); editor.resize(520, 420); editor.show()
    editor.text.setPlainText("\n".join(f"标题{n} " + "很长的目录标题" * 12 + f"\t{n+1}" for n in range(70)))
    application.processEvents()
    cursor = editor.text.textCursor(); cursor.movePosition(cursor.MoveOperation.Start); cursor.movePosition(cursor.MoveOperation.NextBlock, n=39); cursor.movePosition(cursor.MoveOperation.Right, n=3); editor.text.setTextCursor(cursor)
    bar = editor.text.verticalScrollBar(); bar.setValue(bar.maximum() // 2); application.processEvents()
    before = editor.text.textCursor(); block = before.blockNumber(); col = before.position() - before.block().position(); char = before.block().text()[col]
    top = editor.text.cursorForPosition(QPoint(2, 2)).blockNumber(); scroll = bar.value()
    editor.indent_selection(1); application.processEvents()
    after = editor.text.textCursor()
    assert after.blockNumber() == block and after.position() - after.block().position() >= 1
    assert after.block().text()[after.position() - after.block().position()] == char
    assert editor.text.cursorForPosition(QPoint(2, 2)).blockNumber() == top
    assert abs(bar.value() - scroll) <= 2  # TAB 可能改变折行高度，允许 Qt 的两格取整误差。


def test_batch_operations_are_single_step_undoable(application: QApplication) -> None:
    editor = TocTextEditor(); editor.text.setPlainText("甲\t10\n乙\t20")
    before = editor.text.toPlainText(); editor.indent_selection(1)
    assert editor.text.document().isUndoAvailable(); editor.text.undo(); assert editor.text.toPlainText() == before
    editor.text.setPlainText("甲\t10\n乙\t20"); before = editor.text.toPlainText(); editor.shift_pages(1)
    assert editor.text.document().isUndoAvailable(); editor.text.undo(); assert editor.text.toPlainText() == before


def test_page_shift_only_touches_the_page_number(application: QApplication) -> None:
    editor = TocTextEditor(); editor.text.setPlainText("第一章　导论 ………… 25\n待确认标题\t?")
    editor.shift_pages(1)
    assert editor.text.toPlainText() == "第一章　导论 ………… 26\n待确认标题\t?"


def test_flatten_and_clean_keep_the_caret_line(application: QApplication) -> None:
    editor = TocTextEditor(); editor.text.setPlainText("\t甲\t1\n\n\t乙\t2\n丙\t3")
    cursor=editor.text.textCursor(); cursor.movePosition(cursor.MoveOperation.Start); cursor.movePosition(cursor.MoveOperation.NextBlock, n=2); cursor.movePosition(cursor.MoveOperation.EndOfBlock); editor.text.setTextCursor(cursor)
    editor.flatten_selection(); assert editor.text.textCursor().blockNumber() == 2
    editor.text.setPlainText("甲\t1\n\n乙\t2\n丙\t3")
    cursor=editor.text.textCursor(); cursor.movePosition(cursor.MoveOperation.Start); cursor.movePosition(cursor.MoveOperation.NextBlock, n=2); editor.text.setTextCursor(cursor)
    editor.remove_blank_lines(); assert editor.text.textCursor().blockNumber() == 1


def test_move_line_keeps_the_neighbouring_text_and_caret(application: QApplication) -> None:
    editor=TocTextEditor(); editor.text.setPlainText("甲\t1\n乙\t2\n丙\t3")
    cursor=editor.text.textCursor(); cursor.movePosition(cursor.MoveOperation.Start); cursor.movePosition(cursor.MoveOperation.NextBlock); cursor.movePosition(cursor.MoveOperation.Right); editor.text.setTextCursor(cursor)
    editor.move_current_line(1)
    assert editor.text.toPlainText() == "甲\t1\n丙\t3\n乙\t2"
    assert editor.text.textCursor().blockNumber() == 2


def test_changed_lines_are_highlighted_after_a_batch_action(application: QApplication) -> None:
    editor=TocTextEditor(); editor.text.setPlainText("甲\t1\n乙\t2"); editor.indent_selection(1)
    assert len(editor.text.extraSelections()) == 2
    editor.clear_change_highlight(); assert editor.text.extraSelections() == []


def test_workbench_text_mode_does_not_rerender_the_same_page(application: QApplication, tmp_path: Path) -> None:
    dialog=_dialog(tmp_path)
    try:
        dialog.tabs.setCurrentIndex(1); dialog._preview_page=10
        calls=[]; dialog.viewer.set_page=lambda *a, **k: calls.append(a)
        dialog.text_editor.text.setPlainText("甲\t10\n乙\t10\n丙\t12")
        cursor=dialog.text_editor.text.textCursor(); cursor.movePosition(cursor.MoveOperation.NextBlock); dialog.text_editor.text.setTextCursor(cursor)
        assert calls == []
        cursor.movePosition(cursor.MoveOperation.NextBlock); dialog.text_editor.text.setTextCursor(cursor)
        assert len(calls) == 1
    finally: dialog.close()


# ------------------------------------------------- 就地改行：移动行不能复制/丢行


def test_moving_a_line_up_swaps_only_those_two_lines(application: QApplication) -> None:
    editor = TocTextEditor()
    editor.text.setPlainText("甲\t1\n乙\t2\n丙\t3\n丁\t4")
    cursor = editor.text.textCursor()
    cursor.movePosition(cursor.MoveOperation.Start)
    cursor.movePosition(cursor.MoveOperation.NextBlock, n=2)  # 丙
    editor.text.setTextCursor(cursor)

    editor.move_current_line(-1)

    assert editor.text.toPlainText() == "甲\t1\n丙\t3\n乙\t2\n丁\t4"
    assert editor.text.document().blockCount() == 4, "不许复制或多出行"
    assert editor.text.textCursor().blockNumber() == 1, "光标要跟着被移动的那一行"


def test_moving_a_line_down_keeps_the_caret_on_the_moved_line(application: QApplication) -> None:
    editor = TocTextEditor()
    editor.text.setPlainText("甲\t1\n乙\t2\n丙\t3\n丁\t4")
    cursor = editor.text.textCursor()
    cursor.movePosition(cursor.MoveOperation.Start)
    cursor.movePosition(cursor.MoveOperation.NextBlock)  # 乙
    editor.text.setTextCursor(cursor)

    editor.move_current_line(1)

    assert editor.text.toPlainText() == "甲\t1\n丙\t3\n乙\t2\n丁\t4"
    assert editor.text.textCursor().blockNumber() == 2, "光标在被下移的那一行上"


def test_moving_a_block_up_moves_the_whole_block(application: QApplication) -> None:
    editor = TocTextEditor()
    editor.text.setPlainText("甲\t1\n乙\t2\n丙\t3\n丁\t4")
    document = editor.text.document()
    cursor = QTextCursor(document.findBlockByNumber(1))
    cursor.setPosition(document.findBlockByNumber(2).position(), QTextCursor.MoveMode.KeepAnchor)
    editor.text.setTextCursor(cursor)

    editor.move_current_line(-1)

    assert editor.text.toPlainText() == "乙\t2\n丙\t3\n甲\t1\n丁\t4"
    assert editor.text.document().blockCount() == 4


def test_moving_at_the_edges_does_nothing(application: QApplication) -> None:
    editor = TocTextEditor()
    editor.text.setPlainText("甲\t1\n乙\t2")
    document = editor.text.document()

    editor.text.setTextCursor(QTextCursor(document.findBlockByNumber(0)))
    editor.move_current_line(-1)
    assert editor.text.toPlainText() == "甲\t1\n乙\t2"

    editor.text.setTextCursor(QTextCursor(document.findBlockByNumber(1)))
    editor.move_current_line(1)
    assert editor.text.toPlainText() == "甲\t1\n乙\t2"


def test_page_shift_keeps_the_view_when_the_caret_is_midway(application: QApplication) -> None:
    editor = TocTextEditor()
    editor.resize(520, 420)
    editor.show()
    editor.text.setPlainText(
        "\n".join(f"第{n + 1}章　" + "很长的目录标题" * 12 + f"\t{n + 1}" for n in range(70))
    )
    application.processEvents()
    cursor = editor.text.textCursor()
    cursor.movePosition(cursor.MoveOperation.Start)
    cursor.movePosition(cursor.MoveOperation.NextBlock, n=39)
    editor.text.setTextCursor(cursor)
    bar = editor.text.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    application.processEvents()
    top = editor.text.cursorForPosition(QPoint(2, 2)).blockNumber()
    scroll = bar.value()

    editor.page_spin.setValue(3)
    editor.shift_pages(1)

    assert editor.text.cursorForPosition(QPoint(2, 2)).blockNumber() == top
    assert abs(bar.value() - scroll) <= 2
    assert editor.text.textCursor().blockNumber() == 39
    assert pages_of(editor.text.toPlainText().splitlines())[:2] == (4, 5)


def test_level_edits_are_clamped_and_never_touch_titles(application: QApplication) -> None:
    editor = TocTextEditor()
    editor.text.setPlainText("\t\t\t\t\t第六章　标题\t40")

    for _ in range(4):
        editor.indent_selection(1)  # 最多到 6 级

    assert editor.text.toPlainText() == "\t\t\t\t\t第六章　标题\t40", "已经到顶就不再变"
    editor.flatten_selection()
    assert editor.text.toPlainText() == "第六章　标题\t40"
