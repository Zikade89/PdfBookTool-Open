"""The finish dialog and the main window's 完成处理 action, driven offscreen."""

from __future__ import annotations

import os
from pathlib import Path

import fitz
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtWidgets import (  # noqa: E402
    QAbstractItemView,
    QApplication,
    QDialog,
    QFileDialog,
    QMessageBox,
    QTableWidgetSelectionRange,
)

from pdf_book_tool.services.job_manager import JobManager  # noqa: E402
from pdf_book_tool.services.job_store import JobStore  # noqa: E402
from pdf_book_tool.services.workflow import PdfWorkflow, WorkflowExecutionError  # noqa: E402
from pdf_book_tool.ui.finish_dialog import FinishDialog  # noqa: E402
from pdf_book_tool.ui.main_window import MainWindow  # noqa: E402


def _pdf(path: Path, *, pages: int = 3, marker: str = "") -> Path:
    with fitz.open() as document:
        for _ in range(pages):
            page = document.new_page()
            page.draw_rect(fitz.Rect(40, 40, 240, 240), color=(1, 0, 0), fill=(1, 0, 0))
            if marker:
                page.insert_text((60, 300), marker)
        document.save(path)
    return path


class _FakeOptimizer:
    def optimize(self, source: Path, destination: Path, *, work_directory: Path | None = None) -> object:
        _pdf(destination, pages=3, marker="optimized")
        return object()


