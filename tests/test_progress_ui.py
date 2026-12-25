"""Progress reporting: a long step must show movement, not a frozen window.

The optimisation used to run on the GUI thread, so the window really did freeze
with no indication of progress.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from pdf_book_tool.services.job_manager import JobManager
from pdf_book_tool.services.job_store import JobStore
from pdf_book_tool.services.progress import StageProgress
from pdf_book_tool.ui import main_window as window_module
from pdf_book_tool.ui.main_window import MainWindow
from pdf_book_tool.ui.task_worker import WorkflowTask


@pytest.fixture(scope="module")
def application() -> QApplication:
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def no_modal_dialogs(monkeypatch) -> None:
    """A real modal dialog would block an offscreen test forever."""

    for name in ("information", "warning", "critical"):
        monkeypatch.setattr(window_module.QMessageBox, name, staticmethod(lambda *a, **k: None))


def test_stage_progress_percentage() -> None:
    assert StageProgress("正在组装…").percent is None  # uncountable step
    assert StageProgress("渲染", 25, 100).percent == 25
    assert StageProgress("渲染", 5, 4).percent == 100  # clamped


def test_workflow_task_forwards_progress_and_result() -> None:
    seen: list[object] = []
    finished: list[object] = []

    def task(report):
        report(StageProgress("渲染黑白页", 1, 4))
        return "candidate"

    worker = WorkflowTask(task, with_progress=True)
    worker.progress.connect(seen.append)
    worker.completed.connect(finished.append)
    worker.run()  # same thread: signals are delivered synchronously

    assert [getattr(item, "done") for item in seen] == [1]
    assert finished == ["candidate"]


def test_workflow_task_without_progress_still_works() -> None:
    finished: list[object] = []
    worker = WorkflowTask(lambda: 42)
    worker.completed.connect(finished.append)
    worker.run()
    assert finished == [42]


def test_window_shows_and_hides_the_progress_bar(application: QApplication, tmp_path: Path) -> None:
    window = MainWindow(JobManager(JobStore(tmp_path / "jobs")), workflow=None)
    bar = window.progress_bar

    # isHidden() reflects the widget's own state; isVisible() is always False
    # offscreen because the window itself was never shown.
    assert bar.isHidden() is True
    window._begin_progress("正在优化：a.pdf")
    assert bar.isHidden() is False
    assert bar.maximum() == 0  # busy until counts arrive

    window._update_progress(StageProgress("渲染黑白页（第 2 页）", 1, 4))
    assert bar.maximum() == 100
    assert bar.value() == 25
    assert "%p%" in bar.format()

    window._update_progress(StageProgress("正在组装黑白 PDF…"))
    assert bar.maximum() == 0  # uncountable step -> busy again

    window._end_progress()
    assert bar.isHidden() is True


class _Signal:
    def connect(self, slot) -> None:  # pragma: no cover - no-op stub
        pass


class _FakeWorkflow:
    """Records how the window calls the workflow."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    def run_optimization(self, job_id: str, *, progress=None):
        self.calls.append((job_id, progress))
        return object()


def test_optimize_action_uses_a_worker_and_shows_progress(application, tmp_path, monkeypatch) -> None:
    """The click must not run the optimisation inline on the GUI thread."""

    captured: dict[str, object] = {}

    class FakeWorker:
        def __init__(self, task, parent=None, *, with_progress=False):
            captured["task"] = task
            captured["with_progress"] = with_progress
            self.progress = _Signal()
            self.completed = _Signal()
            self.failed = _Signal()
            self.started = False
            captured["worker"] = self

        def isRunning(self) -> bool:  # noqa: N802 (Qt naming)
            return False

        def start(self) -> None:
            self.started = True

    monkeypatch.setattr(window_module, "WorkflowTask", FakeWorker)

    source = tmp_path / "book.pdf"
    source.write_bytes(b"%PDF-1.4\n")
    manager = JobManager(JobStore(tmp_path / "jobs"))
    job = manager.create(source)
    workflow = _FakeWorkflow()
    window = MainWindow(manager, workflow=workflow)
    window.job_table.setCurrentCell(0, 0)
    window._run_selected_optimization()

    worker = captured["worker"]
    assert worker.started is True
    assert captured["with_progress"] is True  # the workflow gets a progress hook
    assert window.progress_bar.isHidden() is False
    assert "book.pdf" in window.progress_bar.format()

    # Running the task must forward the hook into the workflow call.
    def hook(update) -> None:
        pass

    captured["task"](hook)
    assert workflow.calls == [(job.id, hook)]

    window._optimization_finished(object())
    assert window.progress_bar.isHidden() is True

    window._begin_progress("正在优化：b.pdf")
    window._optimization_failed("boom")
    assert window.progress_bar.isHidden() is True
