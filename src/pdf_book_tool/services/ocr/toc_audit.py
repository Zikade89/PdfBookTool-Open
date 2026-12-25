"""AI 校对整份目录：标题、层级、页码（跳转目标）与增删提议。

本地识别（文本层 / PaddleOCR-VL / NDLOCR / 视觉 API）给出的条目质量总是不够好：
引线点没去干净、层级乱、偶尔漏条或页码错位。这个模块把整份目录交给绑定的
OpenAI 兼容接口再校一遍，但**页码不允许模型说了算**：

1. **本机页码锚定**（`anchor_pages`，不联网）：逐条去看它指向的那一页页眉/页脚
   印着的页码。印着的号码与条目期望的印刷页码一致 → 该跳转目标被本机核验
   （``confirmed``）；不一致、但目标页前后某页真的印着这个号码 → 给出"应该跳
   第 X 页"的本地证据（``moved``）；扫描件没有文字层就如实标为 ``unknown``。
2. **AI 只管文字与结构**：标题与层级由模型改写（沿用 title_repair 的分批 / 关思考 /
   重试策略）；**页码的值只能来自上面那条本机证据**——实测模型会凭空编造页码
   （例如给连续条目编出一串 220/230/240…），所以它只能填 ``page_suspect`` 说明
   它觉得哪条可疑（记进 `PageSuspicion`，提示用户自己对照），不会拿到页码的决定权。
   新增/删除条目永远是**待确认提议**（`PendingChange`），在「AI 校对结果」窗口里
   逐条点采纳。"

所以这一层能安全地对整份目录做这件事：模型负责"文字与结构"，页面的**页脚本身**
负责"这页是不是第 N 页"，两者都同意才动书签的跳转。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import fitz
import httpx

from pdf_book_tool.domain.provider_settings import ProviderSettings
from pdf_book_tool.domain.toc import TocCandidate
from pdf_book_tool.services.toc_pages import (
    _looks_vertical_page, extract_page_lines, parse_page_number,
)
from pdf_book_tool.services.ocr.title_repair import (
    MAXIMUM_LEVEL,
    MAXIMUM_OUTPUT_TOKENS,
    THINKING_FIELD,
    TitleRepairError,
    _ParameterRejected,
    _as_level,
    _load_json_object,
    _post_for_repair,
)

#: 页眉/页脚各占页面高度的比例——印刷页码几乎总在这两条带子里。
BAND_RATIO = 0.14
#: 条目指的页上没找到该页码时，在它前后各查几页。
DEFAULT_WINDOW = 3
DEFAULT_TIMEOUT_SECONDS = 180.0
#: 一次请求最多带多少条（与 AI 修正标题一致的思路：整本一次性发容易读超时、
#: 也更容易让模型把条数数错）。目录页噪点多时，20 条一批比 40 条稳。
DEFAULT_CHUNK_SIZE = 20
#: 标题改动比例超过这个数（且总数够多）时，提示用户重点抽查。
BIG_REWRITE_SHARE = 0.5
BIG_REWRITE_MINIMUM = 8

CONFIRMED = "confirmed"
MOVED = "moved"
UNKNOWN = "unknown"
OUT_OF_RANGE = "out_of_range"

PAGE = "page"
ADD = "add"
REMOVE = "remove"

_ANCHOR_LABEL = {
    CONFIRMED: "已核验",
    MOVED: "已核验（页码需改）",
    UNKNOWN: "无法核验",
    OUT_OF_RANGE: "页码越界",
}

_INTEGER = re.compile(r"(?<!\d)(\d{1,4})(?!\d)")
_PAGE_TOKEN = re.compile(r"(?<![0-9〇零O一二三四五六七八九十百千])[0-9〇零O一二三四五六七八九十百千]+(?![0-9〇零O一二三四五六七八九十百千])")
#: 清理时会被删掉的"噪声"字符（引线点、省略号、标点、空白）。两边都去掉后若还不同，
#: 才算**实质性改写**——只去掉引线点的改动不该被当成"AI 大改"来吓唬用户。
_NOISE = str.maketrans(
    "", "", "．.·。…⋯、，,;；:：!！?？-—–―_~～ \t\u3000\"'“”‘’()（）[]【】<>《》|/"
)


def _is_cosmetic(before: str, after: str) -> bool:
    """只差引线点/标点/空格？"""

    return before.translate(_NOISE) == after.translate(_NOISE)


@dataclass(frozen=True)
class PageAnchor:
    """一条目录条目的跳转目标在本机得到的核对结论。"""

    index: int
    pdf_page: int | None
    printed_page: int | None
    status: str
    found_page: int | None
    evidence: str

    @property
    def label(self) -> str:
        return _ANCHOR_LABEL.get(self.status, self.status)


@dataclass(frozen=True)
class OffsetShift:
    start_index: int
    end_index: int
    delta: int
    count: int
    summary: str


def detect_offset_shifts(
    anchors: Sequence[PageAnchor], *, min_run: int = 2
) -> tuple[OffsetShift, ...]:
    """Find consecutive moved anchors that agree on a nonzero page shift."""

    shifts: list[OffsetShift] = []
    run: list[PageAnchor] = []
    def flush() -> None:
        if len(run) >= max(1, min_run):
            first, last = run[0], run[-1]
            delta = int(first.found_page) - int(first.pdf_page)
            cause = "疑似中间多扫/插页导致偏移变化" if delta > 0 else "疑似中间缺扫页导致偏移变化"
            shifts.append(OffsetShift(first.index, last.index, delta, len(run),
                f"第 {first.index + 1}–{last.index + 1} 条连续偏移 {delta:+d} 页（{cause}）"))
        run.clear()

    for anchor in anchors:
        if anchor.status in (UNKNOWN, OUT_OF_RANGE):
            continue
        delta = ((anchor.found_page - anchor.pdf_page)
                 if anchor.status == MOVED and anchor.found_page is not None and anchor.pdf_page is not None
                 else 0)
        if not delta or (run and delta != run[-1].found_page - run[-1].pdf_page):
            flush()
        if delta:
            run.append(anchor)
    flush()
    return tuple(shifts)


@dataclass(frozen=True)
class PendingChange:
    """一条**需要用户点头**的修改建议（页码 / 新增 / 删除）。"""

    kind: str
    index: int
    title: str
    current: str
    suggested: str
    reason: str
    verified: bool = False
    page: int | None = None
    level: int | None = None

    @property
    def kind_label(self) -> str:
        return {PAGE: "页码", ADD: "新增", REMOVE: "删除"}.get(self.kind, self.kind)

    @property
    def evidence_label(self) -> str:
        if self.kind != PAGE:
            return "仅 AI 判断"
        return "本机已核验" if self.verified else "仅 AI 判断"


@dataclass(frozen=True)
class PageSuspicion:
    """AI 觉得页码可疑、但**没有**给出可执行数字（数字只能来自本机证据）。"""

    index: int
    title: str
    reason: str


@dataclass(frozen=True)
class AuditOutcome:
    """AI 校对的结果：已应用的标题/层级 + 待确认的页码/增删建议。"""

    candidates: tuple[TocCandidate, ...]
    anchors: tuple[PageAnchor, ...]
    pending: tuple[PendingChange, ...]
    notes: str
    raw: str
    suspicions: tuple[PageSuspicion, ...] = ()


# --------------------------------------------------------------------- anchors


def _band_numbers(page: Any) -> set[int]:
    """页面顶部/底部带子里出现的整数（印刷页码就在里面）。"""

    rect = page.rect
    height = float(rect.height) or 1.0
    numbers: set[int] = set()
    bands = [
        fitz.Rect(rect.x0, rect.y0, rect.x1, rect.y0 + height * BAND_RATIO),
        fitz.Rect(rect.x0, rect.y1 - height * BAND_RATIO, rect.x1, rect.y1),
    ]
    raw_text = page.get_text("text")
    if _looks_vertical_page(raw_text) or re.search(r"[〇零一二三四五六七八九十百千]", raw_text):
        width = float(rect.width)
        bands.extend((
            fitz.Rect(rect.x0, rect.y0, rect.x0 + width * BAND_RATIO, rect.y1),
            fitz.Rect(rect.x1 - width * BAND_RATIO, rect.y0, rect.x1, rect.y1),
        ))
    for band_index, clip in enumerate(bands):
        text = page.get_text("text", clip=clip)
        if band_index >= 2:
            joined = "".join(text.split())
            if value := parse_page_number(joined):
                numbers.add(value)
        for line in text.splitlines():
            if value := parse_page_number(line):
                numbers.add(value)
            else:
                numbers.update(value for token in _PAGE_TOKEN.findall(line)
                               if (value := parse_page_number(token)) is not None
                               and (token.isascii() or len(token) >= 2))
    return numbers


def _page_has_text(page: Any) -> bool:
    return bool(page.get_text("text").strip())


def _title_core(title: str) -> str:
    title = re.sub(r"[（(][^）)]*[）)]", "", title)
    variants = str.maketrans({
        "説": "說", "録": "錄", "爲": "為", "裏": "裡",
        "眞": "真", "敎": "教", "靑": "青", "黃": "黄",
    })
    return title.translate(_NOISE).translate(variants).casefold()


def _opening_title(page: Any) -> str:
    raw = page.get_text("text")
    lines = extract_page_lines(page) if _looks_vertical_page(raw) else raw.splitlines()
    return "".join(_title_core(line) for line in lines[:4 if _looks_vertical_page(raw) else 12])


def anchor_pages(
    pdf: Path | str,
    candidates: Sequence[TocCandidate],
    *,
    first_page: int = 1,
    page_count: int | None = None,
    window: int = DEFAULT_WINDOW,
) -> tuple[PageAnchor, ...]:
    """本机核对每条目录条目的跳转目标（读页眉/页脚里印着的页码）。

    不做任何网络调用，也不改文件。扫描件（没有文字层）会得到 ``unknown``，
    那是"本机没法判断"，不是"页码错了"。
    """

    first_page = max(1, int(first_page or 1))
    total = int(page_count or 0)
    numbers: dict[int, set[int]] = {}
    text_pages: set[int] = set()
    openings: dict[int, str] = {}

    try:
        document = fitz.open(str(pdf))
    except Exception:  # noqa: BLE001 - 打不开就全部标为无法核验
        document = None
    try:
        if document is not None:
            total = total or int(document.page_count)

            def probe(page_number: int) -> tuple[set[int] | None, bool]:
                """返回 ``(页眉/页脚里的数字, 这一页有没有文字层)``。"""

                if not 1 <= page_number <= int(document.page_count):
                    return None, False
                if page_number not in text_pages and page_number not in numbers:
                    page = document.load_page(page_number - 1)
                    numbers[page_number] = _band_numbers(page)
                    if _page_has_text(page):
                        text_pages.add(page_number)
                return numbers.get(page_number, set()), page_number in text_pages

            def title_probe(page_number: int, core: str) -> bool:
                if not 1 <= page_number <= int(document.page_count):
                    return False
                if page_number not in openings:
                    openings[page_number] = _opening_title(document.load_page(page_number - 1))
                return core in openings[page_number]

            results: list[PageAnchor] = []
            for index, candidate in enumerate(candidates):
                results.append(
                    _anchor_one(index, candidate, first_page, total, window, probe, title_probe)
                )
            return tuple(results)
    finally:
        if document is not None:
            document.close()
    # 文件打不开：如实说"无法核验"
    return tuple(
        PageAnchor(
            index=index,
            pdf_page=candidate.page,
            printed_page=(candidate.page - first_page + 1) if not candidate.page_pending else None,
            status=UNKNOWN,
            found_page=None,
            evidence=("页码还没确定，无法用页眉/页脚核验" if candidate.page_pending
                      else "无法打开这个 PDF，页码没有核验。"),
        )
        for index, candidate in enumerate(candidates)
    )


def _anchor_one(
    index: int,
    candidate: TocCandidate,
    first_page: int,
    total: int,
    window: int,
    probe: Callable[[int], tuple[set[int] | None, bool]],
    title_probe: Callable[[int, str], bool] | None = None,
) -> PageAnchor:
    if candidate.page_pending:
        return PageAnchor(index=index, pdf_page=None, printed_page=None,
                          status=UNKNOWN, found_page=None,
                          evidence="页码还没确定，无法用页眉/页脚核验")
    page_number = int(candidate.page or 0)
    printed = page_number - first_page + 1
    if page_number < 1 or (total and page_number > total):
        return PageAnchor(
            index=index,
            pdf_page=page_number,
            printed_page=printed,
            status=OUT_OF_RANGE,
            found_page=None,
            evidence=(
                f"条目写着 PDF 第 {page_number} 页，而这本书一共 "
                f"{total or '?'} 页——页码本身就越界了。"
            ),
        )
    if printed < 1 and title_probe is None:
        return PageAnchor(
            index=index,
            pdf_page=page_number,
            printed_page=printed,
            status=UNKNOWN,
            found_page=None,
            evidence="该条目在「正文首页」之前（前置页），印的是罗马数字，本机不核验。",
        )

    here, here_has_text = probe(page_number)
    if printed >= 1 and printed in (here or set()):
        return PageAnchor(
            index=index,
            pdf_page=page_number,
            printed_page=printed,
            status=CONFIRMED,
            found_page=page_number,
            evidence=f"PDF 第 {page_number} 页的页眉/页脚确实印着 {printed}。",
        )

    # 目标页上没印这个号码：在前后各 window 页里找哪一页真的印着它。
    saw_text = here_has_text
    for step in range(1, max(1, int(window)) + 1):
        for neighbour in (page_number - step, page_number + step):
            found, has_text = probe(neighbour)
            if found is None:
                continue
            saw_text = saw_text or has_text
            if printed >= 1 and printed in found:
                return PageAnchor(
                    index=index,
                    pdf_page=page_number,
                    printed_page=printed,
                    status=MOVED,
                    found_page=neighbour,
                    evidence=(
                        f"PDF 第 {page_number} 页上没有印 {printed}，但第 {neighbour} 页的"
                        f"页眉/页脚印着 {printed}——跳转目标应该是第 {neighbour} 页。"
                    ),
                )
    core = _title_core(candidate.title)
    if title_probe is not None and len(core) >= 2 and saw_text:
        if title_probe(page_number, core) and not title_probe(page_number - 1, core):
            return PageAnchor(index, page_number, printed, CONFIRMED, page_number,
                              f"PDF 第 {page_number} 页正文标题命中「{candidate.title}」。")
        for step in range(1, max(1, int(window)) + 1):
            for neighbour in (page_number - step, page_number + step):
                if (title_probe(neighbour, core)
                        and not title_probe(neighbour - 1, core)):
                    return PageAnchor(index, page_number, printed, MOVED, neighbour,
                        f"PDF 第 {page_number} 页未见标题，但第 {neighbour} 页正文标题命中「{candidate.title}」。")
    if printed < 1:
        return PageAnchor(index, page_number, printed, UNKNOWN, None,
                          "该条目在「正文首页」之前（前置页），未找到可锚定的正文标题。")
    tail = (
        "（这几页没有文字层，可能是扫描件，本机无法核验页码）"
        if not saw_text
        else "（这些页的页眉/页脚里没有印这个号码）"
    )
    return PageAnchor(
        index=index,
        pdf_page=page_number,
        printed_page=printed,
        status=UNKNOWN,
        found_page=None,
        evidence=f"在第 {page_number} 页前后都没找到印着 {printed} 的页眉/页脚{tail}。",
    )


# ------------------------------------------------------------------- AI 提问

SYSTEM_PROMPT = (
    "你是中文图书目录的校对助手。你只输出 JSON，不解释、不加注释、不用代码块。"
)

USER_TEMPLATE = """下面是从扫描件/文本层识别出的图书目录条目（共 {count} 条，index 是全局序号，顺序即书的顺序）。
每条给出：title（识别出的标题）、printed_page（书上印的页码）、page_check（本机把该条目指向的那一页的页眉/页脚读出来做的核对结论）。