@pytest.fixture(autouse=True)
def _no_real_modal_boxes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never let a real modal box block an offscreen test run."""

    for name in ("information", "warning", "critical"):
        monkeypatch.setattr(
            f"pdf_book_tool.ui.main_window.QMessageBox.{name}",
            lambda *_args, **_kwargs: None,
        )


@pytest.fixture(scope="module")
def application() -> QApplication:
    return QApplication.instance() or QApplication([])


def _window_with_optimized_job(tmp_path: Path) -> tuple[MainWindow, JobManager, Path, PdfWorkflow]:
    manager = JobManager(JobStore(tmp_path / "jobs"))
    source = _pdf(tmp_path / "book.pdf", marker="original")
    job = manager.create(source)
    workflow = PdfWorkflow(manager, optimizer=_FakeOptimizer())
    workflow.run_optimization(job.id)
    window = MainWindow(manager, workflow=workflow)
    window.job_table.setCurrentCell(0, 0)
    return window, manager, source, workflow


def test_dialog_defaults_to_replacing_and_cleaning_up(
    application: QApplication, tmp_path: Path
) -> None:
    window, _, _, workflow = _window_with_optimized_job(tmp_path)
    preview = workflow.preview_finish(window._selected_job_id())

    dialog = FinishDialog(preview)

    assert dialog.replace_source is True
    assert dialog.save_as is None
    assert dialog.cleanup is True
    assert dialog.remove_from_queue is True
    assert dialog.confirm_button.text() == "确认完成"
    assert dialog.preview.candidate == preview.candidate
    dialog.close()
    window.close()


def test_dialog_asks_for_a_destination_when_saving_a_copy(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    window, _, _, workflow = _window_with_optimized_job(tmp_path)
    preview = workflow.preview_finish(window._selected_job_id())
    target = tmp_path / "finished.pdf"
    monkeypatch.setattr(
        "pdf_book_tool.ui.finish_dialog.QFileDialog.getSaveFileName",
        lambda *args, **kwargs: (str(target), "PDF 文件 (*.pdf)"),
    )

    dialog = FinishDialog(preview)
    dialog.save_as_radio.setChecked(True)
    dialog._accept_if_ready()

    assert dialog.result() == QDialog.DialogCode.Accepted
    assert dialog.save_as == target
    dialog.close()
    window.close()


def test_dialog_stays_open_when_the_destination_is_cancelled(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    window, _, _, workflow = _window_with_optimized_job(tmp_path)
    preview = workflow.preview_finish(window._selected_job_id())
    monkeypatch.setattr(
        "pdf_book_tool.ui.finish_dialog.QFileDialog.getSaveFileName",
        lambda *args, **kwargs: ("", ""),
    )

    dialog = FinishDialog(preview)
    dialog.save_as_radio.setChecked(True)
    dialog._accept_if_ready()

    assert dialog.result() != QDialog.DialogCode.Accepted
    assert dialog.save_as is None
    dialog.close()
    window.close()


def test_finish_action_is_only_enabled_once_a_candidate_exists(
    application: QApplication, tmp_path: Path
) -> None:
    manager = JobManager(JobStore(tmp_path / "jobs2"))
    source = _pdf(tmp_path / "fresh.pdf")
    job = manager.create(source)
    workflow = PdfWorkflow(manager, optimizer=_FakeOptimizer())
    window = MainWindow(manager, workflow=workflow)

    window.job_table.setCurrentCell(0, 0)
    assert window.finish_action.isEnabled() is False, "还没有候选 PDF 时不能完成"

    workflow.run_optimization(job.id)
    window._refresh_queue()
    window.job_table.setCurrentCell(0, 0)

    assert window.finish_action.isEnabled() is True
    window.close()


def test_job_table_allows_multi_selection(
    application: QApplication, tmp_path: Path
) -> None:
    window, _, _, _ = _window_with_optimized_job(tmp_path)

    assert (
        window.job_table.selectionMode()
        == QAbstractItemView.SelectionMode.ExtendedSelection
    ), "批量完成需要多选"
    window.close()


def test_main_window_finish_replaces_source_and_empties_the_queue(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    window, manager, source, _ = _window_with_optimized_job(tmp_path)
    original_bytes = source.read_bytes()
    reported: list[str] = []
    monkeypatch.setattr(FinishDialog, "exec", lambda self: QDialog.DialogCode.Accepted)
    monkeypatch.setattr(
        "pdf_book_tool.ui.main_window.QMessageBox.information",
        lambda _parent, _title, text: reported.append(text),
    )

    window._finish_selected_jobs()

    assert source.read_bytes() != original_bytes
    backup_dir = tmp_path / "backup"
    assert (backup_dir / "book.backup.pdf").read_bytes() == original_bytes
    assert manager.list() == []
    assert window.job_table.rowCount() == 0
    assert reported and "已保留上一版备份" in reported[0] and "已清理 1 个任务" in reported[0]
    window.close()


def test_main_window_finishes_a_multi_selection_in_one_batch(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = JobManager(JobStore(tmp_path / "jobs"))
    workflow = PdfWorkflow(manager, optimizer=_FakeOptimizer())
    sources = []
    for name in ("first.pdf", "second.pdf", "third.pdf"):
        source = _pdf(tmp_path / name, marker="original")
        job = manager.create(source)
        workflow.run_optimization(job.id)
        sources.append((source, source.read_bytes()))
    window = MainWindow(manager, workflow=workflow)
    assert window.job_table.rowCount() == 3
    for row in range(3):
        window.job_table.setRangeSelected(QTableWidgetSelectionRange(row, 0, row, 1), True)
    assert window.finish_action.isEnabled() is True

    seen: dict[str, object] = {}

    def fake_exec(self: FinishDialog) -> int:
        seen["count"] = len(self.previews)
        seen["batch"] = self.batch
        seen["button"] = self.confirm_button.text()
        return QDialog.DialogCode.Accepted

    reported: list[str] = []
    monkeypatch.setattr(FinishDialog, "exec", fake_exec)
    monkeypatch.setattr(
        "pdf_book_tool.ui.main_window.QMessageBox.information",
        lambda _parent, _title, text: reported.append(text),
    )

    window._finish_selected_jobs()

    assert seen == {"count": 3, "batch": True, "button": "确认完成这 3 个任务"}
    assert manager.list() == [] and window.job_table.rowCount() == 0
    for source, original_bytes in sources:
        assert source.read_bytes() != original_bytes
        backup_dir = source.parent / "backup"
        assert (backup_dir / f"{source.stem}.backup.pdf").read_bytes() == original_bytes
    assert reported and "✔" in reported[0]
    window.close()


def test_batch_skips_jobs_without_a_candidate_and_says_so(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = JobManager(JobStore(tmp_path / "jobs"))
    workflow = PdfWorkflow(manager, optimizer=_FakeOptimizer())
    ready = _pdf(tmp_path / "ready.pdf", marker="original")
    job = manager.create(ready)
    workflow.run_optimization(job.id)
    original_bytes = ready.read_bytes()
    manager.create(_pdf(tmp_path / "pending.pdf"))
    window = MainWindow(manager, workflow=workflow)
    for row in range(2):
        window.job_table.setRangeSelected(QTableWidgetSelectionRange(row, 0, row, 1), True)
    notices: list[str] = []
    monkeypatch.setattr(FinishDialog, "exec", lambda self: QDialog.DialogCode.Accepted)
    monkeypatch.setattr(
        "pdf_book_tool.ui.main_window.QMessageBox.information",
        lambda _parent, _title, text: notices.append(text),
    )

    window._finish_selected_jobs()

    assert any("已跳过" in text for text in notices), notices
    assert ready.read_bytes() != original_bytes, "有候选的那本仍然被完成"
    assert [item.source.name for item in manager.list()] == ["pending.pdf"]
    window.close()


def test_batch_reports_a_document_that_fails_during_replacement(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One failing document must be reported without hiding the successes.

    The per-document failure is injected at the workflow boundary (a locked or
    corrupt file behaves the same way there); the other job still goes through
    the real replace-and-clean-up path.
    """

    manager = JobManager(JobStore(tmp_path / "jobs"))
    workflow = PdfWorkflow(manager, optimizer=_FakeOptimizer())
    locked = _pdf(tmp_path / "locked.pdf", marker="original")
    other = _pdf(tmp_path / "other.pdf", marker="original")
    for source in (locked, other):
        job = manager.create(source)
        workflow.run_optimization(job.id)
    locked_job = next(job for job in manager.list() if job.source.name == "locked.pdf")
    locked_bytes = locked.read_bytes()
    other_bytes = other.read_bytes()
    window = MainWindow(manager, workflow=workflow)
    for row in range(2):
        window.job_table.setRangeSelected(QTableWidgetSelectionRange(row, 0, row, 1), True)
    warnings: list[str] = []
    real_finish_job = workflow.finish_job

    def flaky_finish_job(job_id: str, **kwargs: object) -> object:
        if job_id == locked_job.id:
            raise WorkflowExecutionError("模拟：该 PDF 正被其他程序占用")
        return real_finish_job(job_id, **kwargs)

    monkeypatch.setattr(workflow, "finish_job", flaky_finish_job)
    monkeypatch.setattr(FinishDialog, "exec", lambda self: QDialog.DialogCode.Accepted)
    monkeypatch.setattr(
        "pdf_book_tool.ui.main_window.QMessageBox.warning",
        lambda _parent, _title, text: warnings.append(text),
    )

    window._finish_selected_jobs()

    assert warnings, "失败必须报告出来"
    assert "未完成" in warnings[0] and "locked.pdf" in warnings[0]
    assert locked.read_bytes() == locked_bytes, "失败的那本原样保留"
    assert other.read_bytes() != other_bytes, "另一本照常完成"
    assert [item.source.name for item in manager.list()] == ["locked.pdf"]
    window.close()


