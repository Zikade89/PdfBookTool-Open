"""Provider-neutral OCR contracts.

Concrete providers belong in separate modules so domain models do not depend on
HTTP clients or a specific OCR service.
"""

from dataclasses import dataclass
from typing import Protocol, Sequence, runtime_checkable

from pdf_book_tool.domain.toc import TocCandidate


@dataclass(frozen=True)
class ProviderSource:
    """Provenance for a single OCR extraction request."""

    provider: str
    model: str
    toc_pages: tuple[int, ...]


@dataclass(frozen=True)
class OcrProviderResult:
    """OCR candidates and the metadata needed to explain their provenance."""

    candidates: tuple[TocCandidate, ...]
    source: ProviderSource


@runtime_checkable
class OcrProvider(Protocol):
    """A provider that extracts unreviewed TOC candidates from selected images."""

    def extract(self, images: Sequence[bytes]) -> OcrProviderResult:
        """Return candidates only; callers must arrange review before writing."""
