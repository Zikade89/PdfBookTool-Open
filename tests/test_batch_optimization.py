"""Batch black-and-white optimization: the whole selection in one run.

Optimising one book at a time was the last manual loop left in the program, so
the workflow gained a per-job-safe batch that the window drives from a
multi-row selection.
"""

from __future__ import annotations

from pathlib import Path

import fitz
import pytest
from PySide6.QtWidgets import QApplication

from pdf_book_tool.domain.models import JobStage
from pdf_book_tool.services.job_manager import JobManager
from pdf_book_tool.services.job_store import JobStore
from pdf_book_tool.services.progress import StageProgress
from pdf_book_tool.services.workflow import OptimizationBatchResult, PdfWorkflow
from pdf_book_tool.ui import main_window as window_module
from pdf_book_tool.ui.main_window import MainWindow


def _pdf(path: Path, *, pages: int = 3, marker: str = "") -> Path:
    with fitz.open() as document:
        for _ in range(pages):
            page = document.new_page()
            page.draw_rect(fitz.Rect(40, 40, 240, 240), color=(0, 0, 0), fill=(0.5, 0.5, 0.5))
            if marker:
                page.insert_text((60, 300), marker)
        document.save(path)
    return path


class _FakeOptimizer:
    """Writes a valid candidate, and fails for the books named in ``fail_for``."""

    def __init__(self, fail_for: frozenset[str] = frozenset()) -> None:
        self.fail_for = fail_for
        self.seen: list[str] = []

    def optimize(
        self,
        source: Path,
        destination: Path,
        *,
        work_directory: Path | None = None,
        progress: object | None = None,
    ) -> object:
        self.seen.append(source.name)
        if source.name in self.fail_for:
            raise RuntimeError("渲染失败（测试）")
        if callable(progress):
            progress(StageProgress("渲染黑白页", 1, 4))
        _pdf(destination, pages=3, marker="optimized")
        return object()


def _queued(tmp_path: Path, names: tuple[str, ...] = ("a.pdf", "b.pdf", "c.pdf")):
    manager = JobManager(JobStore(tmp_path / "jobs"))
    optimizer = _FakeOptimizer()
    workflow = PdfWorkflow(manager, optimizer=optimizer)
    jobs = [manager.create(_pdf(tmp_path / name, marker="original")) for name in names]
    return workflow, manager, optimizer, jobs


def test_batch_optimizes_every_job_and_labels_the_progress(tmp_path: Path) -> None:
    workflow, manager, optimizer, jobs = _queued(tmp_path)
    updates: list[object] = []

    outcome = workflow.run_optimizations([job.id for job in jobs], progress=updates.append)

    assert outcome.optimized_count == 3 and outcome.failed_count == 0
    assert optimizer.seen == ["a.pdf", "b.pdf", "c.pdf"]
    messages = [str(getattr(update, "message", update)) for update in updates]
    assert messages == [
        "第 1/3 本 · 渲染黑白页",
        "第 2/3 本 · 渲染黑白页",
        "第 3/3 本 · 渲染黑白页",
    ]
    for job in jobs:
        assert manager.get(job.id).stage is JobStage.TOC_REVIEW
        assert Path(manager.get(job.id).artifacts["optimized_pdf"]).is_file()


def test_batch_keeps_going_when_one_book_fails(tmp_path: Path) -> None:
    workflow, manager, optimizer, jobs = _queued(tmp_path)
    optimizer.fail_for = frozenset({"b.pdf"})

    outcome = workflow.run_optimizations([job.id for job in jobs])

    assert outcome.optimized_count == 2 and outcome.failed_count == 1
    label, message = outcome.failures[0]
    assert label == "b.pdf" and "渲染失败" in message
    assert manager.get(jobs[1].id).stage is JobStage.FAILED
    assert manager.get(jobs[0].id).stage is JobStage.TOC_REVIEW
    assert manager.get(jobs[2].id).stage is JobStage.TOC_REVIEW


def test_batch_reports_a_broken_record_without_stopping(tmp_path: Path) -> None:
    workflow, _manager, _optimizer, jobs = _queued(tmp_path, names=("a.pdf", "b.pdf"))

    outcome = workflow.run_optimizations(["missing-job-id", *(job.id for job in jobs)])

    assert outcome.optimized_count == 2 and outcome.failed_count == 1
    assert outcome.failures[0][0] == "missing-job-id"


