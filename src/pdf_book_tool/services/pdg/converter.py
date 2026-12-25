"""PDG 压缩包 → PDF 的内置引擎（跨平台，不依赖任何外部程序）。

覆盖：

* 明文「大图版」页面（真身是 JPEG/PNG/TIFF/BMP/GIF/WebP，只是叫 ``.pdg``）；
* ``HH`` 头的 ``J`` 型页面中，经校验可直接取出的 JPEG 图像；
* T3 分层页：优先用已拼好的合成图（``000040.png``），只有分层文件时取第一层并标注；
* 页序按超星规则、页宽统一、每页保留自己的长宽比；
* 元数据取 ``bookinfo.dat``，目录取 ``BookContents.dat``。

解不了的页面（其余 ``HH`` PDG、坏页）**不会被伪装成转换成功**：它们逐页进
报告，并安全跳过受加密保护的页面。
"""

from __future__ import annotations

import io
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

import fitz
from PIL import Image

from pdf_book_tool.domain.toc import TocCandidate
from pdf_book_tool.services.bw_pdf import ensure_unique_page_contents
from pdf_book_tool.services.file_transaction import available_path
from pdf_book_tool.services.pdg.archive import ArchiveContents, is_pdf_member, list_members, read_entries
from pdf_book_tool.services.pdg.bookcontents import (
    ContentsEntry,
    ContentsFormatError,
    find_book_contents,
    parse_book_contents,
    to_candidates,
    to_text,
)
from pdf_book_tool.services.pdg.bookinfo import BookInfo, read_book_info
from pdf_book_tool.services.pdg.pages import (
    DEFAULT_DPI,
    KIND_LABELS,
    PageGroup,
    PageKind,
    group_pages,
    is_page_file,
    page_box,
    page_sort_key,
    parse_pdg_header,
    sniff,
)
from pdf_book_tool.services.progress import StageProgress

#: 这些页面只取第一层（外部工具才懂怎么拼层）。
LAYER_NOTE = "分层页：内置引擎取第一层"


class ConversionError(RuntimeError):
    """Raised when a source yields no usable pages at all."""


@dataclass(frozen=True)
class PageInfo:
    """One page that made it into the PDF."""

    number: int
    name: str
    kind: PageKind
    width_px: int
    height_px: int
    layered: bool = False
    source: str = "archive"


@dataclass(frozen=True)
class SkippedPage:
    """One page that could not be converted, with the reason."""

    number: int
    name: str
    kind: PageKind
    reason: str


@dataclass(frozen=True)
class ConversionReport:
    """Everything the caller needs to report honestly about one conversion."""

    source: Path
    output: Path
    pages: tuple[PageInfo, ...]
    skipped: tuple[SkippedPage, ...]
    book_info: BookInfo
    contents: tuple[ContentsEntry, ...]
    first_body_page: int | None
    sidecars: tuple[Path, ...]
    password: bytes | None = None

    @property
    def page_count(self) -> int:
        return len(self.pages)

    @property
    def needs_decoder(self) -> tuple[SkippedPage, ...]:
        """Pages protected by encryption or an unsupported format."""

        return tuple(page for page in self.skipped if page.kind is not PageKind.BROKEN)

    @property
    def candidates(self) -> tuple[TocCandidate, ...]:
        """Directory entries mapped onto PDF pages, for review in the workbench."""

        if self.first_body_page is None or not self.contents:
            return ()
        return to_candidates(
            self.contents, first_body_page=self.first_body_page, page_count=self.page_count
        )

    def summary(self) -> str:
        """One-line Chinese summary for the status bar."""

        parts = [f"{self.output.name}（{self.page_count} 页）"]
        if self.skipped:
            protected = len(self.needs_decoder)
            if protected:
                parts.append(f"含 {protected} 页受加密保护的页面已跳过")
            broken = len(self.skipped) - protected
            if broken:
                parts.append(f"另有 {broken} 页无法读取")
        if self.contents:
            parts.append(f"包内目录 {len(self.contents)} 条")
        return "，".join(parts)


@dataclass(frozen=True)
class _Rendered:
    group: PageGroup
    data: bytes
    suffix: str
    width_px: int
    height_px: int
    kind: PageKind
    source: str = "archive"


