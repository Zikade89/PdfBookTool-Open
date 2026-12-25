"""Locate a PDF's table-of-contents pages and read their text layer.

Everything here is read-only and works without OCR: it inspects the existing text
layer to propose which pages hold the TOC and which PDF page the printed page 1
starts on.  Those two answers are exactly what the OCR routes need as input, and
the user can override both in the review window.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import fitz

from pdf_book_tool.domain.toc import TocCandidate

DEFAULT_SCAN_LIMIT = 40
MINIMUM_TOC_LINES = 3
HEADING_PATTERN = re.compile(r"^\s*(目\s*[录錄録]|目\s*次|contents|table\s+of\s+contents)\s*$", re.IGNORECASE)
PAGE_TOKEN = r"[0-9〇零O一二三四五六七八九十百千]+"
LEADER_PATTERN = re.compile(rf"^\s*(?P<title>.+?)\s*(?:\.{{2,}}|[…⋯]{{2,}}|·{{2,}}|-{{3,}}|_{{2,}}|/+)\s*(?P<page>{PAGE_TOKEN})\s*$")
#: Characters that are leader noise rather than part of a title.  Includes the
#: CJK leader dots (U+22EF ⋯, U+2026 …) that rendered PDFs commonly produce.
TITLE_NOISE = " \t\u3000.·・…⋯.:;-_—–~﹏＿/／\\|*"
INLINE_PATTERN = re.compile(rf"^(?P<title>.+?\S)\s+(?P<page>{PAGE_TOKEN})\s*$")
STANDALONE_NUMBER = re.compile(rf"^\s*({PAGE_TOKEN})\s*$")
CHAPTER_PATTERN = re.compile(
    r"^\s*(第\s*[0-9一二三四五六七八九十百〇零兩两]+\s*[章编編篇部卷讲講]"
    r"|卷第\s*[0-9一二三四五六七八九十百〇零兩两]+|卷[0-9一二三四五六七八九十百〇零兩两]+"
    r"|上\s*[编編]|下\s*[编編]|前\s*言|序\s*言|自\s*序|[绪緒]\s*[论論]|[导導]\s*[论論]|结\s*论|結\s*論|附\s*[录錄]|[后後]\s*[记記]|[参參]考文[献獻]|索\s*引|校點[説說]明|總目|凡例"
    r"|chapter\s+\w+|part\s+\w+)",
    re.IGNORECASE,
)
SECTION_PATTERN = re.compile(
    r"^\s*(第\s*[0-9一二三四五六七八九十百零两]+\s*节"
    r"|[0-9]+\.[0-9]+"
    r"|[一二三四五六七八九十]+\s*[、.．]"
    r"|（\s*[一二三四五六七八九十0-9]+\s*）"
    r"|\d+\s*[、.．])"
)


@dataclass(frozen=True)
class PageScan:
    """What one page looks like to the detector."""

    page: int
    text: str
    toc_lines: int
    heading: bool
    snippet: str

    @property
    def has_text(self) -> bool:
        return bool(self.text.strip())


@dataclass(frozen=True)
class TocPageDetection:
    """The detector's proposal, with the evidence behind it."""

    scans: tuple[PageScan, ...]
    toc_pages: tuple[int, ...]
    first_page: int
    has_text_layer: bool
    notes: str

    @property
    def body_start_confident(self) -> bool:
        return "正文第一页" in self.notes


_DIGITS = {char: value for value, chars in enumerate(
    ("〇零O0", "一", "二", "三", "四", "五", "六", "七", "八", "九")
) for char in chars}


def parse_page_number(token: str) -> int | None:
    """Read Arabic, positional Chinese, or unit-based Chinese page numbers."""

    token = token.strip()
    if not token:
        return None
    if re.fullmatch(r"[0-9]+", token):
        value = int(token)
    elif all(char in _DIGITS for char in token):
        value = int("".join(str(_DIGITS[char]) for char in token))
    elif re.fullmatch(r"[〇零O0一二三四五六七八九十百千]+", token):
        value = 0
        digit = 0
        for char in token:
            if char in _DIGITS:
                digit = _DIGITS[char]
            else:
                unit = {"十": 10, "百": 100, "千": 1000}[char]
                value += (digit or 1) * unit
                digit = 0
        value += digit
    else:
        return None
    return value if 1 <= value <= 9999 else None


def _looks_vertical_page(raw_text: str) -> bool:
    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    return len(lines) >= 8 and sum(len(line) <= 2 for line in lines) / len(lines) >= 0.75


