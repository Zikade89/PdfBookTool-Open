"""压缩包内现成 PDF 的枚举、解出与轻量元数据读取。"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

import fitz

from pdf_book_tool.services.progress import StageProgress
from pdf_book_tool.services.pdg.archive import (
    ArchiveError,
    extract_members,
    is_pdf_member,
    list_members,
)


@dataclass(frozen=True)
class EmbeddedPdf:
    """One PDF that was already present inside an archive."""

    member: str
    path: Path
    pages: int
    bookmarks: int
    size_bytes: int


def embedded_pdf_members(source: Path) -> tuple[str, ...]:
    """Return PDF members in source order."""

    return tuple(name for name in list_members(source) if is_pdf_member(name))


def extract_embedded_pdfs(
    source: Path,
    folder: Path,
    *,
    members: Iterable[str] | None = None,
    password_file: Path | None = None,
    extra_passwords: Iterable[bytes] = (),
    progress: Callable[[object], None] | None = None,
) -> tuple[EmbeddedPdf, ...]:
    """Extract and inspect all embedded PDFs, reporting byte-based progress."""

    selected = tuple(members) if members is not None else embedded_pdf_members(source)
    if not selected:
        return ()
    total = _member_total(source, selected)
    sent = 0
    last_percent = -1

    def report(done: int, _total: int) -> None:
        nonlocal sent, last_percent
        sent = min(total, done)
        percent = 100 if total == 0 else round(sent * 100 / total)
        if progress is not None and (percent != last_percent or percent in (0, 100)):
            progress(StageProgress("解出 PDF", sent, total))
            last_percent = percent

    paths = extract_members(
        source,
        selected,
        folder,
        password_file=password_file,
        extra_passwords=extra_passwords,
        progress=report,
    )
    result: list[EmbeddedPdf] = []
    for member, path in zip(selected, paths, strict=True):
        try:
            with fitz.open(path) as document:
                pages = document.page_count
                bookmarks = len(document.get_toc(simple=False))
        except (OSError, RuntimeError, ValueError, fitz.FileDataError) as exc:
            path.unlink(missing_ok=True)
            raise ArchiveError(f"包内 PDF 无法打开：{member}") from exc
        result.append(
            EmbeddedPdf(
                member=member,
                path=path,
                pages=pages,
                bookmarks=bookmarks,
                size_bytes=path.stat().st_size,
            )
        )
    if progress is not None and last_percent < 100:
        progress(StageProgress("解出 PDF", total, total))
    return tuple(result)


def _member_total(source: Path, members: tuple[str, ...]) -> int:
    source = Path(source)
    if source.is_dir():
        return sum((source / Path(name.replace("\\", "/"))).stat().st_size for name in members)
    import zipfile

    with zipfile.ZipFile(source) as archive:
        return sum(archive.getinfo(name).file_size for name in members)