这本书：印刷第 1 页 = PDF 第 {first_page} 页；印刷页码最多到 {printed_last}。

请逐条修正，并输出**只包含**下面这个 JSON 对象：
{{"items": [{{"title": "第一章　绪论", "level": 1, "page_suspect": "页码 12 夹在 8 与 30 之间，像是漏了 13-29"}}],
  "changes": [{{"action": "add", "index": 5, "title": "…", "level": 2, "page": 40, "reason": "…"}},
              {{"action": "remove", "index": 9, "reason": "…"}}]}}

要求：
1. items 必须与输入**条数相同、顺序相同**；不要增删、不要重排 items。
2. title：只做**清理**，不要补写——去掉引线点、省略号（...、……、⋯⋯）、页码残留、多余空格与首尾符号；
   修正明显的识别错字；中文数字与标点按书名习惯统一。
   **绝对不要**给标题加上原文里没有的"第X章 / 第X节 / 数字序号"，也**绝对不要**用你对这本书
   （或任何书）的已有知识去改写、补全或重排标题——你不认识这本书，只认识给你的这些字符串。
   原文就不像目录条目（例如 ISBN 行、乱码、只剩引线点、空白）时**原样保留**，只填 page_suspect 说明。
   **把某一行的内容挪到另一行、或按你自己的理解给整份目录重新编号，是最严重的错误**：宁可少改，
   也不要让标题整体错位。