def test_dialog_defaults_to_keeping_a_backup_and_can_turn_it_off(
    application: QApplication, tmp_path: Path
) -> None:
    """用户要的选项：默认保留备份，可以主动选择不保留。"""

    window, _, source, workflow = _window_with_optimized_job(tmp_path)
    preview = workflow.preview_finish(window._selected_job_id())

    dialog = FinishDialog(preview)
    assert dialog.keep_backup is True
    assert "backup" in dialog.hint_label.text()

    dialog.keep_backup_check.setChecked(False)
    assert dialog.keep_backup is False
    assert "不保留备份" in dialog.hint_label.text()

    # 另存不替换原文件，备份选项就没有意义（置灰）
    dialog.save_as_radio.setChecked(True)
    assert dialog.keep_backup_check.isEnabled() is False
    dialog.replace_radio.setChecked(True)
    assert dialog.keep_backup_check.isEnabled() is True
    assert source.exists()
    dialog.close()
    window.close()


def test_finishing_without_a_backup_leaves_no_backup_folder(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    window, _, source, _workflow = _window_with_optimized_job(tmp_path)
    original_bytes = source.read_bytes()

    def accept_without_backup(self: FinishDialog) -> int:
        self.keep_backup_check.setChecked(False)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(FinishDialog, "exec", accept_without_backup)
    window._finish_selected_jobs()

    assert source.read_bytes() != original_bytes, "成品必须已经就位"
    assert not (tmp_path / "backup").exists()
    assert not any(tmp_path.glob("*.backup*"))
    window.close()
