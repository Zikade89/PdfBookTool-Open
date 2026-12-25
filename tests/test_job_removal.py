"""Removing jobs from the queue without touching the imported PDF."""

from __future__ import annotations

from pathlib import Path

import pytest

from pdf_book_tool.domain.models import JobStage
from pdf_book_tool.services.job_manager import JobManager
from pdf_book_tool.services.job_store import JobStore


def _manager(tmp_path: Path) -> JobManager:
    return JobManager(JobStore(tmp_path / "jobs"))


def _create(manager: JobManager, tmp_path: Path, name: str = "book.pdf"):
    source = tmp_path / name
    source.write_bytes(b"%PDF-1.7")
    return manager.create(source), source


def test_store_delete_drops_only_the_record(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    job, _ = _create(manager, tmp_path)

    manager.get_record(job.id)
    manager._store.delete(job.id)  # noqa: SLF001 - targeted store-level check

    assert manager.list() == []


def test_remove_without_files_keeps_candidates(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    job, source = _create(manager, tmp_path)
    candidate = manager.work_directory / "candidates" / job.id / "book.optimized.pdf"
    candidate.parent.mkdir(parents=True)
    candidate.write_bytes(b"%PDF-1.7")

    removed = manager.remove(job.id)

    assert removed == ()
    assert manager.list() == []
    assert candidate.is_file(), "候选文件必须保留"
    assert source.is_file(), "原 PDF 必须保留"


def test_remove_with_files_deletes_the_candidate_folder(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    job, source = _create(manager, tmp_path)
    job_folder = manager.work_directory / "candidates" / job.id
    (job_folder / "optimization-work").mkdir(parents=True)
    (job_folder / "optimization-work" / "replace-report.json").write_text("[]", encoding="utf-8")
    keep = manager.work_directory / "candidates" / "other-job"
    keep.mkdir(parents=True)

    removed = manager.remove(job.id, delete_files=True)

    assert removed == (job_folder,)
    assert not job_folder.exists()
    assert keep.is_dir(), "只删除被移除任务的目录"
    assert source.is_file(), "原 PDF 必须保留"
    assert manager.list() == []


def test_remove_rejects_an_unknown_job(tmp_path: Path) -> None:
    manager = _manager(tmp_path)

    with pytest.raises(ValueError):
        manager.remove("missing-job", delete_files=True)


def test_removed_job_no_longer_blocks_reimport(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    job, source = _create(manager, tmp_path)
    manager.transition(job.id, JobStage.OPTIMIZATION)
    manager.remove(job.id, delete_files=True)

    reimported = manager.create(source)

    assert reimported.id != job.id
    assert [queued.id for queued in manager.list()] == [reimported.id]
