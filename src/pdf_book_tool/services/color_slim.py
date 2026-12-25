"""Shrink bloated colour XObjects and normalize anomalous page geometry."""

from __future__ import annotations

import io
from dataclasses import dataclass

import fitz
from PIL import Image

Image.MAX_IMAGE_PIXELS = None

DEFAULT_OVERSIZE_PT = 1200.0
DEFAULT_TARGET_SHORT_PT = 419.5
DEFAULT_FLATE_RGB_MIN_BYTES = 5 * 1024 * 1024
DEFAULT_JPEG_QUALITY = 88


@dataclass(frozen=True)
class SlimColorSummary:
    compressed_images: int
    bytes_before: int
    bytes_after: int

    @property
    def saved_bytes(self) -> int:
        return self.bytes_before - self.bytes_after


def normalize_oversize_page_scale(
    width_pt: float, height_pt: float, *,
    oversize_pt: float = DEFAULT_OVERSIZE_PT,
    target_short_pt: float = DEFAULT_TARGET_SHORT_PT,
) -> float:
    if max(width_pt, height_pt) > oversize_pt and min(width_pt, height_pt) > 0:
        return target_short_pt / min(width_pt, height_pt)
    return 1.0


def find_bloated_flate_rgb_xrefs(
    document: fitz.Document, *, min_bytes: int = DEFAULT_FLATE_RGB_MIN_BYTES,
) -> list[int]:
    found: set[int] = set()
    for page in document:
        for image in page.get_images(full=True):
            xref, _, _, _, bpc, colorspace = image[:6]
            if xref in found or bpc != 8 or colorspace != "DeviceRGB":
                continue
            if document.xref_get_key(xref, "Filter") != ("name", "/FlateDecode"):
                continue
            if len(document.xref_stream_raw(xref)) >= min_bytes:
                found.add(xref)
    return sorted(found)


def slim_flate_rgb_images(
    document: fitz.Document, *, min_bytes: int = DEFAULT_FLATE_RGB_MIN_BYTES,
    jpeg_quality: int = DEFAULT_JPEG_QUALITY,
) -> SlimColorSummary:
    count = before = after = 0
    for xref in find_bloated_flate_rgb_xrefs(document, min_bytes=min_bytes):
        raw_size = len(document.xref_stream_raw(xref))
        pixmap = fitz.Pixmap(document, xref)
        if pixmap.n != 3:
            pixmap = fitz.Pixmap(fitz.csRGB, pixmap)
        image = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
        buffer = io.BytesIO()
        image.save(buffer, "JPEG", quality=jpeg_quality, optimize=True)
        jpeg = buffer.getvalue()
        if len(jpeg) >= raw_size:
            continue
        width = document.xref_get_key(xref, "Width")
        height = document.xref_get_key(xref, "Height")
        document.update_stream(xref, jpeg, compress=False)
        document.xref_set_key(xref, "Filter", "/DCTDecode")
        document.xref_set_key(xref, "ColorSpace", "/DeviceRGB")
        document.xref_set_key(xref, "BitsPerComponent", "8")
        document.xref_set_key(xref, "DecodeParms", "null")
        document.xref_set_key(xref, "Width", width[1])
        document.xref_set_key(xref, "Height", height[1])
        count += 1
        before += raw_size
        after += len(jpeg)
    return SlimColorSummary(count, before, after)


def rescale_oversized_pages(
    document: fitz.Document, *, oversize_pt: float = DEFAULT_OVERSIZE_PT,
    target_short_pt: float = DEFAULT_TARGET_SHORT_PT,
) -> int:
    count = 0
    for page in document:
        scale = normalize_oversize_page_scale(
            page.rect.width, page.rect.height,
            oversize_pt=oversize_pt, target_short_pt=target_short_pt,
        )
        if scale >= 1.0:
            continue
        # Give this page its own content stream, even when the source shared one.
        original = b"\n".join(document.xref_stream(xref) for xref in page.get_contents())
        content_xref = document.get_new_xref()
        document.update_object(content_xref, "<< >>")
        wrapper = f"q {scale:.12f} 0 0 {scale:.12f} 0 0 cm\n".encode()
        document.update_stream(content_xref, wrapper + original + b"\nQ\n", compress=True)
        media = page.mediabox
        crop = page.cropbox
        document.xref_set_key(page.xref, "Contents", f"{content_xref} 0 R")
        page.set_mediabox(fitz.Rect(*(coordinate * scale for coordinate in media)))
        if crop != media:
            page.set_cropbox(fitz.Rect(*(coordinate * scale for coordinate in crop)))
        count += 1
    return count


def capped_sample_matrix(
    page: fitz.Page, *, render_dpi: int = 72, max_edge_px: int = 1000,
) -> fitz.Matrix:
    scale = render_dpi / 72.0
    longest = max(page.rect.width, page.rect.height)
    if longest * scale > max_edge_px:
        scale = max_edge_px / longest
    return fitz.Matrix(scale, scale)
