"""Split a reviewed master table of contents across independently paged PDFs."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
import re
import tempfile

import fitz

from pdf_book_tool.domain.toc import TocCandidate
from pdf_book_tool.services import file_transaction
from pdf_book_tool.services.bookmarks import (
    BookmarkEntry, verify_written_bookmarks, write_bookmarks,
)
from pdf_book_tool.services.ocr.toc_audit import _band_numbers, _title_core
from pdf_book_tool.services.toc_pages import extract_page_lines
from pdf_book_tool.services.verifier import verify_output


_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "三": 3, "四": 4,
           "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_MARKER = re.compile(
    r"[（(]\s*(上|中|下|[一二三四五六七八九十]{1,3}|\d+)\s*[）)]"
    r"|第\s*([一二三四五六七八九十]{1,3}|\d+)\s*册"
    r"|(?:卷|vol(?:ume)?)[\s._-]*([一二三四五六七八九十]{1,3}|\d+)",
    re.IGNORECASE,
)


def _volume_number(token: str) -> int:
    if token.isdigit():
        return int(token)
    if token in ("上", "中", "下"):
        return {"上": 1, "中": 2, "下": 3}[token]
    if token == "十":
        return 10
    if "十" in token:
        left, right = token.split("十", 1)
        return (_DIGITS.get(left, 1) if left else 1) * 10 + _DIGITS.get(right, 0)
    return _DIGITS.get(token, 0)


def sort_volume_paths(paths: Sequence[Path]) -> tuple[Path, ...]:
    """Sort recognizable volume names naturally, falling back to filename order."""

    def key(path: Path) -> tuple[str, int, int, str]:
        name = Path(path).stem
        match = _MARKER.search(name)
        if match is None:
            return (name.casefold(), 1, 0, Path(path).name.casefold())
        token = next(group for group in match.groups() if group is not None)
        family = (name[:match.start()] + name[match.end():]).strip(" _-.").casefold()
        return (family, 0, _volume_number(token), Path(path).name.casefold())

    return tuple(sorted((Path(path) for path in paths), key=key))


@dataclass(frozen=True)
class VolumeSlice:
    pdf: Path
    volume_index: int
    page_count: int
    offset: int | None
    first_printed_page: int | None
    last_printed_page: int | None
    entries: tuple[TocCandidate, ...]
    offset_source: str
    notes: str


@dataclass(frozen=True)
class SeriesSplitResult:
    master_pdf: Path
    master_first_page: int
    volumes: tuple[VolumeSlice, ...]
    unassigned: tuple[TocCandidate, ...]


def _title_offset(document: fitz.Document, available: list[tuple[int, TocCandidate, int]],
                  minimum_printed: int) -> int | None:
    votes: Counter[int] = Counter()
    first_hits: dict[int, int] = {}
    for pdf_page in range(1, min(document.page_count, 20) + 1):
        page = document[pdf_page - 1]
        lines = extract_page_lines(page)
        cores = [_title_core(line) for line in lines]
        joined_core = _title_core("".join(lines[:24]))
        for index, entry, printed in available:
            if printed < minimum_printed or len(_title_core(entry.title)) < 2:
                continue
            core = _title_core(entry.title)
            if index not in first_hits and (any(core in line for line in cores)
                                            or core in joined_core):
                first_hits[index] = pdf_page
                votes[pdf_page - printed] += 1
    if not votes:
        return None
    return max(votes, key=lambda offset: (votes[offset],
                                         -abs((1 - offset) - minimum_printed), -abs(offset)))


def _number_offset(document: fitz.Document, minimum_printed: int) -> int | None:
    votes: Counter[int] = Counter()
    for pdf_page in range(1, min(document.page_count, 15) + 1):
        for printed in _band_numbers(document[pdf_page - 1]):
            if printed >= minimum_printed:
                votes[pdf_page - printed] += 1
    if not votes:
        return None
    return max(votes, key=lambda offset: (votes[offset],
                                         -abs((1 - offset) - minimum_printed), -abs(offset)))


def _with_ancestors(entries: list[tuple[int, TocCandidate, int]],
                    all_entries: Sequence[TocCandidate]) -> tuple[TocCandidate, ...]:
    if not entries:
        return ()
    first_index, first, first_page = entries[0]
    ancestors: list[TocCandidate] = []
    target_level = first.level
    for candidate in reversed(all_entries[:first_index]):
        if candidate.level < target_level:
            ancestors.append(candidate)
            target_level = candidate.level
            if target_level == 1:
                break
    result = [replace(item, page=first_page, source="series-split", reviewed=False)
              for item in reversed(ancestors)]
    previous_level = result[-1].level if result else 0
    for _index, entry, page in entries:
        level = min(max(1, entry.level), previous_level + 1)
        result.append(replace(entry, level=level, page=page,
                              source="series-split", reviewed=False))
        previous_level = level
    return tuple(result)


def split_master_toc(
    master_entries: Sequence[TocCandidate], *, master_pdf: Path,
    master_first_page: int, volume_pdfs: Sequence[Path],
    offset_overrides: Mapping[Path, int] | None = None,
) -> SeriesSplitResult:
    """Find per-volume offsets and map master entries into independent trees."""

    master_pdf = Path(master_pdf)
    paths = sort_volume_paths(volume_pdfs)
    if master_pdf not in paths:
        raise ValueError("master_pdf must be included in volume_pdfs")
    if paths[0] != master_pdf:
        paths = (master_pdf, *(path for path in paths if path != master_pdf))
    overrides = {Path(path): int(offset) for path, offset in (offset_overrides or {}).items()}
    eligible = [(index, entry, int(entry.page) - master_first_page + 1)
                for index, entry in enumerate(master_entries) if not entry.page_pending]
    used: set[int] = set()
    volumes: list[VolumeSlice] = []
    previous_last = 0
    for volume_index, pdf in enumerate(paths, 1):
        with fitz.open(pdf) as document:
            page_count = document.page_count
            if pdf == master_pdf:
                offset = overrides.get(pdf, master_first_page - 1)
                source = "manual" if pdf in overrides else "master"
                first_printed = 1
                notes = ""
            elif pdf in overrides:
                offset, source, notes = overrides[pdf], "manual", ""
                first_printed = 1 - offset
            else:
                available = [item for item in eligible if item[0] not in used]
                minimum = previous_last + 1
                offset = _title_offset(document, available, minimum)
                source, notes = "title", ""
                if offset is None:
                    offset = _number_offset(document, minimum)
                    source = "page-number"
                if offset is None:
                    offset = 1 - minimum
                    source = "estimated"
                    notes = "纯扫描/未检测到文字层，偏移为按前册顺延估算，请核对"
                first_printed = 1 - offset
            last_printed = page_count - offset
            assigned: list[tuple[int, TocCandidate, int]] = []
            for index, entry, printed in eligible:
                if index in used:
                    continue
                pdf_page = printed + offset
                if 1 <= pdf_page <= page_count and (pdf == master_pdf or printed >= first_printed):
                    assigned.append((index, entry, pdf_page))
                    used.add(index)
            volumes.append(VolumeSlice(pdf, volume_index, page_count, offset,
                                       first_printed, last_printed,
                                       _with_ancestors(assigned, master_entries), source, notes))
            previous_last = last_printed
    unassigned = tuple(entry for index, entry, _printed in eligible if index not in used)
    return SeriesSplitResult(master_pdf, master_first_page, tuple(volumes), unassigned)


def _chosen(result: SeriesSplitResult, selected_pdfs: Sequence[Path] | None) -> list[VolumeSlice]:
    chosen = None if selected_pdfs is None else {Path(path).resolve() for path in selected_pdfs}
    return [volume for volume in result.volumes if volume.entries and
            (chosen is None or volume.pdf.resolve() in chosen)]


def apply_series_bookmarks(
    result: SeriesSplitResult, *, selected_pdfs: Sequence[Path] | None = None,
    keep_backup: bool = True,
) -> tuple[list[tuple[Path, int, Path | None]], list[tuple[Path, str]]]:
    """Write, verify, and replace each selected volume independently."""

    successes: list[tuple[Path, int, Path | None]] = []
    failures: list[tuple[Path, str]] = []
    for volume in _chosen(result, selected_pdfs):
        candidate: Path | None = None
        try:
            entries = tuple(BookmarkEntry(row.title, row.level, row.page)
                            for row in volume.entries)
            with tempfile.NamedTemporaryFile(prefix=".series-toc-", suffix=".pdf",
                                             dir=volume.pdf.parent, delete=False) as temporary:
                candidate = Path(temporary.name)
            candidate.unlink()
            write_bookmarks(volume.pdf, candidate, entries)

            def verify(source: Path, output: Path):
                verify_written_bookmarks(source, output, entries)
                return verify_output(source, output)

            backup = file_transaction.replace_with_backup(volume.pdf, candidate, verify)
            candidate = None
            if not keep_backup:
                file_transaction.discard_backup(backup)
                backup = None
            successes.append((volume.pdf, len(entries), backup))
        except Exception as exc:  # one damaged volume must not block the others
            failures.append((volume.pdf, str(exc)))
        finally:
            if candidate is not None:
                candidate.unlink(missing_ok=True)
    return successes, failures


def export_series_toc_texts(
    result: SeriesSplitResult, output_dir: Path, *,
    selected_pdfs: Sequence[Path] | None = None,
) -> list[Path]:
    """Export each selected volume's mapped titles and one-based PDF pages."""

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for volume in _chosen(result, selected_pdfs):
        output = output_dir / f"{volume.pdf.stem}_目录.txt"
        output.write_text("".join("  " * (entry.level - 1) +
                                  f"{entry.title}\t{entry.page}\n" for entry in volume.entries),
                          encoding="utf-8")
        paths.append(output)
    return paths