def extract_page_lines(page: fitz.Page, *, col_tol: float = 8.0) -> list[str]:
    """Return ordinary lines unchanged, or reconstruct vertical OCR columns."""

    raw_text = page.get_text("text")
    if not _looks_vertical_page(raw_text):
        return raw_text.splitlines()
    characters: list[tuple[float, float, str]] = []
    for block in page.get_text("rawdict").get("blocks", ()):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", ()):
            for span in line.get("spans", ()):
                for char in span.get("chars", ()):
                    value = char.get("c", "")
                    if not value.strip():
                        continue
                    x0, y0, x1, y1 = char["bbox"]
                    characters.append(((x0 + x1) / 2, (y0 + y1) / 2, value))
    if not characters:
        return raw_text.splitlines()
    height = float(page.rect.height)
    positions = sorted(char[1] for char in characters)
    split: float | None = None
    widest_gap = 0.0
    for lower, upper in zip(positions, positions[1:]):
        gap = upper - lower
        if (gap >= 0.035 * height and gap > widest_gap
                and lower <= 0.58 * height and upper >= 0.42 * height
                and sum(y <= lower for y in positions) >= 4
                and sum(y >= upper for y in positions) >= 4):
            split = (lower + upper) / 2
            widest_gap = gap
    bands = ([char for char in characters if char[1] < split],
             [char for char in characters if char[1] >= split]) if split is not None else (characters,)
    result: list[str] = []
    for band in bands:
        columns: list[tuple[float, list[tuple[float, str]]]] = []
        for cx, cy, value in sorted(band, key=lambda item: -item[0]):
            for index, (center, values) in enumerate(columns):
                if abs(cx - center) <= col_tol:
                    values.append((cy, value))
                    columns[index] = ((center * (len(values) - 1) + cx) / len(values), values)
                    break
            else:
                columns.append((cx, [(cy, value)]))
        for _, values in sorted(columns, key=lambda column: -column[0]):
            result.append("".join(value for _, value in sorted(values)).strip())
    return [line for line in result if line]


def scan_pages(pdf: Path, *, limit: int | None = DEFAULT_SCAN_LIMIT) -> tuple[PageScan, ...]:
    """Read the text layer of the first *limit* pages (or all of them)."""

    scans: list[PageScan] = []
    with fitz.open(Path(pdf)) as document:
        total = document.page_count if limit is None else min(limit, document.page_count)
        for index in range(total):
            text = "\n".join(extract_page_lines(document.load_page(index)))
            scans.append(_scan_page(index + 1, text))
    return tuple(scans)


def _scan_page(page_number: int, text: str) -> PageScan:
    toc_lines = 0
    heading = False
    snippet = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if not snippet:
            snippet = line[:60]
        if HEADING_PATTERN.match(line):
            heading = True
        if LEADER_PATTERN.match(line) or _looks_like_entry(line):
            toc_lines += 1
    return PageScan(page=page_number, text=text, toc_lines=toc_lines, heading=heading, snippet=snippet)


def _looks_like_entry(line: str) -> bool:
    """A title ending in a plausible page number, without leader dots."""

    match = INLINE_PATTERN.match(line)
    if match is None or len(match.group("title").strip()) < 2:
        return False
    return parse_page_number(match.group("page")) is not None


def detect_toc_pages(pdf: Path, *, scan_limit: int = DEFAULT_SCAN_LIMIT) -> TocPageDetection:
    """Propose the TOC pages and the PDF page that holds printed page 1."""

    scans = scan_pages(pdf, limit=scan_limit)
    if not scans:
        raise ValueError("PDF 没有可读取的页面")
    has_text_layer = any(scan.has_text for scan in scans)

    toc_pages: list[int] = []
    for scan in scans:
        if scan.heading or scan.toc_lines >= MINIMUM_TOC_LINES:
            toc_pages.append(scan.page)

    if toc_pages:
        # A continuation page (still entry-dense) directly after a TOC page
        # belongs to the TOC as well; stop at the first page that looks like body
        # text, so a chapter page carrying a stray number is not swallowed.
        last = toc_pages[-1]
        for scan in scans:
            if scan.page == last + 1 and (scan.toc_lines >= 2 or scan.heading):
                toc_pages.append(scan.page)
                last = scan.page
            elif scan.page > last:
                break

    first_page, first_page_note = _estimate_first_page(pdf, scans, toc_pages)
    if not toc_pages:
        notes = (
            "没有在文本层里找到目录页（可能是纯扫描件）："
            "请手动勾选目录页，并填写正文第一页的 PDF 页码。"
            if has_text_layer
            else "此 PDF 没有文本层（纯扫描件）：请手动勾选目录页，"
            "并填写正文第一页的 PDF 页码，再选择识别方式。"
        )
    else:
        notes = (
            f"已找到目录页 {','.join(str(page) for page in toc_pages)}；"
            f"{first_page_note}（可手动修改）"
        )
    return TocPageDetection(
        scans=scans,
        toc_pages=tuple(toc_pages),
        first_page=first_page,
        has_text_layer=has_text_layer,
        notes=notes,
    )


