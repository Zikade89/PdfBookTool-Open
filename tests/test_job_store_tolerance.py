"""A user's work folder may contain unrelated JSON files."""

from __future__ import annotations

import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from pdf_book_tool.services.job_manager import JobManager
from pdf_book_tool.services.job_store import JobStore
from pdf_book_tool.ui.main_window import MainWindow


@pytest.fixture(scope="module")
def application() -> QApplication:
    return QApplication.instance() or QApplication([])


def _write_foreign_json(directory: Path) -> None:
    sample = [["🇺🇸美国洛杉矶02|流媒体|0.01x", "206", 5242881, 9.461202, 541.15]]
    (directory / "google_bench.json").write_text(json.dumps(sample, ensure_ascii=False), encoding="utf-8")
    (directory / "us_delay.json").write_text(json.dumps(sample, ensure_ascii=False), encoding="utf-8")


def test_foreign_top_level_arrays_are_skipped(tmp_path: Path) -> None:
    _write_foreign_json(tmp_path)
    store = JobStore(tmp_path)

    assert store.list() == []
    assert len(store.skipped) == 2
    assert {path.name for path, _reason in store.skipped} == {"google_bench.json", "us_delay.json"}


def test_valid_job_survives_a_partial_job_record(tmp_path: Path) -> None:
    manager = JobManager(JobStore(tmp_path))
    manager.create(tmp_path / "book.pdf")
    (tmp_path / "broken.json").write_text(
        json.dumps({"id": "broken", "source": "book.pdf", "stage": "analysis"}), encoding="utf-8"
    )

    jobs = manager.list()

    assert len(jobs) == 1
    assert len(manager._store.skipped) == 1
    assert manager._store.skipped[0][0].name == "broken.json"


def test_load_remains_strict_for_bad_and_missing_records(tmp_path: Path) -> None:
    _write_foreign_json(tmp_path)
    (tmp_path / "broken.json").write_text(
        '{"id": "broken", "source": "book.pdf", "stage": "analysis"}', encoding="utf-8"
    )
    store = JobStore(tmp_path)

    with pytest.raises(ValueError):
        store.load("google_bench")
    with pytest.raises(ValueError):
        store.load("broken")
    with pytest.raises(FileNotFoundError):
        store.load("missing")


def test_job_manager_exposes_skipped_records(tmp_path: Path) -> None:
    _write_foreign_json(tmp_path)
    manager = JobManager(JobStore(tmp_path))

    assert manager.list() == []
    assert isinstance(manager.skipped_records, tuple)
    assert len(manager.skipped_records) == 2


def test_window_starts_with_only_foreign_json_and_reports_it(application: QApplication, tmp_path: Path) -> None:
    _write_foreign_json(tmp_path)
    window = MainWindow(JobManager(JobStore(tmp_path)), workflow=None)

    assert window.job_table.rowCount() == 0
    message = window.statusBar().currentMessage()
    assert "跳过" in message and "google_bench.json" in message


def test_window_reports_skipped_json_alongside_a_valid_job(application: QApplication, tmp_path: Path) -> None:
    _write_foreign_json(tmp_path)
    manager = JobManager(JobStore(tmp_path))
    manager.create(tmp_path / "book.pdf")
    window = MainWindow(manager, workflow=None)

    assert window.job_table.rowCount() == 1
    message = window.statusBar().currentMessage()
    assert "跳过" in message and "google_bench.json" in message
