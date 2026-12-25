"""预览查看器：整页适应窗口、自由缩放、边界与重渲染。"""

from __future__ import annotations

import os
from pathlib import Path

import fitz
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pdf_book_tool.ui import page_viewer  # noqa: E402
from pdf_book_tool.ui.page_viewer import PageViewer  # noqa: E402


@pytest.fixture(scope="module")
def application() -> QApplication:
    return QApplication.instance() or QApplication([])


def _pdf(tmp_path: Path, pages: int = 3) -> Path:
    with fitz.open() as document:
        for index in range(pages):
            page = document.new_page()
            page.insert_text((72, 90), f"page {index + 1}", fontsize=12)
        path = tmp_path / "book.pdf"
        document.save(path)
    return path


def _viewer(application: QApplication, tmp_path: Path) -> tuple[PageViewer, Path]:
    viewer = PageViewer()
    viewer.resize(700, 500)
    viewer.show()
    application.processEvents()
    return viewer, _pdf(tmp_path)


def test_a_page_is_shown_and_fits_the_window(application: QApplication, tmp_path: Path) -> None:
    viewer, pdf = _viewer(application, tmp_path)

    assert viewer.set_page(pdf, 2) is True

    assert viewer.has_page() is True
    assert viewer.page_number == 2
    assert viewer.is_fit_mode() is True
    assert "适应窗口" in viewer.zoom_label.text()
    # 整页必须放得下：缩放不超过视口能容纳的比例
    width, height = viewer._page_size
    viewport = viewer.view.viewport().size()
    assert viewer.scale() <= min(viewport.width() / width, viewport.height() / height) + 1e-6


def test_zooming_in_and_out_is_free(application: QApplication, tmp_path: Path) -> None:
    viewer, pdf = _viewer(application, tmp_path)
    viewer.set_page(pdf, 1)
    start = viewer.scale()

    viewer.zoom_in_button.click()
    assert viewer.scale() > start
    assert viewer.is_fit_mode() is False
    assert "%" in viewer.zoom_label.text()

    viewer.zoom_out_button.click()
    assert viewer.scale() == pytest.approx(start, rel=0.05)


def test_actual_size_and_scale_clamping(application: QApplication, tmp_path: Path) -> None:
    viewer, pdf = _viewer(application, tmp_path)
    viewer.set_page(pdf, 1)

    viewer.actual_button.click()
    assert viewer.scale() == pytest.approx(1.0, abs=1e-6)

    viewer.set_scale(99.0)
    assert viewer.scale() == pytest.approx(page_viewer.MAXIMUM_SCALE)

    viewer.set_scale(0.0001)
    assert viewer.scale() == pytest.approx(page_viewer.MINIMUM_SCALE)


def test_fit_again_after_zooming(application: QApplication, tmp_path: Path) -> None:
    viewer, pdf = _viewer(application, tmp_path)
    viewer.set_page(pdf, 1)
    viewer.zoom_by(3.0)

    viewer.fit_button.click()

    assert viewer.is_fit_mode() is True
    assert "适应窗口" in viewer.zoom_label.text()


def test_resizing_keeps_fitting_the_page(application: QApplication, tmp_path: Path) -> None:
    viewer, pdf = _viewer(application, tmp_path)
    viewer.set_page(pdf, 1)
    before = viewer.scale()

    viewer.resize(1100, 800)
    application.processEvents()

    assert viewer.is_fit_mode() is True
    assert viewer.scale() != before, "视口变大后应重新适配"
    width, height = viewer._page_size
    viewport = viewer.view.viewport().size()
    assert viewer.scale() <= min(viewport.width() / width, viewport.height() / height) + 1e-6


def test_pages_out_of_range_are_refused(application: QApplication, tmp_path: Path) -> None:
    viewer, pdf = _viewer(application, tmp_path)
    viewer.set_page(pdf, 1)

    assert viewer.set_page(pdf, 99) is False
    assert viewer.set_page(pdf, 0) is False
    assert viewer.page_number == 1, "越界请求不该改变当前页"

    viewer.clear_page()
    assert viewer.has_page() is False
    assert viewer.page_number == 0
