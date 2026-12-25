"""Per-page colour decisions: read the optimizer's report, review, and correct.

The optimizer pipeline already records, for every page, whether the original
(colour) page or the rebuilt (monochrome) page ended up in the candidate PDF —
``replace-report.json`` in its work folder.  This module normalises that report,
can re-derive it by measuring an existing candidate, and can rebuild a candidate
from an explicit "these pages stay colour" decision without repeating monochrome rendering.

The measurement below mirrors ``replace_bw_pages.py`` in the external toolchain
(same DPI, thresholds and ratio) so in-app numbers match the report exactly.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

import fitz

from pdf_book_tool.services.color_slim import capped_sample_matrix

RENDER_DPI = 72
COLOR_THRESHOLD = 18
COLOR_RATIO_THRESHOLD = 0.001
IGNORE_DARK = 30
IGNORE_LIGHT = 245
SUSPICIOUS_FACTOR = 1.5

PIPELINE_REPORT_NAME = "replace-report.json"
COLOR_PAGES_REPORT_NAME = "color-pages.json"

KEEP_ORIGINAL = "original"
USE_REPLACEMENT = "replacement"

KEEP_REASONS = frozenset({"color-detected", "preserved-by-override", "manual-keep", "inferred-color"})
REPLACE_REASONS = frozenset({"monochrome-detected", "forced-replace", "not-in-force-pages", "manual-replace", "inferred-monochrome"})
MANUAL_REASONS = frozenset({"forced-replace", "preserved-by-override", "manual-keep", "manual-replace"})
INFERRED_REASONS = frozenset({"inferred-color", "inferred-monochrome"})

ProgressCallback = Callable[[int, int], None]


@dataclass(frozen=True)
class PageDecision:
    """What the optimizer (or the user) decided for one one-based page."""

    page: int
    source: str
    reason: str
    color_ratio: float | None

    @property
    def kept(self) -> bool:
        """True when the page was kept exactly as in the source PDF (colour)."""

        return self.source == KEEP_ORIGINAL

    @property
    def manual(self) -> bool:
        """True when the decision came from an explicit user override."""

        return self.reason in MANUAL_REASONS

    @property
    def inferred(self) -> bool:
        """True when this app measured it because no pipeline report existed."""

        return self.reason in INFERRED_REASONS

    @property
    def suspicious(self) -> bool:
        """True when the decision sits close to the automatic threshold."""

        if self.color_ratio is None:
            return False
        if self.kept:
            return self.color_ratio < COLOR_RATIO_THRESHOLD * SUSPICIOUS_FACTOR
        return self.color_ratio > COLOR_RATIO_THRESHOLD / SUSPICIOUS_FACTOR


def measure_color_ratio(page: fitz.Page, *, render_dpi: int = RENDER_DPI) -> float:
    """Return the coloured-pixel ratio of *page*, ignoring near-dark/light pixels."""

    pixmap = page.get_pixmap(matrix=capped_sample_matrix(page, render_dpi=render_dpi, max_edge_px=1000), alpha=False)
    samples = pixmap.samples
    components = pixmap.n
    if components < 3:
        return 0.0
    colored = considered = 0
    for index in range(0, len(samples), components):
        red, green, blue = samples[index], samples[index + 1], samples[index + 2]
        if red <= IGNORE_DARK and green <= IGNORE_DARK and blue <= IGNORE_DARK:
            continue
        if red >= IGNORE_LIGHT and green >= IGNORE_LIGHT and blue >= IGNORE_LIGHT:
            continue
        considered += 1
        if max(red, green, blue) - min(red, green, blue) >= COLOR_THRESHOLD:
            colored += 1
    return colored / considered if considered else 0.0


def parse_report(path: Path | None) -> tuple[PageDecision, ...]:
    """Read a ``replace-report.json``/``color-pages.json`` file, tolerantly.

    A missing or unreadable file yields no decisions, and malformed rows are
    skipped rather than aborting a review the user is waiting for.
    """

    if path is None:
        return ()
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    if not isinstance(payload, list):
        return ()

    decisions: list[PageDecision] = []
    for entry in payload:
        if not isinstance(entry, dict):
            continue
        page = entry.get("page")
        source = entry.get("source")
        if not isinstance(page, int) or isinstance(page, bool) or page < 1:
            continue
        if source not in (KEEP_ORIGINAL, USE_REPLACEMENT):
            continue
        reason = entry.get("reason")
        ratio = entry.get("color_ratio")
        decisions.append(
            PageDecision(
                page=page,
                source=source,
                reason=reason if isinstance(reason, str) else "unknown",
                color_ratio=float(ratio) if isinstance(ratio, (int, float)) and not isinstance(ratio, bool) else None,
            )
        )
    return tuple(decisions)


def write_report(path: Path, decisions: Iterable[PageDecision]) -> Path:
    """Persist decisions atomically; the format matches the pipeline's report."""

    path = Path(path)
    payload = [
        {
            "page": decision.page,
            "source": decision.source,
            "reason": decision.reason,
            "color_ratio": decision.color_ratio,
        }
        for decision in decisions
    ]
    encoded = json.dumps(payload, ensure_ascii=False, indent=2)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.tmp")
    temporary.write_text(f"{encoded}\n", encoding="utf-8", newline="\n")
    temporary.replace(path)
    return path


