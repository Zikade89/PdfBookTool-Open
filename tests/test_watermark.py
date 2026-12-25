"""Tests for the in-app structure-based stream-filter watermark removal."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pymupdf as fitz
import pytest

from pdf_book_tool.services import watermark as wm

BODY = "BODY TEXT 123"


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_plain_pdf(path: Path, *, pages: int = 1) -> Path:
    doc = fitz.open()
    try:
        for _ in range(pages):
            page = doc.new_page()
            page.insert_text((72, 100), BODY, fontname="helv", fontsize=14)
        doc.save(path)
    finally:
        doc.close()
    return path


def _watermark_ops(text: str = "WATERMARK") -> bytes:
    return (
        b"\nq\n/Artifact <</Subtype/Watermark/Type/Pagination>> BDC\n"
        b"BT /helv 48 Tf 0.85 g 1 0 0 1 72 500 Tm (" + text.encode() + b") Tj ET\n"
        b"EMC\nQ\n"
    )


def make_marked_pdf(
    path: Path, *, pages: int = 1, blocks_per_page: int = 1
) -> Path:
    doc = fitz.open()
    try:
        for _ in range(pages):
            page = doc.new_page()
            page.insert_font(fontname="helv")
            page.insert_text((72, 100), BODY, fontname="helv", fontsize=14)
            xref = page.get_contents()[0]
            data = doc.xref_stream(xref)
            doc.update_stream(xref, data + _watermark_ops() * blocks_per_page)
        doc.save(path)
    finally:
        doc.close()
    return path


def make_form_watermark_pdf(path: Path, marked: Path) -> Path:
    """Page whose only content is a Form XObject holding the marked block."""

    source = fitz.open(marked)
    output = fitz.open()
    try:
        page = output.new_page()
        page.show_pdf_page(page.rect, source, 0)
        output.save(path)
    finally:
        output.close()
        source.close()
    return path


# --- structural scan -------------------------------------------------------


def test_scan_finds_marked_block_in_page_stream(tmp_path: Path) -> None:
    marked = make_marked_pdf(tmp_path / "marked.pdf")
    hits = wm.scan_marked_watermarks(marked)
    assert len(hits) == 1
    hit = hits[0]
    assert (hit.page, hit.scope, hit.blocks) == (1, wm.SCOPE_PAGE, 1)
    assert hit.xref > 0


def test_scan_reports_every_block_and_page(tmp_path: Path) -> None:
    marked = make_marked_pdf(tmp_path / "marked.pdf", pages=3, blocks_per_page=2)
    hits = wm.scan_marked_watermarks(marked)
    assert sum(hit.blocks for hit in hits) == 6
    assert sorted({hit.page for hit in hits}) == [1, 2, 3]


def test_plain_pdf_scan_is_unknown_not_clean(tmp_path: Path) -> None:
    plain = make_plain_pdf(tmp_path / "plain.pdf")
    assert wm.scan_marked_watermarks(plain) == []
    assert wm.watermark_presence_status(0) == wm.PRESENCE_UNKNOWN
    assert wm.watermark_presence_status(1) == wm.PRESENCE_DETECTED


def test_marked_block_inside_form_xobject_is_found_only_when_asked(
    tmp_path: Path,
) -> None:
    marked = make_marked_pdf(tmp_path / "marked.pdf")
    nested = make_form_watermark_pdf(tmp_path / "nested.pdf", marked)
    assert wm.scan_marked_watermarks(nested) == []
    hits = wm.scan_marked_watermarks(nested, include_forms=True)
    assert sum(hit.blocks for hit in hits) == 1
    assert hits[0].scope == wm.SCOPE_FORM


# --- removal ---------------------------------------------------------------


def test_removal_strips_blocks_and_keeps_body_and_geometry(tmp_path: Path) -> None:
    marked = make_marked_pdf(tmp_path / "marked.pdf")
    output = tmp_path / "clean.pdf"
    report = wm.remove_marked_watermarks(marked, output)

    assert report.marked_blocks_before == 1
    assert report.marked_blocks_after == 0
    assert report.pages == 1
    assert report.presence_before == wm.PRESENCE_DETECTED
    assert report.removed is True
    assert report.marked_pages_before == [1]
    assert report.source_sha256_unchanged is True
    assert report.rendered_pixels_changed and report.rendered_pixels_changed > 0

    # watermark gone, body text and page count intact
    doc = fitz.open(output)
    try:
        assert doc.page_count == 1
        assert BODY in doc[0].get_text()
        assert "WATERMARK" not in doc[0].get_text()
        xref = doc[0].get_contents()[0]
        stream = doc.xref_stream(xref)
        assert b"/Subtype /Watermark" not in stream
        assert b"/Subtype/Watermark" not in stream
        assert b"TJ" in stream  # body drawing ops survive
    finally:
        doc.close()
    assert wm.scan_marked_watermarks(output) == []


def test_removal_never_modifies_source_even_when_rerun(tmp_path: Path) -> None:
    marked = make_marked_pdf(tmp_path / "marked.pdf")
    before_hash = _hash(marked)
    wm.remove_marked_watermarks(marked, tmp_path / "a.pdf")
    wm.remove_marked_watermarks(marked, tmp_path / "b.pdf")
    assert _hash(marked) == before_hash
    assert len(wm.scan_marked_watermarks(marked)) == 1
    assert wm.scan_marked_watermarks(tmp_path / "a.pdf") == []
    assert wm.scan_marked_watermarks(tmp_path / "b.pdf") == []


def test_removal_refuses_zero_hits_as_unknown(tmp_path: Path) -> None:
    plain = make_plain_pdf(tmp_path / "plain.pdf")
    output = tmp_path / "out.pdf"
    with pytest.raises(wm.WatermarkUnknownError):
        wm.remove_marked_watermarks(plain, output)
    assert not output.exists()


def test_removal_requires_distinct_paths(tmp_path: Path) -> None:
    marked = make_marked_pdf(tmp_path / "marked.pdf")
    with pytest.raises(ValueError):
        wm.remove_marked_watermarks(marked, marked)


def test_removal_handles_forms_and_creates_parent_directories(tmp_path: Path) -> None:
    marked = make_marked_pdf(tmp_path / "marked.pdf")
    nested = make_form_watermark_pdf(tmp_path / "nested.pdf", marked)
    output = tmp_path / "deep" / "dir" / "clean.pdf"
    report = wm.remove_marked_watermarks(nested, output, include_forms=True)
    assert output.exists()
    assert report.marked_blocks_before == 1
    assert report.marked_blocks_after == 0
    assert report.include_form_xobjects is True
    assert wm.scan_marked_watermarks(output, include_forms=True) == []


def test_report_is_json_serialisable_and_written(tmp_path: Path) -> None:
    marked = make_marked_pdf(tmp_path / "marked.pdf")
    output = tmp_path / "clean.pdf"
    report_path = tmp_path / "reports" / "watermark-report.json"
    report = wm.remove_marked_watermarks(marked, output, report_path=report_path)
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["backend"] == "in-house-stream-filter"
    assert payload["marked_watermark_blocks_before"] == 1
    assert payload["marked_watermark_blocks_after"] == 0
    assert payload["rendered_pixels_changed"] == report.rendered_pixels_changed
    assert "移除标记水印块 1 → 0" in report.summary()
    assert json.dumps(payload, ensure_ascii=False)


def test_progress_callback_receives_phases(tmp_path: Path) -> None:
    marked = make_marked_pdf(tmp_path / "marked.pdf")
    notes: list[tuple[str, int, int]] = []
    wm.remove_marked_watermarks(
        marked,
        tmp_path / "clean.pdf",
        progress=lambda message, done, total: notes.append((message, done, total)),
    )
    messages = [note[0] for note in notes]
    assert any("扫描" in message for message in messages)
    assert any("移除" in message for message in messages)
    assert notes[-1][1:] == (100, 100)


def test_rendered_pixel_difference_detects_change_and_identity(tmp_path: Path) -> None:
    marked = make_marked_pdf(tmp_path / "marked.pdf")
    clean = tmp_path / "clean.pdf"
    wm.remove_marked_watermarks(marked, clean)
    assert wm.rendered_pixel_difference(marked, marked) == 0
    assert wm.rendered_pixel_difference(marked, clean) > 0
    assert wm.rendered_pixel_difference(marked, clean, page=99) is not None


def test_strip_marked_watermarks_reports_removed_streams(tmp_path: Path) -> None:
    marked = make_marked_pdf(tmp_path / "marked.pdf", pages=2, blocks_per_page=3)
    doc = fitz.open(marked)
    try:
        removed, total = wm.strip_marked_watermarks(doc)
        assert total == 6
        assert len(removed) == 2
        assert {item["page"] for item in removed} == {1, 2}
        assert all(item["removed_blocks"] == 3 for item in removed)
        assert wm.strip_marked_watermarks(doc) == ([], 0)
    finally:
        doc.close()
