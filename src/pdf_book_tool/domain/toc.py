"""Domain models for OCR-derived table-of-contents candidates."""

from dataclasses import dataclass
import re


SLASH_PAGE_TAIL = re.compile(r"^(?P<title>.+?)\s*[/／]\s*(?P<page>\d{1,4})\s*$")


def split_trailing_page_slash(title: str, page: int | None = None) -> tuple[str, int | None]:
    """把「题目 作者/210」拆成（「题目 作者」, 210），并清掉标题尾部的斜杠。

    已有页码优先；只处理行尾的斜杠与数字，保留标题中间的斜杠。
    """

    title = " ".join(title.split()).strip()
    match = SLASH_PAGE_TAIL.match(title)
    if match is not None:
        slash_page = int(match.group("page"))
        if page is not None or slash_page >= 1:
            title = match.group("title").rstrip(" .·・…⋯、,，:;；-—_")
            if page is None:
                page = slash_page
    return title.rstrip(" /／").strip(), page


@dataclass(frozen=True)
class TocCandidate:
    """A proposed bookmark that must be reviewed before it can be written."""

    title: str
    level: int
    page: int | None
    confidence: float | None
    source: str
    reviewed: bool = False

    @property
    def page_pending(self) -> bool:
        return self.page is None or int(self.page) < 1