def infer_decisions(
    pdf: Path, *, progress: ProgressCallback | None = None
) -> tuple[PageDecision, ...]:
    """Derive decisions by measuring an already-built candidate PDF.

    Used for jobs optimized before the report was retained: a page that still
    shows colour in the candidate was kept from the source, a page that does not
    was replaced by the monochrome rebuild.  This is a measurement, not a record
    of what the optimizer actually did, so the callers label it as inferred.
    """

    decisions: list[PageDecision] = []
    with fitz.open(Path(pdf)) as document:
        total = document.page_count
        for index, page in enumerate(document):
            ratio = measure_color_ratio(page)
            kept = ratio >= COLOR_RATIO_THRESHOLD
            decisions.append(
                PageDecision(
                    page=index + 1,
                    source=KEEP_ORIGINAL if kept else USE_REPLACEMENT,
                    reason="inferred-color" if kept else "inferred-monochrome",
                    color_ratio=ratio,
                )
            )
            if progress is not None:
                progress(index + 1, total)
    return tuple(decisions)


def rebuild_candidate(
    *,
    source: Path,
    replacement: Path,
    output: Path,
    kept_pages: Iterable[int],
    previous: Iterable[PageDecision] = (),
    progress: ProgressCallback | None = None,
) -> tuple[PageDecision, ...]:
    """Rebuild *output* page by page from *source* and the monochrome *replacement*.

    Pages listed in *kept_pages* come from the source PDF (colour preserved),
    every other page from the rebuilt monochrome PDF.  Bookmark/metadata
    restoration mirrors the toolchain so the result stays equivalent to a normal
    optimization run.  Returns the decisions that describe the new file.
    """

    source, replacement, output = Path(source), Path(replacement), Path(output)
    if source.resolve() == output.resolve():
        raise ValueError("修正输出不能覆盖原文件")
    if not replacement.is_file():
        raise ValueError(f"缺少黑白重建文件：{replacement}")

    known_ratios: Mapping[int, float | None] = {item.page: item.color_ratio for item in previous}
    keep = {int(page) for page in kept_pages}

    with fitz.open(source) as origin, fitz.open(replacement) as rebuilt:
        if origin.page_count != rebuilt.page_count:
            raise ValueError(
                f"页数不一致：原文件 {origin.page_count} 页，黑白重建文件 {rebuilt.page_count} 页"
            )
        total = origin.page_count
        decisions: list[PageDecision] = []
        merged = fitz.open()
        try:
            for index in range(total):
                page_number = index + 1
                keeps_page = page_number in keep
                ratio = known_ratios.get(page_number)
                if ratio is None:
                    ratio = measure_color_ratio(origin[index])
                decisions.append(
                    PageDecision(
                        page=page_number,
                        source=KEEP_ORIGINAL if keeps_page else USE_REPLACEMENT,
                        reason="manual-keep" if keeps_page else "manual-replace",
                        color_ratio=ratio,
                    )
                )
                chosen = origin if keeps_page else rebuilt
                merged.insert_pdf(chosen, from_page=index, to_page=index)
                if progress is not None:
                    progress(page_number, total)
            output.parent.mkdir(parents=True, exist_ok=True)
            staged = output.with_name(f"{output.name}.pages.tmp")
            if staged.exists():
                staged.unlink()
            merged.save(staged, garbage=4, deflate=True)
        finally:
            merged.close()

    try:
        restore_toc_and_metadata(source, staged)
        staged.replace(output)
    finally:
        if staged.exists():
            staged.unlink()
    return tuple(decisions)


def restore_toc_and_metadata(source: Path, target: Path) -> None:
    """Copy bookmarks and metadata from *source* onto *target*, in place."""

    source, target = Path(source), Path(target)
    staged = target.with_name(f"{target.name}.toc.tmp")
    if staged.exists():
        staged.unlink()
    with fitz.open(source) as origin, fitz.open(target) as candidate:
        if origin.metadata:
            candidate.set_metadata(origin.metadata)
        simple_toc = origin.get_toc(simple=True)
        if simple_toc:
            candidate.set_toc(simple_toc)
        candidate.save(staged, garbage=4, deflate=True, clean=True)
    try:
        staged.replace(target)
    finally:
        if staged.exists():
            staged.unlink()


def describe_reason(reason: str) -> str:
    """Return a short Chinese label for a decision reason."""

    return {
        "color-detected": "自动判定：检测到彩色",
        "monochrome-detected": "自动判定：检测为黑白",
        "forced-replace": "手动：指定替换为黑白",
        "preserved-by-override": "手动：指定保留原页",
        "not-in-force-pages": "手动：未在指定替换范围内",
        "manual-keep": "手动：保留原页",
        "manual-replace": "手动：替换为黑白",
        "inferred-color": "推断：成品仍含彩色",
        "inferred-monochrome": "推断：成品已无彩色",
    }.get(reason, reason)
