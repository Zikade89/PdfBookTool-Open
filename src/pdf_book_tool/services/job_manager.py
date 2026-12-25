"""Workflow state transitions for persisted PDF jobs."""

from __future__ import annotations

import shutil
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from pdf_book_tool.domain.models import JobStage, PdfJob
from pdf_book_tool.services.job_store import JobStore, PersistedJob
from pdf_book_tool.services.work_directory import MoveReport, is_within, move_work_directory


class InvalidJobTransition(ValueError):
    """Raised when a workflow stage would skip required review or verification."""


_TRANSITIONS: dict[JobStage, frozenset[JobStage]] = {
    JobStage.ANALYSIS: frozenset({JobStage.OPTIMIZATION, JobStage.TOC_REVIEW, JobStage.FAILED}),
    JobStage.OPTIMIZATION: frozenset({JobStage.TOC_REVIEW, JobStage.FAILED}),
    JobStage.TOC_REVIEW: frozenset({JobStage.BOOKMARK_WRITE, JobStage.FAILED}),
    JobStage.BOOKMARK_WRITE: frozenset({JobStage.VERIFY, JobStage.FAILED}),
    JobStage.VERIFY: frozenset({JobStage.COMPLETE, JobStage.FAILED}),
    JobStage.COMPLETE: frozenset(),
    JobStage.FAILED: frozenset(
        {
            JobStage.ANALYSIS,
            JobStage.OPTIMIZATION,
            JobStage.TOC_REVIEW,
            JobStage.BOOKMARK_WRITE,
            JobStage.VERIFY,
        }
    ),
}


class JobManager:
    """Creates, resumes and advances jobs while using :class:`JobStore` as truth."""

    def __init__(self, store: JobStore) -> None:
        self._store = store

    @property
    def work_directory(self) -> Path:
        """Directory containing this manager's persisted, resumable jobs."""

        return self._store.directory

    @property
    def skipped_records(self) -> tuple[tuple[Path, str], ...]:
        """Records the store refused to read (foreign or corrupt JSON files)."""

        return tuple(self._store.skipped)

    def create(self, source: Path, settings: Mapping[str, Any] | None = None) -> PdfJob:
        job = PdfJob.create(source)
        self._store.save(job, settings)
        return job

    def set_work_directory(self, directory: Path) -> MoveReport:
        """Move existing job data to *directory* and keep using it from now on.

        Without the move, previously imported jobs would silently disappear
        from the queue and their candidate files would be unreachable.
        """

        report = move_work_directory(self._store.directory, Path(directory))
        self._store.directory = report.destination
        return report

    def get(self, job_id: str) -> PdfJob:
        return self._store.load(job_id).job

    def get_record(self, job_id: str) -> PersistedJob:
        return self._store.load(job_id)

    def update_artifacts(self, job_id: str, artifacts: Mapping[str, Path]) -> PdfJob:
        """Record extra output files without moving the workflow stage."""

        record = self._store.load(job_id)
        updated = replace(record.job, artifacts={**record.job.artifacts, **artifacts})
        self._store.save(updated, record.settings)
        return updated

    def update_source(
        self, job_id: str, source: Path, *, artifacts: Mapping[str, Path] | None = None
    ) -> PdfJob:
        """Point an existing job at a different source file, adding artifacts.

        The archive importer creates the record while it still only knows the
        archive (the output PDF's name comes from the archive's own
        ``bookinfo.dat``), so it rewrites the source afterwards and keeps the
        archive path as an artifact.
        """

        record = self._store.load(job_id)
        updated = replace(
            record.job,
            source=Path(source),
            artifacts={**record.job.artifacts, **(artifacts or {})},
        )
        self._store.save(updated, record.settings)
        return updated

    def remove(self, job_id: str, *, delete_files: bool = False) -> tuple[Path, ...]:
        """Drop *job_id* from the queue, optionally deleting its candidate files.

        Only files this application created below its work directory are ever
        removed, and the imported source PDF is always left alone.
        """

        if not self._store.exists(job_id):
            raise ValueError(f"未找到任务记录：{job_id}")
        removed: list[Path] = []
        if delete_files:
            job_directory = self._store.directory / "candidates" / job_id
            if job_directory.is_dir() and is_within(job_directory, self._store.directory):
                shutil.rmtree(job_directory)
                removed.append(job_directory)
        self._store.delete(job_id)
        return tuple(removed)

    def list(self) -> list[PdfJob]:
        return [record.job for record in self._store.list()]

    def transition(
        self,
        job_id: str,
        destination: JobStage,
        *,
        artifacts: Mapping[str, Path] | None = None,
        settings: Mapping[str, Any] | None = None,
    ) -> PdfJob:
        record = self._store.load(job_id)
        if not isinstance(destination, JobStage) or destination not in _TRANSITIONS[record.job.stage]:
            raise InvalidJobTransition(
                f"cannot transition job {job_id} from {record.job.stage.value} to {destination!s}"
            )
        updated = replace(
            record.job,
            stage=destination,
            artifacts=artifacts if artifacts is not None else record.job.artifacts,
        )
        self._store.save(updated, settings if settings is not None else record.settings)
        return updated
