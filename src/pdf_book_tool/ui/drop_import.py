"""Drag-and-drop import: turn a drop payload into importable PDF paths.

Windows Explorer (and Finder) hand over ``file://`` URLs for dragged files,
folders and shortcuts.  Dropping a folder should import the books inside it,
which is the whole point of the feature, so folders are expanded recursively
with a cap so that a stray drop never queues up thousands of jobs.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any

PDF_SUFFIX = ".pdf"
EPUB_SUFFIX = ".epub"
ARCHIVE_SUFFIXES = (".zip", ".cbz")
PAGE_SUFFIXES = (".pdg",)
MAX_DROPPED_FILES = 500
DROP_HINT = "支持拖入 .pdf、.epub、PDG 压缩包（.zip / .cbz）、PDG 文件夹或包含它们的文件夹"


def dropped_paths(mime: Any) -> list[Path]:
    """Return the local paths in a drag payload, in drop order.

    URLs that are not local files (an http link, a mail attachment) are skipped
    instead of being turned into a nonsense relative path.
    """

    if mime is None or not mime.hasUrls():
        return []
    paths: list[Path] = []
    for url in mime.urls():
        if not url.isLocalFile():
            continue
        paths.append(Path(url.toLocalFile()))
    return paths


def accepts_drop(paths: Iterable[Path]) -> bool:
    """True when the payload holds something this window can work with."""

    for path in paths:
        try:
            if path.is_dir():
                return True
            if path.is_file() and path.suffix.lower() in (PDF_SUFFIX, EPUB_SUFFIX, *ARCHIVE_SUFFIXES):
                return True
        except OSError:
            continue
    return False


def collect_pdfs(
    paths: Iterable[Path], *, limit: int | None = None
) -> tuple[list[Path], int]:
    """Expand *paths* into importable PDF files.

    Folders are searched recursively; the drop order is preserved and repeated
    entries are dropped (compared case-insensitively, as Windows paths must be).
    Returns the files plus the number of entries ignored by the cap (read from
    :data:`MAX_DROPPED_FILES` at call time, so the limit stays configurable).
    """

    return _collect(paths, suffixes=(PDF_SUFFIX,), limit=limit)


def collect_epubs(paths: Iterable[Path], *, limit: int | None = None) -> tuple[list[Path], int]:
    """Expand EPUB paths separately from PDF imports."""
    return _collect(paths, suffixes=(EPUB_SUFFIX,), limit=limit)


def collect_archives(
    paths: Iterable[Path], *, limit: int | None = None
) -> tuple[list[Path], int]:
    """Expand *paths* into ZIP/CBZ archives that should be converted."""

    return _collect(paths, suffixes=ARCHIVE_SUFFIXES, limit=limit)


def collect_pdg_folders(
    paths: Iterable[Path], *, limit: int | None = None
) -> tuple[list[Path], int]:
    """Find dropped folders that directly hold loose PDG pages.

    Such a folder is converted as a single book, so the search stops at the first
    folder that has ``.pdg`` files — recursing further would queue the same pages
    twice from inside the book's own subfolder.
    """

    cap = MAX_DROPPED_FILES if limit is None else limit
    folders: list[Path] = []
    seen: set[str] = set()
    overflow = 0
    for path in paths:
        try:
            if not path.is_dir():
                continue
            has_pages = any(
                item.is_file() and item.suffix.lower() in PAGE_SUFFIXES
                for item in path.iterdir()
            )
        except OSError:
            continue
        if not has_pages:
            continue
        key = _key(path)
        if key in seen:
            continue
        if len(folders) >= cap:
            overflow += 1
            continue
        seen.add(key)
        folders.append(path)
    return folders, overflow


def _collect(
    paths: Iterable[Path], *, suffixes: tuple[str, ...], limit: int | None
) -> tuple[list[Path], int]:
    cap = MAX_DROPPED_FILES if limit is None else limit
    files: list[Path] = []
    seen: set[str] = set()
    overflow = 0

    def add(candidate: Path) -> None:
        nonlocal overflow
        key = _key(candidate)
        if key is None or key in seen:
            return
        if len(files) >= cap:
            overflow += 1
            return
        seen.add(key)
        files.append(candidate)

    for path in paths:
        try:
            is_file = path.is_file()
            is_dir = path.is_dir()
        except OSError:
            continue
        if is_file and path.suffix.lower() in suffixes:
            add(path)
        elif is_dir:
            try:
                contained = sorted(
                    item
                    for item in path.rglob("*")
                    if item.is_file() and item.suffix.lower() in suffixes
                )
            except OSError:
                continue
            for candidate in contained:
                add(candidate)
    return files, overflow


def _key(path: Path) -> str | None:
    try:
        return os.path.normcase(os.path.abspath(str(path)))
    except OSError:
        return None
