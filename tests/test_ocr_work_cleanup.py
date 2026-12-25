"""Test NDLOCR work directory cleanup in toc_workbench_dialog."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from pdf_book_tool.domain.toc import TocCandidate  # noqa: E402
from pdf_book_tool.services.ocr.skill_toc import (  # noqa: E402
    TocExtraction,
    TocOcrCancelled,
    TocOcrError,
)
from pdf_book_tool.ui.toc_workbench_dialog import TocWorkbenchDialog  # noqa: E402


class _FakeWorkflowWithOcrDir:
    """Workflow替身，带 ocr_work_directory 方法。"""
    def __init__(self, work_dir: Path) -> None:
        self._work_dir = work_dir

    def ocr_work_directory(self, job_id: str) -> Path:
        folder = self._work_dir / "candidates" / job_id / "ocr-work"
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def write_reviewed_toc(self, job_id: str, candidates: Any) -> None:
        pass


class _FakeWorkflowWithoutOcrDir:
    """Workflow替身，没有 ocr_work_directory 方法（模拟旧版本）。"""
    def write_reviewed_toc(self, job_id: str, candidates: Any) -> None:
        pass


@pytest.fixture(autouse=True)
def _no_real_modal_boxes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never let a real modal box block an offscreen test run."""
    for name in ("information", "warning", "critical", "question"):
        monkeypatch.setattr(
            f"pdf_book_tool.ui.toc_workbench_dialog.QMessageBox.{name}",
            lambda *_args, **_kwargs: QMessageBox.StandardButton.No,
        )


@pytest.fixture(scope="module")
def application() -> QApplication:
    return QApplication.instance() or QApplication([])


