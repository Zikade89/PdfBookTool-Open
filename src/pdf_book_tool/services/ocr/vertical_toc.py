"""竖排/古籍目录：云端多模态模型 + 竖排专用提示词。

竖排古籍这类影印本目录是**竖排、从右到左、繁体**，而且往往是把每个字单独
定位的 OCR 文本层（按列读取，字序被打乱），所以「文本层」「文本整理」都读不出页码。
例如一组竖排目录页面：

- 图像 + 竖排提示词 + `qwen3-vl-plus` → 条目与页码都对得上（《学籥》两页 18 条、
  《阳明学述要》两页 10 条，页码单调递增且与页脚印码一致）；
- 同一提示词交给纯文本模型（`qwen-flash`）→ 0 条或凭空编造的英文目录；
- 先 OCR 转写再让文本模型整理 → 条目重复、页码错位（不采用）。

因此这条路线的做法是：**逐页渲染成图片 → 每页一次请求（专用提示词）→ 解析成条目**。
提示词里写死了三件事：照抄原文汉字、页码看不清就填 null 绝不许猜、不许用模型自己
对这本书已知的内容补写或重排。
"""

from __future__ import annotations

import base64
import json
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import fitz
import httpx

from pdf_book_tool.domain.provider_settings import ProviderSettings, is_loopback_url  # noqa: E402, F401
from pdf_book_tool.domain.toc import TocCandidate, split_trailing_page_slash
from pdf_book_tool.services.ocr.skill_toc import TocOcrCancelled, TocOcrError

#: 渲染倍率：竖排小字要 200 dpi 才读得稳（实测 150 dpi 会漏字）。
VERTICAL_DPI = 200
#: 一次请求带几页图。实测《学籥》的目录跨两页，**一次请求带两页**时模型能靠上下文
#: 把「栏顶只印百位数」的页码读全（115/131/199/219 全对），拆成一页一请求时同一本
#: 书会把 115 读成 15——所以按批发送，别退化成逐页。
VERTICAL_BATCH_PAGES = 3
#: 本机推理服务（vLLM 的 OpenAI 兼容端点）一次只能带一张图：同一次请求里放两页会被
#: 服务端拒绝（`Cannot merge different batch sizes for modality='image'`，2026-10-11 实测
#: PaddleOCR-VL-1.6-0.9B / genai_server）。所以本机地址自动退成一页一请求。
VERTICAL_LOCAL_BATCH_PAGES = 1
#: 实测可用的多模态模型（本机 key 上 qwen-vl-max / qwen2.5-vl-* 都返回 404/403）。
DEFAULT_VERTICAL_MODEL = "qwen3-vl-plus"
#: 云端一次请求实测 30–60 秒；给到 120 秒足够，卡住也能在 2 分钟内报错而不是干等 5 分钟。
REQUEST_TIMEOUT = 120.0
#: 本机推理服务（0.9B）慢一些，但也不能无限等。
LOCAL_REQUEST_TIMEOUT = 240.0
MAXIMUM_LEVEL = 6

ProgressCallback = Callable[[str], None]

VERTICAL_PROMPT = """这本书是竖排、从右到左、繁体字的旧书（影印本）目录页。下面可能一次给你同一本书连续的几页目录，请按「先给的那页在前」的顺序输出。
只输出一个 JSON 对象：{"entries":[{"title":"…","level":1,"page":12,"confidence":0.9}]}
规则：
1. title 照抄书上原文的汉字（保持繁体，不要转简体、不要加书名号或空格），去掉引线点、省略号与装饰符号；整页是竖排多列时按「从右到左、每列自上而下」的阅读顺序排列。
2. page 是**书上印的页码**（汉字数字要转成阿拉伯数字，例如「七」→7）；看不清、被裁掉或是罗马数字就填 null，**绝不允许猜测或推算**。
3. 条目前面的编号（一、二、三…或 1. 2. 3.）只是顺序号，**不是页码**，别把它写进 page；页码通常印在标题右侧或另一栏。
4. 古籍目录常把「百位数」只印在整栏顶端一次（栏顶印「一」，下面写「15」，实际是 115；栏顶印「二」表示那一栏都是 200 多页）。判断时要结合栏顶/页端的那个数字，以及前后条目页码递增的规律；仍然拿不准就把 page 填 null。
5. level：卷/篇/部为 1，章为 2，节/子目为 3。
6. 不要凭借你对这本书已知的内容补写、改写或重排标题，不要增删条目；只做「读图 → 逐条抄录」。
7. confidence 是 0~1 的小数，表示你对这条 title+page 的把握。
8. 如果这一页不是目录页，就跳过它的条目继续读下一页。
"""

