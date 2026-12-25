"""Variant-watermark tests: per-file scanning, nesting, false-positive guards.

The user's point behind this file: every PDF may mark its watermark
differently, so detection must be structural and re-run per file rather than
keyed on the one shape we have already seen.
"""

from __future__ import annotations

from pathlib import Path

import pymupdf as fitz
import pytest

from pdf_book_tool.services import watermark as wm

BODY = "BODY TEXT 123"


def _page_with_ops(doc: fitz.Document, ops: bytes, body: bytes = b"") -> int:
    page = doc.new_page()
    page.insert_font(fontname="helv")
    page.insert_text((72, 100), BODY, fontname="helv", fontsize=14)
    xref = page.get_contents()[0]
    doc.update_stream(xref, doc.xref_stream(xref) + body + ops)
    return page.number


def _wm_block(text: bytes = b"WATERMARK", inner: bytes = b"") -> bytes:
    return (
        b"\nq\n/Artifact <</Subtype/Watermark/Type/Pagination>> BDC\n"
        b"BT /helv 48 Tf 0.85 g 1 0 0 1 72 500 Tm (" + text + b") Tj ET\n"
        + inner
        + b"EMC\nQ\n"
    )


def build(tmp_path: Path, ops: bytes, *, pages: int = 1) -> Path:
    doc = fitz.open()
    try:
        for _ in range(pages):
            _page_with_ops(doc, ops)
        path = tmp_path / "variant.pdf"
        doc.save(path)
    finally:
        doc.close()
    return path


# --- nesting ---------------------------------------------------------------


def test_nested_marked_content_inside_watermark_is_removed_whole(
    tmp_path: Path,
) -> None:
    inner = b"/Span <<>> BDC\nBT /helv 12 Tf (nested) Tj ET\nEMC\n"
    path = build(tmp_path, _wm_block(inner=inner))
    stream = fitz.open(path)
    try:
        data = stream[0].read_contents()
    finally:
        stream.close()
    assert b"nested" in data
    # The plain regex stops at the first standalone EMC, leaving the rest behind.
    assert len(wm.find_marked_watermark_blocks(data)) == 1
    assert wm.find_watermark_ranges(data)[0].end >= data.rindex(b"nested")

    output = tmp_path / "clean.pdf"
    report = wm.remove_marked_watermarks(path, output)
    assert report.marked_blocks_before == 1
    assert report.marked_blocks_after == 0
    doc = fitz.open(output)
    try:
        remaining = doc[0].read_contents()
        assert b"nested" not in remaining
        assert b"WATERMARK" not in remaining
        assert b"TJ" in remaining  # body drawing ops survive
        assert "nested" not in doc[0].get_text()
        assert BODY in doc[0].get_text()
    finally:
        doc.close()


def test_removal_leaves_no_dangling_operand(tmp_path: Path) -> None:
    path = build(tmp_path, b"q " + b"/Artifact <</Subtype/Watermark>> BDC\nEMC\n" + b"Q\n")
    output = tmp_path / "clean.pdf"
    wm.remove_marked_watermarks(path, output)
    doc = fitz.open(output)
    try:
        remaining = doc[0].read_contents()
        assert b"/Artifact" not in remaining
        assert b"BDC" not in remaining
        assert b"EMC" not in remaining
    finally:
        doc.close()


# --- structure variants ----------------------------------------------------


@pytest.mark.parametrize(
    "opening",
    [
        b"/Artifact <</Subtype/Watermark>> BDC\n",  # compact dict
        b"/Artifact << /Subtype /Watermark /Type /Pagination >> BDC\n",  # spaced
        b"/Artifact\n  <<\n  /Subtype\n  /Watermark\n  >>\n  BDC\n",  # wrapped
        b"/Artifact <</Subtype/Watermark/Opaque/Both/BBox[0 0 100 100]>> BDC\n",
    ],
)
def test_watermark_dict_layout_variants_are_all_detected(
    tmp_path: Path, opening: bytes
) -> None:
    path = build(tmp_path, b"\nq\n" + opening + b"BT /helv 40 Tf (X) Tj ET\nEMC\nQ\n")
    hits = wm.scan_marked_watermarks(path)
    assert sum(hit.blocks for hit in hits) == 1
    report = wm.remove_marked_watermarks(path, tmp_path / "clean.pdf")
    assert (report.marked_blocks_before, report.marked_blocks_after) == (1, 0)


def test_multiple_variants_in_one_file_are_each_detected(tmp_path: Path) -> None:
    doc = fitz.open()
    try:
        _page_with_ops(doc, b"\nq\n/Artifact <</Subtype/Watermark>> BDC\n(X) Tj\nEMC\nQ\n")
        _page_with_ops(
            doc,
            b"\nq\n/Artifact << /Subtype /Watermark >> BDC\nq (Y) Tj Q\nEMC\nQ\n",
        )
        path = tmp_path / "mixed.pdf"
        doc.save(path)
    finally:
        doc.close()
    hits = wm.scan_marked_watermarks(path)
    assert sorted({hit.page for hit in hits}) == [1, 2]
    assert sum(hit.blocks for hit in hits) == 2
    report = wm.remove_marked_watermarks(path, tmp_path / "clean.pdf")
    assert report.marked_blocks_after == 0
    assert report.marked_pages_before == [1, 2]


