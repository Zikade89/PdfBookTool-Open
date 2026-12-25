"""Workflow-level colour review: recorded decisions, inference, correction."""

from __future__ import annotations

import json
from pathlib import Path

import fitz
import pytest

from pdf_book_tool.services.color_pages import COLOR_RATIO_THRESHOLD, measure_color_ratio
from pdf_book_tool.services.job_manager import JobManager
from pdf_book_tool.services.job_store import JobStore
from pdf_book_tool.services.workflow import PdfWorkflow, WorkflowExecutionError

KEPT_BY_OPTIMIZER = {1, 3}


def _pdf(path: Path, *, colored: set[int], pages: int = 4, marker: bool = True) -> Path:
    """Write a test PDF; coloured pages carry a red block, others a grey one."""

    with fitz.open() as document:
        for index in range(pages):
            page = document.new_page()
            if marker:
                fill = (1, 0, 0) if index + 1 in colored else (0.5, 0.5, 0.5)
                page.draw_rect(fitz.Rect(40, 40, 240, 240), color=fill, fill=fill)
        document.save(path)
    return path


class _FakeOptimizer:
    """Stands in for the built-in optimization: candidate plus retained work folder."""

    def __init__(self, *, write_report: bool = True, write_rebuilt: bool = True) -> None:
        self.write_report = write_report
        self.write_rebuilt = write_rebuilt

    def optimize(self, source: Path, destination: Path, *, work_directory: Path | None = None) -> object:
        source, destination = Path(source), Path(destination)
        with fitz.open(source) as origin, fitz.open() as candidate:
            page_count = origin.page_count
            for index in range(page_count):
                if index + 1 in KEPT_BY_OPTIMIZER:
                    candidate.insert_pdf(origin, from_page=index, to_page=index)
                else:
                    blank = candidate.new_page()
                    blank.draw_rect(
                        fitz.Rect(40, 40, 240, 240), color=(0.5, 0.5, 0.5), fill=(0.5, 0.5, 0.5)
                    )
            candidate.save(destination)
        if work_directory is not None:
            work_directory = Path(work_directory)
            work_directory.mkdir(parents=True, exist_ok=True)
            if self.write_rebuilt:
                # The rebuild is marker-free white, so provenance is observable.
                _pdf(
                    work_directory / f"{source.stem}.monochrome.pdf",
                    colored=set(),
                    pages=page_count,
                    marker=False,
                )
            if self.write_report:
                report = [
                    {
                        "page": number,
                        "source": "original" if number in KEPT_BY_OPTIMIZER else "replacement",
                        "reason": "color-detected" if number in KEPT_BY_OPTIMIZER else "monochrome-detected",
                        "color_ratio": 0.2 if number in KEPT_BY_OPTIMIZER else 0.0,
                    }
                    for number in range(1, page_count + 1)
                ]
                (work_directory / "replace-report.json").write_text(
                    json.dumps(report), encoding="utf-8"
                )
        return object()


def _workflow(tmp_path: Path, optimizer: _FakeOptimizer) -> tuple[PdfWorkflow, JobManager, Path, str]:
    manager = JobManager(JobStore(tmp_path / "jobs"))
    source = _pdf(tmp_path / "book.pdf", colored=KEPT_BY_OPTIMIZER)
    job = manager.create(source)
    workflow = PdfWorkflow(manager, optimizer=optimizer)
    workflow.run_optimization(job.id)
    return workflow, manager, source, job.id


def test_optimization_records_report_work_folder_and_rebuild(tmp_path: Path) -> None:
    workflow, manager, source, job_id = _workflow(tmp_path, _FakeOptimizer())

    artifacts = manager.get(job_id).artifacts

    assert set(artifacts) >= {"optimized_pdf", "optimization_work", "rebuilt_pdf", "color_pages_report"}
    assert artifacts["color_pages_report"].is_file()
    assert artifacts["color_pages_report"].name == "color-pages.json"
    assert artifacts["optimization_work"].name == "optimization-work"
    assert artifacts["rebuilt_pdf"].is_file()
    assert artifacts["optimized_pdf"].is_file()


def test_review_reports_recorded_decisions(tmp_path: Path) -> None:
    workflow, _, _, job_id = _workflow(tmp_path, _FakeOptimizer())

    review = workflow.load_color_page_review(job_id)

    assert review.kept_pages == (1, 3)
    assert review.replaced_pages == (2, 4)
    assert review.inferred is False
    assert review.correction_available is True
    assert review.suspicious_pages == ()


def test_review_infers_decisions_for_jobs_without_a_report(tmp_path: Path) -> None:
    workflow, _, _, job_id = _workflow(tmp_path, _FakeOptimizer(write_report=False))

    review = workflow.load_color_page_review(job_id)

    assert review.inferred is True
    assert review.kept_pages == (1, 3), "colour pages are measured from the candidate itself"
    assert review.correction_available is True
    assert "推断" in review.note


def test_review_without_a_rebuilt_file_cannot_be_corrected(tmp_path: Path) -> None:
    workflow, _, _, job_id = _workflow(tmp_path, _FakeOptimizer(write_rebuilt=False))

    review = workflow.load_color_page_review(job_id)

    assert review.correction_available is False
    assert "重新运行" in review.note

    with pytest.raises(WorkflowExecutionError, match="缺少黑白重建中间文件"):
        workflow.apply_color_page_corrections(job_id, {1})


def test_correction_rebuilds_candidate_and_updates_artifacts(tmp_path: Path) -> None:
    workflow, manager, source, job_id = _workflow(tmp_path, _FakeOptimizer())
    original_candidate = manager.get(job_id).artifacts["optimized_pdf"]

    review = workflow.apply_color_page_corrections(job_id, {1})

    corrected = review.candidate
    assert corrected.name.endswith(".corrected.pdf")
    assert corrected.is_file()
    assert corrected != original_candidate
    assert manager.get(job_id).artifacts["optimized_pdf"] == corrected
    assert review.kept_pages == (1,)

    with fitz.open(source) as original, fitz.open(corrected) as candidate:
        assert candidate.page_count == original.page_count
        ratios = [measure_color_ratio(page) for page in candidate]
    assert ratios[0] > COLOR_RATIO_THRESHOLD, "page 1 was kept from the source"
    assert all(ratio <= COLOR_RATIO_THRESHOLD for ratio in ratios[1:]), "the other pages came from the rebuild"


def test_correction_is_repeatable(tmp_path: Path) -> None:
    workflow, _, _, job_id = _workflow(tmp_path, _FakeOptimizer())

    workflow.apply_color_page_corrections(job_id, {1})
    second = workflow.apply_color_page_corrections(job_id, {1, 3})

    assert second.kept_pages == (1, 3)
    assert second.candidate.is_file()
    assert len(list(second.candidate.parent.glob("*.corrected.pdf"))) == 1


def test_recorded_report_is_written_back_with_manual_reasons(tmp_path: Path) -> None:
    workflow, manager, _, job_id = _workflow(tmp_path, _FakeOptimizer())

    workflow.apply_color_page_corrections(job_id, {2})

    report = json.loads(
        manager.get(job_id).artifacts["color_pages_report"].read_text(encoding="utf-8")
    )
    assert [entry["source"] for entry in report] == [
        "replacement",
        "original",
        "replacement",
        "replacement",
    ]
    assert report[1]["reason"] == "manual-keep"
