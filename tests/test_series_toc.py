"""Synthetic PDF coverage for splitting a master TOC across volumes."""

from pathlib import Path

import fitz

from pdf_book_tool.domain.toc import TocCandidate
from pdf_book_tool.services.series_toc import (
    apply_series_bookmarks, export_series_toc_texts, sort_volume_paths,
    split_master_toc,
)


def _pdf(path: Path, count: int, *, printed_start: int | None = None,
         first_title: str | None = None, vertical: bool = False) -> Path:
    with fitz.open() as document:
        for index in range(count):
            page = document.new_page()
            if printed_start is not None:
                page.insert_text((300, 760), str(printed_start + index), fontsize=10)
            if first_title and index == 0:
                if vertical:
                    for column, character in enumerate(first_title):
                        page.insert_text((450, 100 + column * 23), character,
                                         fontsize=16, fontname="china-s")
                else:
                    page.insert_text((72, 100), first_title, fontsize=16, fontname="china-s")
        document.save(path)
    return path


def _entry(title: str, level: int, printed: int) -> TocCandidate:
    return TocCandidate(title, level, printed + 2, None, "test", reviewed=True)


def test_sort_volume_paths_recognizes_chinese_and_numeric_markers(tmp_path: Path) -> None:
    names = ["书（下）.pdf", "书（上）.pdf", "书（中）.pdf"]
    assert [path.name for path in sort_volume_paths([tmp_path / name for name in names])] == [
        "书（上）.pdf", "书（中）.pdf", "书（下）.pdf"]
    names = ["书（十）.pdf", "书（九）.pdf", "书（一）.pdf", "书（二）.pdf"]
    assert [path.name for path in sort_volume_paths([tmp_path / name for name in names])] == [
        "书（一）.pdf", "书（二）.pdf", "书（九）.pdf", "书（十）.pdf"]
    names = ["set vol10.pdf", "set vol2.pdf", "set vol1.pdf"]
    assert [path.name for path in sort_volume_paths([tmp_path / name for name in names])] == [
        "set vol1.pdf", "set vol2.pdf", "set vol10.pdf"]


def test_split_detects_title_then_page_number_and_restores_ancestors(tmp_path: Path) -> None:
    first = _pdf(tmp_path / "书（上）.pdf", 8, printed_start=None)
    second = _pdf(tmp_path / "书（中）.pdf", 8, first_title="第二章")
    third = _pdf(tmp_path / "书（下）.pdf", 5, printed_start=15)
    entries = [
        _entry("全书", 1, 1), _entry("第一章", 2, 5),
        _entry("第二章", 2, 7), _entry("第三章", 1, 14),
        _entry("第三章续", 2, 15),
    ]
    result = split_master_toc(entries, master_pdf=first, master_first_page=3,
                              volume_pdfs=[third, first, second])
    assert [(v.offset, v.offset_source) for v in result.volumes] == [
        (2, "master"), (-6, "title"), (-14, "page-number")]
    assert [(e.title, e.level, e.page) for e in result.volumes[1].entries] == [
        ("全书", 1, 1), ("第二章", 2, 1), ("第三章", 1, 8)]
    assert [(e.title, e.level, e.page) for e in result.volumes[2].entries] == [
        ("第三章", 1, 1), ("第三章续", 2, 1)]
    assert all(not e.reviewed and e.source == "series-split"
               for volume in result.volumes for e in volume.entries)
    assert result.unassigned == ()


def test_split_estimates_scanned_volume_and_honors_manual_offset(tmp_path: Path) -> None:
    first = _pdf(tmp_path / "书（一）.pdf", 5)
    second = _pdf(tmp_path / "书（二）.pdf", 4)
    entries = [_entry("全书", 1, 1), _entry("后篇", 2, 4)]
    estimated = split_master_toc(entries, master_pdf=first, master_first_page=3,
                                 volume_pdfs=[first, second])
    assert estimated.volumes[1].offset_source == "estimated"
    assert estimated.volumes[1].offset == -3
    assert "纯扫描" in estimated.volumes[1].notes
    assert [entry.title for entry in estimated.volumes[1].entries] == ["全书", "后篇"]
    manual = split_master_toc(entries, master_pdf=first, master_first_page=3,
                              volume_pdfs=[first, second], offset_overrides={second: -2})
    assert manual.volumes[1].offset_source == "manual"
    assert manual.volumes[1].offset == -2
    assert manual.volumes[1].entries[-1].page == 2


def test_split_matches_vertical_title(tmp_path: Path) -> None:
    first = _pdf(tmp_path / "古籍（上）.pdf", 4)
    second = _pdf(tmp_path / "古籍（下）.pdf", 3,
                  first_title="文公", vertical=True)
    entries = [_entry("全书", 1, 1), _entry("文公", 2, 3)]
    result = split_master_toc(entries, master_pdf=first, master_first_page=3,
                              volume_pdfs=[first, second])
    assert result.volumes[1].offset_source == "title"
    assert [(entry.title, entry.level, entry.page) for entry in result.volumes[1].entries] == [
        ("全书", 1, 1), ("文公", 2, 1)]


def test_apply_bookmarks_preserves_text_and_backup_policy(tmp_path: Path) -> None:
    first = _pdf(tmp_path / "书（上）.pdf", 5, first_title="Body")
    entries = [_entry("全书", 1, 1)]
    result = split_master_toc(entries, master_pdf=first, master_first_page=3,
                              volume_pdfs=[first])
    before = fitz.open(first)[0].get_text("text")
    successes, failures = apply_series_bookmarks(result)
    assert not failures
    assert successes[0][1] == 1
    assert successes[0][2] is not None and successes[0][2].exists()
    with fitz.open(first) as document:
        assert document[0].get_text("text") == before
        assert document.get_toc() == [[1, "全书", 3]]
    successes, failures = apply_series_bookmarks(result, keep_backup=False)
    assert not failures and successes[0][2] is None
    assert len(list((tmp_path / "backup").glob("*.pdf"))) == 1


def test_export_series_toc_texts(tmp_path: Path) -> None:
    first = _pdf(tmp_path / "书（上）.pdf", 5)
    result = split_master_toc([_entry("全书", 1, 1), _entry("第一章", 2, 2)],
                              master_pdf=first, master_first_page=3, volume_pdfs=[first])
    paths = export_series_toc_texts(result, tmp_path / "out")
    assert len(paths) == 1
    assert paths[0].read_text(encoding="utf-8") == "全书\t3\n  第一章\t4\n"