3. level：章/编/篇/部/卷＝1，「一、二、」或节＝2，更细一级＝3，最多 {maximum_level}。
4. **你不需要、也不要给出题目的 PDF 页码**（页面上印的页码与 PDF 页码的对应关系由软件用它自己读到的
   页眉/页脚核对，你猜的数字没有依据）。如果你认为某条的页码有问题（例如前后不连贯、明显少了若干页、
   或与 page_check 的结论矛盾），只填 `page_suspect` 写明理由；没问题就不要这个字段。
   `page_check` 已经写着"页眉/页脚确实印着"的条目，页码就是对的，不要写 page_suspect。
5. changes：只有在目录**确实漏条、多条**时才填；没有就是空数组。不要为了凑数乱提；
   add 的 index 表示"插到第 index 条之前"（index 等于条数表示追加到末尾），必须给出 title 与
   page（**书上印的页码**，你已经能从上下文推出时才填）。

输入条目：
{payload}"""


def build_audit_payload(
    candidates: Sequence[TocCandidate],
    anchors: Sequence[PageAnchor] = (),
    *,
    model: str,
    first_page: int = 1,
    page_count: int | None = None,
    index_offset: int = 0,
    disable_thinking: bool = True,
) -> dict[str, object]:
    """构造一次校对请求（纯文本：标题 + 印刷页码 + 本机核对结论）。"""

    by_index = {anchor.index: anchor for anchor in anchors}
    items: list[dict[str, object]] = []
    for index, candidate in enumerate(candidates):
        anchor = by_index.get(index)
        printed = "待确认" if candidate.page_pending else (
            anchor.printed_page if anchor is not None else candidate.page - first_page + 1
        )
        entry: dict[str, object] = {
            "index": index + index_offset,
            "title": candidate.title,
            "printed_page": printed,
        }
        entry["page_check"] = (
            anchor.evidence if anchor is not None else "本机没有核对这一条（未知）。"
        )
        items.append(entry)
    total = int(page_count or 0)
    printed_last = max(1, total - max(1, int(first_page or 1)) + 1) if total else 0
    body: dict[str, object] = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": USER_TEMPLATE.format(
                    count=len(items),
                    maximum_level=MAXIMUM_LEVEL,
                    first_page=max(1, int(first_page or 1)),
                    printed_last=printed_last or "（未知）",
                    payload=json.dumps(items, ensure_ascii=False),
                ),
            },
        ],
        "temperature": 0,
        "max_tokens": _audit_output_budget(len(items)),
        "response_format": {"type": "json_object"},
    }
    if disable_thinking:
        body[THINKING_FIELD] = False
    return body


def _audit_output_budget(count: int) -> int:
    """输出上限：每条可能要带一句 reason，比只改标题宽一些。"""

    return max(512, min(MAXIMUM_OUTPUT_TOKENS, 512 + 96 * int(count)))


def parse_audit_reply(
    text: str, *, expected: int
) -> tuple[tuple[dict[str, Any], ...], tuple[dict[str, Any], ...]]:
    """读出 ``items`` 与 ``changes``（容忍 ```json 围栏与前后废话）。"""

    data = _load_json_object(text)
    raw_items = data.get("items")
    if not isinstance(raw_items, list):
        raise TitleRepairError("AI 返回的内容里没有 items 数组（目录未修改）")
    if expected and len(raw_items) != expected:
        raise TitleRepairError(
            f"AI 返回了 {len(raw_items)} 条，与输入的 {expected} 条不一致（目录未修改）——"
            "请重试，或改用另一条识别方式。"
        )
    items = tuple(item for item in raw_items if isinstance(item, dict))
    raw_changes = data.get("changes")
    changes = (
        tuple(item for item in raw_changes if isinstance(item, dict))
        if isinstance(raw_changes, list)
        else ()
    )
    return items, changes


def merge_audit(
    candidates: Sequence[TocCandidate],
    items: Sequence[dict[str, Any]],
    changes: Sequence[dict[str, Any]] = (),
    *,
    anchors: Sequence[PageAnchor] = (),
    first_page: int = 1,
    page_count: int | None = None,
    index_offset: int = 0,
) -> tuple[
    tuple[TocCandidate, ...],
    tuple[PendingChange, ...],
    tuple[PageSuspicion, ...],
    int,
    int,
    int,
    int,
]:
    """把模型回复合并回来。

    标题与层级直接采纳（与「AI 修正标题」一致）；**页码一律不由模型给值**——
    模型只能写 ``page_suspect`` 说明它觉得哪条可疑（记进 `PageSuspicion`，供对照），
    真正的页码建议只来自本机页眉/页脚的证据（``PageAnchor``，标成 ``verified``）。
    返回 ``(合并后的条目, 待确认提议, 可疑提示, 改标题数, 改层级数, 丢弃数, 实质性改写数)``。
    """

    if len(items) != len(candidates):
        raise TitleRepairError("AI 条目数与原条目数不一致（目录未修改）")

    first_page = max(1, int(first_page or 1))
    by_index = {anchor.index: anchor for anchor in anchors}
    merged: list[TocCandidate] = []
    pending: list[PendingChange] = []
    suspicions: list[PageSuspicion] = []
    titles_changed = 0
    substantive = 0
    levels_changed = 0
    dropped = 0

    for index, (current, item) in enumerate(zip(candidates, items)):
        title = str(item.get("title") or "").strip() or current.title
        level = _as_level(item.get("level"), current.level)
        if title != current.title:
            titles_changed += 1
            if not _is_cosmetic(current.title, title):
                substantive += 1
        if level != current.level:
            levels_changed += 1
        if title != current.title or level != current.level:
            current = replace(current, title=title, level=level, reviewed=False)
        merged.append(current)

        suspect = str(item.get("page_suspect") or "").strip()
        if suspect:
            anchor = by_index.get(index)
            note = f"（本机核对：{anchor.evidence}）" if anchor is not None else ""
            suspicions.append(
                PageSuspicion(
                    index=index + index_offset, title=current.title, reason=suspect + note
                )
            )

    # 本机页眉/页脚自己有证据的页码错位 → 唯一的页码建议来源（默认勾选）。
    for anchor in anchors:
        index = anchor.index
        if (
            anchor.status != MOVED
            or anchor.found_page is None
            or not 0 <= index < len(candidates)
        ):
            continue
        current = candidates[index]
        if current.page_pending or current.page == anchor.found_page:
            continue
        pending.append(
            PendingChange(
                kind=PAGE,
                index=index + index_offset,
                # 用 AI 清理后的标题：和表格里显示的那一行保持一致。
                title=merged[index].title,
                current=f"PDF 第 {current.page} 页（印刷 {int(current.page or 0) - first_page + 1}）",
                suggested=f"PDF 第 {anchor.found_page} 页（印刷 {anchor.printed_page}）",
                reason=anchor.evidence,
                verified=True,
                page=anchor.found_page,
            )
        )

    for change in changes:
        action = str(change.get("action") or "").strip().lower()
        index = _as_int(change.get("index"))
        if index is None:
            dropped += 1
            continue
        global_index = index  # payload 里的 index 本来就是全局序号
        if action == REMOVE:
            row = candidates[global_index] if 0 <= global_index < len(candidates) else None
            if row is None:
                dropped += 1
                continue
            pending.append(
                PendingChange(
                    kind=REMOVE,
                    index=global_index,
                    title=row.title,
                    current=("页码待确认" if row.page_pending else
                             f"PDF 第 {row.page} 页（印刷 {row.page - first_page + 1}）"),
                    suggested="删除这一条",
                    reason=str(change.get("reason") or "").strip() or "AI 认为这条不是目录条目。",
                )
            )
            continue
        if action == ADD:
            title = str(change.get("title") or "").strip()
            suggested = _printed_page(change.get("page"))
            if not title or suggested is None:
                dropped += 1
                continue
            suggested_pdf = suggested + first_page - 1
            if not 1 <= suggested_pdf <= (int(page_count) if page_count else 10**6):
                dropped += 1
                continue
            if not 0 <= global_index <= len(candidates):
                dropped += 1
                continue
            pending.append(
                PendingChange(
                    kind=ADD,
                    index=global_index,
                    title=title,
                    current="（目录里没有这一条）",
                    suggested=f"插到第 {global_index + 1} 条之前：PDF 第 {suggested_pdf} 页（印刷 {suggested}）",
                    reason=str(change.get("reason") or "").strip() or "AI 认为目录漏了这一条。",
                    page=suggested_pdf,
                    level=_as_level(change.get("level"), 1),
                )
            )
            continue
        dropped += 1

    return (
        tuple(merged),
        tuple(pending),
        tuple(suspicions),
        titles_changed,
        levels_changed,
        dropped,
        substantive,
    )


def apply_pending(
    candidates: Sequence[TocCandidate], accepted: Sequence[PendingChange]
) -> tuple[TocCandidate, ...]:
    """把用户勾选采纳的建议作用到条目上（纯函数，界面只负责收集选择）。

    所有 ``index`` 都按**原始列表的行号**解释：页码改的是那一行本身；``add`` 插到
    该行**之前**（``index == 条数`` 表示追加到末尾）；``remove`` 删掉该行。行号不会
    因为同时新增/删除而错位——最后统一按原始位置重排一次。
    """

    rows = list(candidates)
    for change in accepted:
        if change.kind == PAGE and change.page and 0 <= change.index < len(rows) and not rows[change.index].page_pending:
            rows[change.index] = replace(rows[change.index], page=int(change.page), reviewed=False)

    removed = {change.index for change in accepted if change.kind == REMOVE}
    inserts: dict[int, list[PendingChange]] = {}
    for change in accepted:
        if change.kind != ADD:
            continue
        position = max(0, min(int(change.index), len(candidates)))
        inserts.setdefault(position, []).append(change)

    result: list[TocCandidate] = []
    for position, candidate in enumerate(rows):
        for change in inserts.get(position, ()):
            result.append(_added_candidate(change))
        if position not in removed:
            result.append(candidate)
    for change in inserts.get(len(rows), ()):
        result.append(_added_candidate(change))
    return tuple(result)


def _added_candidate(change: PendingChange) -> TocCandidate:
    """一条被采纳的新增建议变成的条目。"""

    return TocCandidate(
        title=change.title or "新条目",
        level=max(1, int(change.level or 1)),
        page=max(1, int(change.page or 1)),
        confidence=None,
        source="ai-audit",
        reviewed=False,
    )


# ------------------------------------------------------------------- 主流程


def audit_toc(
    candidates: Sequence[TocCandidate],
    *,
    pdf: Path | str | None = None,
    first_page: int = 1,
    page_count: int | None = None,
    window: int = DEFAULT_WINDOW,
    settings: ProviderSettings,
    api_key: str,
    client: httpx.Client | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    on_progress: Callable[[str], None] | None = None,
) -> AuditOutcome:
    """本机锚定 + AI 校对整份目录；页码/增删只作为待确认提议返回。"""

    items = tuple(candidates)
    if not items:
        raise TitleRepairError("还没有可校对的条目")
    if not api_key:
        raise TitleRepairError("没有可用的 API 密钥；请在设置里重新保存密钥")
    if timeout_seconds <= 0:
        raise TitleRepairError("超时设置必须为正数")

    anchors: tuple[PageAnchor, ...] = ()
    if pdf is not None:
        if on_progress is not None:
            on_progress("正在本机核对页码（读每一页的页眉/页脚）…")
        anchors = anchor_pages(
            pdf, items, first_page=first_page, page_count=page_count, window=window
        )

    spans = _chunk_spans(len(items), max(1, int(chunk_size)))
    owned = client is None
    http = client or httpx.Client()
    repaired: list[TocCandidate] = []
    pending: list[PendingChange] = []
    suspicions: list[PageSuspicion] = []
    raws: list[str] = []
    titles_changed = 0
    substantive = 0
    levels_changed = 0
    dropped = 0
    disable_thinking = True
    requests = 0

    def process(start: int, end: int, depth: int = 0) -> None:
        """处理 [start, end) 这一段；条数不符就**拆成两半**重试（比整批失败强）。"""

        nonlocal disable_thinking, titles_changed, levels_changed, substantive, dropped, requests
        chunk = items[start:end]
        local_anchors = tuple(
            replace(anchor, index=anchor.index - start)
            for anchor in anchors
            if start <= anchor.index < end
        )
        label = f"第 {start + 1}-{end} 条"
        while True:
            try:
                raw = _post_for_repair(
                    http,
                    url=settings.chat_completions_url,
                    payload=build_audit_payload(
                        chunk,
                        local_anchors,
                        model=settings.model,
                        first_page=first_page,
                        page_count=page_count,
                        index_offset=start,
                        disable_thinking=disable_thinking,
                    ),
                    api_key=api_key,
                    timeout_seconds=timeout_seconds,
                    batch=label,
                )
            except _ParameterRejected:
                disable_thinking = False
                if on_progress is not None:
                    on_progress("该端点不支持关闭思考的参数，已自动改用默认设置重试…")
                continue
            break
        requests += 1
        try:
            reply_items, reply_changes = parse_audit_reply(raw, expected=len(chunk))
        except TitleRepairError:
            # 真实书籍的目录很脏，模型偶尔会自己"顺手"删掉几条。拆半重试比整批作废好。
            if end - start > 1 and depth < 3:
                middle = (start + end) // 2
                if on_progress is not None:
                    on_progress(
                        f"{label} 的 AI 返回条数不符，已自动拆成两半重试"
                        f"（{start + 1}-{middle} / {middle + 1}-{end}）…"
                    )
                process(start, middle, depth + 1)
                process(middle, end, depth + 1)
                return
            raise
        merged, chunk_pending, chunk_suspicions, titles, levels, lost, deep = merge_audit(
            chunk,
            reply_items,
            reply_changes,
            anchors=local_anchors,
            first_page=first_page,
            page_count=page_count,
            index_offset=start,
        )
        titles_changed += titles
        levels_changed += levels
        substantive += deep
        dropped += lost
        repaired.extend(merged)
        pending.extend(chunk_pending)
        suspicions.extend(chunk_suspicions)
        raws.append(raw)

    try:
        for number, (start, end) in enumerate(spans, start=1):
            if on_progress is not None:
                on_progress(
                    f"正在校对第 {number}/{len(spans)} 批"
                    f"（第 {start + 1}-{end} 条，共 {end - start} 条）…"
                )
            process(start, end)
    finally:
        if owned:
            http.close()

    notes = _describe(
        titles_changed,
        levels_changed,
        pending,
        anchors,
        dropped,
        len(spans),
        suspicions,
        len(items),
        substantive,
    )
    if requests > len(spans):
        notes += f"（模型有几次返回的条数不符，已自动拆成 {requests} 次请求完成）"
    for shift in detect_offset_shifts(anchors):
        notes += f" {shift.summary}"
    return AuditOutcome(
        candidates=tuple(repaired),
        anchors=anchors,
        pending=tuple(pending),
        notes=notes,
        raw="\n".join(raws),
        suspicions=tuple(suspicions),
    )


def _describe(
    titles_changed: int,
    levels_changed: int,
    pending: Sequence[PendingChange],
    anchors: Sequence[PageAnchor],
    dropped: int,
    batches: int,
    suspicions: Sequence[PageSuspicion] = (),
    total: int = 0,
    substantive: int = 0,
) -> str:
    if not titles_changed and not levels_changed:
        notes = "AI 没有改动任何标题或层级（原文可能已经干净）。"
    else:
        notes = f"AI 修正了 {titles_changed} 条标题、{levels_changed} 条层级。"
        if total >= BIG_REWRITE_MINIMUM and substantive > total * BIG_REWRITE_SHARE:
            # 实测模型会"顺手"按自己的理解重排/补写标题，实质改得越多越要抽查。
            # 只去掉引线点/标点的清理不算——那种改动再多也是正常的。
            notes += (
                f"注意：{total} 条里有 {substantive} 条标题被**实质性改写**（不只是去引线点），"
                "比例很高——请重点抽查几条（点条目看预览），若发现它凭空补写或把标题整体错位，"
                "请点「撤销 AI 校对」后改用「批量调整」手工处理。"
            )
    page_pending = [item for item in pending if item.kind == PAGE]
    others = [item for item in pending if item.kind != PAGE]
    if page_pending:
        verified = sum(1 for item in page_pending if item.verified)
        notes += (
            f"另有 {len(page_pending)} 条页码建议（其中 {verified} 条已由本机页眉/页脚核验，"
            "默认勾选）。"
        )
    if others:
        notes += f"还有 {len(others)} 条增删建议。"
    if page_pending or others:
        notes += "这些建议都还没有生效，请在「AI 校对结果」窗口里勾选后再应用。"
    if anchor_moved := [a for a in anchors if a.status == MOVED and a.found_page]:
        # 有本机证据的页码建议一定要说清来源，免得用户以为又是 AI 猜的。
        notes += f"（{len(anchor_moved)} 条页码建议来自本机读到的页眉/页脚，不是 AI 猜的。）"
    if anchors:
        confirmed = sum(1 for anchor in anchors if anchor.status == CONFIRMED)
        unverified = sum(1 for anchor in anchors if anchor.status == UNKNOWN)
        notes += (
            f"（本机核对：{confirmed} 条跳转目标与页眉/页脚印的页码一致，"
            f"{unverified} 条没有可核验的页码。）"
        )
    if suspicions:
        listed = "、".join(f"第 {item.index + 1} 条" for item in suspicions[:5])
        more = f" 等 {len(suspicions)} 条" if len(suspicions) > 5 else ""
        notes += (
            f"AI 另外觉得 {listed}{more} 的页码可疑，但它没有提供数字（页码只能由本机证据给出）——"
            "请点开这些条目自己对照页脚确认。"
        )
    if dropped:
        notes += f"（{dropped} 条 AI 建议格式不合法，已丢弃）"
    if batches > 1:
        notes += f"（分 {batches} 批完成）"
    return notes


def _chunk_spans(count: int, size: int) -> list[tuple[int, int]]:
    return [(start, min(count, start + size)) for start in range(0, count, size)]


def _as_int(value: object) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _printed_page(value: object) -> int | None:
    """模型给的印刷页码；不合法一律当"没有建议"。"""

    number = _as_int(value)
    if number is None or number < 1:
        return None
    return number
