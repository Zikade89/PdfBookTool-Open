"""Durable, non-secret storage for resumable PDF processing jobs."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pdf_book_tool.domain.models import JobStage, PdfJob
from pdf_book_tool.services.app_settings import default_work_directory


@dataclass(frozen=True)
class PersistedJob:
    """A PDF job and the safe-to-persist options used to process it."""

    job: PdfJob
    settings: dict[str, Any]


class JobStore:
    """Stores each job in an atomically replaced JSON file."""

    def __init__(self, directory: Path | None = None) -> None:
        self.directory = Path(directory) if directory is not None else default_work_directory()
        self.skipped: list[tuple[Path, str]] = []

    def save(self, job: PdfJob, settings: Mapping[str, Any] | None = None) -> PersistedJob:
        """Persist a job without ever serializing API keys or other secret values."""

        safe_settings = dict(settings or {})
        _validate_job_id(job.id)
        _assert_non_secret(safe_settings)
        payload = {
            "id": job.id,
            "source": str(job.source),
            "stage": job.stage.value,
            "artifacts": {name: str(path) for name, path in job.artifacts.items()},
            "settings": safe_settings,
        }
        try:
            encoded = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
        except (TypeError, ValueError) as exc:
            raise ValueError("job settings must be JSON-serializable") from exc

        self.directory.mkdir(parents=True, exist_ok=True)
        target = self._path_for(job.id)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{job.id}.", suffix=".tmp", dir=self.directory, text=True
        )
        temporary_path = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as temporary_file:
                temporary_file.write(encoded)
                temporary_file.flush()
                os.fsync(temporary_file.fileno())
            os.replace(temporary_path, target)
        finally:
            if temporary_path.exists():
                temporary_path.unlink()
        return PersistedJob(job=job, settings=safe_settings)

    def load(self, job_id: str) -> PersistedJob:
        """Load one persisted job, rejecting malformed records instead of guessing."""

        _validate_job_id(job_id)
        try:
            payload = json.loads(self._path_for(job_id).read_text(encoding="utf-8"))
            artifact_values = _required_mapping(payload, "artifacts")
            if not all(isinstance(name, str) and isinstance(path, str) for name, path in artifact_values.items()):
                raise ValueError("invalid artifact record")
            job = PdfJob(
                id=_required_string(payload, "id"),
                source=Path(_required_string(payload, "source")),
                stage=JobStage(_required_string(payload, "stage")),
                artifacts={name: Path(path) for name, path in artifact_values.items()},
            )
            settings = dict(_required_mapping(payload, "settings"))
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"invalid persisted job: {job_id}") from exc
        if job.id != job_id:
            raise ValueError(f"persisted job id does not match filename: {job_id}")
        _assert_non_secret(settings)
        return PersistedJob(job=job, settings=settings)

    def list(self) -> list[PersistedJob]:
        """Return readable jobs, skipping unrelated or corrupt JSON files.

        The work directory is a user-selected folder, so JSON files from other
        software or written by the user are normal. One bad file must not make
        the whole queue (and application startup) fail.
        """

        self.skipped.clear()
        if not self.directory.exists():
            return []
        records: list[PersistedJob] = []
        for path in sorted(self.directory.glob("*.json")):
            try:
                records.append(self.load(path.stem))
            except ValueError as exc:
                self.skipped.append((path, str(exc)))
        return records

    def delete(self, job_id: str) -> None:
        """Drop one persisted record.  The imported source PDF is never touched."""

        _validate_job_id(job_id)
        self._path_for(job_id).unlink(missing_ok=True)

    def exists(self, job_id: str) -> bool:
        """Return whether a readable record file is present for *job_id*."""

        _validate_job_id(job_id)
        return self._path_for(job_id).is_file()

    def _path_for(self, job_id: str) -> Path:
        return self.directory / f"{job_id}.json"


def _required_string(payload: object, key: str) -> str:
    if not isinstance(payload, dict) or not isinstance(payload.get(key), str):
        raise ValueError(f"missing {key}")
    return payload[key]


def _required_mapping(payload: object, key: str) -> Mapping[str, Any]:
    if not isinstance(payload, dict) or not isinstance(payload.get(key), dict):
        raise ValueError(f"missing {key}")
    return payload[key]


def _validate_job_id(job_id: str) -> None:
    if not job_id or Path(job_id).name != job_id or job_id in {".", ".."}:
        raise ValueError("job id must be a filename, not a path")


def _assert_non_secret(value: Any, path: str = "settings") -> None:
    """Keep raw credentials out of crash-recovery files and diagnostic copies."""

    if isinstance(value, Mapping):
        for key, nested_value in value.items():
            if not isinstance(key, str):
                raise ValueError("settings keys must be strings")
            normalized = key.lower().replace("_", "").replace("-", "")
            is_reference = normalized.endswith("reference")
            if not is_reference and (
                normalized == "key"
                or any(token in normalized for token in ("apikey", "password", "token", "secret"))
            ):
                raise ValueError(f"secret material cannot be persisted ({path}.{key})")
            _assert_non_secret(nested_value, f"{path}.{key}")
    elif isinstance(value, list):
        for index, nested_value in enumerate(value):
            _assert_non_secret(nested_value, f"{path}[{index}]")