def _estimate_first_page(
    pdf: Path, scans: Sequence[PageScan], toc_pages: Sequence[int]
) -> tuple[int, str]:
    """Estimate the PDF page holding printed page 1, and say how confident we are."""

    last_toc = max(toc_pages) if toc_pages else 0
    if not toc_pages:
        return 1, "未找到目录页，正文第一页暂按第 1 页估计"
    with fitz.open(Path(pdf)) as document:
        total = document.page_count
        tail_by_page = {
            number: [line.strip() for line in extract_page_lines(document.load_page(number - 1)) if line.strip()][-4:]
            for number in range(max(1, last_toc + 1), min(last_toc + 16, total) + 1)
        }
    guess = min(last_toc + 1, total) if last_toc else 1
    # Look for a page right after the TOC whose text layer carries a page number
    # matching the smallest printed page seen in the TOC: a strong offset clue.
    smallest = _smallest_printed_page(scans, toc_pages)
    lookahead = range(last_toc + 1, min(last_toc + 16, total) + 1)
    if smallest is not None:
        for page_number in lookahead:
            tail_lines = tail_by_page.get(page_number, ())
            if any(parse_page_number(line) == smallest for line in tail_lines):
                return page_number, f"正文第一页（印刷第 {smallest} 页）在第 {page_number} 页：由页脚数字推断"
    return guess, "正文第一页暂按目录页之后一页估计"


def _smallest_printed_page(scans: Sequence[PageScan], toc_pages: Sequence[int]) -> int | None:
    printed: list[int] = []
    for scan in scans:
        if scan.page not in toc_pages:
            continue
        for line in scan.text.splitlines():
            parsed = parse_entry_line(line)
            if parsed is not None:
                printed.append(parsed[1])
    return min(printed) if printed else None


def document_text(pdf: Path, page_number: int) -> str | None:
    """Return one page's text layer, or ``None`` when the page is unavailable."""

    try:
        with fitz.open(Path(pdf)) as document:
            if not 1 <= page_number <= document.page_count:
                return None
            return document.load_page(page_number - 1).get_text("text")
    except Exception:  # noqa: BLE001 - detection must never break the window
        return None


def parse_entry_line(line: str) -> tuple[str, int] | None:
    """Parse one TOC line into ``(title, printed_page)`` when it looks like an entry."""

    stripped = line.strip()
    if not stripped or HEADING_PATTERN.match(stripped):
        return None
    match = LEADER_PATTERN.match(stripped)
    if match is None:
        match = INLINE_PATTERN.match(stripped)
    if match is None:
        return None
    title = match.group("title").strip(TITLE_NOISE)
    page = parse_page_number(match.group("page"))
    if len(title) < 2 or page is None:
        return None
    if CHAPTER_PATTERN.match(title) is None and len(title) > 80:
        return None
    return title, page


def estimate_level(title: str, previous_level: int) -> int:
    """Guess a nesting level from the title's numbering, never jumping more than 1."""

    if CHAPTER_PATTERN.match(title):
        level = 1
    elif SECTION_PATTERN.match(title):
        level = 2
    else:
        level = min(previous_level, 2)
    return max(1, min(level, previous_level + 1))


def read_text_layer_entries(
    pdf: Path, toc_pages: Sequence[int], *, first_page: int
) -> tuple[TocCandidate, ...]:
    """Read entries from the text layer of *toc_pages* and map to PDF pages.

    Prints pages are converted with ``pdf_page = printed + first_page - 1``, the
    same rule the OCR pipeline uses, so both engines produce comparable targets.
    """

    candidates: list[TocCandidate] = []
    previous_level = 1
    pending_title: str | None = None
    with fitz.open(Path(pdf)) as document:
        total = document.page_count
        for page_number in sorted({int(page) for page in toc_pages}):
            if not 1 <= page_number <= total:
                continue
            for raw_line in extract_page_lines(document.load_page(page_number - 1)):
                line = raw_line.strip()
                if not line:
                    continue
                standalone = STANDALONE_NUMBER.match(line)
                if pending_title is not None and standalone is not None:
                    printed = parse_page_number(standalone.group(1))
                    if printed is None:
                        continue
                    pending_title, previous_level = _append_entry(
                        candidates, pending_title, printed, previous_level, first_page, total
                    )
                    continue
                parsed = parse_entry_line(line)
                if parsed is None:
                    # A title whose page sits on the next line, common in OCR'd
                    # text layers, is kept as pending instead of being dropped.
                    if pending_title is not None:
                        previous_level = _append_pending(candidates, pending_title, previous_level)
                    pending_title = line if 2 <= len(line) <= 80 and not standalone and not HEADING_PATTERN.match(line) else None
                    continue
                if pending_title is not None:
                    previous_level = _append_pending(candidates, pending_title, previous_level)
                title, printed = parsed
                pending_title, previous_level = _append_entry(
                    candidates, title, printed, previous_level, first_page, total
                )
        if pending_title is not None:
            _append_pending(candidates, pending_title, previous_level)
    return tuple(candidates)


def _append_pending(candidates: list[TocCandidate], title: str, previous_level: int) -> int:
    level = estimate_level(title, previous_level)
    candidates.append(TocCandidate(title=title, level=level, page=None, confidence=None,
                                   source="text-layer:页码未识别"))
    return level


def _append_entry(
    candidates: list[TocCandidate],
    title: str,
    printed: int,
    previous_level: int,
    first_page: int,
    page_count: int,
) -> tuple[None, int]:
    pdf_page = printed + int(first_page) - 1
    if 1 <= pdf_page <= page_count:
        level = estimate_level(title, previous_level)
        candidates.append(
            TocCandidate(title=title, level=level, page=pdf_page, confidence=None, source="text-layer")
        )
        return None, level
    return None, previous_level