CORRECTION_PROMPT = """这是一页竖排、从右到左、繁体字的影印目录页。请只根据图片核对，不要使用对这本书的先知。
图片是竖排/繁体影印目录页，照抄原文汉字，不要转简体、不要改写。
下面是机器上一次读出来的结果，请逐条核对并改正：标题抄错、页码读错/相邻串行、层级错误、把正文行当成条目的，都要改掉。
页码看不清就填 null，绝不许猜；条目序号（一、二、三…）不是页码；栏顶只印百位数的要结合栏顶判断。
允许删除明显不是条目的行（用 "drop": true 表示），也允许补上图上明显漏掉的条目；但不许用对这本书的先知编造。
只输出 JSON：{"entries":[{"title":"…","level":1,"page":115,"confidence":0.9,"drop":false}]}。
page 用书上印的页码；看不清时用 null。当前图片对应 PDF 第 {pdf_page} 页。

机器上一次的结果（上一次的结果）：
{previous}
"""


@dataclass(frozen=True)
class VerticalPageResult:
    """One request (a batch of consecutive TOC pages) and its outcome."""

    pages: tuple[int, ...]
    entries: int
    error: str | None = None
    reply: str = ""


@dataclass(frozen=True)
class VerticalOcrResult:
    """Reviewable candidates plus what the cloud actually returned."""

    candidates: tuple[TocCandidate, ...]
    source: str
    model: str
    pages: tuple[int, ...]
    raw_text: str
    per_page: tuple[VerticalPageResult, ...] = ()


def render_page_png(pdf: Path, page_number: int, *, dpi: int = VERTICAL_DPI) -> bytes:
    """Render one page to PNG bytes (only the requested page is ever rendered)."""

    with fitz.open(Path(pdf)) as document:
        if not 1 <= int(page_number) <= document.page_count:
            raise TocOcrError(f"目录页 {page_number} 超出这本 PDF 的页数范围")
        scale = dpi / 72
        page = document.load_page(int(page_number) - 1)
        return page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False).tobytes("png")


def parse_entries_reply(reply: str) -> tuple[dict, ...]:
    """Read the model's JSON out of a reply, tolerating fences and chatter."""

    text = str(reply or "")
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < 0 or end < start:
        return ()
    try:
        payload = json.loads(text[start : end + 1])
    except ValueError:
        return ()
    rows = payload.get("entries") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        return ()
    return tuple(row for row in rows if isinstance(row, dict))


def candidate_from_row(
    row: dict, *, source: str, first_page: int, page_count: int | None
) -> TocCandidate | None:
    """Turn one model row into a candidate (``page=None`` = 页码待确认)."""

    title = " ".join(str(row.get("title") or "").split())
    title = title.strip(" .·・…⋯、,，:;；-—_")
    title, slash_page = split_trailing_page_slash(title)
    if not title:
        return None
    try:
        level = int(row.get("level") or 1)
    except (TypeError, ValueError):
        level = 1
    level = max(1, min(level, MAXIMUM_LEVEL))

    printed = row.get("page")
    try:
        printed = int(printed) if printed is not None and str(printed).strip() != "" else None
    except (TypeError, ValueError):
        printed = None
    if printed is None:
        printed = slash_page
    pdf_page = None if printed is None or printed < 1 else printed + int(first_page) - 1

    confidence = row.get("confidence")
    try:
        confidence = float(confidence) if confidence is not None else None
    except (TypeError, ValueError):
        confidence = None
    if confidence is not None and not 0.0 <= confidence <= 1.0:
        confidence = None
    return TocCandidate(
        title=title,
        level=level,
        page=pdf_page,
        confidence=confidence,
        source=source,
    )


