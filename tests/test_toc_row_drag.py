from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QAbstractItemView, QHeaderView  # noqa: E402

from pdf_book_tool.domain.toc import TocCandidate
from pdf_book_tool.ui.toc_editor import TocEditor


def test_drag_configuration_and_reorder():
    app = QApplication.instance() or QApplication([])
    editor = TocEditor([TocCandidate(str(i), 1, i + 1, None, "test") for i in range(5)])
    tree = editor.tree
    assert tree.dragDropMode() == QAbstractItemView.DragDropMode.InternalMove
    assert tree.defaultDropAction() == Qt.DropAction.MoveAction
    assert tree.dragEnabled() and tree.acceptDrops() and tree.showDropIndicator()
    assert editor.reorder_block([2], 0, position="before")
    assert [c.title for c in editor.candidates()][:3] == ["2", "0", "1"]
    assert editor.reorder_block([0, 1], 4, position="after")
    assert [c.title for c in editor.candidates()] == ["1", "3", "4", "2", "0"]
    assert not editor.reorder_block([0, 1], 1)
    tree.setCurrentItem(tree.topLevelItem(0))
    assert editor.reorder_block(target=3, position="after")
    editor.close()


def test_title_column_can_be_dragged_and_page_sort_keeps_unknown_pages_last():
    # 用户症状：标题列无法拖宽，目录条目还需要手工按页码重排。
    app = QApplication.instance() or QApplication([])
    from pdf_book_tool.domain.toc import TocCandidate

    editor = TocEditor(
        [
            TocCandidate("同页先", 1, 2, None, "test"),
            TocCandidate("未知页", 1, None, None, "test"),
            TocCandidate("前页", 1, 1, None, "test"),
            TocCandidate("同页后", 1, 2, None, "test"),
        ]
    )
    assert editor.tree.header().sectionResizeMode(0) == QHeaderView.ResizeMode.Interactive
    editor.tree.setColumnWidth(0, 420)
    assert editor.tree.columnWidth(0) == 420

    editor.sort_by_page()
    assert [row.title for row in editor.candidates()] == ["前页", "同页先", "同页后", "未知页"]
    editor.close()
