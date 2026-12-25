from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Mapping
from uuid import uuid4


class JobStage(StrEnum):
    ANALYSIS = "analysis"
    OPTIMIZATION = "optimization"
    TOC_REVIEW = "toc_review"
    BOOKMARK_WRITE = "bookmark_write"
    VERIFY = "verify"
    COMPLETE = "complete"
    FAILED = "failed"


@dataclass(frozen=True)
class PdfJob:
    id: str
    source: Path
    stage: JobStage = JobStage.ANALYSIS
    artifacts: Mapping[str, Path] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "artifacts", MappingProxyType(dict(self.artifacts)))

    @classmethod
    def create(cls, source: Path) -> "PdfJob":
        return cls(id=str(uuid4()), source=source)