def test_second_run_on_output_reports_unknown_not_false_positive(
    tmp_path: Path,
) -> None:
    """Detection is per file, so re-running on a clean file must find nothing."""

    path = build(tmp_path, _wm_block())
    clean = tmp_path / "clean.pdf"
    wm.remove_marked_watermarks(path, clean)
    scan = wm.diagnose_watermarks(clean)
    assert scan.block_count == 0
    assert scan.clues == []
    assert scan.presence == wm.PRESENCE_UNKNOWN
    with pytest.raises(wm.WatermarkUnknownError):
        wm.remove_marked_watermarks(clean, tmp_path / "again.pdf")


# --- false positives -------------------------------------------------------


def test_marker_text_inside_a_string_is_not_a_watermark(tmp_path: Path) -> None:
    trap = b"\nq\nBT /helv 10 Tf (Artifact <</Subtype/Watermark>> BDC EMC) Tj ET\nQ\n"
    path = build(tmp_path, trap)
    scan = wm.diagnose_watermarks(path)
    assert scan.block_count == 0
    assert scan.presence == wm.PRESENCE_UNKNOWN
    with pytest.raises(wm.WatermarkUnknownError):
        wm.remove_marked_watermarks(path, tmp_path / "out.pdf")


def test_marker_inside_a_comment_is_not_a_watermark(tmp_path: Path) -> None:
    trap = b"\nq\n% /Artifact <</Subtype/Watermark>> BDC\n(X) Tj\n% EMC\nQ\n"
    path = build(tmp_path, trap)
    assert wm.diagnose_watermarks(path).block_count == 0


def test_unmarked_artifact_block_is_reported_as_clue(tmp_path: Path) -> None:
    path = build(tmp_path, b"\nq\n/Artifact << /Type /Pagination >> BDC\n(X) Tj\nEMC\nQ\n")
    scan = wm.diagnose_watermarks(path)
    assert scan.block_count == 0
    assert scan.clues, "an unmarked artifact block must not be silently ignored"
    assert "Artifact" in scan.clues[0].clue
    assert scan.presence == wm.PRESENCE_SUSPECTED
    with pytest.raises(wm.WatermarkUnknownError) as error:
        wm.remove_marked_watermarks(path, tmp_path / "out.pdf")
    assert "疑似结构" in str(error.value)


def test_watermark_dictionary_without_marked_block_is_a_clue(tmp_path: Path) -> None:
    path = build(tmp_path, b"\nq\n/Watermark (TODO remove me)\nQ\n")
    scan = wm.diagnose_watermarks(path)
    assert scan.block_count == 0
    assert scan.clues
    assert "Watermark" in scan.clues[0].clue


def test_body_marked_content_alone_is_only_a_clue_not_a_removal(
    tmp_path: Path,
) -> None:
    path = build(tmp_path, b"\nq\n/Span <<>> BDC\n(X) Tj\nEMC\nQ\n")
    scan = wm.diagnose_watermarks(path)
    assert scan.block_count == 0
    assert scan.clues
    with pytest.raises(wm.WatermarkUnknownError):
        wm.remove_marked_watermarks(path, tmp_path / "out.pdf")


# --- audit trail -----------------------------------------------------------


def test_report_records_what_was_matched_in_this_file(tmp_path: Path) -> None:
    path = build(tmp_path, _wm_block(text=b"CONFIDENTIAL"))
    report = wm.remove_marked_watermarks(path, tmp_path / "clean.pdf")
    assert report.matched_samples
    sample = report.matched_samples[0]
    assert sample["page"] == 1
    assert sample["scope"] == wm.SCOPE_PAGE
    assert "Subtype/Watermark" in sample["preview"].replace(" ", "")
    assert sample["bytes"] > 0
    payload = report.to_dict()
    assert payload["matched_samples"][0]["preview"].startswith("/Artifact")


def test_scan_is_fresh_per_call_and_per_file(tmp_path: Path) -> None:
    first = build(tmp_path, _wm_block(), pages=2)
    second_doc = fitz.open()
    try:
        _page_with_ops(second_doc, b"")
        second = tmp_path / "no-wm.pdf"
        second_doc.save(second)
    finally:
        second_doc.close()
    assert sum(hit.blocks for hit in wm.scan_marked_watermarks(first)) == 2
    assert wm.scan_marked_watermarks(second) == []
    assert wm.scan_marked_watermarks(second) == []
    assert sum(hit.blocks for hit in wm.scan_marked_watermarks(first)) == 2