def convert(
    source: Path,
    output_dir: Path,
    *,
    dpi: int = DEFAULT_DPI,
    password_file: Path | None = None,
    extra_passwords: Iterable[bytes] = (),
    target_width_pt: float | None = None,
    progress: Callable[[StageProgress], None] | None = None,
    temp_directory: Path | None = None,
) -> ConversionReport:
    """Convert one zip/folder of PDG pages into a PDF.

    ``progress`` receives :class:`StageProgress` updates; the render step is the
    only countable one, exactly like the built-in monochrome engine.
    """

    source = Path(source)
    output_dir = Path(output_dir)
    member_names = list_members(source)
    page_names = [name for name in member_names if is_page_file(name)]
    if not page_names:
        if any(is_pdf_member(name) for name in member_names):
            raise ConversionError(
                f"{source.name} 里有现成 PDF；它将直接加入任务列表，不需要 PDG 转换"
            )
        raise ConversionError(f"{source.name} 里没有找到页面文件（.pdg / 图片）")
    contents, archive, info = _collect(
        source, password_file=password_file, extra_passwords=extra_passwords, progress=progress, temp_directory=temp_directory
    )

    names = [name for name in archive.files if is_page_file(name)]
    groups = group_pages(names)

    slots: list[_Rendered | None] = [None] * len(groups)
    skipped: list[SkippedPage] = []
    total = len(groups)
    for index, group in enumerate(groups, start=1):
        if progress is not None:
            progress(StageProgress("读取页面", index, total))
        try:
            page = _render(group, archive)
        except _SkipPage as skip:
            skipped.append(SkippedPage(index, skip.name, skip.kind, skip.reason))
            continue
        slots[index - 1] = page
    # Protected pages remain in the skipped-page report.
    rendered = [page for page in slots if page is not None]
    if not rendered:
        raise ConversionError(
            "没有一页能转换成 PDF："
            + _summarize_skips(skipped)
            + "（受加密保护的页面已跳过）"
        )

    target_width = target_width_pt or max(page.width_px for page in rendered) / max(1, dpi) * 72.0
    output_dir.mkdir(parents=True, exist_ok=True)
    output = available_path(output_dir / f"{info.output_stem(source.stem)}.pdf")
    pages = _assemble(rendered, output, info, dpi=dpi, target_width_pt=target_width, progress=progress)
    first_body_page = _first_body_page(pages)
    sidecars = _write_sidecars(output, info, contents, first_body_page)

    return ConversionReport(
        source=source,
        output=output,
        pages=pages,
        skipped=tuple(skipped),
        book_info=info,
        contents=contents,
        first_body_page=first_body_page,
        sidecars=sidecars,
        password=archive.password,
    )


# --------------------------------------------------------------------------- #
# 内部实现
# --------------------------------------------------------------------------- #


class _SkipPage(Exception):
    """Internal control flow: this page cannot be converted."""

    def __init__(self, name: str, kind: PageKind, reason: str) -> None:
        super().__init__(reason)
        self.name = name
        self.kind = kind
        self.reason = reason


def _collect(
    source: Path,
    *,
    password_file: Path | None,
    extra_passwords: Iterable[bytes],
    progress: Callable[[StageProgress], None] | None,
    temp_directory: Path | None = None,
) -> tuple[tuple[ContentsEntry, ...], ArchiveContents, BookInfo]:
    if progress is not None:
        progress(StageProgress("读取压缩包", 0, 0))
    archive = read_entries(
        source, password_file=password_file, extra_passwords=extra_passwords, temp_directory=temp_directory
    )
    info = read_book_info(archive.files)
    raw_contents = find_book_contents(archive.files)
    contents: tuple[ContentsEntry, ...] = ()
    if raw_contents is not None:
        try:
            contents = parse_book_contents(raw_contents)
        except ContentsFormatError:
            # 目录读不懂不该毁掉转换本身：书签交给目录工作台去做。
            contents = ()
    return contents, archive, info


def _render(group: PageGroup, archive: ArchiveContents) -> _Rendered:
    name = group.name
    data = archive.files[name]
    kind = sniff(data)
    if kind is PageKind.PDG_ENCRYPTED:
        unwrapped = _unwrap_jpeg_pdg(data)
        if unwrapped is not None:
            data = unwrapped
            kind = PageKind.JPEG
    if kind is PageKind.BROKEN:
        raise _SkipPage(name, kind, "坏页（超星错误页或空文件）")
    if not kind.decodable:
        header = parse_pdg_header(data) if kind is PageKind.PDG_ENCRYPTED else None
        detail = ""
        if header is not None:
            detail = f"，{header.width}×{header.height}，类型 {header.type_char}"
        raise _SkipPage(name, kind, f"加密 PDG（HH 头{detail}），内置引擎解不了")

    # 像素尺寸一律用 Pillow 量：MuPDF 打开 JPEG/PNG 时按内嵌 DPI 给出「点」尺寸，
    # 有的图带 DPI 信息、有的不带，混用会把页面尺寸算错（实测吃过这个亏）。
    with Image.open(io.BytesIO(data)) as image:
        width_px, height_px = image.size
        if kind in (PageKind.JPEG, PageKind.PNG):
            suffix = ".jpg" if kind is PageKind.JPEG else ".png"
            return _Rendered(group, data, suffix, width_px, height_px, kind)
        if image.mode in ("1", "L", "P"):
            buffer = io.BytesIO()
            image.save(buffer, format="PNG", optimize=True)
            return _Rendered(group, buffer.getvalue(), ".png", width_px, height_px, kind)
        buffer = io.BytesIO()
        image.convert("RGB").save(buffer, format="JPEG", quality=92)
    return _Rendered(group, buffer.getvalue(), ".jpg", width_px, height_px, kind)


