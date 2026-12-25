"""GUI-level checks for the work-directory setting, driven offscreen."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QDialog  # noqa: E402

from pdf_book_tool.services.app_settings import AppSettingsStore  # noqa: E402
from pdf_book_tool.services.job_manager import JobManager  # noqa: E402
from pdf_book_tool.services.job_store import JobStore  # noqa: E402
from pdf_book_tool.ui.main_window import MainWindow  # noqa: E402
from pdf_book_tool.ui.settings_dialog import SettingsDialog  # noqa: E402


@pytest.fixture(scope="module")
def application() -> QApplication:
    return QApplication.instance() or QApplication([])


def test_settings_action_is_enabled(application: QApplication, tmp_path: Path) -> None:
    window = MainWindow(JobManager(JobStore(tmp_path / "old")))

    assert window.settings_action.isEnabled()
    window.close()


def test_dialog_accepts_a_typed_directory(application: QApplication, tmp_path: Path) -> None:
    dialog = SettingsDialog(tmp_path / "old", default=tmp_path / "default")

    dialog.directory_edit.setText(str(tmp_path / "chosen"))
    dialog._accept_if_usable()

    assert dialog.result() == QDialog.DialogCode.Accepted
    assert dialog.chosen_directory() == tmp_path / "chosen"
    assert (tmp_path / "chosen").is_dir()


def test_dialog_reports_an_unusable_directory(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocked = tmp_path / "already-a-file.pdf"
    blocked.write_text("x", encoding="utf-8")
    warnings: list[str] = []
    monkeypatch.setattr(
        "pdf_book_tool.ui.settings_dialog.QMessageBox.warning",
        lambda _parent, _title, text: warnings.append(text),
    )
    dialog = SettingsDialog(tmp_path / "old", default=tmp_path / "default")

    dialog.directory_edit.setText(str(blocked))
    dialog._accept_if_usable()

    assert warnings and "无法使用该工作目录" in warnings[0]
    assert dialog.result() != QDialog.DialogCode.Accepted
    with pytest.raises(RuntimeError):
        dialog.chosen_directory()


def test_apply_work_directory_moves_the_queue_and_persists(
    application: QApplication, tmp_path: Path
) -> None:
    settings_path = tmp_path / "settings.json"
    manager = JobManager(JobStore(tmp_path / "old"))
    source = tmp_path / "book.pdf"
    source.write_bytes(b"%PDF-1.7")
    job = manager.create(source)
    window = MainWindow(manager, settings_store=AppSettingsStore(settings_path))

    report = window.apply_work_directory(tmp_path / "new")

    assert report is not None
    assert report.destination == tmp_path / "new"
    assert manager.work_directory == tmp_path / "new"
    assert window.job_table.rowCount() == 1
    assert (tmp_path / "new" / f"{job.id}.json").is_file()
    stored = json.loads(settings_path.read_text(encoding="utf-8"))
    assert Path(stored["work_directory"]) == tmp_path / "new"
    assert AppSettingsStore(settings_path).load().work_directory == tmp_path / "new"
    window.close()


def test_applying_the_current_directory_changes_nothing(
    application: QApplication, tmp_path: Path
) -> None:
    settings_path = tmp_path / "settings.json"
    window = MainWindow(
        JobManager(JobStore(tmp_path / "old")), settings_store=AppSettingsStore(settings_path)
    )

    assert window.apply_work_directory(tmp_path / "old") is None
    assert not settings_path.exists()
    window.close()