def recognise_vertical_toc(
    *,
    pdf: Path,
    toc_pages: Sequence[int],
    first_page: int,
    settings: ProviderSettings,
    api_key: str,
    model: str = DEFAULT_VERTICAL_MODEL,
    page_count: int | None = None,
    client: httpx.Client | None = None,
    cancel: threading.Event | None = None,
    progress: ProgressCallback | None = None,
    timeout: float | None = None,
) -> VerticalOcrResult:
    """Read the vertical TOC pages in the cloud and return reviewable candidates."""

    pages = tuple(sorted({int(page) for page in toc_pages}))
    if not pages:
        raise TocOcrError("请先指定至少一个目录页")
    if not api_key and not is_loopback_url(settings.api_base_url):
        raise TocOcrError(
            "这条路线需要绑定视觉 API 密钥（设置 → 远程识别）；"
            "如果指向的是本机推理服务（127.0.0.1），可以留空不填密钥"
        )
    if not str(model).strip():
        raise TocOcrError("请先在设置里填写「竖排/古籍识别用模型」（例如 qwen3-vl-plus）")
    if timeout is None:
        timeout = LOCAL_REQUEST_TIMEOUT if is_loopback_url(settings.api_base_url) else REQUEST_TIMEOUT

    owned_client = client is None
    active = client or httpx.Client(timeout=timeout)
    results: list[VerticalPageResult] = []
    candidates: list[TocCandidate] = []
    replies: list[str] = []
    source = f"vertical-cloud:{model}"
    batch_size = VERTICAL_LOCAL_BATCH_PAGES if is_loopback_url(settings.api_base_url) else VERTICAL_BATCH_PAGES
    batches = [pages[start : start + batch_size] for start in range(0, len(pages), batch_size)]
    try:
        for index, batch in enumerate(batches, 1):
            if cancel is not None and cancel.is_set():
                raise TocOcrCancelled("已取消识别")
            if progress is not None:
                where = (
                    f"PDF 第 {batch[0]} 页"
                    if len(batch) == 1
                    else f"PDF 第 {batch[0]}–{batch[-1]} 页"
                )
                progress(f"{model} 正在读目录第 {index}/{len(batches)} 批（{where}）…")
            try:
                reply = _call_batch(
                    active,
                    settings=settings,
                    api_key=api_key,
                    model=model,
                    images=[render_page_png(pdf, page) for page in batch],
                    timeout=timeout,
                )
            except (httpx.HTTPError, TocOcrError) as exc:
                results.append(VerticalPageResult(pages=batch, entries=0, error=str(exc)))
                continue
            rows = parse_entries_reply(reply)
            replies.append(reply)
            batch_candidates = [
                candidate
                for row in rows
                if (
                    candidate := candidate_from_row(
                        row, source=source, first_page=first_page, page_count=page_count
                    )
                )
                is not None
            ]
            candidates.extend(batch_candidates)
            results.append(
                VerticalPageResult(pages=batch, entries=len(batch_candidates), reply=reply)
            )

        if not candidates:
            reason = next((item.error for item in results if item.error), None)
            hint = (
                f"（第一个失败原因：{reason}）"
                if reason
                else "（模型没有返回可用的条目：检查模型名是否支持看图，例如 qwen3-vl-plus）"
            )
            raise TocOcrError(f"竖排/古籍识别没有拿到条目{hint}")
        # 模型可能按批次分别返回目录片段；合并后才按 PDF 页排序，Python 的
        # 稳定排序会保留同一页（以及页码缺失项）的模型原始相对顺序。
        candidates.sort(
            key=lambda candidate: (
                candidate.page is None,
                candidate.page if candidate.page is not None else 0,
            )
        )
        return VerticalOcrResult(
            candidates=tuple(candidates),
            source=source,
            model=model,
            pages=pages,
            raw_text="\n\n".join(replies),
            per_page=tuple(results),
        )
    finally:
        if owned_client:
            active.close()


