"""Colour-page review dialog behaviour, driven offscreen."""

from __future__ import annotations

import os
from pathlib import Path

import fitz
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pdf_book_tool.services.color_pages import PageDecision  # noqa: E402
from pdf_book_tool.services.workflow import ColorPageReview  # noqa: E402
from pdf_book_tool.ui.color_page_review_dialog import (  # noqa: E402
    ColorPageReviewDialog,
    render_page_thumbnail,
)


def _pdf(path: Path, *, colored: set[int], pages: int = 4) -> Path:
    with fitz.open() as document:
        for index in range(pages):
            page = document.new_page()
            fill = (1, 0, 0) if index + 1 in colored else (0.5, 0.5, 0.5)
            page.draw_rect(fitz.Rect(40, 40, 240, 240), color=fill, fill=fill)
        document.save(path)
    return path


@pytest.fixture(scope="module")
def application() -> QApplication:
    return QApplication.instance() or QApplication([])


class _StubWorkflow:
    """Records correction requests and returns a prepared review."""

    def __init__(self, corrected: ColorPageReview) -> None:
        self.corrected = corrected
        self.requests: list[tuple[str, set[int]]] = []

    def apply_color_page_corrections(self, job_id: str, kept_pages: set[int]) -> ColorPageReview:
        self.requests.append((job_id, set(kept_pages)))
        return self.corrected


def _review(tmp_path: Path, *, correction_available: bool = True, kept: set[int] = None) -> ColorPageReview:
    decisions = (
        PageDecision(1, "original", "color-detected", 0.2),
        PageDecision(2, "replacement", "monochrome-detected", 0.0),
        PageDecision(3, "original", "color-detected", 0.0012),
        PageDecision(4, "replacement", "monochrome-detected", 0.0009),
    )
    if kept is not None:
        decisions = tuple(
            PageDecision(
                item.page,
                "original" if item.page in kept else "replacement",
                "manual-keep" if item.page in kept else "manual-replace",
                item.color_ratio,
            )
            for item in decisions
        )
    return ColorPageReview(
        job_id="job-1",
        source=_pdf(tmp_path / "book.pdf", colored={1, 3}),
        candidate=_pdf(tmp_path / "book.optimized.pdf", colored={1}),
        decisions=decisions,
        correction_available=correction_available,
        inferred=False,
        note="测试用判定数据",
    )


def _texts(widget: object) -> list[str]:
    return [widget.item(row).text() for row in range(widget.count())]


def test_lists_show_decisions_sorted_most_doubtful_first(
    application: QApplication, tmp_path: Path
) -> None:
    dialog = ColorPageReviewDialog(_review(tmp_path), _StubWorkflow(_review(tmp_path)))

    assert dialog.kept_list.count() == 2 and dialog.replaced_list.count() == 2
    assert "第 3 页" in _texts(dialog.kept_list)[0], "the borderline kept page comes first"
    assert "第 4 页" in _texts(dialog.replaced_list)[0], "the borderline replaced page comes first"
    assert "⚠ 可疑" in _texts(dialog.kept_list)[0]
    assert "共 4 页：保留彩色 2 页，替换为黑白 2 页，其中可疑 2 页" in dialog.summary_label.text()
    assert dialog.changed is False and dialog.apply_button.isEnabled() is False
    dialog.close()


def test_selecting_a_page_renders_both_previews(
    application: QApplication, tmp_path: Path
) -> None:
    dialog = ColorPageReviewDialog(_review(tmp_path), _StubWorkflow(_review(tmp_path)))

    dialog.kept_list.setCurrentRow(0)

    assert not dialog.source_preview.pixmap().isNull()
    assert not dialog.candidate_preview.pixmap().isNull()
    dialog.close()


def test_moving_a_page_to_colour_enables_the_apply_button(
    application: QApplication, tmp_path: Path
) -> None:
    dialog = ColorPageReviewDialog(_review(tmp_path), _StubWorkflow(_review(tmp_path)))
    dialog.replaced_list.item(0).setSelected(True)

    dialog.keep_button.click()

    assert 4 in dialog.kept_pages(), "第 4 页 已被改为保留彩色"
    assert dialog.kept_list.count() == 3 and dialog.replaced_list.count() == 1
    assert dialog.changed is True and dialog.apply_button.isEnabled() is True
    dialog.close()


def test_bulk_buttons_and_reset(application: QApplication, tmp_path: Path) -> None:
    dialog = ColorPageReviewDialog(_review(tmp_path), _StubWorkflow(_review(tmp_path)))

    dialog.replace_all_button.click()
    assert dialog.kept_pages() == set() and dialog.changed is True

    dialog.keep_all_button.click()
    assert dialog.kept_pages() == {1, 2, 3, 4}

    dialog.reset_button.click()
    assert dialog.kept_pages() == {1, 3} and dialog.changed is False
    assert dialog.apply_button.isEnabled() is False
    dialog.close()


def test_suspicious_filter_narrows_both_lists(
    application: QApplication, tmp_path: Path
) -> None:
    dialog = ColorPageReviewDialog(_review(tmp_path), _StubWorkflow(_review(tmp_path)))

    dialog.suspicious_only.setChecked(True)

    assert _texts(dialog.kept_list) == [text for text in _texts(dialog.kept_list) if "第 3 页" in text]
    assert _texts(dialog.replaced_list) == [
        text for text in _texts(dialog.replaced_list) if "第 4 页" in text
    ]
    assert dialog.kept_pages() == {1, 3}, "过滤只影响显示，不影响判定"
    dialog.close()


def test_apply_runs_the_correction_and_refreshes(
    application: QApplication, tmp_path: Path
) -> None:
    corrected = _review(tmp_path, kept={1, 2})
    workflow = _StubWorkflow(corrected)
    dialog = ColorPageReviewDialog(_review(tmp_path), workflow)
    dialog.replace_all_button.click()

    dialog._apply_corrections()
    assert dialog._worker is not None
    assert dialog._worker.wait(20000)
    application.processEvents()

    assert workflow.requests and workflow.requests[0][0] == "job-1"
    assert workflow.requests[0][1] == set(), "全部替换黑白后传回的保留页为空"
    assert dialog.kept_pages() == {1, 2}, "对话框应采用修正后的新判定"
    assert dialog.changed is False
    assert "已重新生成并核验通过" in dialog.status_label.text()
    dialog.close()


def test_unavailable_correction_disables_apply_and_explains(
    application: QApplication, tmp_path: Path
) -> None:
    dialog = ColorPageReviewDialog(
        _review(tmp_path, correction_available=False), _StubWorkflow(_review(tmp_path))
    )

    dialog.replace_all_button.click()

    assert dialog.apply_button.isEnabled() is False
    assert "无法直接修正" in dialog.status_label.text()
    dialog.close()


def test_thumbnail_rendering_guards_bad_pages(application: QApplication, tmp_path: Path) -> None:
    pdf = _pdf(tmp_path / "book.pdf", colored={1})

    assert render_page_thumbnail(pdf, 1) is not None
    assert render_page_thumbnail(pdf, 99) is None
    assert render_page_thumbnail(tmp_path / "absent.pdf", 1) is None
