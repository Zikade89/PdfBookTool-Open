"""Moving the job folder: records, candidates and artifact paths."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pdf_book_tool.domain.models import JobStage
from pdf_book_tool.services.job_manager import JobManager
from pdf_book_tool.services.job_store import JobStore
from pdf_book_tool.services.work_directory import move_work_directory


def _write_record(directory: Path, job_id: str, artifact: Path, source: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    record = directory / f"{job_id}.json"
    record.write_text(
        json.dumps(
            {
                "id": job_id,
                "source": str(source),
                "stage": JobStage.TOC_REVIEW.value,
                "artifacts": {"optimized_pdf": str(artifact)},
                "settings": {},
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    return record


def test_move_relocates_records_candidates_and_rewrites_paths(tmp_path: Path) -> None:
    old, new = tmp_path / "old", tmp_path / "new"
    job_id = "job-1"
    artifact = old / "candidates" / job_id / "book.optimized.pdf"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"%PDF-1.7")
    _write_record(old, job_id, artifact, tmp_path / "book.pdf")

    report = move_work_directory(old, new)

    assert report.moved_entries == ("candidates", f"{job_id}.json")
    assert report.rewritten_records == (f"{job_id}.json",)
    moved_artifact = new / "candidates" / job_id / "book.optimized.pdf"
    assert moved_artifact.is_file()

    payload = json.loads((new / f"{job_id}.json").read_text(encoding="utf-8"))
    assert Path(payload["artifacts"]["optimized_pdf"]) == moved_artifact
    assert Path(payload["artifacts"]["optimized_pdf"]).is_file()
    assert payload["source"] == str(tmp_path / "book.pdf"), "the imported source path must be untouched"


def test_move_keeps_existing_destination_entries(tmp_path: Path) -> None:
    old, new = tmp_path / "old", tmp_path / "new"
    new.mkdir()
    (new / "job-1.json").write_text("{}", encoding="utf-8")
    _write_record(old, "job-1", old / "candidates" / "job-1" / "a.pdf", tmp_path / "book.pdf")

    report = move_work_directory(old, new)

    assert report.skipped_entries == ("job-1.json",)
    assert (new / "job-1.json").read_text(encoding="utf-8") == "{}"
    assert (old / "job-1.json").is_file(), "a skipped entry stays where it was"


def test_move_into_the_same_folder_is_a_no_op(tmp_path: Path) -> None:
    target = tmp_path / "jobs"
    _write_record(target, "job-1", target / "candidates" / "job-1" / "a.pdf", tmp_path / "book.pdf")

    report = move_work_directory(target, target)

    assert report.moved_entries == ()
    assert (target / "job-1.json").is_file()


def test_move_inside_itself_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="子文件夹"):
        move_work_directory(tmp_path / "jobs", tmp_path / "jobs" / "nested")


def test_missing_source_folder_is_accepted(tmp_path: Path) -> None:
    report = move_work_directory(tmp_path / "never-created", tmp_path / "new")

    assert report.moved_entries == ()
    assert (tmp_path / "new").is_dir()


def test_job_manager_switches_folder_and_keeps_the_queue(tmp_path: Path) -> None:
    source = tmp_path / "book.pdf"
    source.write_bytes(b"%PDF-1.7")
    manager = JobManager(JobStore(tmp_path / "old"))
    job = manager.create(source)
    optimized = manager.work_directory / "candidates" / job.id / "book.optimized.pdf"
    optimized.parent.mkdir(parents=True)
    optimized.write_bytes(b"%PDF-1.7")
    manager.transition(job.id, JobStage.OPTIMIZATION)
    manager.transition(job.id, JobStage.TOC_REVIEW, artifacts={"optimized_pdf": optimized})

    report = manager.set_work_directory(tmp_path / "new")

    assert manager.work_directory == tmp_path / "new"
    assert report.moved_entries
    assert [queued.id for queued in manager.list()] == [job.id]
    resumed = manager.get(job.id).artifacts["optimized_pdf"]
    assert resumed.is_file(), f"artifact path was not rewritten: {resumed}"
    assert resumed.parent.parent.parent == tmp_path / "new"
