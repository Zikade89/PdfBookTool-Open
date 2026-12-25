"""「AI 校对结果」窗口：默认只勾选有本机证据的页码建议。"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pdf_book_tool.services.ocr.toc_audit import (  # noqa: E402
    ADD,
    PAGE,
    REMOVE,
    PendingChange,
)
from pdf_book_tool.ui.toc_audit_dialog import TocAuditDialog  # noqa: E402


@pytest.fixture(scope="module")
def application() -> QApplication:
    return QApplication.instance() or QApplication([])


def _pending() -> tuple[PendingChange, ...]:
    return (
        PendingChange(
            kind=PAGE,
            index=2,
            title="第二章　文献综述",
            current="PDF 第 12 页（印刷 9）",
            suggested="PDF 第 13 页（印刷 9）",
            reason="PDF 第 13 页的页眉/页脚确实印着 9。",
            verified=True,
            page=13,
        ),
        PendingChange(
            kind=PAGE,
            index=5,
            title="第三章　研究方法",
            current="PDF 第 30 页（印刷 27）",
            suggested="PDF 第 33 页（印刷 30）",
            reason="AI 认为这一条的页码不对。",
            page=33,
        ),
        PendingChange(
            kind=ADD,
            index=5,
            title="2.1　抽样",
            current="（目录里没有这一条）",
            suggested="插到第 6 条之前：PDF 第 33 页（印刷 30）",
            reason="AI 认为目录漏了这一条。",
            page=33,
            level=2,
        ),
        PendingChange(
            kind=REMOVE,
            index=9,
            title="ISBN 978-7-5117-3369",
            current="PDF 第 45 页（印刷 42）",
            suggested="删除这一条",
            reason="AI 认为这条不是目录条目。",
        ),
    )


def test_defaults_check_only_the_locally_verified_changes(application: QApplication) -> None:
    dialog = TocAuditDialog(_pending())
    try:
        states = [
            dialog.tree.topLevelItem(row).checkState(0)
            for row in range(dialog.tree.topLevelItemCount())
        ]
        assert states == [
            Qt.CheckState.Checked,
            Qt.CheckState.Unchecked,
            Qt.CheckState.Unchecked,
            Qt.CheckState.Unchecked,
        ], "只有本机页眉/页脚核验过的页码建议默认勾选"
        assert len(dialog.checked_changes()) == 1
        assert dialog.checked_changes()[0].page == 13
        assert "应用勾选的修改（1 项）" == dialog.apply_button.text()
        assert dialog.apply_button.isEnabled() is True
        assert "1 项页码已由本机页眉/页脚核对通过" in dialog.summary_label.text()

        labels = [
            dialog.tree.topLevelItem(row).text(6)
            for row in range(dialog.tree.topLevelItemCount())
        ]
        assert labels[0].startswith("本机已核验")
        assert labels[1].startswith("仅 AI 判断")
        assert [dialog.tree.topLevelItem(row).text(1) for row in range(4)] == [
            "页码",
            "页码",
            "新增",
            "删除",
        ]
        assert dialog.tree.topLevelItem(2).text(5).startswith("插到第 6 条之前")
    finally:
        dialog.close()


def test_check_all_and_uncheck_all_drive_the_apply_button(application: QApplication) -> None:
    dialog = TocAuditDialog(_pending())
    try:
        dialog.check_all_button.click()
        assert len(dialog.checked_changes()) == 4
        assert "（4 项）" in dialog.apply_button.text()
        assert dialog.accepted() == dialog.checked_changes()

        dialog.uncheck_all_button.click()
        assert dialog.checked_changes() == ()
        assert dialog.apply_button.isEnabled() is False, "一项都没勾就不该能应用"
    finally:
        dialog.close()


def test_an_empty_review_window_is_harmless(application: QApplication) -> None:
    dialog = TocAuditDialog(())
    try:
        assert dialog.checked_changes() == ()
        assert dialog.apply_button.isEnabled() is False
    finally:
        dialog.close()