def _unwrap_jpeg_pdg(data: bytes) -> bytes | None:
    """Return a verified JPEG from an HH/J wrapper, leaving other PDG untouched.

    In real HH/J pages the declared data span begins with a complete JPEG. The
    wrapper is not itself a JPEG, so changing its extension cannot decode it.
    """

    header = parse_pdg_header(data)
    if header is None or header.type_char != "J" or not header.spans(len(data)):
        return None
    payload = data[header.data_offset : header.data_offset + header.data_size]
    if sniff(payload) is not PageKind.JPEG:
        return None
    try:
        with Image.open(io.BytesIO(payload)) as image:
            if image.format != "JPEG" or image.size != (header.width, header.height):
                return None
            image.load()
    except (OSError, ValueError):
        return None
    return payload


def _assemble(
    rendered: list[_Rendered],
    output: Path,
    info: BookInfo,
    *,
    dpi: int,
    target_width_pt: float,
    progress: Callable[[StageProgress], None] | None,
) -> tuple[PageInfo, ...]:
    document = fitz.open()
    pages: list[PageInfo] = []
    try:
        for index, page in enumerate(rendered, start=1):
            if progress is not None:
                progress(StageProgress("组装 PDF", index, len(rendered)))
            width, height = page_box(
                page.width_px, page.height_px, dpi=dpi, target_width_pt=target_width_pt
            )
            sheet = document.new_page(width=width, height=height)
            sheet.insert_image(sheet.rect, stream=page.data)
            pages.append(
                PageInfo(
                    number=index,
                    name=page.group.name,
                    kind=page.kind,
                    width_px=page.width_px,
                    height_px=page.height_px,
                    layered=page.group.layered,
                    source=page.source,
                )
            )
        metadata = {"producer": "PDF 扫描书整理器（内置 PDG 引擎）"}
        if info.title:
            metadata["title"] = info.title
        if info.author:
            metadata["author"] = info.author
        if info.ssid:
            metadata["subject"] = f"超星 SS 号 {info.ssid}"
        if info.publisher:
            metadata["keywords"] = info.publisher
        document.set_metadata(metadata)
        document.save(output, deflate=True)
    finally:
        document.close()
    # 内容流被多页共用会在 Acrobat「识别文本」后整本变白（0.1.31 的老教训）。
    ensure_unique_page_contents(output)
    return tuple(pages)


def _first_body_page(pages: tuple[PageInfo, ...]) -> int | None:
    """Return the PDF page where the numbered body starts (1-based).

    BookContents page numbers are printed page numbers, so the mapping needs this
    anchor.  In 超星 archives the body is the numeric file-name run after the
    front matter (``cov``/``bok``/``leg``/``fow``/``!``), which is exactly what
    :func:`page_sort_key` already encodes.
    """

    for page in pages:
        if _group_of(page.name) == _BODY_GROUP:
            return page.number
    return None


_BODY_GROUP = 70


def _group_of(name: str) -> int:
    return page_sort_key(name)[0]


def _write_sidecars(
    output: Path,
    info: BookInfo,
    contents: tuple[ContentsEntry, ...],
    first_body_page: int | None,
) -> tuple[Path, ...]:
    """Write the metadata/contents text next to the PDF.

    The directory text is deliberately the workbench's text-mode format so it can
    be pasted straight into 「文本模式」 after the user sets 正文首页.
    """

    written: list[Path] = []
    if info.has_metadata:
        target = output.with_name(f"{output.stem}.bookinfo.txt")
        target.write_text(info.describe(), encoding="utf-8", newline="\n")
        written.append(target)
    if contents:
        header = ["# 包内目录（BookContents.dat）"]
        if first_body_page is None:
            header.append("# 页码一列是书上印的页码，需要在目录工作台里设定「正文首页」后再用")
        else:
            header.append(f"# 已按「正文首页 = PDF 第 {first_body_page} 页」换算成 PDF 页码")
        header.append("# 可直接粘进目录工作台的「文本模式」逐行校对")
        body = to_text(contents, first_body_page=first_body_page)
        target = output.with_name(f"{output.stem}.目录.txt")
        target.write_text("\n".join(header) + "\n" + body, encoding="utf-8", newline="\n")
        written.append(target)
    return tuple(written)


def _summarize_skips(skipped: list[SkippedPage]) -> str:
    if not skipped:
        return "所有页面都无法识别"
    kinds = {KIND_LABELS.get(page.kind, page.kind.value) for page in skipped}
    return f"跳过了 {len(skipped)} 页（{'、'.join(sorted(kinds))}）"


def describe_skipped(skipped: Iterable[SkippedPage], *, limit: int = 12) -> str:
    """Render skipped pages for a message box (bounded so it stays readable)."""

    items = list(skipped)
    lines = [f"第 {page.number} 页 {page.name}：{page.reason}" for page in items[:limit]]
    if len(items) > limit:
        lines.append(f"……另有 {len(items) - limit} 页")
    return "\n".join(lines)


def read_pages_metadata(source: Path) -> Mapping[str, PageKind]:
    """Small helper for diagnostics: ``{name: kind}`` without building a PDF."""

    archive = read_entries(source)
    return {name: sniff(data) for name, data in archive.files.items() if is_page_file(name)}
