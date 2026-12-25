"""Colour-page decisions: report parsing, measurement, and candidate rebuilds."""

from __future__ import annotations

import json
from pathlib import Path

import fitz
import pytest

from pdf_book_tool.services.color_pages import (
    COLOR_RATIO_THRESHOLD,
    PageDecision,
    infer_decisions,
    measure_color_ratio,
    parse_report,
    rebuild_candidate,
    write_report,
)


def _page_with_color(path: Path, *, colored_pages: set[int], pages: int = 4) -> Path:
    """Write a PDF whose coloured pages carry a red block, others stay grey."""

    with fitz.open() as document:
        for index in range(pages):
            page = document.new_page()
            if index + 1 in colored_pages:
                page.draw_rect(fitz.Rect(50, 50, 250, 250), color=(1, 0, 0), fill=(1, 0, 0))
            else:
                page.draw_rect(fitz.Rect(50, 50, 250, 250), color=(0.5, 0.5, 0.5), fill=(0.5, 0.5, 0.5))
        document.save(path)
    return path


def test_measure_color_ratio_separates_colour_from_grey(tmp_path: Path) -> None:
    pdf = _page_with_color(tmp_path / "mixed.pdf", colored_pages={1, 3})

    with fitz.open(pdf) as document:
        ratios = [measure_color_ratio(page) for page in document]

    assert ratios[0] > COLOR_RATIO_THRESHOLD, "the red page is colour"
    assert ratios[1] <= COLOR_RATIO_THRESHOLD, "the grey page is not"
    assert ratios[2] > COLOR_RATIO_THRESHOLD
    assert ratios[3] <= COLOR_RATIO_THRESHOLD


def test_report_round_trip_and_parsing(tmp_path: Path) -> None:
    decisions = (
        PageDecision(1, "original", "color-detected", 0.25),
        PageDecision(2, "replacement", "monochrome-detected", 0.0),
    )
    path = write_report(tmp_path / "color-pages.json", decisions)

    assert parse_report(path) == decisions
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload[0]["source"] == "original" and payload[1]["reason"] == "monochrome-detected"


@pytest.mark.parametrize(
    "content",
    ["not json", "{}", '[{"page": 0, "source": "original"}]', '[{"page": 1, "source": "weird"}]'],
)
def test_broken_reports_yield_no_decisions(tmp_path: Path, content: str) -> None:
    path = tmp_path / "color-pages.json"
    path.write_text(content, encoding="utf-8")

    assert parse_report(path) == ()


def test_missing_report_path_is_tolerated(tmp_path: Path) -> None:
    assert parse_report(None) == ()
    assert parse_report(tmp_path / "absent.json") == ()


def test_suspicious_flags_mark_decisions_near_the_threshold() -> None:
    borderline_keep = PageDecision(1, "original", "color-detected", COLOR_RATIO_THRESHOLD * 1.1)
    solid_keep = PageDecision(2, "original", "color-detected", 0.4)
    borderline_replace = PageDecision(3, "replacement", "monochrome-detected", COLOR_RATIO_THRESHOLD * 0.9)
    solid_replace = PageDecision(4, "replacement", "monochrome-detected", 0.0)

    assert borderline_keep.suspicious and not solid_keep.suspicious
    assert borderline_replace.suspicious and not solid_replace.suspicious


def test_infer_decisions_reads_an_existing_candidate(tmp_path: Path) -> None:
    pdf = _page_with_color(tmp_path / "candidate.pdf", colored_pages={2})

    decisions = infer_decisions(pdf)

    assert [decision.page for decision in decisions] == [1, 2, 3, 4]
    assert [decision.kept for decision in decisions] == [False, True, False, False]
    assert all(decision.inferred for decision in decisions)


def test_rebuild_candidate_keeps_only_the_chosen_pages(tmp_path: Path) -> None:
    source = _page_with_color(tmp_path / "source.pdf", colored_pages={1, 2, 3, 4})
    replacement = _page_with_color(tmp_path / "rebuilt.pdf", colored_pages=set())
    output = tmp_path / "source.optimized.corrected.pdf"

    decisions = rebuild_candidate(
        source=source, replacement=replacement, output=output, kept_pages={2}
    )

    assert output.is_file()
    assert [decision.kept for decision in decisions] == [False, True, False, False]
    assert all(decision.manual for decision in decisions)
    with fitz.open(output) as document:
        assert document.page_count == 4
        ratios = [measure_color_ratio(page) for page in document]
    assert ratios[1] > COLOR_RATIO_THRESHOLD, "page 2 stays colour"
    assert all(ratio <= COLOR_RATIO_THRESHOLD for index, ratio in enumerate(ratios) if index != 1)


def test_rebuild_candidate_restores_bookmarks_and_metadata(tmp_path: Path) -> None:
    source = _page_with_color(tmp_path / "source.pdf", colored_pages={1, 2})
    with fitz.open(source) as document:
        document.set_toc([[1, "第一章", 2]])
        document.set_metadata({"title": "测试书"})
        document.saveIncr()
    replacement = _page_with_color(tmp_path / "rebuilt.pdf", colored_pages=set())
    output = tmp_path / "corrected.pdf"

    rebuild_candidate(source=source, replacement=replacement, output=output, kept_pages={1})

    with fitz.open(output) as document:
        assert [entry[1] for entry in document.get_toc()] == ["第一章"]
        assert document.metadata["title"] == "测试书"


def test_rebuild_candidate_reuses_known_ratios(tmp_path: Path) -> None:
    source = _page_with_color(tmp_path / "source.pdf", colored_pages={1, 2})
    replacement = _page_with_color(tmp_path / "rebuilt.pdf", colored_pages=set())
    previous = (
        PageDecision(1, "original", "color-detected", 0.123456),
        PageDecision(2, "replacement", "monochrome-detected", 0.000123),
    )

    decisions = rebuild_candidate(
        source=source,
        replacement=replacement,
        output=tmp_path / "corrected.pdf",
        kept_pages={1},
        previous=previous,
    )

    assert [decision.color_ratio for decision in decisions] == [0.123456, 0.000123, 0.0, 0.0]


def test_rebuild_candidate_refuses_page_count_mismatch(tmp_path: Path) -> None:
    source = _page_with_color(tmp_path / "source.pdf", colored_pages={1}, pages=3)
    replacement = _page_with_color(tmp_path / "rebuilt.pdf", colored_pages=set(), pages=2)

    with pytest.raises(ValueError, match="页数不一致"):
        rebuild_candidate(
            source=source,
            replacement=replacement,
            output=tmp_path / "out.pdf",
            kept_pages={1},
        )


def test_rebuild_candidate_refuses_missing_replacement(tmp_path: Path) -> None:
    source = _page_with_color(tmp_path / "source.pdf", colored_pages={1})

    with pytest.raises(ValueError, match="缺少黑白重建文件"):
        rebuild_candidate(
            source=source,
            replacement=tmp_path / "absent.pdf",
            output=tmp_path / "out.pdf",
            kept_pages={1},
        )
