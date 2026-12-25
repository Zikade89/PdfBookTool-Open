"""The archive importer as the rest of the app sees it: jobs, artifacts, review."""

from __future__ import annotations

from pathlib import Path
import shutil

import pytest

from pdg_fixtures import encrypted_pdg_bytes, make_zip, sample_book

from pdf_book_tool.domain.models import JobStage
from pdf_book_tool.services.job_manager import JobManager
from pdf_book_tool.services.job_store import JobStore
from pdf_book_tool.services.pdg.converter import ConversionError
from pdf_book_tool.services.workflow import ARCHIVE_CONTENTS_ARTIFACT, PdfWorkflow


@pytest.fixture
def stack(tmp_path: Path) -> tuple[JobManager, PdfWorkflow]:
    store = JobStore(tmp_path / "jobs")
    manager = JobManager(store)
    return manager, PdfWorkflow(manager, optimizer=None)


def test_import_archive_queues_the_generated_pdf_and_keeps_the_archive(
    stack: tuple[JobManager, PdfWorkflow], tmp_path: Path
) -> None:
    manager, workflow = stack
    source = sample_book(tmp_path / "14673739.zip", ssid="14673739")

    result = workflow.import_archive(source)
    job = manager.get(result.job_id)

    assert job.source == result.report.output
    assert job.source.suffix == ".pdf"
    assert job.stage is JobStage.ANALYSIS
    assert job.artifacts["archive"] == source
    assert job.artifacts["pdf_from_archive"] == result.report.output
    assert ARCHIVE_CONTENTS_ARTIFACT in job.artifacts
    assert result.report.output.parent == manager.work_directory / "candidates" / result.job_id
    assert result.report.output.is_file()


def test_the_archive_directory_feeds_the_toc_workbench(
    stack: tuple[JobManager, PdfWorkflow], tmp_path: Path
) -> None:
    manager, workflow = stack
    result = workflow.import_archive(sample_book(tmp_path / "book.zip"))

    candidates = workflow.prepare_toc_review(result.job_id)

    assert [(candidate.title, candidate.page, candidate.level) for candidate in candidates] == [
        ("第一章  起点", 3, 1),
        ("第二章  继续", 4, 1),
    ]
    assert all(candidate.source == "pdg-contents" for candidate in candidates)
    assert all(candidate.reviewed is False for candidate in candidates)
    assert manager.get(result.job_id).stage is JobStage.TOC_REVIEW


def test_a_failed_conversion_leaves_no_job_behind(
    stack: tuple[JobManager, PdfWorkflow], tmp_path: Path
) -> None:
    manager, workflow = stack
    source = make_zip(
        tmp_path / "encrypted-only.zip", {"000001.pdg": encrypted_pdg_bytes()}
    )
    with pytest.raises(ConversionError):
        workflow.import_archive(source)
    assert manager.list() == []


def test_a_batch_reports_failures_and_still_imports_the_good_books(
    stack: tuple[JobManager, PdfWorkflow], tmp_path: Path
) -> None:
    manager, workflow = stack
    good = sample_book(tmp_path / "good.zip", title="好书", ssid="1")
    bad = tmp_path / "bad.zip"
    bad.write_bytes(b"not a zip at all")

    outcome = workflow.import_archives([good, bad])

    assert outcome.imported_count == 1
    assert outcome.failed_count == 1
    assert outcome.failures[0][0] == "bad.zip"
    assert len(manager.list()) == 1


def test_batch_progress_is_labelled_with_the_book_number(
    stack: tuple[JobManager, PdfWorkflow], tmp_path: Path
) -> None:
    _, workflow = stack
    first = sample_book(tmp_path / "one.zip", ssid="1")
    second = sample_book(tmp_path / "two.zip", ssid="2")
    updates = []
    workflow.import_archives([first, second], progress=updates.append)

    assert any(str(getattr(update, "message", update)).startswith("第 1/2 本") for update in updates)
    assert any(str(getattr(update, "message", update)).startswith("第 2/2 本") for update in updates)


def test_finishing_imported_archive_keeps_product_and_backup_outside_cleanup(
    stack: tuple[JobManager, PdfWorkflow], tmp_path: Path
) -> None:
    class CopyOptimizer:
        def optimize(self, source: Path, destination: Path, *, work_directory=None):
            shutil.copy2(source, destination)

    manager, workflow = stack
    workflow.set_optimizer(CopyOptimizer())
    archive = sample_book(tmp_path / "book.zip")
    imported = workflow.import_archive(archive)
    original = imported.report.output.read_bytes()
    workflow.run_optimization(imported.job_id)

    result = workflow.finish_job(imported.job_id, replace_source=True)

    assert result.destination.parent == archive.parent
    assert result.destination.is_file()
    assert result.backup is not None and result.backup.is_file()
    assert result.backup.read_bytes() == original
    assert not (manager.work_directory / "candidates" / imported.job_id).exists()
    assert archive.is_file()