def correct_entries(
    *,
    pdf: Path,
    entries: Sequence[TocCandidate],
    settings: ProviderSettings,
    api_key: str,
    model: str = DEFAULT_VERTICAL_MODEL,
    page_count: int | None = None,
    cancel: threading.Event | None = None,
    progress: ProgressCallback | None = None,
    client: httpx.Client | None = None,
    timeout: float | None = None,
    first_page: int = 1,
) -> tuple[TocCandidate, ...]:
    """Re-read the selected entries' PDF pages with image plus correction context."""

    if not entries:
        raise TocOcrError("请先指定要校正的条目")
    if not api_key and not is_loopback_url(settings.api_base_url):
        raise TocOcrError("这条路线需要绑定视觉 API 密钥；本机服务可以留空")
    if not str(model).strip():
        raise TocOcrError("请先填写竖排/古籍识别用模型")
    if timeout is None:
        timeout = LOCAL_REQUEST_TIMEOUT if is_loopback_url(settings.api_base_url) else REQUEST_TIMEOUT

    pages = tuple(sorted({int(row.page) for row in entries if row.page is not None}))
    if not pages:
        raise TocOcrError("选中的条目没有有效的 PDF 页码")
    if page_count is not None and any(page < 1 or page > int(page_count) for page in pages):
        raise TocOcrError("选中的条目有页码超出本书范围")
    owned_client = client is None
    active = client or httpx.Client(timeout=timeout)
    source = f"vertical-corrected:{model}"
    corrected: list[TocCandidate] = []
    had_reply = False
    try:
        for index, page in enumerate(pages, 1):
            if cancel is not None and cancel.is_set():
                raise TocOcrCancelled("已取消校正")
            page_entries = [row for row in entries if row.page == page]
            previous = json.dumps(
                [{"title": row.title, "level": row.level, "page": row.page,
                  "confidence": row.confidence, "drop": False} for row in page_entries],
                ensure_ascii=False,
            )
            prompt = CORRECTION_PROMPT.replace("{pdf_page}", str(page)).replace("{previous}", previous)
            if progress is not None:
                progress(f"{model} 正在校正第 {index}/{len(pages)} 页（PDF 第 {page} 页）…")
            reply = _call_batch(
                active,
                settings=settings,
                api_key=api_key,
                model=model,
                images=[render_page_png(pdf, page, dpi=VERTICAL_DPI)],
                timeout=timeout,
                prompt=prompt,
            )
            rows = parse_entries_reply(reply)
            had_reply = True
            corrected.extend(
                candidate
                for row in rows
                if not bool(row.get("drop"))
                if (candidate := candidate_from_row(
                    row, source=source, first_page=first_page, page_count=page_count
                )) is not None
            )
    finally:
        if owned_client:
            active.close()
    if not had_reply:
        raise TocOcrError("校正模型没有返回结果")
    # 用户症状：模型看图时把邻页一行也带回来，合并后出现重复目录条目。
    unique: list[TocCandidate] = []
    seen: set[tuple[str, int, int | None]] = set()
    for row in corrected:
        key = (row.title, row.level, row.page)
        if key not in seen:
            seen.add(key)
            unique.append(row)
    unique.sort(key=lambda row: (row.page is None, row.page if row.page is not None else 0))
    return tuple(unique)


STRUCTURE_PROMPT = """下面是从**竖排繁体古籍目录页**用 OCR 得到的文字（可能一行一个标题、下一行才是页码，也可能整段连在一起；页码可能是汉字数字，例如「一一五」=115）。
请把它整理成目录条目，只输出一个 JSON 对象：{"entries":[{"title":"…","level":1,"page":115,"confidence":0.9}]}
规则：
1. title 用原文汉字（保持繁体），去掉条目前的顺序号（一、二、三…）与装饰符号。
2. page 取**紧邻该标题的那个页码**，汉字数字转成阿拉伯数字；找不到就填 null，**绝不允许猜测或推算**（实测提醒：如果某几行的页码在原文里整个缺失，模型会把下一段的页码挪用过来——所以这里宁可留空）。
3. 顺序号（一、二、三…）本身不是页码，别把它当 page。
4. level：卷/篇/部为 1，章为 2，节/子目为 3；不确定就都用 1。
5. 不要增删条目、不要重排、不要用你对这本书已知的内容补写标题；按原文顺序输出。
OCR 原文如下：
---
{text}
---
"""

CORRECTION_CONTEXT_PROMPT = """
上一次工作台读出的条目如下。请逐条对照 OCR 原文核对并修正：允许 drop 明显错误项，也允许补上漏掉的项；不要因为上一次有某条就强行保留，页码找不到仍填 null。
---
{correction_context}
---
"""


