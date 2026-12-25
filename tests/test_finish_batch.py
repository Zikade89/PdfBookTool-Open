"""Batch finishing: several jobs replaced, saved or reported in one pass."""

from __future__ import annotations

from pathlib import Path

import fitz
import pytest

from pdf_book_tool.services.job_manager import JobManager
from pdf_book_tool.services.job_store import JobStore
from pdf_book_tool.services.workflow import PdfWorkflow, WorkflowExecutionError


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
        if work_directory is not None:
            work_directory = Path(work_directory)
            work_directory.mkdir(parents=True, exist_ok=True)
            (work_directory / "replace-report.json").write_text("[]", encoding="utf-8")
        return object()


def _batch(tmp_path: Path, names: tuple[str, ...] = ("a.pdf", "b.pdf", "c.pdf")):
    manager = JobManager(JobStore(tmp_path / "jobs"))
    workflow = PdfWorkflow(manager, optimizer=_FakeOptimizer())
    jobs = []
    for name in names:
        source = _pdf(tmp_path / name, marker="original")
        job = manager.create(source)
        workflow.run_optimization(job.id)
        jobs.append((job.id, source, source.read_bytes()))
    return workflow, manager, jobs


def test_batch_replaces_every_source_and_cleans_up(tmp_path: Path) -> None:
    workflow, manager, jobs = _batch(tmp_path)

    outcome = workflow.finish_jobs([job_id for job_id, _, _ in jobs], replace_source=True)

    assert outcome.finished_count == 3 and outcome.failed_count == 0
    for job_id, source, original in jobs:
        assert source.read_bytes() != original, f"{source.name} 应已被成品替换"
        backup_dir = source.parent / "backup"
        assert (backup_dir / f"{source.stem}.backup.pdf").read_bytes() == original
        assert not (manager.work_directory / "candidates" / job_id).exists()
    assert len(outcome.cleaned) == 3
    assert manager.list() == []


def test_batch_keeps_going_when_one_job_fails(tmp_path: Path) -> None:
    workflow, manager, jobs = _batch(tmp_path)
    broken_id, broken_source, broken_original = jobs[1]
    _pdf(Path(manager.get(broken_id).artifacts["optimized_pdf"]), pages=7, marker="tampered")

    outcome = workflow.finish_jobs([job_id for job_id, _, _ in jobs], replace_source=True)

    assert outcome.finished_count == 2 and outcome.failed_count == 1
    label, message = outcome.failures[0]
    assert label == "b.pdf" and "未通过核验" in message
    assert broken_source.read_bytes() == broken_original, "失败的那本必须原样保留"
    assert [job.source.name for job in manager.list()] == ["b.pdf"]
    for job_id, source, original in (jobs[0], jobs[2]):
        assert source.read_bytes() != original


def test_batch_saves_copies_into_one_folder(tmp_path: Path) -> None:
    workflow, manager, jobs = _batch(tmp_path)
    folder = tmp_path / "成品合集"

    outcome = workflow.finish_jobs(
        [job_id for job_id, _, _ in jobs], replace_source=False, save_to_directory=folder
    )

    assert outcome.failed_count == 0
    for _job_id, source, original in jobs:
        copied = folder / f"{source.stem}.completed.pdf"
        assert copied.is_file()
        assert source.read_bytes() == original, "另存模式不改动原文件"
    assert manager.list() == []
    assert not any((manager.work_directory / "candidates").glob("*"))


def test_batch_saving_never_overwrites_an_existing_copy(tmp_path: Path) -> None:
    workflow, _manager, jobs = _batch(tmp_path, names=("a.pdf",))
    folder = tmp_path / "成品合集"
    folder.mkdir()
    existing = folder / "a.completed.pdf"
    existing.write_bytes(b"occupied")

    workflow.finish_jobs(
        [job_id for job_id, _, _ in jobs], replace_source=False, save_to_directory=folder
    )

    assert existing.read_bytes() == b"occupied"
    assert (folder / "a.completed-2.pdf").is_file()


def test_batch_requires_a_folder_when_saving(tmp_path: Path) -> None:
    workflow, _manager, jobs = _batch(tmp_path, names=("a.pdf",))

    outcome = workflow.finish_jobs([job_id for job_id, _, _ in jobs], replace_source=False)

    assert outcome.finished_count == 0 and outcome.failed_count == 1
    assert "另存文件夹" in outcome.failures[0][1]


def test_batch_previews_skip_jobs_without_a_candidate(tmp_path: Path) -> None:
    workflow, manager, jobs = _batch(tmp_path, names=("a.pdf",))
    pending = manager.create(_pdf(tmp_path / "pending.pdf"))

    previews = workflow.preview_finish_many([jobs[0][0], pending.id])

    assert [preview.source.name for preview in previews] == ["a.pdf"]
    with pytest.raises(WorkflowExecutionError):
        workflow.preview_finish(pending.id)
