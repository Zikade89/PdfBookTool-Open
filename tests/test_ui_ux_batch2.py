"""Regression checks for the light theme and queue presentation."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication, QStackedWidget, QWidget

from pdf_book_tool.domain.models import JobStage, PdfJob
from pdf_book_tool.services.job_manager import JobManager
from pdf_book_tool.services.job_store import JobStore
from pdf_book_tool.services.workflow import ArchiveImportBatchResult
from pdf_book_tool.ui.job_table import JobTable
from pdf_book_tool.ui.main_window import MainWindow
from pdf_book_tool.ui.pdg_import_dialog import PdgImportDialog, describe_outcome
from pdf_book_tool.ui.theme import Theme, apply_theme


@pytest.fixture(scope="module")
def application() -> QApplication:
    return QApplication.instance() or QApplication([])


def test_application_theme(application: QApplication) -> None:
    assert Theme.app_stylesheet().strip()
    apply_theme(application)
    assert "#2563eb" in application.styleSheet()


def test_empty_queue_switches_after_import_and_removal(application: QApplication, tmp_path: Path) -> None:
    manager = JobManager(JobStore(tmp_path / "jobs"))
    window = MainWindow(manager, workflow=None)
    assert isinstance(window.central_stack, QStackedWidget)
    assert window.central_stack.objectName() == "centralStack"
    assert window.empty_state.objectName() == "emptyImportState"
    assert window.central_stack.currentWidget() is window.empty_state
    for name in ("emptyImportPdfButton", "emptyConvertArchiveButton", "emptyConvertEpubButton"):
        assert window.findChild(QWidget, name) is not None

    source = tmp_path / "sample.pdf"
    source.write_bytes(b"%PDF-1.4\n")
    assert window.import_paths([source]) == 1
    assert window.central_stack.currentWidget() is window.job_table
    assert window.job_table.objectName() == "jobTable"
    for job in manager.list():
        manager.remove(job.id)
    window._refresh_queue()
    assert window.central_stack.currentWidget() is window.empty_state
    window.close()


def test_job_table_chinese_status_and_size(application: QApplication, tmp_path: Path) -> None:
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"x" * (2 * 1024 * 1024))
    table = JobTable()
    table.display_jobs([PdfJob.create(source), PdfJob(id="missing", source=tmp_path / "lost.pdf", stage=JobStage.FAILED)])
    assert [table.horizontalHeaderItem(i).text() for i in range(3)] == ["书名 / 文件", "当前状态", "文件大小"]
    assert table.item(0, 0).text() == "sample.pdf"
    assert table.item(0, 0).toolTip() == str(source)
    assert table.item(0, 1).text() == "已导入"
    assert table.item(0, 2).text() == "2.0 MB"
    assert table.item(1, 1).text() == "处理失败"
    assert table.item(1, 2).text() == "—"


def test_pdg_summary_bar_keeps_public_interface(application: QApplication) -> None:
    outcome = ArchiveImportBatchResult(results=(), failures=())
    dialog = PdgImportDialog(outcome)
    assert dialog.findChild(QWidget, "pdgSummaryBar") is not None
    assert dialog.summary_edit.objectName() == "pdgImportText"
    assert dialog.summary_edit.toPlainText() == describe_outcome(outcome)
    assert dialog.open_folder_button.objectName() == "openOutputFolderButton"
    assert dialog.outputs == ()
    dialog.close()
