"""Regression tests for oversized scans and bloated lossless colour plates."""

from __future__ import annotations

import io
import random
import zlib
from pathlib import Path

import fitz
import pytest
from PIL import Image

from pdf_book_tool.services.bw_export import monochrome
from pdf_book_tool.services.bw_pdf import shared_page_contents
from pdf_book_tool.services.bw_pipeline import optimize_monochrome
from pdf_book_tool.services.color_pages import measure_color_ratio
from pdf_book_tool.services.color_slim import (
    capped_sample_matrix, find_bloated_flate_rgb_xrefs,
    normalize_oversize_page_scale, rescale_oversized_pages, slim_flate_rgb_images,
)
from pdf_book_tool.services.pdf_inspector import inspect_pdf
from pdf_book_tool.tools.replace_bw_pages import is_color_page


BIG_WIDTH, BIG_HEIGHT = 2623.5, 3721.5


@pytest.fixture(scope="module")
def large_png() -> bytes:
    # High entropy makes a genuinely large Flate stream; JPEG remains far smaller.
    image = Image.frombytes("RGB", (1450, 1250), random.Random(11).randbytes(1450 * 1250 * 3))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _image_page(document: fitz.Document, png: bytes, *, rotation: int = 0, large: bool = True) -> fitz.Page:
    width, height = (BIG_WIDTH, BIG_HEIGHT) if large else (419.5, 595.5)
    page = document.new_page(width=width, height=height)
    page.insert_image(page.rect, stream=png)
    xref = page.get_images(full=True)[0][0]
    document.update_stream(xref, zlib.compress(document.xref_stream(xref)), compress=False)
    document.xref_set_key(xref, "Filter", "/FlateDecode")
    document.xref_set_key(xref, "ColorSpace", "/DeviceRGB")
    page.set_rotation(rotation)
    return page


def _gray_page(document: fitz.Document) -> None:
    page = document.new_page(width=BIG_WIDTH, height=BIG_HEIGHT)
    page.insert_text((300, 500), "BLACK TEXT", fontsize=180, color=(0, 0, 0))


def test_slim_updates_xref_without_duplicate_image_or_rotation(large_png: bytes, tmp_path: Path) -> None:
    with fitz.open() as document:
        page = _image_page(document, large_png, rotation=270)
        xref = page.get_images(full=True)[0][0]
        assert document.xref_get_key(xref, "Filter") == ("name", "/FlateDecode")
        assert len(document.xref_stream_raw(xref)) > 5 * 1024 * 1024
        summary = slim_flate_rgb_images(document)
        assert summary.compressed_images == 1
        assert summary.saved_bytes > 3 * 1024 * 1024
        assert document.xref_get_key(xref, "Filter") == ("name", "/DCTDecode")
        assert len(page.get_images(full=True)) == 1
        assert page.rotation == 270
        assert slim_flate_rgb_images(document).compressed_images == 0
        path = tmp_path / "slim.pdf"
        document.save(path, garbage=3, deflate=True)
    assert path.stat().st_size < len(large_png) / 2
    with fitz.open(path) as reopened:
        assert len(reopened[0].get_images(full=True)) == 1
        assert reopened[0].rotation == 270


def test_small_flate_and_existing_jpeg_unchanged(large_png: bytes) -> None:
    small = Image.new("RGB", (20, 20), (220, 20, 10))
    buffer = io.BytesIO()
    small.save(buffer, format="PNG")
    with fitz.open() as document:
        page = _image_page(document, buffer.getvalue(), large=False)
        xref = page.get_images(full=True)[0][0]
        assert find_bloated_flate_rgb_xrefs(document) == []
        assert slim_flate_rgb_images(document).compressed_images == 0
        assert document.xref_get_key(xref, "Filter") == ("name", "/FlateDecode")
        jpeg = io.BytesIO()
        small.save(jpeg, format="JPEG")
        other = document.new_page(width=420, height=595)
        other.insert_image(other.rect, stream=jpeg.getvalue())
        assert slim_flate_rgb_images(document, min_bytes=0).compressed_images == 0
        assert document.xref_get_key(other.get_images(full=True)[0][0], "Filter") == ("name", "/DCTDecode")


