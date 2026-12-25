"""Bookmark/metadata restore for the monochrome rebuild (macOS fallback path)."""

from __future__ import annotations

from pathlib import Path

import fitz
import pytest

from pdf_book_tool.services.toc_restore import (
    BookmarkVerificationError,
    restore_toc_and_metadata,
    verify_toc_targets,
)


def _pdf(path: Path, *, toc: list, pages: int = 3, title: str = "Book") -> Path:
    document = fitz.open()
    for number in range(1, pages + 1):
        page = document.new_page(width=420, height=595)
        page.insert_text((50, 90), f"Page {number}", fontsize=20)
    document.set_toc(toc)
    document.set_metadata({"title": title, "author": "Tester"})
    document.save(path)
    document.close()
    return path


def test_restore_copies_bookmarks_and_metadata(tmp_path: Path) -> None:
    source = _pdf(tmp_path / "source.pdf", toc=[[1, "第一章", 1], [1, "第二章", 3]])
    rebuilt = _pdf(tmp_path / "rebuilt.pdf", toc=[], title="Rebuilt")

    pages, count = restore_toc_and_metadata(source, rebuilt)

    assert (pages, count) == (3, 2)
    with fitz.open(rebuilt) as document:
        assert [entry[1] for entry in document.get_toc()] == ["第一章", "第二章"]
        assert document.metadata["title"] == "Book"
        assert document.metadata["author"] == "Tester"


def test_restore_works_when_the_source_has_no_bookmarks(tmp_path: Path) -> None:
    source = _pdf(tmp_path / "source.pdf", toc=[])
    rebuilt = _pdf(tmp_path / "rebuilt.pdf", toc=[])

    pages, count = restore_toc_and_metadata(source, rebuilt)

    assert (pages, count) == (3, 0)
    with fitz.open(rebuilt) as document:
        assert document.get_toc() == []


def test_verification_rejects_a_wrong_target(tmp_path: Path) -> None:
    source = _pdf(tmp_path / "source.pdf", toc=[[1, "第一章", 1]])
    other = _pdf(tmp_path / "other.pdf", toc=[[1, "第一章", 2]])

    with pytest.raises(BookmarkVerificationError):
        verify_toc_targets(source, other)


def test_verification_accepts_a_faithful_copy(tmp_path: Path) -> None:
    source = _pdf(tmp_path / "source.pdf", toc=[[1, "第一章", 1], [2, "1.1 小节", 2]])
    rebuilt = _pdf(tmp_path / "rebuilt.pdf", toc=[])

    pages, count = restore_toc_and_metadata(source, rebuilt)

    assert (pages, count) == (3, 2)
    assert verify_toc_targets(source, rebuilt) == (3, 2)
