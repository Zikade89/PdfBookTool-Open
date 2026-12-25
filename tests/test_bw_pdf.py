"""Round-trip tests for the in-house PDF assembler.

The polarity assertion is the important one: Pillow's G4 encoder inverts the
samples relative to T.6's "first run is white" convention, and getting
``/BlackIs1`` wrong inverts every page.  These tests read the assembled PDF back
and compare pixels, so a future refactor cannot ship an inverted book.
"""

from __future__ import annotations

from pathlib import Path

import fitz
from PIL import Image, ImageChops

from pdf_book_tool.services.bw_export import export_monochrome_tiffs
from pdf_book_tool.services.bw_pdf import (
    assemble_pdf,
    ensure_unique_page_contents,
    read_g4_tiff,
    shared_page_contents,
)


def _pattern(path: Path, *, size: tuple[int, int] = (600, 400), offset: int = 0) -> Path:
    """A 1-bit test page: border, diagonal, and a few blocks."""
    image = Image.new("1", size, 255)
    pixels = image.load()
    for x in range(size[0]):
        for y in range(size[1]):
            inside = 20 + offset < x < size[0] - 20 - offset or 20 + offset < y < size[1] - 20 - offset
            diagonal = abs((x - y) % 80) < 6
            block = 100 + offset < x < 220 + offset and 120 < y < 260
            if (inside and (x < 30 + offset or x > size[0] - 30 - offset or y < 30 + offset or y > size[1] - 30 - offset)) or diagonal or block:
                pixels[x, y] = 0
    image.save(path, format="TIFF", compression="group4", dpi=(300, 300))
    return path


def _render(pdf: Path, index: int, dpi: int = 300) -> Image.Image:
    with fitz.open(pdf) as document:
        page = document[index]
        pixmap = page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY, alpha=False)
        return Image.frombytes("L", (pixmap.width, pixmap.height), pixmap.samples).point(
            lambda value: 0 if value <= 128 else 255, "L"
        ).convert("1", dither=Image.Dither.NONE)


def test_assemble_preserves_pixels(tmp_path: Path) -> None:
    source = _pattern(tmp_path / "page1.tif")
    pdf = assemble_pdf([source], tmp_path / "out.pdf")

    with Image.open(source) as original:
        expected = original.convert("1")
    rendered = _render(pdf, 0)
    assert rendered.size == expected.size
    assert ImageChops.difference(rendered, expected).getbbox() is None  # 0 differing pixels


def test_pages_keep_their_order_and_geometry(tmp_path: Path) -> None:
    first = _pattern(tmp_path / "a.tif", offset=0)
    second = _pattern(tmp_path / "b.tif", offset=40)
    pdf = assemble_pdf([first, second], tmp_path / "out.pdf")

    with fitz.open(pdf) as document:
        assert document.page_count == 2
        # 600 px at 300 dpi = 144 pt
        assert document[0].rect.width == 144.0
        assert document[1].rect.height == 96.0
    with Image.open(first) as page_one, Image.open(second) as page_two:
        assert ImageChops.difference(_render(pdf, 0), page_one.convert("1")).getbbox() is None
        assert ImageChops.difference(_render(pdf, 1), page_two.convert("1")).getbbox() is None


def test_g4_stream_is_copied_not_re_encoded(tmp_path: Path) -> None:
    source = _pattern(tmp_path / "page.tif")
    pdf = assemble_pdf([source], tmp_path / "out.pdf")

    # The bitstream must appear verbatim (that is what keeps these PDFs small), and the
    # added bytes must be page plumbing only.
    assert read_g4_tiff(source).data in pdf.read_bytes()
    assert pdf.stat().st_size - source.stat().st_size < 1500


def test_non_g4_input_is_normalised(tmp_path: Path) -> None:
    plain = tmp_path / "lzw.tif"
    image = Image.new("1", (200, 150), 255)
    for x in range(10, 190):
        for y in range(10, 40):
            image.putpixel((x, y), 0)
    image.save(plain, format="TIFF", compression="tiff_lzw")

    image_info = read_g4_tiff(plain)
    assert image_info.width == 200 and image_info.height == 150
    pdf = assemble_pdf([plain], tmp_path / "out.pdf")
    with Image.open(plain) as original:
        assert ImageChops.difference(_render(pdf, 0), original.convert("1")).getbbox() is None


def _similarity(a: Image.Image, b: Image.Image) -> float:
    """Fraction of identical pixels (PIL only, no numpy dependency)."""
    assert a.size == b.size
    differing = sum(ImageChops.difference(a, b).histogram()[1:])
    return 1.0 - differing / (a.width * a.height)


def _drawn_page(width: int = 1167, height: int = 1653) -> Image.Image:
    """A larger 1-bit page image with fine detail (drawn, so the test stays fast)."""
    from PIL import ImageDraw

    image = Image.new("1", (width, height), 255)
    draw = ImageDraw.Draw(image)
    draw.rectangle([30, 30, width - 30, height - 30], outline=0, width=4)
    for y in range(80, height - 60, 23):
        draw.line([(60, y), (width - 60, y)], fill=0, width=2)
    draw.rectangle([100, 400, width - 120, 700], fill=0)
    draw.ellipse([200, 900, width - 200, 1200], outline=0, width=3)
    return image


def _strip_count(path: Path) -> int:
    """Number of TIFF strips (Pillow returns an int for one strip, a tuple for many)."""
    with Image.open(path) as image:
        offsets = image.tag_v2[273]
    return 1 if isinstance(offsets, int) else len(offsets)


