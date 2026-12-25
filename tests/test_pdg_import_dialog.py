"""The result window for archive conversions (offscreen, no file work)."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from pdg_fixtures import broken_html_bytes, encrypted_pdg_bytes, jpeg_bytes, make_zip

from pdf_book_tool.services.job_manager import JobManager
from pdf_book_tool.services.job_store import JobStore
from pdf_book_tool.services.workflow import PdfWorkflow
from pdf_book_tool.ui.pdg_import_dialog import PdgImportDialog, describe_outcome


@pytest.fixture(scope="module")
def application() -> QApplication:
    return QApplication.instance() or QApplication([])


def _outcome(tmp_path: Path):
    store = JobStore(tmp_path / "jobs")
    workflow = PdfWorkflow(JobManager(store), optimizer=None)
    good = make_zip(
        tmp_path / "good.zip",
        {
            "cov001.pdg": jpeg_bytes(),
            "000001.pdg": encrypted_pdg_bytes(),
            "000002.pdg": broken_html_bytes(),
        },
    )
    bad = tmp_path / "bad.zip"
    bad.write_bytes(b"definitely not a zip")
    return workflow.import_archives([good, bad])


def test_describe_outcome_reports_pages_skips_and_failures(
    application: QApplication, tmp_path: Path
) -> None:
    text = describe_outcome(_outcome(tmp_path))

    assert "已转换 1 本" in text
    assert "（1 页）" in text
    assert "含 1 页受加密保护的页面已跳过；另有 1 页无法读取" in text
    assert "加密 PDG" in text
    assert "有 1 本没有转换成功：" in text
    assert "bad.zip" in text
    assert "密码" not in text  # 密码内容绝不回显