def test_batch_without_a_progress_hook_still_optimizes(tmp_path: Path) -> None:
    workflow, _manager, _optimizer, jobs = _queued(tmp_path, names=("a.pdf", "b.pdf"))

    outcome = workflow.run_optimizations([job.id for job in jobs])

    assert outcome.optimized_count == 2


@pytest.fixture(scope="module")
def application() -> QApplication:
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def no_modal_dialogs(monkeypatch) -> None:
    """A real modal dialog would block an offscreen test forever."""

    for name in ("information", "warning", "critical"):
        monkeypatch.setattr(window_module.QMessageBox, name, staticmethod(lambda *a, **k: None))


class _Signal:
    def connect(self, slot) -> None:  # pragma: no cover - no-op stub
        pass


class _FakeWorkflow:
    """Records how the window asks for work."""

    def __init__(self) -> None:
        self.single: list[tuple[str, object]] = []
        self.batch: list[tuple[list[str], object]] = []

    def run_optimization(self, job_id: str, *, progress=None):
        self.single.append((job_id, progress))
        return object()

    def run_optimizations(self, job_ids, *, progress=None):
        self.batch.append((list(job_ids), progress))
        return OptimizationBatchResult(results=(), failures=())


def _capture_worker(monkeypatch) -> dict:
    captured: dict[str, object] = {}

    class FakeWorker:
        def __init__(self, task, parent=None, *, with_progress=False):
            captured["task"] = task
            captured["worker"] = self
            self.progress = _Signal()
            self.completed = _Signal()
            self.failed = _Signal()
            self.started = False

        def isRunning(self) -> bool:  # noqa: N802 (Qt naming)
            return False

        def start(self) -> None:
            self.started = True

    monkeypatch.setattr(window_module, "WorkflowTask", FakeWorker)
    return captured


def _window_with_jobs(tmp_path: Path, names: tuple[str, ...], workflow):
    manager = JobManager(JobStore(tmp_path / "jobs"))
    jobs = []
    for name in names:
        source = tmp_path / name
        source.write_bytes(b"%PDF-1.4\n")
        jobs.append(manager.create(source))
    return MainWindow(manager, workflow=workflow), jobs


def test_window_runs_every_selected_row_in_one_batch(
    application: QApplication, tmp_path: Path, monkeypatch
) -> None:
    captured = _capture_worker(monkeypatch)
    workflow = _FakeWorkflow()
    window, jobs = _window_with_jobs(tmp_path, ("a.pdf", "b.pdf", "c.pdf"), workflow)

    window.job_table.selectAll()
    window._run_selected_optimization()

    assert captured["worker"].started is True
    assert "批量优化 3 个 PDF" in window.progress_bar.format()

    hook = object()
    captured["task"](hook)
    assert workflow.single == []  # a multi-row selection never runs the single path
    batched_ids, batched_hook = workflow.batch[0]
    assert sorted(batched_ids) == sorted(job.id for job in jobs)
    assert batched_hook is hook


def test_window_still_uses_the_single_call_for_one_selection(
    application: QApplication, tmp_path: Path, monkeypatch
) -> None:
    """The one-book path is unchanged (its progress text is asserted elsewhere)."""

    captured = _capture_worker(monkeypatch)
    workflow = _FakeWorkflow()
    window, jobs = _window_with_jobs(tmp_path, ("a.pdf", "b.pdf"), workflow)

    window.job_table.setCurrentCell(1, 0)
    selected_name = window.job_table.item(1, 0).text()
    window._run_selected_optimization()

    assert "批量" not in window.progress_bar.format()
    assert selected_name in window.progress_bar.format()
    hook = object()
    captured["task"](hook)
    expected_id = next(job.id for job in jobs if job.source.name == selected_name)
    assert workflow.single == [(expected_id, hook)]
    assert workflow.batch == []


def test_batch_result_lists_the_failures(application: QApplication, tmp_path: Path, monkeypatch) -> None:
    captured_messages: list[tuple[str, str]] = []
    monkeypatch.setattr(
        window_module.QMessageBox,
        "warning",
        staticmethod(lambda parent, title, text, *a, **k: captured_messages.append((title, text))),
    )
    window, _jobs = _window_with_jobs(tmp_path, ("a.pdf",), _FakeWorkflow())
    window._begin_progress("正在优化")

    window._optimization_finished(
        OptimizationBatchResult(results=(), failures=(("a.pdf", "渲染失败（测试）"),))
    )

    assert window.progress_bar.isHidden() is True
    title, text = captured_messages[-1]
    assert "部分完成" in title and "a.pdf" in text and "渲染失败" in text
    assert "失败 1 个" in window.statusBar().currentMessage()
