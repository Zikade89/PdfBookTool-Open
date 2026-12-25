"""超星 PDG 页面：类型探测、页序规则与页尺寸归一。

一个 PDG 压缩包里通常混着好几类页面（实测样本的常态）：

* 真身是 JPEG/PNG/TIFF 的「大图版」页面，只是扩展名叫 ``.pdg``；
* ``HH`` 开头的 PDG 容器：部分 ``J`` 页内是可直接提取的 JPEG，其他变体可能需要解码器；
* T3 分层页 ``000040.000`` / ``000040.001``，一般还配一张拼好的 ``000040.png``；
* 超星返回的错误页（HTML）与 0 字节空页。

页序按压缩包页面类型和编号排序：

``cov001``(封面) → ``bok``(书名页) → ``leg``(版权页) → ``fow``(前言) → ``att``
→ ``!``(目录页) → 正文数字页 → ``cov002``(封底，永远最后)。

按文件名 ASCII 排序会把 ``!00001`` 排到最前面，那是错的。
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

DEFAULT_DPI = 300
POINTS_PER_INCH = 72.0

PAGE_SUFFIXES = frozenset(
    {".pdg", ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".gif", ".webp"}
)
#: 非页面文件：目录/元数据/接口文件等，转换时只当资料读，不当作页。
SIDECAR_SUFFIXES = frozenset({".dat", ".txt", ".xml", ".itf", ".ini", ".json", ".db"})

#: 附属页前缀的排序组（数字越小越靠前）。
_FRONT_GROUPS = {"bok": 20, "leg": 30, "fow": 40, "att": 50}
_COVER_FRONT = 10
_COVER_BACK = 90
_CONTENTS = 60
_BODY = 70
_OTHER_FRONT = 80


class PageKind(StrEnum):
    """页面真实类型，以及两类「不能直接嵌入」的情况。"""

    JPEG = "jpeg"
    PNG = "png"
    TIFF = "tiff"
    BMP = "bmp"
    GIF = "gif"
    WEBP = "webp"
    PDG_ENCRYPTED = "pdg-encrypted"
    PDG_UNKNOWN = "pdg-unknown"
    BROKEN = "broken"

    @property
    def decodable(self) -> bool:
        """True when this page can be put into a PDF without an external tool."""

        return self in _DECODABLE


_DECODABLE = frozenset(
    {
        PageKind.JPEG,
        PageKind.PNG,
        PageKind.TIFF,
        PageKind.BMP,
        PageKind.GIF,
        PageKind.WEBP,
    }
)
#: 可以直接塞进 PDF 的流；其余先交给 Pillow 转成 JPEG。
_DIRECT = frozenset({PageKind.JPEG, PageKind.PNG})

KIND_LABELS = {
    PageKind.JPEG: "JPEG",
    PageKind.PNG: "PNG",
    PageKind.TIFF: "TIFF",
    PageKind.BMP: "BMP",
    PageKind.GIF: "GIF",
    PageKind.WEBP: "WebP",
    PageKind.PDG_ENCRYPTED: "加密 PDG",
    PageKind.PDG_UNKNOWN: "未知格式",
    PageKind.BROKEN: "坏页",
}


@dataclass(frozen=True)
class PdgHeader:
    """PDG 的 ``HH`` 容器头字段；容器本身不代表图像已加密。"""

    type_char: str
    subtype: int
    width: int
    height: int
    bits_per_pixel: int
    data_offset: int
    data_size: int
    signature: bytes

    def spans(self, file_size: int) -> bool:
        """True when the declared data range fits inside the file."""

        return 0 < self.data_offset <= file_size and self.data_offset + self.data_size <= file_size


def sniff(data: bytes) -> PageKind:
    """猜一个页面文件的真实类型（只看文件头，不看扩展名）。"""

    if not data:
        return PageKind.BROKEN
    if data.startswith(b"\xff\xd8\xff"):
        return PageKind.JPEG
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return PageKind.PNG
    if data.startswith((b"II*\x00", b"MM\x00*")):
        return PageKind.TIFF
    if data.startswith(b"BM"):
        return PageKind.BMP
    if data.startswith((b"GIF87a", b"GIF89a")):
        return PageKind.GIF
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return PageKind.WEBP
    lowered = data[:64].lstrip().lower()
    if lowered.startswith((b"<!doctype", b"<html", b"<?xml")):
        # 超星在缺页/坏页时会塞回一个错误页面，别把它当成图像。
        return PageKind.BROKEN
    if data.startswith(b"HH"):
        return PageKind.PDG_ENCRYPTED
    return PageKind.PDG_UNKNOWN


def parse_pdg_header(data: bytes) -> PdgHeader | None:
    """解析 ``HH`` 头；字段越界就返回 ``None``（宁可报告，也不瞎猜）。"""

    if len(data) < 0x40 or not data.startswith(b"HH"):
        return None
    try:
        width, height = struct.unpack_from("<HH", data, 0x10)
        (bits_per_pixel,) = struct.unpack_from("<I", data, 0x14)
        (data_offset,) = struct.unpack_from("<I", data, 0x18)
        (data_size,) = struct.unpack_from("<I", data, 0x1C)
    except struct.error:
        return None
    if not (0 < width < 1_000_000 and 0 < height < 1_000_000):
        return None
    type_byte = data[0x0E]
    type_char = chr(type_byte) if 0x20 <= type_byte < 0x7F else f"0x{type_byte:02X}"
    return PdgHeader(
        type_char=type_char,
        subtype=data[0x0F],
        width=width,
        height=height,
        bits_per_pixel=bits_per_pixel if 0 < bits_per_pixel <= 32 else 0,
        data_offset=data_offset,
        data_size=data_size,
        signature=bytes(data[0x40:0x50]),
    )


def is_page_file(name: str) -> bool:
    """True when *name* looks like a book page rather than a sidecar file."""

    suffix = Path(name).suffix.lower()
    if suffix in SIDECAR_SUFFIXES:
        return False
    if suffix in PAGE_SUFFIXES:
        return True
    # T3 分层页用 ``000040.000`` / ``.001`` 这种数字扩展名。
    return len(suffix) == 4 and suffix[1:].isdigit()


def page_sort_key(name: str) -> tuple[int, int, str]:
    """Sort key implementing the verified 超星 page order."""

    stem = Path(name).stem
    letters = "".join(ch for ch in stem if ch.isalpha()).lower()
    digits = "".join(ch for ch in stem if ch.isdigit())
    number = int(digits) if digits else -1

    if stem.startswith("!"):
        group = _CONTENTS
    elif letters == "cov" and number == 1:
        group = _COVER_FRONT
    elif letters == "cov" and number == 2:
        group = _COVER_BACK
    elif letters in _FRONT_GROUPS:
        group = _FRONT_GROUPS[letters]
    elif not letters and number >= 0:
        group = _BODY
    else:
        group = _OTHER_FRONT
    return (group, number, stem)


@dataclass(frozen=True)
class PageGroup:
    """同一逻辑页的所有文件（T3 分层页会给出多个）。"""

    stem: str
    names: tuple[str, ...]

    @property
    def name(self) -> str:
        """The file that should be used for this page."""

        return self.names[0]

    @property
    def layered(self) -> bool:
        return len(self.names) > 1


def group_pages(names: list[str] | tuple[str, ...]) -> tuple[PageGroup, ...]:
    """Group layer files of one logical page and return them in reading order.

    A layer set (``000040.000`` / ``.001`` / ``.002``) and its flattened
    sibling (``000040.png``) share the same stem, so a plain ``dict`` keyed by
    stem already collects them; the flattened image is preferred because it is
    what the reader shows.
    """

    grouped: dict[str, list[str]] = {}
    for name in names:
        stem = Path(name).stem
        grouped.setdefault(stem, []).append(name)

    result: list[PageGroup] = []
    for stem, members in grouped.items():
        suffix_of = {member: Path(member).suffix.lower() for member in members}
        real = [member for member in members if suffix_of[member] in PAGE_SUFFIXES]
        if real:
            preferred = sorted(real, key=_real_suffix_rank)
        else:  # 只有分层文件：取第一层，其余层信息留待外部工具处理
            preferred = sorted(members, key=lambda item: suffix_of[item])
        ordered = preferred + [m for m in sorted(members) if m not in preferred]
        result.append(PageGroup(stem=stem, names=tuple(ordered)))
    result.sort(key=lambda group: page_sort_key(group.name))
    return tuple(result)


def _real_suffix_rank(name: str) -> int:
    """Rank real image suffixes so the flattened composite wins."""

    order = {".png": 0, ".jpg": 1, ".jpeg": 1, ".webp": 2, ".tif": 3, ".tiff": 4, ".bmp": 5, ".gif": 6}
    return order.get(Path(name).suffix.lower(), 9)


def page_box(
    width_px: int, height_px: int, *, dpi: int = DEFAULT_DPI, target_width_pt: float | None = None
) -> tuple[float, float]:
    """Return the PDF page size in points for one page image.

    The scanned pixel size divided by the assumed DPI is the physical size; a
    unified *target_width_pt* keeps every page the same width (as the source archive
    does), with the page's own aspect ratio preserved.
    Using the raw pixel count as points instead produces absurd pages such as
    1680×2556 pt.
    """

    if width_px <= 0 or height_px <= 0:
        raise ValueError("页面尺寸必须为正")
    scale = POINTS_PER_INCH / max(1, int(dpi))
    width = width_px * scale
    height = height_px * scale
    if target_width_pt and width > 0:
        ratio = target_width_pt / width
        width *= ratio
        height *= ratio
    return (width, height)
