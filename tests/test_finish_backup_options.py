"""Test backup directory placement and keep_backup option."""

from __future__ import annotations

from pathlib import Path

import fitz
import pytest

from pdf_book_tool.services.file_transaction import (
    BACKUP_DIRECTORY_NAME,
    next_available_backup,
    discard_backup,
    replace_with_backup,
    OutputVerificationError,
)
from pdf_book_tool.services.job_manager import JobManager
from pdf_book_tool.services.job_store import JobStore
from pdf_book_tool.services.workflow import PdfWorkflow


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
        return object()


def test_backup_goes_into_backup_subdirectory(tmp_path: Path) -> None:
    source = _pdf(tmp_path / "book.pdf", marker="original")

    backup = next_available_backup(source)

    assert backup.parent.name == BACKUP_DIRECTORY_NAME
    assert backup.parent == tmp_path / BACKUP_DIRECTORY_NAME
    assert backup.name == "book.backup.pdf"


def test_finish_with_keep_backup_true_keeps_backup(tmp_path: Path) -> None:
    manager = JobManager(JobStore(tmp_path / "jobs"))
    source = _pdf(tmp_path / "book.pdf", marker="original")
    original_bytes = source.read_bytes()
    job = manager.create(source)
    workflow = PdfWorkflow(manager, optimizer=_FakeOptimizer())
    workflow.run_optimization(job.id)

    result = workflow.finish_job(job.id, replace_source=True, keep_backup=True)

    assert result.backup is not None
    assert result.backup.parent.name == BACKUP_DIRECTORY_NAME
    assert result.backup.read_bytes() == original_bytes
    assert source.read_bytes() != original_bytes


def test_finish_with_keep_backup_false_deletes_backup(tmp_path: Path) -> None:
    manager = JobManager(JobStore(tmp_path / "jobs"))
    source = _pdf(tmp_path / "book.pdf", marker="original")
    original_bytes = source.read_bytes()
    job = manager.create(source)
    workflow = PdfWorkflow(manager, optimizer=_FakeOptimizer())
    workflow.run_optimization(job.id)
    backup_dir = tmp_path / BACKUP_DIRECTORY_NAME

    result = workflow.finish_job(job.id, replace_source=True, keep_backup=False)

    assert result.backup is None
    assert source.read_bytes() != original_bytes
    assert not any(tmp_path.glob("*.backup*"))
    assert not backup_dir.exists()


def test_two_backups_do_not_overwrite(tmp_path: Path) -> None:
    manager = JobManager(JobStore(tmp_path / "jobs"))
    source = _pdf(tmp_path / "book.pdf", marker="original")
    original_bytes = source.read_bytes()
    job = manager.create(source)
    workflow = PdfWorkflow(manager, optimizer=_FakeOptimizer())
    workflow.run_optimization(job.id)
    workflow.finish_job(job.id, replace_source=True, keep_backup=True)

    job2 = manager.create(source)
    workflow.run_optimization(job2.id)
    result = workflow.finish_job(job2.id, replace_source=True, keep_backup=True)

    backup_dir = tmp_path / BACKUP_DIRECTORY_NAME
    assert (backup_dir / "book.backup.pdf").exists()
    assert (backup_dir / "book.backup-2.pdf").exists()
    assert result.backup == backup_dir / "book.backup-2.pdf"


def test_preflight_failure_does_not_create_backup_directory(tmp_path: Path) -> None:
    source = _pdf(tmp_path / "source.pdf", pages=3)
    candidate = _pdf(tmp_path / "candidate.pdf", pages=5)
    backup_dir = tmp_path / BACKUP_DIRECTORY_NAME

    from pdf_book_tool.services.verifier import verify_output
    with pytest.raises(OutputVerificationError):
        replace_with_backup(source, candidate, verify_output)

    assert not backup_dir.exists()
    assert source.is_file()


def test_discard_backup_removes_empty_backup_directory(tmp_path: Path) -> None:
    backup_dir = tmp_path / BACKUP_DIRECTORY_NAME
    backup_dir.mkdir()
    backup = backup_dir / "file.backup.pdf"
    backup.write_bytes(b"content")

    discard_backup(backup)

    assert not backup.exists()
    assert not backup_dir.exists()


def test_discard_backup_keeps_non_empty_backup_directory(tmp_path: Path) -> None:
    backup_dir = tmp_path / BACKUP_DIRECTORY_NAME
    backup_dir.mkdir()
    backup = backup_dir / "file.backup.pdf"
    backup.write_bytes(b"content")
    other = backup_dir / "other.backup.pdf"
    other.write_bytes(b"other")

    discard_backup(backup)

    assert not backup.exists()
    assert backup_dir.is_dir()
    assert other.is_file()