def test_monochrome_caps_oversized_render_and_preserves_a5() -> None:
    with fitz.open() as document:
        huge = document.new_page(width=BIG_WIDTH, height=BIG_HEIGHT)
        huge.insert_text((200, 500), "INK", fontsize=160)
        image, _ = monochrome(huge, dpi=300)
        assert image.size == pytest.approx((1748, 2481), abs=3)
        ordinary = document.new_page(width=419.5, height=595.5)
        image, _ = monochrome(ordinary, dpi=300)
        assert image.size == pytest.approx((1748, 2481), abs=3)
        assert capped_sample_matrix(ordinary).a == 1
        assert capped_sample_matrix(document[0]).a < 1
        assert normalize_oversize_page_scale(BIG_WIDTH, BIG_HEIGHT) < 0.2


@pytest.mark.parametrize("rotation", [180, 270])
def test_rescale_retains_rotation_image_count_and_render(large_png: bytes, rotation: int) -> None:
    with fitz.open() as document:
        page = _image_page(document, large_png, rotation=rotation)
        factor = normalize_oversize_page_scale(page.rect.width, page.rect.height)
        before = page.get_pixmap(matrix=fitz.Matrix(factor, factor), alpha=False)
        assert rescale_oversized_pages(document) == 1
        page = document[0]
        after = page.get_pixmap(matrix=fitz.Matrix(1, 1), alpha=False)
        assert page.rotation == rotation
        assert max(page.rect.width, page.rect.height) < 1200
        assert len(page.get_images(full=True)) == 1
        assert len(page.get_contents()) == 1
        assert (after.width, after.height) == pytest.approx((before.width, before.height), abs=1)
        # The same corners must survive scaling and PDF page rotation.
        for x, y in ((0.15, 0.15), (0.8, 0.2), (0.2, 0.8), (0.8, 0.8)):
            bx, by = int(x * before.width), int(y * before.height)
            ax, ay = int(x * after.width), int(y * after.height)
            assert all(abs(a - b) < 15 for a, b in zip(before.pixel(bx, by), after.pixel(ax, ay)))


def test_inspector_reports_oversized_and_bloated(large_png: bytes, tmp_path: Path) -> None:
    path = tmp_path / "source.pdf"
    with fitz.open() as document:
        page = _image_page(document, large_png)
        raw_size = len(document.xref_stream_raw(page.get_images(full=True)[0][0]))
        document.new_page(width=420, height=595)
        document.save(path)
    result = inspect_pdf(path)
    assert result.oversized_pages == (1,)
    assert result.bloated_flate_rgb_bytes == raw_size
    assert result.color_pages == (1,)


def test_color_sampling_is_capped_and_consistent() -> None:
    with fitz.open() as document:
        page = document.new_page(width=BIG_WIDTH, height=BIG_HEIGHT)
        page.draw_rect(fitz.Rect(200, 200, 2000, 3000), fill=(1, 0, 0))
        ratio = measure_color_ratio(page)
        detected, script_ratio = is_color_page(page, 72, 18, 0.001, 30, 245)
        assert detected and ratio == pytest.approx(script_ratio)
        assert ratio > 0.9


def test_pipeline_normalizes_pages_and_keeps_toc(large_png: bytes, tmp_path: Path) -> None:
    source = tmp_path / "source.pdf"
    with fitz.open() as document:
        _image_page(document, large_png, rotation=180)
        _gray_page(document)
        _gray_page(document)
        document.set_toc([[1, "彩页", 1], [1, "正文", 2]])
        document.save(source)
    output = tmp_path / "out.pdf"
    result = optimize_monochrome(source, output, work_directory=tmp_path / "work", dpi=72)
    assert result.page_count == 3 and result.toc_count == 2
    with fitz.open(output) as document:
        assert document.page_count == 3
        assert [item[1] for item in document.get_toc()] == ["彩页", "正文"]
        assert all(max(page.rect.width, page.rect.height) < 1200 for page in document)
        assert document[0].rotation == 180
        assert document.xref_get_key(document[0].get_images(full=True)[0][0], "Filter") == ("name", "/DCTDecode")
        assert all(len(page.get_images(full=True)) == 1 for page in document)
        assert shared_page_contents(document) == {}
        for page in (document[1], document[2]):
            pixmap = page.get_pixmap(matrix=fitz.Matrix(0.25, 0.25), colorspace=fitz.csGRAY)
            values = pixmap.samples
            assert sum(values) / len(values) > 240
            assert min(values) < 100
