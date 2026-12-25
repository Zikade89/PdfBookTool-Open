"""Read-only PDF inspection helpers."""

from dataclasses import dataclass
from pathlib import Path

import fitz

from pdf_book_tool.services.color_slim import (
    DEFAULT_OVERSIZE_PT, find_bloated_flate_rgb_xrefs, capped_sample_matrix,
)


@dataclass(frozen=True)
class InspectionResult:
    """Basic properties used to configure a PDF processing job."""

    page_count: int
    bookmark_count: int
    color_pages: tuple[int, ...]
    oversized_pages: tuple[int, ...] = ()
    bloated_flate_rgb_bytes: int = 0


def inspect_pdf(path: Path) -> InspectionResult:
    """Inspect *path* without changing it.

    Pages are rendered at 72 DPI and considered color pages when they contain
    enough pixels whose RGB channels differ noticeably.  Page numbers are
    one-based so they can be shown directly in the user interface.
    """

    with fitz.open(path) as document:
        color_pages = tuple(
            page_number
            for page_number, page in enumerate(document, start=1)
            if _has_color(page)
        )
        return InspectionResult(
            page_count=document.page_count,
            bookmark_count=len(document.get_toc(simple=False)),
            color_pages=color_pages,
            oversized_pages=tuple(
                number for number, page in enumerate(document, start=1)
                if max(page.rect.width, page.rect.height) > DEFAULT_OVERSIZE_PT
            ),
            bloated_flate_rgb_bytes=sum(
                len(document.xref_stream_raw(xref))
                for xref in find_bloated_flate_rgb_xrefs(document)
            ),
        )


def _has_color(page: fitz.Page) -> bool:
    pixmap = page.get_pixmap(matrix=capped_sample_matrix(page), colorspace=fitz.csRGB, alpha=False)
    color_pixels = 0
    samples = pixmap.samples
    for index in range(0, len(samples), 3):
        red, green, blue = samples[index : index + 3]
        if max(red, green, blue) - min(red, green, blue) >= 16:
            color_pixels += 1
            if color_pixels >= 16:
                return True
    return False
