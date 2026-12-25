"""Assemble 1-bit CCITT G4 TIFFs into a PDF with the built-in assembler.

The assembler wraps each monochrome page
image into a PDF, copying the G4 bitstream verbatim (that is why those PDFs stay
small — the data is never re-encoded).  We do the same in-process.

Polarity note: a TIFF written with ``compression="group4"`` by Pillow carries
``PhotometricInterpretation = 0`` (WhiteIsZero), i.e. 0 bits are white.  PDF's
``/BlackIs1 true`` means "1 bits are black", which is the same convention — the
pixel-level round-trip test in tests/test_bw_pdf.py pins this down empirically so a
future refactor cannot silently invert the pages.
"""
from __future__ import annotations

import io
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from PIL import Image

import fitz

Image.MAX_IMAGE_PIXELS = None

_TIFF_COMPRESSION = 259
_TIFF_PHOTOMETRIC = 262
_TIFF_IMAGE_WIDTH = 256
_TIFF_IMAGE_LENGTH = 257
_TIFF_STRIP_OFFSETS = 273
_TIFF_STRIP_BYTE_COUNTS = 279
_TIFF_ROWS_PER_STRIP = 278
_TIFF_X_RESOLUTION = 282
_TIFF_Y_RESOLUTION = 283

_GROUP4 = 4
_WHITE_IS_ZERO = 0


def single_strip_options(height: int) -> dict[int, int]:
    """Encoder options that keep a G4 TIFF in exactly one strip.

    Every TIFF strip is an independent G4 bitstream, byte-aligned at its end, so
    concatenating strips desynchronises the decoder (a 4-strip page decoded as one
    stream turns to noise from the first strip boundary on).  Asking Pillow for a
    single strip is cheaper and safer than re-encoding later.
    """

    return {_TIFF_ROWS_PER_STRIP: int(height)}


@dataclass(frozen=True)
class G4Image:
    """One monochrome page image ready to be embedded in a PDF."""

    width: int
    height: int
    data: bytes
    black_is_1: bool
    page_size: tuple[float, float]

    @property
    def pixel_count(self) -> int:
        return self.width * self.height


def _as_tiff_bytes(source: Path | bytes) -> bytes:
    return source if isinstance(source, bytes) else Path(source).read_bytes()


def read_g4_tiff(source: Path | bytes, *, fallback_dpi: int = 300) -> G4Image:
    """Read a monochrome TIFF and return its G4 bitstream plus page geometry.

    A TIFF that is not already G4-compressed is re-encoded to G4 in memory, so
    callers may pass any 1-bit page image.
    """
    raw = _as_tiff_bytes(source)
    with Image.open(io.BytesIO(raw)) as image:
        compression = image.tag_v2.get(_TIFF_COMPRESSION, _GROUP4)
        if compression == _GROUP4 and image.mode == "1" and _strip_count(image) == 1:
            data = _strip_bytes(image, raw)
            photometric = image.tag_v2.get(_TIFF_PHOTOMETRIC, _WHITE_IS_ZERO)
            width, height = image.size
            dpi = _dpi(image, fallback_dpi)
            return G4Image(
                width=width,
                height=height,
                data=data,
                # Pillow's G4 encoder inverts the samples (T.6 requires the first run to be
                # white, while PIL's 0-bit means black), so a Photometric=0 file must be read
                # back with /BlackIs1 false.  Verified by the pixel round-trip test.
                black_is_1=photometric != _WHITE_IS_ZERO,
                page_size=(width / dpi[0] * 72.0, height / dpi[1] * 72.0),
            )
        # Not a single-strip G4 file (or not G4 at all): decode and re-encode it as one
        # strip, because strips cannot be concatenated into a PDF image stream.
        binary = image.convert("1", dither=Image.Dither.NONE)
        buffer = io.BytesIO()
        source_dpi = _dpi(image, fallback_dpi)
        # Keep the resolution: dropping it would make the page size (and the reader's
        # rendering) collapse to 72 dpi, i.e. a page thousands of points wide.
        binary.save(
            buffer,
            format="TIFF",
            compression="group4",
            dpi=source_dpi,
            tiffinfo=single_strip_options(binary.height),
        )
    return read_g4_tiff(buffer.getvalue(), fallback_dpi=fallback_dpi)


def _strip_count(image: Image.Image) -> int:
    offsets = image.tag_v2.get(_TIFF_STRIP_OFFSETS, 0)
    return 1 if isinstance(offsets, int) else len(offsets)


def _strip_bytes(image: Image.Image, raw: bytes) -> bytes:
    offsets = image.tag_v2.get(_TIFF_STRIP_OFFSETS, 0)
    counts = image.tag_v2.get(_TIFF_STRIP_BYTE_COUNTS, 0)
    offset_list = [offsets] if isinstance(offsets, int) else list(offsets)
    count_list = [counts] if isinstance(counts, int) else list(counts)
    if not offset_list or not count_list:
        raise ValueError("TIFF has no strip data")
    chunks = [raw[offset: offset + count] for offset, count in zip(offset_list, count_list)]
    return b"".join(chunks)


def _dpi(image: Image.Image, fallback: int) -> tuple[float, float]:
    def plausible(value: object) -> float | None:
        try:
            number = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
        # A TIFF written without a resolution tag reports 1 (or 0), which would make the
        # page size nonsense; treat anything below 10 dpi as absent.
        return number if number >= 10 else None

    dpi = image.info.get("dpi")
    if dpi:
        try:
            x, y = plausible(dpi[0]), plausible(dpi[1])
        except (TypeError, IndexError):
            x = y = None
        if x and y:
            return x, y
    x = plausible(image.tag_v2.get(_TIFF_X_RESOLUTION))
    y = plausible(image.tag_v2.get(_TIFF_Y_RESOLUTION))
    if x and y:
        return x, y
    return float(fallback), float(fallback)