def test_ndlocr_output_dir_passed_to_recognise(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fitz
    pdf = tmp_path / "book.pdf"
    with fitz.open() as doc:
        doc.new_page()
        doc.save(pdf)

    work_dir = tmp_path / "work"
    workflow = _FakeWorkflowWithOcrDir(work_dir)
    dialog = TocWorkbenchDialog("job1", pdf, workflow, parent=None)

    captured_ndlocr_dir: Path | None = None

    def fake_recognise(*args: Any, **kwargs: Any) -> TocExtraction:
        nonlocal captured_ndlocr_dir
        captured_ndlocr_dir = kwargs.get("ndlocr_output_dir")
        return TocExtraction(
            candidates=(TocCandidate("章节", 1, 1, None, "test"),),
            source="test",
            route="auto",
        )

    monkeypatch.setattr("pdf_book_tool.services.ocr.skill_toc.recognise", fake_recognise)
    dialog.page_list.item(0).setCheckState(Qt.CheckState.Checked)
    dialog._recognise("auto")

    assert captured_ndlocr_dir is not None
    assert captured_ndlocr_dir == work_dir / "candidates" / "job1" / "ocr-work" / "ndlocr"
    dialog.close()


def test_success_retains_ocr_work_until_bookmark_write(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fitz
    pdf = tmp_path / "book.pdf"
    with fitz.open() as doc:
        doc.new_page()
        doc.save(pdf)

    work_dir = tmp_path / "work"
    workflow = _FakeWorkflowWithOcrDir(work_dir)
    dialog = TocWorkbenchDialog("job2", pdf, workflow, parent=None)
    ocr_work = work_dir / "candidates" / "job2" / "ocr-work"

    def fake_recognise(*args: Any, **kwargs: Any) -> TocExtraction:
        # 模拟识别过程中创建了文件
        ndlocr_dir = kwargs.get("ndlocr_output_dir")
        if ndlocr_dir:
            ndlocr_dir.mkdir(parents=True, exist_ok=True)
            (ndlocr_dir / "merged.txt").write_text("识别文本")
        return TocExtraction(
            candidates=(TocCandidate("章节", 1, 1, None, "test"),),
            source="test",
            route="auto",
        )

    monkeypatch.setattr("pdf_book_tool.services.ocr.skill_toc.recognise", fake_recognise)
    dialog.page_list.item(0).setCheckState(Qt.CheckState.Checked)
    dialog._recognise("auto")

    assert ocr_work.exists()
    text_runs = list((ocr_work.parent / "ocr-text").glob("run-*/summary.json"))
    assert len(text_runs) == 1
    dialog.editor.set_candidates((TocCandidate("章节", 1, 1, None, "test", reviewed=True),))
    dialog._write_reviewed()
    assert not ocr_work.exists()
    assert text_runs[0].exists()
    dialog.close()


def test_failure_keeps_ocr_work_directory(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fitz
    pdf = tmp_path / "book.pdf"
    with fitz.open() as doc:
        doc.new_page()
        doc.save(pdf)

    work_dir = tmp_path / "work"
    workflow = _FakeWorkflowWithOcrDir(work_dir)
    dialog = TocWorkbenchDialog("job3", pdf, workflow, parent=None)
    ocr_work = work_dir / "candidates" / "job3" / "ocr-work"

    def fake_recognise(*args: Any, **kwargs: Any) -> TocExtraction:
        ndlocr_dir = kwargs.get("ndlocr_output_dir")
        if ndlocr_dir:
            ndlocr_dir.mkdir(parents=True, exist_ok=True)
            (ndlocr_dir / "merged.txt").write_text("识别文本")
        raise TocOcrError("识别失败：切不出条目")

    monkeypatch.setattr("pdf_book_tool.services.ocr.skill_toc.recognise", fake_recognise)
    dialog.page_list.item(0).setCheckState(Qt.CheckState.Checked)

    with pytest.raises(TocOcrError, match="本次识别的中间文件保留在"):
        dialog._recognise("auto")

    assert ocr_work.is_dir()
    assert (ocr_work / "ndlocr" / "merged.txt").is_file()
    dialog.close()


def test_fallback_to_tempdir_when_no_ocr_work_directory_method(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fitz
    pdf = tmp_path / "book.pdf"
    with fitz.open() as doc:
        doc.new_page()
        doc.save(pdf)

    workflow = _FakeWorkflowWithoutOcrDir()
    dialog = TocWorkbenchDialog("job4", pdf, workflow, parent=None)

    captured_work_dir: Path | None = None

    def fake_recognise(*args: Any, **kwargs: Any) -> TocExtraction:
        nonlocal captured_work_dir
        dry_run = kwargs.get("dry_run_json")
        if dry_run:
            captured_work_dir = dry_run.parent
        return TocExtraction(
            candidates=(TocCandidate("章节", 1, 1, None, "test"),),
            source="test",
            route="auto",
        )

    monkeypatch.setattr("pdf_book_tool.services.ocr.skill_toc.recognise", fake_recognise)
    dialog.page_list.item(0).setCheckState(Qt.CheckState.Checked)
    dialog._recognise("auto")

    assert captured_work_dir is not None
    assert captured_work_dir.name.startswith("toc-ocr-")
    assert captured_work_dir.exists()
    dialog.editor.set_candidates((TocCandidate("章节", 1, 1, None, "test", reviewed=True),))
    dialog._write_reviewed()
    assert not captured_work_dir.exists()
    dialog.close()


def test_cancel_keeps_the_cancelled_error_type(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """用户主动取消不能被包装成「识别失败」，但中间文件同样要留下来。"""

    import fitz
    pdf = tmp_path / "book.pdf"
    with fitz.open() as doc:
        doc.new_page()
        doc.save(pdf)

    work_dir = tmp_path / "work"
    dialog = TocWorkbenchDialog("job5", pdf, _FakeWorkflowWithOcrDir(work_dir), parent=None)
    ocr_work = work_dir / "candidates" / "job5" / "ocr-work"

    def fake_recognise(*args: Any, **kwargs: Any) -> TocExtraction:
        ndlocr_dir = kwargs.get("ndlocr_output_dir")
        if ndlocr_dir:
            ndlocr_dir.mkdir(parents=True, exist_ok=True)
            (ndlocr_dir / "merged.txt").write_text("识别文本")
        raise TocOcrCancelled("已取消识别")

    monkeypatch.setattr("pdf_book_tool.services.ocr.skill_toc.recognise", fake_recognise)
    dialog.page_list.item(0).setCheckState(Qt.CheckState.Checked)

    with pytest.raises(TocOcrCancelled):
        dialog._recognise("auto")

    assert ocr_work.is_dir()
    dialog.close()
