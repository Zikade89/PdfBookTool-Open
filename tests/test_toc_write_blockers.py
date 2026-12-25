"""「为什么写入书签按钮是灰的」必须说清楚（0.1.43）。

用户实测卡点：识别的目录里有一条页码超出全书（竖排模型把「附錄講辭大綱」读成
印刷 284 页，而书只有 248 页），写入按钮一直灰着，而旧版只给一句泛泛的
「请先补齐待确认或越界的页码，并校对所有条目」——几十条目录里根本找不到是哪条。
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pdf_book_tool.domain.toc import TocCandidate  # noqa: E402
from pdf_book_tool.ui.toc_editor import TocEditor  # noqa: E402


@pytest.fixture(scope="module")
def application() -> QApplication:
    return QApplication.instance() or QApplication([])


def _editor(*candidates: TocCandidate, page_ceiling: int = 248) -> TocEditor:
    editor = TocEditor(list(candidates))
    editor.set_first_page(13)
    editor.set_page_ceiling(page_ceiling)
    return editor


def _row(title: str, page: int | None, *, reviewed: bool = True) -> TocCandidate:
    return TocCandidate(
        title=title, level=1, page=page, confidence=0.9, source="vertical-cloud:qwen3-vl-plus",
        reviewed=reviewed,
    )


def test_out_of_range_row_is_named_in_the_hint(application: QApplication) -> None:
    editor = _editor(
        _row("一中國文化精神", 13),
        _row("附錄講辭大綱", 296),   # 印刷 284 → 超出 248 页
    )

    assert editor.write_bookmarks_button.isEnabled() is False
    hint = editor.write_hint_label.text()
    assert "第 2 条" in hint and "附錄講辭大綱" in hint
    assert "296" in hint and "248" in hint
    assert "超出" in hint
    assert hint == editor.write_bookmarks_button.toolTip()


def test_out_of_range_cell_is_marked_red(application: QApplication) -> None:
    editor = _editor(_row("一", 13), _row("越界条目", 296))

    good = editor.tree.topLevelItem(0)
    bad = editor.tree.topLevelItem(1)

    assert bad.foreground(2).color().name() == "#c0392b"
    assert "超出全书 248 页" in bad.toolTip(2)
    assert good.foreground(2).style() == 0 or good.foreground(2).color().name() != "#c0392b"


def test_pending_page_is_named_too(application: QApplication) -> None:
    editor = _editor(_row("一", None))

    assert "待确认" in editor.write_hint_label.text()
    assert "第 1 条" in editor.write_hint_label.text()


def test_unreviewed_rows_are_named_and_counted(application: QApplication) -> None:
    editor = _editor(
        *[_row(f"第{i}章", 13 + i, reviewed=False) for i in range(1, 8)],
    )

    hint = editor.write_hint_label.text()
    assert "第 1 条、第 2 条、第 3 条、第 4 条、第 5 条 等 7 条" in hint
    assert "已校对" in hint


def test_after_fixing_the_page_the_button_turns_on(application: QApplication) -> None:
    editor = _editor(_row("一", 13), _row("越界条目", 296))
    assert not editor.write_bookmarks_button.isEnabled()

    editor._apply(1, page=117)      # 把越界那条改到有效页（改内容会取消「已校对」）
    assert not editor.write_bookmarks_button.isEnabled()
    editor.mark_all_reviewed()      # 重新勾一遍

    assert editor.can_write_bookmarks is True
    assert editor.write_bookmarks_button.isEnabled() is True
    assert editor.write_hint_label.text() == "全部条目已校对、页码有效，可以写入书签。"
    assert editor.tree.topLevelItem(1).foreground(2).color().name() != "#c0392b"


def test_painting_does_not_send_the_editor_into_recursion(application: QApplication) -> None:
    """标红会发 itemChanged 信号——不能因此把 _refresh_item 递归调下去（0.1.43 自坑）。"""

    editor = _editor(_row("一", 13), _row("越界条目", 296))

    for _ in range(5):              # 以前这里会 RecursionError / 卡死
        editor._refresh_item(1)
        editor.set_page_ceiling(248)
        editor.set_first_page(13)

    editor.tree.topLevelItem(1).setText(2, "100")   # 用户改页码这条路也走一遍
    assert editor.candidates()[1].page == 100
    assert editor.can_write_bookmarks is False       # 改内容会取消「已校对」


def test_empty_table_says_so(application: QApplication) -> None:
    editor = TocEditor([])

    assert editor.can_write_bookmarks is False
    assert "还没有条目" in editor.write_hint_label.text()


def test_deleting_the_bad_row_unblocks_writing(application: QApplication) -> None:
    editor = _editor(_row("一", 13), _row("多余条目", 296))

    editor.tree.topLevelItem(1).setSelected(True)
    assert editor.remove_selected() == 1

    assert editor.can_write_bookmarks is True
    assert editor.write_bookmarks_button.isEnabled() is True
