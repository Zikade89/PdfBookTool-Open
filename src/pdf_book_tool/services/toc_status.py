"""把目录识别脚本的输出行，翻译成"当前用哪个引擎 + 进度百分比"。

脚本（``pdf_toc_qwen.py``）本身会打印它正在走哪条路（文本层 / NDLOCR /
PaddleOCR-VL / 云端 API），以及"Recognizing PDF page X (i/N)"这类逐页计数。
本模块只做一件事：把这些行解析成引擎名与 0–100 的百分比，好让界面显示
"现在在做什么、做到哪了"，而不必让界面懂脚本的内部逻辑。

百分比是**单调递增**的：脚本偶尔重试某页时不会让进度条倒退。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: 百分比分段：粗粒度标记把进度条推到该段的起点，逐页计数在段内推进。
START = 2
TEXT_LAYER = 10
TEXT_LAYER_DONE = 15
NDLOCR = 20
PADDLE_VL = 30
MODEL_BAND = (30, 85)  # (开始, 结束)：逐页计数所在的区间
MODEL_PARSED = 88
LEVELS = 90
BOOKMARKS = 95
SAVED = 98
DONE = 100

ENGINE_AUTO = "自动（本机 PaddleOCR-VL → 云端 API）"

#: 脚本输出 → 引擎名。顺序有意义：先匹配到的胜出。
ENGINE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # “Calling PaddleOCR API (PaddleOCR-VL)…” 同时含两个关键词，云端必须排在前面。
    (re.compile(r"PaddleOCR API|PADDOCR_API_TOKEN", re.IGNORECASE), "云端 PaddleOCR API"),
    (re.compile(r"PaddleOCR-VL", re.IGNORECASE), "本机 PaddleOCR-VL-1.6"),
    (re.compile(r"NDLOCR", re.IGNORECASE), "本机 NDLOCR（日文/竖排）"),
    (re.compile(r"PyMuPDF TOC extraction|local entries", re.IGNORECASE), "本地文本层"),
    (re.compile(r"legacy local PaddleOCR", re.IGNORECASE), "本机 PaddleOCR 2.x"),
)

_PAGE_COUNTER = re.compile(r"\((\d+)\s*/\s*(\d+)\)")

#: 粗粒度标记 → 百分比。用正则匹配脚本的真实输出。
_PHASE_PATTERNS: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"Dry run saved|^Done\b|\bDone:", re.IGNORECASE), DONE),
    (re.compile(r"verified .*bookmarks|Overwrote original", re.IGNORECASE), SAVED),
    (re.compile(r"Building bookmarks|valid bookmarks", re.IGNORECASE), BOOKMARKS),
    (re.compile(r"Fixing hierarchy levels", re.IGNORECASE), LEVELS),
    (re.compile(r"PaddleOCR-VL parsed", re.IGNORECASE), MODEL_PARSED),
    (re.compile(r"Trying local PaddleOCR-VL|Calling PaddleOCR API|Calling .*\.\.\.", re.IGNORECASE), PADDLE_VL),
    (re.compile(r"Trying NDLOCR", re.IGNORECASE), NDLOCR),
    (re.compile(r"Trying local PyMuPDF|got \d+ local entries", re.IGNORECASE), TEXT_LAYER),
    (re.compile(r"Loading local entries JSON", re.IGNORECASE), START),
)


@dataclass(frozen=True)
class StatusUpdate:
    """One parsed status line: what to show, and how far along we are."""

    message: str
    engine: str | None = None
    percent: int = 0
    done: int | None = None
    total: int | None = None


class StatusTracker:
    """Feed raw pipeline lines; read back engine name and percentage."""

    def __init__(self, total_pages: int = 0, *, engine: str | None = None) -> None:
        self.total_pages = max(0, int(total_pages))
        self.engine = engine
        self.percent = 0
        self.done: int | None = None
        self.total: int | None = None

    def feed(self, line: str) -> StatusUpdate | None:
        """Parse one output line; ``None`` when there is nothing new to show."""

        text = " ".join(str(line).split())
        if not text:
            return None

        for pattern, label in ENGINE_PATTERNS:
            if pattern.search(text):
                self.engine = label
                break

        counted = self._page_counter(text)
        percent = counted if counted is not None else self._phase(text)
        if percent is not None:
            # 单调递增：重试或回退都不会让进度条倒退。
            self.percent = max(self.percent, min(100, max(0, percent)))
        return StatusUpdate(
            message=text,
            engine=self.engine,
            percent=self.percent,
            done=self.done,
            total=self.total,
        )

    # ---------------------------------------------------------------- internals

    def _page_counter(self, text: str) -> int | None:
        """Map ``Recognizing PDF page 3 (2/4)`` into the model band."""

        match = _PAGE_COUNTER.search(text)
        if match is None:
            return None
        index, count = int(match.group(1)), int(match.group(2))
        if count <= 0:
            return None
        index = min(max(index, 0), count)
        self.done, self.total = index, count
        start, end = MODEL_BAND
        return round(start + (end - start) * index / count)

    def _phase(self, text: str) -> int | None:
        for pattern, percent in _PHASE_PATTERNS:
            if pattern.search(text):
                return percent
        return None


ENGINE_LABELS = {
    "auto": ENGINE_AUTO,
    "local-paddleocr-vl": "本机 PaddleOCR-VL（只用本机模型）",
    "japanese-ndlocr": "日文/竖排优先：本机 NDLOCR",
    "vertical-cloud": "竖排/古籍：云端视觉 OCR + 专用提示词",
    "cloud-api": "云端 PaddleOCR API",
    "local-text": "本地文本层（最快，扫描件无效）",
    "vision-api": "视觉大模型 API（OpenAI 兼容）",
}


def describe_engine(engine: str, *, total_pages: int = 0) -> str:
    """Human label for the engine that was chosen for this run."""

    label = ENGINE_LABELS.get(engine, engine or ENGINE_AUTO)
    if total_pages > 0 and engine in ("vision-api", "vertical-cloud"):
        return f"{label} · 共 {total_pages} 页"
    return label
