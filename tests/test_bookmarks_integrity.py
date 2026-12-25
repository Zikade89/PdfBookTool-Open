"""Write-time integrity checks for PDF bookmarks."""

from pathlib import Path

import fitz
import pytest

from pdf_book_tool.services import bookmarks
from pdf_book_tool.services.bookmarks import BookmarkEntry, verify_written_bookmarks, write_bookmarks


def _pdf(path: Path, texts: tuple[str, ...], toc: list[list] | None = None) -> Path:
    with fitz.open() as document:
        for text in texts:
            page = document.new_page()
            if text:
                page.insert_text((60, 80), text)
        if toc:
            document.set_toc(toc)
        document.save(path)
    return path


def test_write_preserves_pages_text_and_exact_bookmarks(tmp_path: Path) -> None:
    source = _pdf(tmp_path / "source.pdf", ("first page", "second page"))
    output = tmp_path / "output.pdf"
    entries = (BookmarkEntry("Start", 1, 1), BookmarkEntry("Next", 2, 2))
    write_bookmarks(source, output, entries)
    verify_written_bookmarks(source, output, entries)
    with fitz.open(source) as before, fitz.open(output) as after:
        assert after.page_count == before.page_count
        assert sum(len(page.get_text("text")) for page in after) == sum(
            len(page.get_text("text")) for page in before)
        assert after.get_toc() == [[1, "Start", 1], [2, "Next", 2]]


@pytest.mark.parametrize("texts,toc,reason", [
    (("first page",), None, "页数不符"),
    (("", "second page"), None, "文字层字符数不符"),
    (("first page", "second page"), [[1, "Wrong", 1]], "书签树"),
])
def test_verify_rejects_corrupt_output(
    tmp_path: Path, texts: tuple[str, ...], toc: list[list] | None, reason: str
) -> None:
    source = _pdf(tmp_path / "source.pdf", ("first page", "second page"))
    output = _pdf(tmp_path / "output.pdf", texts, toc)
    with pytest.raises(RuntimeError, match=reason):
        verify_written_bookmarks(source, output, (BookmarkEntry("Start", 1, 1),))


def test_failed_verification_removes_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = _pdf(tmp_path / "source.pdf", ("first page",))
    output = tmp_path / "output.pdf"

    def fail(*_args: object) -> None:
        raise RuntimeError("校验失败")

    monkeypatch.setattr(bookmarks, "verify_written_bookmarks", fail)
    with pytest.raises(RuntimeError, match="校验失败"):
        write_bookmarks(source, output, (BookmarkEntry("Start", 1, 1),))
    assert not output.exists()
