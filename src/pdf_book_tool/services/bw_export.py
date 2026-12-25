"""In-process monochrome TIFF export.

The output uses page dimensions and the requested DPI:
  page 1  (8-bit JPEG scan, 206 dpi source) — 99.935% pixel agreement at the Otsu
          threshold 145, zero "gross" differences, all残余差异 within 1 px of an edge;
  page 20 (already 1-bit 300 dpi in the source) — the only difference is the reference export's
          own 1-pixel vertical offset (100% of mismatches disappear after a 1 px dilation).
So the reference export's effect == rasterise at page-size x DPI -> global threshold -> 1-bit CCITT G4.

Nothing in here launches the reference exporter or any external program.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Sequence

import fitz
from PIL import Image

from pdf_book_tool.services.bw_pdf import single_strip_options
from pdf_book_tool.services.color_slim import (
    DEFAULT_OVERSIZE_PT, DEFAULT_TARGET_SHORT_PT, normalize_oversize_page_scale,
)

DEFAULT_DPI = 300
# 300 dpi scans blow past Pillow's decompression-bomb guard on big pages; we are the source of these files.
Image.MAX_IMAGE_PIXELS = None

ProgressHook = Callable[[int, int, int, int], None]


def otsu_threshold(histogram: Iterable[int]) -> int:
    """Return the Otsu threshold of a 256-bin greyscale histogram."""
    hist = list(histogram)
    total = sum(hist)
    if total <= 0:
        return 128
    sum_all = float(sum(index * count for index, count in enumerate(hist)))
    sum_background = 0.0
    weight_background = 0
    best_threshold = 128
    best_variance = -1.0
    for threshold in range(256):
        weight_background += hist[threshold]
        if weight_background == 0:
            continue
        weight_foreground = total - weight_background
        if weight_foreground == 0:
            break
        sum_background += threshold * hist[threshold]
        mean_background = sum_background / weight_background
        mean_foreground = (sum_all - sum_background) / weight_foreground
        variance = weight_background * weight_foreground * (mean_background - mean_foreground) ** 2
        if variance > best_variance:
            best_variance = variance
            best_threshold = threshold
    return best_threshold


def monochrome(
    page: fitz.Page, *, dpi: int = DEFAULT_DPI, threshold: int | None = None,
    oversize_pt: float = DEFAULT_OVERSIZE_PT,
    target_short_pt: float = DEFAULT_TARGET_SHORT_PT,
) -> tuple[Image.Image, int]:
    """Rasterise *page* at *dpi* and binarise it the way the reference exporter does: no dithering."""
    scale = normalize_oversize_page_scale(
        page.rect.width, page.rect.height,
        oversize_pt=oversize_pt, target_short_pt=target_short_pt,
    )
    if scale < 1.0:
        factor = dpi * scale / 72.0
        pixmap = page.get_pixmap(matrix=fitz.Matrix(factor, factor), colorspace=fitz.csGRAY, alpha=False)
    else:
        pixmap = page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY, alpha=False)
    grey = Image.frombytes("L", (pixmap.width, pixmap.height), pixmap.samples)
    level = monochrome_threshold(grey) if threshold is None else int(threshold)
    # Image.convert("1") *dithers* by default — normalise to 0/255 first, then convert without it.
    binary = grey.point(lambda value: 0 if value <= level else 255, "L").convert("1", dither=Image.Dither.NONE)
    return binary, level


def monochrome_threshold(grey: Image.Image) -> int:
    """Otsu threshold for an "L" image."""
    return otsu_threshold(grey.histogram())


@dataclass(frozen=True)
class RenderedPage:
    """One exported monochrome page."""

    number: int
    path: Path
    width: int
    height: int
    threshold: int
    bytes_written: int


def export_monochrome_tiffs(
    source: Path,
    output_dir: Path,
    *,
    dpi: int = DEFAULT_DPI,
    pages: Sequence[int] | None = None,
    threshold: int | None = None,
    progress: ProgressHook | None = None,
    oversize_pt: float = DEFAULT_OVERSIZE_PT,
    target_short_pt: float = DEFAULT_TARGET_SHORT_PT,
) -> list[RenderedPage]:
    """Export every page of *source* as a 1-bit CCITT G4 TIFF (the reference export's 单色TIFF).

    File names follow the reference export's convention (``000001.tif``) so downstream tools that
    sort by name keep the page order.
    """
    source = Path(source)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    rendered: list[RenderedPage] = []
    with fitz.open(source) as doc:
        wanted = list(range(1, doc.page_count + 1)) if pages is None else [n for n in pages if 1 <= n <= doc.page_count]
        for index, number in enumerate(wanted, start=1):
            binary, level = monochrome(
                doc[number - 1], dpi=dpi, threshold=threshold,
                oversize_pt=oversize_pt, target_short_pt=target_short_pt,
            )
            target = output_dir / f"{number:06d}.tif"
            # One strip per page: TIFF strips are independent G4 bitstreams, so a
            # multi-strip file cannot be embedded in a PDF as a single image.
            binary.save(
                target,
                format="TIFF",
                compression="group4",
                dpi=(dpi, dpi),
                tiffinfo=single_strip_options(binary.height),
            )
            rendered.append(
                RenderedPage(
                    number=number,
                    path=target,
                    width=binary.width,
                    height=binary.height,
                    threshold=level,
                    bytes_written=target.stat().st_size,
                )
            )
            if progress is not None:
                progress(index, len(wanted), number, level)
    return rendered
