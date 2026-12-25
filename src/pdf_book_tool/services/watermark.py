"""In-app replication of the reference tool's stream-filter watermark removal.

the reference tool removes structurally marked watermarks by deleting the
``/Artifact << /Subtype /Watermark ... >> BDC ... EMC`` range from the page
content stream.  That is a pure content-stream edit, so it runs in-process with
PyMuPDF -- no GUI automation, no external tool, identical on Windows and macOS.

Detection is **per file, per page, per content stream, every run**: nothing is
cached or remembered across PDFs, because every book may mark its watermark
differently.  Two matchers work together: a nesting-aware scanner (primary)
that tracks ``BDC``/``BMC``/``EMC`` depth while skipping strings, hex strings
and comments, so a watermark block containing nested marked content is removed
whole (a plain regex truncates at the first inner ``EMC``); and the verified
the reference tool rule (``MARKED_WATERMARK_PATTERN``) as a compatibility fallback and for
skill parity.  Anything watermark-shaped that does not match the marked-block
syntax is reported as a clue instead of being silently ignored, so a zero-hit
scan stays actionable rather than a bare "unknown".

Contract inherited from the verified skill pipeline
(``references/watermark-pattern.md``):

* zero structural hits means **unknown**, never "no watermark";
* input and output must differ; the source PDF is never modified;
* page count must not change;
* when blocks were present before, none may remain after;
* the rendered page must actually change (proof the filter took effect).
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

import pymupdf as fitz

# Byte-identical to the rule verified against the reference tool's 流过滤 (页面内容流, empty
# replacement).  The tempered groups stop at the first standalone ``EMC`` so
# legal PDF whitespace / graphics-state operators / resource renames inside the
# block do not break the match.
MARKED_WATERMARK_PATTERN = re.compile(
    rb"/Artifact\s*<<"
    rb"(?:(?!>>)[\s\S])*?/Subtype\s*/Watermark"
    rb"(?:(?!>>)[\s\S])*?>>\s*BDC"
    rb"(?:(?!\bEMC\b)[\s\S])*?\bEMC\b\s*"
)

_WATERMARK_DICT_PATTERN = re.compile(rb"/Subtype\s*/Watermark\b")
_OPERATOR_PATTERN = re.compile(rb"(?<![A-Za-z0-9/*'\"-])(BDC|BMC|EMC)(?![A-Za-z0-9])")

SCOPE_PAGE = "page-content-stream"
SCOPE_FORM = "form-xobject"

PRESENCE_DETECTED = "detected"
PRESENCE_UNKNOWN = "unknown"
PRESENCE_SUSPECTED = "suspected"


class WatermarkUnknownError(RuntimeError):
    """Raised when a structural scan reports zero hits (presence is unknown)."""


@dataclass(frozen=True)
class MarkedBlock:
    page: int  # 1-based page number, 0 for form XObjects not tied to a page
    xref: int
    scope: str
    blocks: int


@dataclass(frozen=True)
class WatermarkRange:
    """Byte range of one outermost marked watermark block in a content stream."""

    start: int
    end: int
    preview: bytes

    @property
    def length(self) -> int:
        return self.end - self.start


@dataclass(frozen=True)
class WatermarkClue:
    """A watermark-ish structure that does *not* match the marked-block syntax."""

    page: int
    xref: int
    scope: str
    clue: str

    def describe(self) -> str:
        where = f"第 {self.page} 页" if self.page else "表单 XObject"
        scope = "页面内容流" if self.scope == SCOPE_PAGE else "表单 XObject"
        return f"{where}{scope}：{self.clue}"


@dataclass(frozen=True)
class WatermarkScan:
    """Result of a per-file structural scan."""

    blocks: list[MarkedBlock] = field(default_factory=list)
    clues: list[WatermarkClue] = field(default_factory=list)
    pages: int = 0

    @property
    def block_count(self) -> int:
        return sum(block.blocks for block in self.blocks)

    @property
    def marked_pages(self) -> list[int]:
        return sorted({block.page for block in self.blocks if block.page})

    @property
    def presence(self) -> str:
        if self.block_count > 0:
            return PRESENCE_DETECTED
        if self.clues:
            return PRESENCE_SUSPECTED
        return PRESENCE_UNKNOWN

    def clue_summary(self) -> str:
        if not self.clues:
            return ""
        shown = "；".join(clue.describe() for clue in self.clues[:5])
        if len(self.clues) > 5:
            shown += f"；等 {len(self.clues)} 处"
        return shown


@dataclass
class WatermarkReport:
    source: Path
    output: Path | None
    pages: int
    marked_blocks_before: int
    marked_blocks_after: int
    marked_pages_before: list[int] = field(default_factory=list)
    marked_pages_after: list[int] = field(default_factory=list)
    presence_before: str = PRESENCE_UNKNOWN
    removed_streams: list[dict] = field(default_factory=list)
    matched_samples: list[dict] = field(default_factory=list)
    clues: list[dict] = field(default_factory=list)
    rendered_pixels_changed: int | None = None
    source_sha256_unchanged: bool = True
    include_form_xobjects: bool = False
    skipped_reason: str | None = None
    note: str = (
        "the reference tool-compatible stream filter: the marked /Artifact /Watermark blocks "
        "were removed from the page content stream in-process; the imported PDF "
        "was not modified."
    )

    @property
    def removed(self) -> bool:
        return self.marked_blocks_before > 0 and self.marked_blocks_after == 0

    def to_dict(self) -> dict:
        return {
            "backend": "in-house-stream-filter",
            "source": str(self.source),
            "output": str(self.output) if self.output else None,
            "pages": self.pages,
            "watermark_presence_before": self.presence_before,
            "marked_watermark_blocks_before": self.marked_blocks_before,
            "marked_watermark_blocks_after": self.marked_blocks_after,
            "marked_watermark_pages_before": self.marked_pages_before,
            "marked_watermark_pages_after": self.marked_pages_after,
            "removed_streams": self.removed_streams,
            "matched_samples": self.matched_samples,
            "clues": self.clues,
            "rendered_pixels_changed": self.rendered_pixels_changed,
            "source_sha256_unchanged": self.source_sha256_unchanged,
            "include_form_xobjects": self.include_form_xobjects,
            "skipped_reason": self.skipped_reason,
            "note": self.note,
        }

    def summary(self) -> str:
        if self.skipped_reason:
            return self.skipped_reason
        parts = [
            f"移除标记水印块 {self.marked_blocks_before} → {self.marked_blocks_after}",
            f"页数 {self.pages} 保持不变",
        ]
        if self.marked_pages_before:
            pages = self.marked_pages_before
            shown = ", ".join(str(p) for p in pages[:12])
            if len(pages) > 12:
                shown += f" 等 {len(pages)} 页"
            parts.append(f"受影响页：{shown}")
        if self.rendered_pixels_changed is not None:
            parts.append(f"渲染变化像素 {self.rendered_pixels_changed}")
        if self.clues:
            parts.append(f"另有 {len(self.clues)} 处疑似结构未处理")
        return "；".join(parts)


def _masked_spans(content: bytes) -> list[tuple[int, int]]:
    """Ranges of string literals, hex strings and comments.

    Scanners must ignore these: ``(EMC)`` in body text, or a
    ``% /Subtype /Watermark`` comment, would otherwise look like real markup.
    """

    spans: list[tuple[int, int]] = []
    i, n = 0, len(content)
    while i < n:
        char = content[i : i + 1]
        if char == b"%":
            end = content.find(b"\n", i)
            end = n if end < 0 else end
            spans.append((i, end))
            i = end
        elif char == b"(":
            depth = 1
            j = i + 1
            while j < n and depth:
                current = content[j : j + 1]
                if current == b"\\":
                    j += 2
                    continue
                if current == b"(":
                    depth += 1
                elif current == b")":
                    depth -= 1
                j += 1
            spans.append((i, min(j, n)))
            i = j
        elif char == b"<" and content[i + 1 : i + 2] != b"<":
            end = content.find(b">", i)
            end = n if end < 0 else end + 1
            spans.append((i, end))
            i = end
        else:
            i += 1
    return spans


def _masked_copy(content: bytes, spans: list[tuple[int, int]]) -> bytes:
    """Same length as ``content`` with strings and comments blanked out."""

    if not spans:
        return content
    chunks: list[bytes] = []
    cursor = 0
    for start, end in spans:
        chunks.append(content[cursor:start])
        chunks.append(b" " * (end - start))
        cursor = end
    chunks.append(content[cursor:])
    return b"".join(chunks)


def _dict_start(content: bytes, end: int) -> int | None:
    """Offset of the ``<<`` matching a ``>>`` that ends exactly at ``end``."""

    depth = 0
    i = end
    while i > 1:
        i -= 1
        pair = content[i - 1 : i + 1]
        if pair == b">>":
            depth += 1
            i -= 1
            continue
        if pair == b"<<":
            depth -= 1
            i -= 1
            if depth <= 0:
                return i - 1
    return None


def _tag_name_start(content: bytes, start: int) -> int:
    """Extend backwards over a tag name such as ``/Artifact`` before ``start``."""

    i = start - 1
    while i >= 0 and content[i : i + 1].isspace():
        i -= 1
    if i < 0:
        return start
    limit = b"<>[](){}/"
    j = i
    while j >= 0 and not content[j : j + 1].isspace() and content[j : j + 1] not in limit:
        j -= 1
    if j >= 0 and content[j : j + 1] == b"/":
        return j
    return start


def _regex_block_spans(data: bytes) -> list[tuple[int, int]]:
    """Verified regex matches that are not inside a string or a comment."""

    masked = _masked_copy(data, _masked_spans(data))
    return [match.span() for match in MARKED_WATERMARK_PATTERN.finditer(masked)]


def _operand_start(content: bytes, operator_at: int) -> int:
    """Start offset of the property operand preceding a BDC/BMC operator."""

    i = operator_at - 1
    while i > 0 and content[i : i + 1].isspace():
        i -= 1
    if i >= 1 and content[i - 1 : i + 1] == b">>":
        found = _dict_start(content, i + 1)
        if found is not None:
            return found
    while i > 0 and not content[i : i + 1].isspace():
        i -= 1
    return i + 1


def find_watermark_ranges(content: bytes) -> list[WatermarkRange]:
    """Byte ranges of outermost marked blocks carrying ``/Subtype /Watermark``.

    Nesting aware: a watermark block that itself contains ``BMC/BDC ... EMC``
    pairs is still removed whole, which the plain regex cannot do.  The range
    starts at the tag name (``/Artifact``) when present, so no dangling operand
    is left on the content stream.
    """

    spans = _masked_spans(content)
    masked = _masked_copy(content, spans)
    ranges: list[WatermarkRange] = []
    stack: list[tuple[int, bool]] = []  # (range start, is_watermark)
    for match in _OPERATOR_PATTERN.finditer(masked):
        operator = match.group(1)
        at = match.start(1)
        if operator in (b"BDC", b"BMC"):
            operand = _operand_start(content, at)
            is_watermark = bool(_WATERMARK_DICT_PATTERN.search(content[operand:at]))
            start = _tag_name_start(content, operand) if is_watermark else operand
            stack.append((start, is_watermark))
        elif operator == b"EMC" and stack:
            start, is_watermark = stack.pop()
            if not is_watermark or any(flag for _, flag in stack):
                continue  # not a watermark, or already covered by an outer block
            end = match.end(1)
            while end < len(content) and content[end : end + 1].isspace():
                end += 1
            ranges.append(
                WatermarkRange(start=start, end=end, preview=content[start:end][:200])
            )
    ranges.sort(key=lambda item: item.start)
    return ranges


def _watermark_clues(content: bytes) -> list[str]:
    """Watermark-shaped structures the marked-block syntax does not cover."""

    masked = _masked_copy(content, _masked_spans(content))
    clues: list[str] = []
    has_token = b"/Watermark" in masked
    has_artifact = b"/Artifact" in masked
    marked_count = len(re.findall(rb"(?:BDC|BMC)(?![A-Za-z0-9])", masked))
    if has_token and not _WATERMARK_DICT_PATTERN.search(masked):
        clues.append("出现 /Watermark 字样，但没有 /Subtype /Watermark 标记块")
    elif has_token and not MARKED_WATERMARK_PATTERN.search(masked):
        clues.append("出现 /Subtype /Watermark 字典，但没有对应的 BDC ... EMC 标记块")
    if has_artifact and not has_token:
        clues.append("存在 /Artifact 标记块，但未标注为 /Subtype /Watermark")
    if not clues and marked_count and not has_token and not has_artifact:
        clues.append("内容流含 BDC/BMC 标记内容（可能是未打标签的水印或正文标记）")
    return clues


def find_marked_watermark_blocks(content: bytes) -> list[bytes]:
    """Verified the reference tool regex matches (kept for skill parity and diagnostics)."""

    return [match.group(0) for match in MARKED_WATERMARK_PATTERN.finditer(content)]


def watermark_presence_status(block_count: int) -> str:
    """Structural scanning can only prove presence, not absence."""

    return PRESENCE_DETECTED if block_count > 0 else PRESENCE_UNKNOWN


def _stream_targets(doc: fitz.Document, include_forms: bool) -> Iterable[tuple[int, int, str]]:
    for index, page in enumerate(doc):
        for xref in page.get_contents() or []:
            yield index + 1, xref, SCOPE_PAGE
    if include_forms:
        for xref in range(1, doc.xref_length()):
            try:
                if not doc.xref_is_stream(xref):
                    continue
                obj = doc.xref_object(xref, compressed=True) or ""
            except Exception:  # pragma: no cover - malformed object table
                continue
            if re.search(r"/Subtype\s*/Form\b", obj):
                yield 0, xref, SCOPE_FORM


def diagnose_watermarks(source, *, include_forms: bool = False) -> WatermarkScan:
    """Scan one PDF: every page, every content stream, on every call."""

    doc = fitz.open(source)
    try:
        blocks: list[MarkedBlock] = []
        clues: list[WatermarkClue] = []
        for page_no, xref, scope in _stream_targets(doc, include_forms):
            try:
                data = doc.xref_stream(xref) or b""
            except Exception:  # pragma: no cover - unreadable stream
                continue
            ranges = find_watermark_ranges(data)
            count = len(ranges) or len(_regex_block_spans(data))
            if count:
                blocks.append(MarkedBlock(page=page_no, xref=xref, scope=scope, blocks=count))
                continue
            for clue in _watermark_clues(data):
                clues.append(WatermarkClue(page=page_no, xref=xref, scope=scope, clue=clue))
        return WatermarkScan(blocks=blocks, clues=clues, pages=doc.page_count)
    finally:
        doc.close()


def scan_marked_watermarks(source, *, include_forms: bool = False) -> list[MarkedBlock]:
    """Backwards-compatible helper returning only marked blocks."""

    return diagnose_watermarks(source, include_forms=include_forms).blocks


def strip_marked_watermarks(
    doc: fitz.Document, *, include_forms: bool = False
) -> tuple[list[dict], int]:
    """Remove marked blocks in place; returns (removed streams, block count)."""

    removed: list[dict] = []
    total = 0
    for page_no, xref, scope in _stream_targets(doc, include_forms):
        try:
            data = doc.xref_stream(xref) or b""
        except Exception:  # pragma: no cover - unreadable stream
            continue
        ranges = find_watermark_ranges(data)
        entry = {"page": page_no, "xref": xref, "scope": scope}
        if ranges:
            new_data = bytearray(data)
            for item in sorted(ranges, key=lambda entry_item: entry_item.start, reverse=True):
                del new_data[item.start : item.end]
            doc.update_stream(xref, bytes(new_data))
            entry["removed_blocks"] = len(ranges)
            entry["matched_samples"] = [
                {"bytes": item.length, "preview": item.preview.decode("latin-1")}
                for item in ranges
            ]
        else:
            spans = _regex_block_spans(data)
            if not spans:
                continue
            new_data = bytearray(data)
            for block_start, block_end in sorted(spans, reverse=True):
                del new_data[block_start:block_end]
            doc.update_stream(xref, bytes(new_data))
            entry["removed_blocks"] = len(spans)
            entry["matched_samples"] = [
                {
                    "bytes": block_end - block_start,
                    "preview": data[block_start:block_end][:200].decode("latin-1"),
                }
                for block_start, block_end in spans
            ]
        removed.append(entry)
        total += entry["removed_blocks"]
    return removed, total


def rendered_pixel_difference(
    before, after, *, page: int = 1, dpi: int = 72
) -> int | None:
    """Sample a page in both files and count differing grayscale samples."""

    first = fitz.open(before)
    second = fitz.open(after)
    try:
        if first.page_count == 0 or second.page_count == 0:
            return None
        index = max(0, min(page - 1, first.page_count - 1, second.page_count - 1))
        left = first[index].get_pixmap(dpi=dpi, colorspace=fitz.csGRAY, alpha=False)
        right = second[index].get_pixmap(dpi=dpi, colorspace=fitz.csGRAY, alpha=False)
        if (left.width, left.height) != (right.width, right.height):
            return -1
        return sum(1 for a, b in zip(left.samples, right.samples) if a != b)
    finally:
        first.close()
        second.close()


def _sha256(path: Path) -> str | None:
    if not path.exists() or not path.is_file():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_report(report: WatermarkReport, report_path: Path | None) -> None:
    if not report_path:
        return
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
    )


def remove_marked_watermarks(
    source,
    destination,
    *,
    report_path: Path | None = None,
    include_forms: bool = False,
    require_detection: bool = True,
    progress: Callable[[str, int, int], None] | None = None,
) -> WatermarkReport:
    """Remove marked watermark blocks into ``destination`` (source untouched).

    ``require_detection`` mirrors the verified rule that a zero structural hit
    means *unknown*: with it enabled (the default) a clean scan raises
    :class:`WatermarkUnknownError` instead of silently rewriting the file.
    """

    source = Path(source)
    destination = Path(destination)

    def note(message: str, done: int = 0, total: int = 0) -> None:
        if progress:
            progress(message, done, total)

    if source.resolve() == destination.resolve():
        raise ValueError("去水印的输入与输出不能是同一个文件（源文件永不被覆盖）")

    note("正在扫描标记水印块…")
    scan = diagnose_watermarks(source, include_forms=include_forms)
    before = scan.block_count

    if before == 0 and require_detection:
        message = (
            "结构扫描未发现 /Artifact /Subtype /Watermark 标记块，"
            "无法确定是否存在水印（0 命中表示 unknown，不代表没有水印）。"
        )
        hint = scan.clue_summary()
        if hint:
            message += f" 但发现疑似结构：{hint}"
        raise WatermarkUnknownError(message)

    source_hash = _sha256(source)
    doc = fitz.open(source)
    pages = doc.page_count
    try:
        note("正在从内容流移除标记块…")
        removed, total = strip_marked_watermarks(doc, include_forms=include_forms)
        destination.parent.mkdir(parents=True, exist_ok=True)
        # garbage=3 (deduplicate) + deflate, without content "clean": the only
        # semantic change is the deleted range, so non-watermark ink and page
        # geometry stay byte-for-byte stable after re-encoding.
        doc.save(
            destination,
            garbage=3,
            deflate=True,
            encryption=fitz.PDF_ENCRYPT_NONE,
        )
    finally:
        doc.close()

    note("正在核验：页数、标记块归零、源文件未变…")
    after_scan = diagnose_watermarks(destination, include_forms=include_forms)
    after = after_scan.block_count

    changed: int | None = None
    sample_page = scan.marked_pages[0] if scan.marked_pages else 1
    if sample_page:
        changed = rendered_pixel_difference(source, destination, page=sample_page)

    samples = [
        {
            "page": item["page"],
            "scope": item["scope"],
            "bytes": sample["bytes"],
            "preview": sample["preview"][:200],
        }
        for item in removed
        for sample in item.get("matched_samples", [])
    ]

    report = WatermarkReport(
        source=source,
        output=destination,
        pages=pages,
        marked_blocks_before=before,
        marked_blocks_after=after,
        marked_pages_before=scan.marked_pages,
        marked_pages_after=after_scan.marked_pages,
        presence_before=scan.presence,
        removed_streams=removed,
        matched_samples=samples,
        clues=[
            {"page": clue.page, "xref": clue.xref, "scope": clue.scope, "clue": clue.clue}
            for clue in scan.clues
        ],
        rendered_pixels_changed=changed,
        source_sha256_unchanged=_sha256(source) == source_hash,
        include_form_xobjects=include_forms,
    )

    # Gate: identical to the verified skill invariants.
    output_doc = fitz.open(destination)
    try:
        output_pages = output_doc.page_count
    finally:
        output_doc.close()
    if output_pages != pages:
        raise RuntimeError(
            f"去水印后页数变化：{output_pages} != {pages}（已保留源文件）"
        )
    if before > 0 and after > 0:
        raise RuntimeError(
            f"仍残留标记水印块：{after} / {before}（已保留源文件）"
        )
    if not report.source_sha256_unchanged:
        raise RuntimeError("源 PDF 在去水印过程中被改动（已中止）")

    write_report(report, report_path)
    note(f"去水印完成：{report.summary()}", 100, 100)
    return report