def assemble_pdf(sources: Sequence[Path], output: Path) -> Path:
    """Write *sources* (monochrome TIFFs, in page order) into one PDF.

    Every page gets its **own** image resource name (``/Im1``, ``/Im2``, ...), so no
    two pages share a byte-identical content stream.  That matters because Acrobat's
    OCR (Text Recognition / Paper Capture) rewrites a page's content stream in place:
    when many pages point at one shared stream object it keeps the first page and
    loses the rest (measured on a 258-page book — 243 pages came back with no
    ``/Contents`` at all, i.e. blank white pages).  PyMuPDF's ``garbage=4`` merges
    identical streams, so this in-house writer must not emit identical ones — the
    same reason the reference assembler numbers each page's image ``/Im1``, ``/Im2``, ... .
    """
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    images = [read_g4_tiff(Path(source)) for source in sources]
    if not images:
        raise ValueError("没有可写入的页图像")

    pages = len(images)
    stream = io.BytesIO()
    offsets: dict[int, int] = {}

    def write(payload: bytes) -> None:
        stream.write(payload)

    def begin(number: int) -> None:
        offsets[number] = stream.tell()
        write(f"{number} 0 obj\n".encode())

    def end() -> None:
        write(b"endobj\n")

    write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")

    begin(1)
    write(b"<< /Type /Catalog /Pages 2 0 R >>\n")
    end()

    kids = " ".join(f"{3 + 3 * index} 0 R" for index in range(pages))
    begin(2)
    write(f"<< /Type /Pages /Count {pages} /Kids [{kids}] >>\n".encode())
    end()

    for index, image in enumerate(images):
        page_number = 3 + 3 * index
        content_number = 4 + 3 * index
        image_number = 5 + 3 * index
        width_pt, height_pt = image.page_size
        # One resource name per page: keeps every content stream byte-unique, so a
        # saver with stream deduplication (garbage=4) cannot merge them into a single
        # object shared by hundreds of pages.  See the docstring.
        name = f"Im{index + 1}"

        content = f"q {width_pt:.4f} 0 0 {height_pt:.4f} 0 0 cm /{name} Do Q".encode()

        begin(page_number)
        write(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width_pt:.4f} {height_pt:.4f}] "
            f"/Resources << /XObject << /{name} {image_number} 0 R >> >> "
            f"/Contents {content_number} 0 R >>\n".encode()
        )
        end()

        begin(content_number)
        write(f"<< /Length {len(content)} >>\nstream\n".encode())
        write(content)
        write(b"\nendstream\n")
        end()

        begin(image_number)
        write(
            f"<< /Type /XObject /Subtype /Image /Width {image.width} /Height {image.height} "
            f"/ColorSpace /DeviceGray /BitsPerComponent 1 /Filter /CCITTFaxDecode "
            f"/DecodeParms << /K -1 /Columns {image.width} /Rows {image.height} "
            f"/BlackIs1 {'true' if image.black_is_1 else 'false'} >> "
            f"/Length {len(image.data)} >>\nstream\n".encode()
        )
        write(image.data)
        write(b"\nendstream\n")
        end()

    xref_offset = stream.tell()
    size = pages * 3 + 3
    write(f"xref\n0 {size}\n".encode())
    write(b"0000000000 65535 f \n")
    for number in range(1, size):
        write(f"{offsets.get(number, 0):010d} 00000 n \n".encode())
    write(f"trailer\n<< /Size {size} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode())

    output.write_bytes(stream.getvalue())
    return output


def shared_page_contents(document: fitz.Document) -> dict[int, list[int]]:
    """Content-stream objects used by more than one page, as ``{xref: [pages]}``.

    A non-empty result means the file is unsafe for Acrobat's OCR: Paper Capture
    rewrites each page's content stream, keeps only the first page that used a shared
    object, and turns the others into blank pages.
    """

    usage: dict[int, list[int]] = {}
    for index in range(document.page_count):
        for xref in document[index].get_contents():
            usage.setdefault(xref, []).append(index + 1)
    return {xref: pages for xref, pages in usage.items() if len(pages) > 1}


def ensure_unique_page_contents(path: Path) -> int:
    """Give every page its own content stream; return how many pages were changed.

    Our own assembler never shares streams, but a source PDF (or a save with stream
    deduplication) can, and such a file loses almost every page when Acrobat OCRs it.
    Only the shared pages are copied, and each copy gets a unique comment so a later
    ``garbage=4`` save cannot merge them again.
    """

    path = Path(path)
    document = fitz.open(path)
    temporary = path.with_suffix(path.suffix + ".contents.tmp")
    try:
        shared = shared_page_contents(document)
        if not shared:
            return 0
        changed = 0
        for xref, pages in shared.items():
            data = document.xref_stream(xref)
            for page_number in pages[1:]:
                new_xref = document.get_new_xref()
                document.update_object(new_xref, "<< >>")
                document.update_stream(new_xref, data + f"\n% page {page_number}\n".encode())
                document[page_number - 1].set_contents(new_xref)
                changed += 1
        if temporary.exists():
            temporary.unlink()
        document.save(temporary, garbage=4, deflate=True)
    finally:
        document.close()
    temporary.replace(path)

    with fitz.open(path) as check:
        remaining = shared_page_contents(check)
    if remaining:
        raise RuntimeError(
            "内容流拆分失败：仍有 "
            + ", ".join(f"{len(pages)} 页共用对象 {xref}" for xref, pages in remaining.items())
        )
    return changed
