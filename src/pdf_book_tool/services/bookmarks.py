"""Validated, non-destructive PDF bookmark writing."""

from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

import fitz

from pdf_book_tool.domain.toc import TocCandidate


@dataclass(frozen=True)
class BookmarkEntry:
    """A user-reviewed bookmark target, using one-based page numbers."""

    title: str
    level: int
    page: int | None


@dataclass(frozen=True)
class BookmarkWriteResult:
    """Details about bookmarks persisted to an output PDF."""

    levels: tuple[int, ...]


def normalize_entries(
    entries: Iterable[BookmarkEntry], page_count: int
) -> tuple[BookmarkEntry, ...]:
    """Validate entries and clamp each nesting jump to one level."""

    normalized: list[BookmarkEntry] = []
    previous_level = 0
    for index, entry in enumerate(entries, 1):
        title = entry.title.strip()
        if not title:
            raise ValueError("bookmark title must not be empty")
        if entry.page is None:
            raise ValueError(f"第 {index} 条「{title}」的页码还没确定，请补上页码或删除这一行")
        if not isinstance(entry.page, int) or isinstance(entry.page, bool):
            raise ValueError("bookmark page target must be an integer")
        if not 1 <= entry.page <= page_count:
            raise ValueError(f"第 {index} 条「{title}」的 PDF 页码 {entry.page} 超出本书 1–{page_count} 页的范围")
        if not isinstance(entry.level, int) or isinstance(entry.level, bool) or entry.level < 1:
            raise ValueError("bookmark level must be a positive integer")

        level = min(entry.level, previous_level + 1)
        normalized.append(BookmarkEntry(title, level, entry.page))
        previous_level = level
    return tuple(normalized)


def write_bookmarks(
    source: Path, output: Path, entries: Iterable[BookmarkEntry | TocCandidate]
) -> BookmarkWriteResult:
    """Write validated bookmarks to *output* while leaving *source* untouched."""

    source = Path(source)
    output = Path(output)
    if source.resolve() == output.resolve():
        raise ValueError("output path must differ from the source path")

    bookmark_entries = tuple(_reviewed_entries(entries))
    save_started = False
    try:
        with fitz.open(source) as document:
            normalized = normalize_entries(bookmark_entries, document.page_count)
            document.set_toc([[entry.level, entry.title, entry.page] for entry in normalized])
            save_started = True
            document.save(output, incremental=False, garbage=0, deflate=True)
        verify_written_bookmarks(source, output, normalized)
    except Exception:
        if save_started and output.exists():
            output.unlink()
        raise

    return BookmarkWriteResult(levels=tuple(entry.level for entry in normalized))


def verify_written_bookmarks(
    source: Path, output: Path, expected_entries: Sequence[BookmarkEntry]
) -> None:
    """Reopen both PDFs and verify pages, text, and the exact bookmark tree."""

    with fitz.open(Path(source)) as source_doc, fitz.open(Path(output)) as output_doc:
        if output_doc.page_count != source_doc.page_count:
            raise RuntimeError(f"书签写入后页数不符：原文件 {source_doc.page_count} 页，输出文件 {output_doc.page_count} 页")
        source_chars = sum(len(page.get_text("text")) for page in source_doc)
        output_chars = sum(len(page.get_text("text")) for page in output_doc)
        if output_chars != source_chars:
            raise RuntimeError(f"书签写入后文字层字符数不符：原文件 {source_chars} 字，输出文件 {output_chars} 字")
        expected = [[entry.level, entry.title, entry.page] for entry in expected_entries]
        if output_doc.get_toc() != expected:
            raise RuntimeError("书签写入后书签树与预期不符")


def _reviewed_entries(
    entries: Iterable[BookmarkEntry | TocCandidate],
) -> Iterable[BookmarkEntry]:
    """Convert reviewed OCR candidates while retaining legacy manual entries."""

    for entry in entries:
        if isinstance(entry, TocCandidate):
            if not entry.reviewed:
                raise ValueError("TOC candidates must be reviewed before writing bookmarks")
            yield BookmarkEntry(entry.title, entry.level, entry.page)
        else:
            yield entry
