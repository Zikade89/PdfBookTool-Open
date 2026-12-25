"""End-to-end checks that need no GUI: job storage plus bookmark writing."""

from __future__ import annotations

from pathlib import Path

import fitz

from pdf_book_tool.domain.models import JobStage
from pdf_book_tool.services.bookmarks import BookmarkEntry, write_bookmarks
from pdf_book_tool.services.job_manager import JobManager
from pdf_book_tool.services.job_store import JobStore
from pdf_book_tool.services.verifier import verify_output


def _make_pdf(path: Path, pages: int = 3) -> Path:
    with fitz.open() as document:
        for _ in range(pages):
            document.new_page()
        document.save(path)
    return path


def test_job_store_round_trip(tmp_path: Path) -> None:
    source = _make_pdf(tmp_path / "book.pdf")
    manager = JobManager(JobStore(tmp_path / "jobs"))

    job = manager.create(source)
    manager.transition(job.id, JobStage.OPTIMIZATION)

    assert manager.get(job.id).stage is JobStage.OPTIMIZATION
    assert [queued.id for queued in manager.list()] == [job.id]


def test_write_bookmarks_is_verified_and_non_destructive(tmp_path: Path) -> None:
    source = _make_pdf(tmp_path / "book.pdf")
    output = tmp_path / "book.bookmarked.pdf"

    write_bookmarks(
        source,
        output,
        [BookmarkEntry("第一章", 1, 2), BookmarkEntry("第二章", 2, 3)],
    )
    report = verify_output(source, output)

    assert report.ok
    assert report.bookmark_count == 2
    assert report.candidate_page_count == report.source_page_count == 3
    with fitz.open(output) as document:
        assert [entry[1] for entry in document.get_toc()] == ["第一章", "第二章"]
    with fitz.open(source) as original:
        assert original.get_toc() == [], "the source PDF must stay untouched"
