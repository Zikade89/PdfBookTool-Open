"""Recognition slot and process-tree cleanup regressions."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import fitz
import pytest

from pdf_book_tool.services.ocr import skill_toc
from pdf_book_tool.services.ocr.run_lock import OcrBusyError, _pid_alive, acquire_run_lock


@pytest.mark.skipif(sys.platform != "win32", reason="Windows process API")
def test_windows_pid_alive() -> None:
    assert _pid_alive(os.getpid()) is True
    assert _pid_alive(999999) is False
    for pid in (0, None, True):
        assert _pid_alive(pid) is False


@pytest.mark.skipif(sys.platform != "win32", reason="Windows process API")
def test_windows_pid_alive_does_not_call_os_kill(monkeypatch: pytest.MonkeyPatch) -> None:
    def invalid_handle(*_args: object) -> None:
        raise OSError(6, "句柄无效")

    monkeypatch.setattr(os, "kill", invalid_handle)
    assert _pid_alive(os.getpid()) is True


@pytest.mark.skipif(sys.platform != "win32", reason="Windows process API")
def test_run_lock_blocks_second_run_when_os_kill_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def invalid_handle(*_args: object) -> None:
        raise OSError(6, "句柄无效")

    monkeypatch.setattr(os, "kill", invalid_handle)
    first = acquire_run_lock("A", directory=tmp_path)
    try:
        with pytest.raises(OcrBusyError):
            acquire_run_lock("B", directory=tmp_path)
    finally:
        first.release()
    second = acquire_run_lock("B", directory=tmp_path)
    second.release()


def test_run_lock_blocks_second_run_and_releases(tmp_path: Path) -> None:
    first = acquire_run_lock("A", directory=tmp_path)
    try:
        with pytest.raises(OcrBusyError, match="已经有一个识别任务正在运行") as exc:
            acquire_run_lock("B", directory=tmp_path)
        assert "A" in str(exc.value)
    finally:
        first.release()
    second = acquire_run_lock("B", directory=tmp_path)
    second.release()


@pytest.mark.parametrize("contents", [
    '{"pid": 999999, "started": "2026-01-01T00:00:00", "label": "旧任务"}',
    "not json",
])
def test_run_lock_replaces_stale_or_damaged_file(tmp_path: Path, contents: str) -> None:
    path = tmp_path / "ocr-run.lock"
    path.write_text(contents, encoding="utf-8")
    lock = acquire_run_lock("新任务", directory=tmp_path)
    try:
        assert json.loads(path.read_text(encoding="utf-8"))["label"] == "新任务"
    finally:
        lock.release()


def test_run_lock_release_is_idempotent_and_checks_owner(tmp_path: Path) -> None:
    lock = acquire_run_lock("A", directory=tmp_path)
    lock.release()
    lock.release()
    replacement = acquire_run_lock("B", directory=tmp_path)
    lock.release()
    assert replacement.path.exists()
    replacement.release()


def test_workbench_warns_on_busy_lock_and_starts_after_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from pdf_book_tool.services.app_settings import AppSettings, OcrSettings
    from pdf_book_tool.services.job_manager import JobManager
    from pdf_book_tool.services.job_store import JobStore
    from pdf_book_tool.services.workflow import PdfWorkflow
    from pdf_book_tool.ui.toc_workbench_dialog import TocWorkbenchDialog

    application = QApplication.instance() or QApplication([])
    monkeypatch.setenv("PDFBOOKTOOL_APP_DIR", str(tmp_path / "appdata"))
    source = tmp_path / "book.pdf"
    with fitz.open() as document:
        document.new_page()
        page = document.new_page()
        page.insert_text((72, 90), "目录 第一章", fontsize=12)
        document.new_page()
        document.save(source)
    manager = JobManager(JobStore(tmp_path / "jobs"))
    job = manager.create(source)
    dialog = TocWorkbenchDialog(
        job.id, source, PdfWorkflow(manager, optimizer=None),
        settings=AppSettings(ocr=OcrSettings(engine="local-text")),
    )
    for row in range(dialog.page_list.count()):
        dialog.page_list.item(row).setCheckState(
            Qt.CheckState.Checked if row == 1 else Qt.CheckState.Unchecked
        )

    class FakeSignal:
        def connect(self, _callback):
            pass

    class FakeWorker:
        def __init__(self, *_args, **_kwargs):
            self.completed = FakeSignal()
            self.failed = FakeSignal()

        def start(self):
            pass

        def isRunning(self):
            return False

    monkeypatch.setattr("pdf_book_tool.ui.toc_workbench_dialog.WorkflowTask", FakeWorker)
    warnings = []
    monkeypatch.setattr(
        "pdf_book_tool.ui.toc_workbench_dialog.QMessageBox.warning",
        lambda _parent, title, message: warnings.append((title, message)),
    )
    other = acquire_run_lock("别的任务")
    try:
        dialog.start_recognition()
        assert warnings and warnings[-1][0] == "已有一个识别任务在运行"
        assert "别的任务" in warnings[-1][1]
        assert dialog._worker is None
        assert dialog.start_button.isEnabled()
    finally:
        other.release()
    try:
        dialog.start_recognition()
        assert dialog._worker is not None
    finally:
        dialog.close()
    assert not (tmp_path / "appdata" / "ocr-run.lock").exists()
    application.processEvents()


def test_terminate_process_tree_uses_platform_command(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    class FakeProcess:
        pid = 1234
        killed = False

        def kill(self):
            self.killed = True

        def wait(self, *, timeout):
            assert timeout == 30

    process = FakeProcess()
    monkeypatch.setattr(skill_toc.subprocess, "run", lambda *args, **kwargs: calls.append((args, kwargs)))
    skill_toc._terminate_process_tree(process)
    if sys.platform == "win32":
        assert calls[0][0][0] == ["taskkill", "/F", "/T", "/PID", "1234"]
        assert calls[0][1]["capture_output"] is True
    else:
        assert process.killed


def test_cancel_terminates_silent_script_without_waiting_for_output(tmp_path: Path) -> None:
    script = tmp_path / "silent.py"
    script.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    cancel = threading.Event()
    from pdf_book_tool.services.ocr.skill_toc import SkillPaths, TocOcrCancelled

    timer = threading.Timer(0.3, cancel.set)
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(TocOcrCancelled):
            skill_toc.recognise(
                pdf=tmp_path / "book.pdf",
                toc_pages=(1,),
                first_page=1,
                dry_run_json=tmp_path / "out.json",
                paths=SkillPaths(script=script, python=Path(sys.executable)),
                cancel=cancel,
            )
    finally:
        timer.join()
    assert time.monotonic() - started < 10
