"""End-to-end integrity checks for generated PDF files."""

from dataclasses import dataclass
from pathlib import Path

import fitz


@dataclass(frozen=True)
class VerificationReport:
    """Facts collected when comparing a candidate PDF with its source."""

    ok: bool
    source_page_count: int
    candidate_page_count: int
    bookmark_count: int
    invalid_targets: tuple[int, ...]


def verify_output(source: Path, candidate: Path) -> VerificationReport:
    """Verify that *candidate* preserves pages and has valid bookmark targets.

    Bookmark page targets are interpreted as one-based page numbers, matching
    PyMuPDF's table-of-contents API.  The files are opened read-only and are
    never modified by this check.
    """

    with fitz.open(source) as source_document, fitz.open(candidate) as candidate_document:
        source_page_count = source_document.page_count
        candidate_page_count = candidate_document.page_count
        toc = candidate_document.get_toc()

    invalid_targets = tuple(
        target
        for _level, _title, target in toc
        if not isinstance(target, int)
        or isinstance(target, bool)
        or not 1 <= target <= candidate_page_count
    )
    return VerificationReport(
        ok=(
            source_page_count == candidate_page_count
            and not invalid_targets
        ),
        source_page_count=source_page_count,
        candidate_page_count=candidate_page_count,
        bookmark_count=len(toc),
        invalid_targets=invalid_targets,
    )
