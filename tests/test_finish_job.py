"""Finishing a job: publishing the candidate, replacing, and cleaning up."""

from __future__ import annotations

import shutil
from pathlib import Path

import fitz
import pytest

from pdf_book_tool.services.file_transaction import next_available_backup
from pdf_book_tool.services.job_manager import JobManager
from pdf_book_tool.services.job_store import JobStore
from pdf_book_tool.services.workflow import PdfWorkflow, WorkflowExecutionError


def _pdf(path: Path, *, pages: int = 3, marker: str = "") -> Path:
    with fitz.open() as document:
        for _ in range(pages):
            page = document.new_page()
            page.draw_rect(
                fitz.Rect(40, 40, 240, 240), color=(1, 0, 0), fill=(1, 0, 0)
            )
            if marker:
                page.insert_text((60, 300), marker)
        document.save(path)
    return path


class _FakeOptimizer:
    """Produces a candidate (one extra page marker) and a work folder."""

    def optimize(self, source: Path, destination: Path, *, work_directory: Path | None = None) -> object:
        _pdf(destination, pages=3, marker="optimized")
        if work_directory is not None:
            work_directory = Path(work_directory)
            (work_directory / "monochrome_images").mkdir(parents=True, exist_ok=True)
            (work_directory / "monochrome_images" / "000001.tif").write_bytes(b"tiff")
            (work_directory / "replace-report.json").write_text("[]", encoding="utf-8")
        return object()


def _job(tmp_path: Path, name: str = "book.pdf"):
    manager = JobManager(JobStore(tmp_path / "jobs"))
    source = _pdf(tmp_path / name, marker="original")
    original_bytes = source.read_bytes()
    job = manager.create(source)
    workflow = PdfWorkflow(manager, optimizer=_FakeOptimizer())
    workflow.run_optimization(job.id)
    return workflow, manager, job.id, source, original_bytes


def test_preview_finish_uses_the_latest_candidate(tmp_path: Path) -> None:
    workflow, manager, job_id, source, _ = _job(tmp_path)

    preview = workflow.preview_finish(job_id)

    assert preview.source == source
    assert preview.candidate == manager.get(job_id).artifacts["optimized_pdf"]
    assert preview.report.ok and not preview.uses_bookmarks


def test_preview_finish_without_a_candidate_explains_itself(tmp_path: Path) -> None:
    manager = JobManager(JobStore(tmp_path / "jobs"))
    source = _pdf(tmp_path / "fresh.pdf")
    job = manager.create(source)
    workflow = PdfWorkflow(manager, optimizer=_FakeOptimizer())

    with pytest.raises(WorkflowExecutionError, match="还没有可用的候选 PDF"):
        workflow.preview_finish(job.id)


def test_finishing_replaces_the_source_keeps_a_backup_and_cleans_up(tmp_path: Path) -> None:
    workflow, manager, job_id, source, original_bytes = _job(tmp_path)
    work_folder = manager.work_directory / "candidates" / job_id
    backup_dir = source.parent / "backup"

    result = workflow.finish_job(job_id, replace_source=True)

    assert result.destination == source
    assert source.read_bytes() != original_bytes, "原文件已被成品替换"
    with fitz.open(source) as document:
        assert "optimized" in document[0].get_text()
    assert result.backup is not None and result.backup.read_bytes() == original_bytes
    assert result.backup.parent == backup_dir
    assert not work_folder.exists(), "中间文件应被清理"
    assert result.cleaned == (work_folder,)
    assert result.job_removed and manager.list() == []


def test_finishing_can_save_a_copy_and_leave_the_source_alone(tmp_path: Path) -> None:
    workflow, manager, job_id, source, original_bytes = _job(tmp_path)
    destination = tmp_path / "输出" / "成品.pdf"
    work_folder = manager.work_directory / "candidates" / job_id

    result = workflow.finish_job(job_id, replace_source=False, save_as=destination)

    assert result.destination == destination and destination.is_file()
    assert result.backup is None
    assert source.read_bytes() == original_bytes, "原文件必须保持不动"
    assert not work_folder.exists()
    assert manager.list() == []


def test_cleanup_preserves_a_requested_save_path_inside_work_folder(tmp_path: Path) -> None:
    workflow, manager, job_id, _, _ = _job(tmp_path)
    work_folder = manager.work_directory / "candidates" / job_id
    destination = work_folder / "my-final.pdf"

    result = workflow.finish_job(job_id, replace_source=False, save_as=destination)

    assert destination.is_file()
    assert result.cleaned == ()
    assert work_folder.is_dir()


def test_finishing_can_keep_the_working_files_and_the_queue_entry(tmp_path: Path) -> None:
    workflow, manager, job_id, _, _ = _job(tmp_path)
    work_folder = manager.work_directory / "candidates" / job_id

    result = workflow.finish_job(
        job_id, replace_source=True, cleanup=False, remove_from_queue=False
    )

    assert result.cleaned == () and work_folder.is_dir()
    assert result.job_removed is False
    assert [job.id for job in manager.list()] == [job_id]


def test_finishing_twice_uses_a_second_backup_name(tmp_path: Path) -> None:
    workflow, manager, job_id, source, original_bytes = _job(tmp_path)
    backup_dir = source.parent / "backup"
    workflow.finish_job(job_id, replace_source=True)

    again = manager.create(source)
    workflow.run_optimization(again.id)
    result = workflow.finish_job(again.id, replace_source=True)

    assert result.backup is not None and result.backup.name.endswith(".backup-2.pdf")
    assert result.backup.parent == backup_dir
    assert result.backup.read_bytes() != original_bytes


def test_finishing_refuses_a_candidate_that_fails_verification(tmp_path: Path) -> None:
    workflow, manager, job_id, source, original_bytes = _job(tmp_path)
    candidate = Path(manager.get(job_id).artifacts["optimized_pdf"])
    _pdf(candidate, pages=5, marker="tampered")  # page count no longer matches
    work_folder = manager.work_directory / "candidates" / job_id

    with pytest.raises(WorkflowExecutionError, match="未通过核验"):
        workflow.finish_job(job_id, replace_source=True)

    assert source.read_bytes() == original_bytes, "核验失败时不能动原文件"
    assert work_folder.is_dir() and [job.id for job in manager.list()] == [job_id]


def test_finishing_requires_a_destination_when_saving_a_copy(tmp_path: Path) -> None:
    workflow, _, job_id, source, original_bytes = _job(tmp_path)

    with pytest.raises(WorkflowExecutionError, match="请选择另存位置"):
        workflow.finish_job(job_id, replace_source=False)

    assert source.read_bytes() == original_bytes


def test_finishing_cannot_save_over_the_source_itself(tmp_path: Path) -> None:
    workflow, _, job_id, source, original_bytes = _job(tmp_path)

    with pytest.raises(WorkflowExecutionError, match="不能就是原文件"):
        workflow.finish_job(job_id, replace_source=False, save_as=source)

    assert source.read_bytes() == original_bytes


def test_next_available_backup_skips_taken_names(tmp_path: Path) -> None:
    source = _pdf(tmp_path / "book.pdf")
    backup_dir = tmp_path / "backup"

    assert next_available_backup(source) == backup_dir / "book.backup.pdf"
    backup_dir.mkdir()
    shutil.copy2(source, backup_dir / "book.backup.pdf")
    assert next_available_backup(source) == backup_dir / "book.backup-2.pdf"
    shutil.copy2(source, backup_dir / "book.backup-2.pdf")
    assert next_available_backup(source) == backup_dir / "book.backup-3.pdf"