def structure_transcript(
    text: str,
    *,
    settings: ProviderSettings,
    api_key: str,
    model: str,
    first_page: int,
    page_count: int | None = None,
    client: httpx.Client | None = None,
    prompt: str = STRUCTURE_PROMPT,
    timeout: float = REQUEST_TIMEOUT,
    correction_context: Sequence[TocCandidate] = (),
    source: str | None = None,
    cancel: threading.Event | None = None,
) -> tuple[TocCandidate, ...]:
    """Turn raw OCR text (竖排目录常见形态) into reviewable candidates.

    这一步不需要看图：OCR 已经跑完，缺的只是「把标题和页码对上」。用文本模型即可，
    所以本机 PaddleOCR-VL / 云端 PaddleOCR API 的原文都能走这里。
    """

    body = str(text or "").strip()
    if not body:
        raise TocOcrError("没有可供整理的识别文本（先跑一次识别）")
    if not api_key and not is_loopback_url(settings.api_base_url):
        raise TocOcrError("整理识别文本需要一个文本模型接口：请先绑定视觉 API 密钥")
    if cancel is not None and cancel.is_set():
        raise TocOcrCancelled("已取消识别")
    owned = client is None
    active = client or httpx.Client(timeout=timeout)
    context = tuple(correction_context)
    context_text = ""
    if context:
        context_text = CORRECTION_CONTEXT_PROMPT.format(
            correction_context=json.dumps(
                [{"title": row.title, "level": row.level, "page": row.page} for row in context],
                ensure_ascii=False,
            )
        )
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        response = active.post(
            settings.chat_completions_url,
            headers=headers,
            json={
                "model": model,
                "messages": [{"role": "user", "content": prompt.replace("{text}", body[:12000]) + context_text}],
                "temperature": 0,
            },
            timeout=timeout,
        )
    except httpx.HTTPError as exc:
        raise TocOcrError(f"连接整理用的模型失败：{exc}") from exc
    finally:
        if owned:
            active.close()
    if cancel is not None and cancel.is_set():
        raise TocOcrCancelled("已取消识别")
    if response.status_code != 200:
        raise TocOcrError(_http_message(response.status_code, response.text, model))
    try:
        reply = str(response.json()["choices"][0]["message"]["content"])
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise TocOcrError(f"整理结果无法解析：{exc}") from exc

    candidates = tuple(
        candidate
        for row in parse_entries_reply(reply)
        if (
            candidate := candidate_from_row(
                row, source=source or f"text-structured:{model}", first_page=first_page, page_count=page_count
            )
        )
        is not None
    )
    if not candidates:
        raise TocOcrError(
            "模型没有从这份文本里整理出条目（可换一个文本模型重试，或改用「文本模式」手工录入）"
        )
    return candidates


def _call_batch(
    client: httpx.Client,
    *,
    settings: ProviderSettings,
    api_key: str,
    model: str,
    images: list[bytes],
    timeout: float,
    prompt: str = VERTICAL_PROMPT,
) -> str:
    """One batch of TOC pages, one request; a 5xx or a connect error is retried once.

    超时**不重试**：重试只会让人多等一倍（用户会以为卡死了），直接报一条能照着做的错。
    """

    content: list[dict] = [{"type": "text", "text": prompt}]
    for image in images:
        content.append(
            {
                "type": "image_url",
                "image_url": {
                    "url": "data:image/png;base64," + base64.b64encode(image).decode("ascii")
                },
            }
        )
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "temperature": 0,
    }
    url = settings.chat_completions_url
    # 本机推理服务（vLLM 的 OpenAI 兼容端点）不校验密钥，没配就不带 Authorization。
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    last_error: Exception | None = None
    for attempt in (1, 2):
        try:
            response = client.post(url, headers=headers, json=payload, timeout=timeout)
        except httpx.TimeoutException as exc:
            raise TocOcrError(
                f"调用 {model} 超时（超过 {int(timeout)} 秒没返回）："
                "检查网络/代理是否稳定，或减少目录页、换更小的模型后重试"
            ) from exc
        except httpx.ConnectError as exc:
            last_error = exc
            if attempt == 1:
                continue
            raise TocOcrError(f"连不上视觉 API：{exc}") from exc
        except httpx.HTTPError as exc:
            last_error = exc
            if attempt == 1:
                continue
            raise TocOcrError(f"连接视觉 API 失败：{exc}") from exc
        if response.status_code == 200:
            try:
                return str(response.json()["choices"][0]["message"]["content"])
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                raise TocOcrError(f"视觉 API 返回的内容无法解析：{exc}") from exc
        if response.status_code >= 500 and attempt == 1:
            last_error = TocOcrError(f"HTTP {response.status_code}")
            continue
        raise TocOcrError(_http_message(response.status_code, response.text, model))
    raise TocOcrError(f"视觉 API 请求失败：{last_error}")


def _http_message(status: int, body: str, model: str) -> str:
    """Turn a status code into something the user can act on."""

    detail = (body or "").strip().replace("\n", " ")[:200]
    if status in (401, 403):
        return f"视觉 API 拒绝访问（HTTP {status}）：检查密钥或账号是否开通了 {model}。{detail}"
    if status == 404:
        return (
            f"模型 {model} 不存在或没开通（HTTP 404）：可在设置里换成 qwen3-vl-plus 等"
            f"支持看图的多模态模型。{detail}"
        )
    if status == 429:
        return f"视觉 API 限流（HTTP 429）：稍后重试或减少目录页。{detail}"
    return f"视觉 API 返回 HTTP {status}：{detail}"
