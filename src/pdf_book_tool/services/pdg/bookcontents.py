"""包内 ``BookContents.dat``（超星目录）解析。

实测结构（真实样本逐字节核出来的）：

.. code-block:: text

    "SSCNTS\\x01" + 若干 0 + u32(解压后长度) + zlib 流
    解压出来是 GBK 文本，一行一条：

        第一章  传染性海绵状脑病概说|00|1|0|6|
        传染性海绵状脑病简史|0001|1|0|6|

字段是 ``标题 | 层级编码 | 印刷页码 | ? | ? |``；层级编码每 2 个字符代表一层
（``00`` = 第 1 级，``0001`` = 第 2 级）。

**这些页码是书上印的页码，不是 PDF 页码。** 要写书签必须先知道「正文第一页在
PDF 里的位置」，所以这里只解析和换算，绝不猜偏移。
"""

from __future__ import annotations

import struct
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from pdf_book_tool.domain.toc import TocCandidate

CONTENTS_STEMS = ("bookcontents",)
MAGIC = b"SSCNTS\x01"
MAX_LEVEL = 6


class ContentsFormatError(ValueError):
    """Raised when a ``BookContents.dat`` cannot be understood at all."""


@dataclass(frozen=True)
class ContentsEntry:
    """One directory line: a title, its nesting level and the printed page."""

    title: str
    level: int
    printed_page: int
    code: str = ""


def find_book_contents(entries: Mapping[str, bytes]) -> bytes | None:
    """Return the raw bytes of the archive's directory file, if it has one."""

    for name in sorted(entries):
        if Path(name).stem.lower() in CONTENTS_STEMS:
            return entries[name]
    return None


def parse_book_contents(data: bytes) -> tuple[ContentsEntry, ...]:
    """Parse a directory file; unknown shapes raise :class:`ContentsFormatError`."""

    if not data:
        raise ContentsFormatError("目录文件为空")
    text = _contents_text(data)
    entries = tuple(_parse_lines(text))
    if not entries:
        raise ContentsFormatError("目录文件里没有可识别的条目")
    return entries


def _contents_text(data: bytes) -> str:
    if data.startswith(MAGIC):
        declared = struct.unpack_from("<I", data, 0x14)[0] if len(data) >= 0x18 else 0
        raw = _inflate(data)
        if declared and declared != len(raw):
            # 长度字段对不上说明不是这个格式；但要如实报告而不是悄悄用。
            raise ContentsFormatError(
                f"目录文件的长度字段（{declared}）与解压结果（{len(raw)}）不一致"
            )
    else:
        raw = data
    for encoding in ("gbk", "utf-8-sig", "utf-8", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("gbk", errors="replace")


def _inflate(data: bytes) -> bytes:
    """Find the zlib stream inside the header and inflate it."""

    limit = min(len(data), 512)
    for offset in range(8, limit):
        if data[offset] == 0x78 and data[offset + 1] in (0x01, 0x5E, 0x9C, 0xDA):
            try:
                return zlib.decompressobj().decompress(data[offset:])
            except zlib.error:
                continue
    raise ContentsFormatError("目录文件里没有找到 zlib 数据流")


def _parse_lines(text: str) -> list[ContentsEntry]:
    entries: list[ContentsEntry] = []
    for line in text.splitlines():
        line = line.strip("\r\n \t\u3000")
        if not line or line.startswith("#"):
            continue
        fields = line.split("|")
        if len(fields) < 3:
            continue
        title = fields[0].strip()
        code = fields[1].strip()
        page_text = fields[2].strip()
        if not title or not page_text.isdigit():
            continue
        page = int(page_text)
        if page <= 0:
            continue
        entries.append(
            ContentsEntry(
                title=title,
                level=level_from_code(code),
                printed_page=page,
                code=code,
            )
        )
    return entries


def level_from_code(code: str) -> int:
    """Derive the nesting level from the 2-characters-per-level code."""

    if not code:
        return 1
    return max(1, min(MAX_LEVEL, len(code) // 2))


def pdf_page(entry: ContentsEntry, first_body_page: int) -> int:
    """Map a printed page number onto a PDF page number.

    ``first_body_page`` is the PDF page where the printed page 1 of the body
    lives — the number the OCR workbench labels 「正文首页」.
    """

    return entry.printed_page + first_body_page - 1


def to_text(entries: tuple[ContentsEntry, ...], *, first_body_page: int | None = None) -> str:
    """Render entries in the workbench's text-mode format (标题 + 页码).

    With *first_body_page* the page column holds PDF page numbers, which is what
    text mode expects; without it the printed page numbers are written out
    verbatim so they can still be pasted after the offset is known.
    """

    lines: list[str] = []
    for entry in entries:
        page = entry.printed_page if first_body_page is None else pdf_page(entry, first_body_page)
        lines.append("\t" * (entry.level - 1) + f"{entry.title}\t{page}")
    return "\n".join(lines) + "\n"


def to_candidates(
    entries: tuple[ContentsEntry, ...], *, first_body_page: int, page_count: int
) -> tuple[TocCandidate, ...]:
    """Turn entries into reviewable candidates, dropping impossible targets.

    Everything out of range is dropped instead of clamped: a bookmark pointing at
    the wrong page is worse than a missing one.
    """

    candidates: list[TocCandidate] = []
    for entry in entries:
        page = pdf_page(entry, first_body_page)
        if 1 <= page <= page_count:
            candidates.append(
                TocCandidate(
                    title=entry.title,
                    level=entry.level,
                    page=page,
                    confidence=None,
                    source="pdg-contents",
                )
            )
    return tuple(candidates)