def test_exported_tiffs_have_a_single_strip(tmp_path: Path) -> None:
    """Strips are independent G4 bitstreams, so each page must be one strip."""
    document = fitz.open()
    page = document.new_page(width=420, height=595)
    page.insert_text((50, 90), "Single strip", fontsize=24)
    source = tmp_path / "source.pdf"
    document.save(source)
    document.close()

    rendered = export_monochrome_tiffs(source, tmp_path / "images", dpi=200)
    assert _strip_count(rendered[0].path) == 1


def test_multi_strip_input_is_normalised(tmp_path: Path) -> None:
    """A file whose strips Pillow split must still round-trip instead of turning to noise."""
    plain = tmp_path / "multi_strip.tif"
    _drawn_page().save(plain, format="TIFF", compression="group4", dpi=(200, 200))
    assert _strip_count(plain) > 1  # the premise: several strips

    pdf = assemble_pdf([plain], tmp_path / "out.pdf")
    with Image.open(plain) as original:
        similarity = _similarity(_render(pdf, 0, dpi=200), original.convert("1"))
    assert similarity > 0.999


def test_exported_then_assembled_pages_are_identical(tmp_path: Path) -> None:
    """End-to-end: our renderer's TIFFs must survive our assembler unchanged.

    The stored G4 stream is copied verbatim; a re-render can still shift sub-pixel
    edges when the page box is not a whole number of points, so this compares with a
    tight tolerance - and proves there is no inversion.
    """
    document = fitz.open()
    page = document.new_page(width=420, height=595)
    page.insert_text((50, 90), "Round trip", fontsize=24)
    for line in range(20):
        page.draw_line(fitz.Point(50, 120 + line * 20), fitz.Point(370, 120 + line * 20), width=1)
    source = tmp_path / "source.pdf"
    document.save(source)
    document.close()

    rendered = export_monochrome_tiffs(source, tmp_path / "images", dpi=200)
    pdf = assemble_pdf([item.path for item in rendered], tmp_path / "out.pdf")
    with Image.open(rendered[0].path) as original:
        similarity = _similarity(_render(pdf, 0, dpi=200), original.convert("1"))
    assert similarity > 0.99  # an inverted or desynchronised page would score near 0
    assert similarity > 0.999


def test_every_page_keeps_its_own_content_stream(tmp_path: Path) -> None:
    """No two pages may share a /Contents object.

    Acrobat's OCR rewrites each page's content stream and keeps only the first page
    that used a shared object: a book whose 256 pages pointed at one stream came back
    with 243 blank pages.  ``garbage=4`` merges byte-identical streams, so the writer
    must give every page its own image resource name.
    """
    pages = [_pattern(tmp_path / f"p{index}.tif", offset=17 * index) for index in range(3)]
    pdf = assemble_pdf(pages, tmp_path / "out.pdf")

    with fitz.open(pdf) as document:
        assert shared_page_contents(document) == {}
        second_page = document.xref_object(document[1].xref)
        assert "/Im2" in second_page  # per-page resource name, not one shared /Im0

    # Still unique after the same kind of save the pipeline performs.
    with fitz.open(pdf) as document:
        document.save(tmp_path / "saved.pdf", garbage=4, deflate=True)
    with fitz.open(tmp_path / "saved.pdf") as document:
        assert shared_page_contents(document) == {}


def test_new_and_saved_pages_stay_unique(tmp_path: Path) -> None:
    """A re-save with deduplication must not re-merge the streams it just split."""
    pages = [_pattern(tmp_path / f"p{index}.tif", offset=9 * index) for index in range(4)]
    pdf = assemble_pdf(pages, tmp_path / "out.pdf")
    with fitz.open(pdf) as document:
        document.save(tmp_path / "twice.pdf", garbage=4, deflate=True)
    with fitz.open(tmp_path / "twice.pdf") as document:
        document.save(tmp_path / "thrice.pdf", garbage=4, deflate=True)
    with fitz.open(tmp_path / "thrice.pdf") as document:
        assert shared_page_contents(document) == {}


def test_shared_content_streams_are_split(tmp_path: Path) -> None:
    """The guard repairs a file whose pages already share one content stream."""
    pages = [_pattern(tmp_path / f"p{index}.tif", offset=13 * index) for index in range(3)]
    pdf = assemble_pdf(pages, tmp_path / "out.pdf")

    shared_file = tmp_path / "shared.pdf"
    with fitz.open(pdf) as document:
        first = document[0].get_contents()[0]
        for index in range(1, document.page_count):
            document[index].set_contents(first)
        document.save(shared_file, garbage=4, deflate=True)

    with fitz.open(shared_file) as document:
        assert shared_page_contents(document)  # the premise: all pages share one stream
        before = [document[index].get_text() for index in range(document.page_count)]

    changed = ensure_unique_page_contents(shared_file)
    assert changed == 2  # one page keeps the original stream, two get their own copy

    with fitz.open(shared_file) as document:
        assert document.page_count == 3
        assert shared_page_contents(document) == {}
        assert [document[index].get_text() for index in range(document.page_count)] == before

    # A later deduplicating save must not merge the copies again.
    with fitz.open(shared_file) as document:
        document.save(tmp_path / "again.pdf", garbage=4, deflate=True)
    with fitz.open(tmp_path / "again.pdf") as document:
        assert shared_page_contents(document) == {}


def test_unique_guard_is_a_no_op_for_clean_files(tmp_path: Path) -> None:
    pages = [_pattern(tmp_path / f"p{index}.tif", offset=5 * index) for index in range(2)]
    pdf = assemble_pdf(pages, tmp_path / "out.pdf")
    before = pdf.read_bytes()
    assert ensure_unique_page_contents(pdf) == 0
    assert pdf.read_bytes() == before
