"""Use a text LLM to clean up TOC titles extracted from a text layer.

Text-layer extraction is fast but noisy: rendered PDFs often hand back dot
leaders, ellipsis noise, wrapped fragments and OCR-ish confusions.  This module
sends **titles and levels only** (never page images, never page numbers) to an
OpenAI-compatible chat endpoint and merges the reply back onto the existing
candidates.

The merge is deliberately conservative: the model may rewrite a title and
suggest a level, but the **page numbers always come from the parse**, so a bad
model reply cannot silently break every bookmark's target.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any

import httpx

from pdf_book_tool.domain.provider_settings import ProviderSettings
from pdf_book_tool.domain.toc import TocCandidate

MAXIMUM_LEVEL = 6
DEFAULT_TIMEOUT_SECONDS = 180.0
#: 一次请求最多带多少条标题。大书拆成几批，单批更快、失败也只损失这一批。
DEFAULT_CHUNK_SIZE = 40
#: 输出上限：给每条的 JSON 留足空间，同时防止模型无限"思考"。
MAXIMUM_OUTPUT_TOKENS = 8192
#: 会"思考"的模型（如 Qwen3 系列）在这种批量改写任务上会拖很久；这个字段用来
#: 关掉思考。不是所有 OpenAI 兼容端点都认它，所以被拒时会自动退回不带该字段。
THINKING_FIELD = "enable_thinking"


class _ParameterRejected(RuntimeError):
    """The endpoint refused an extra body field we sent."""


def _looks_like_parameter_rejection(body: str) -> bool:
    """Is this 400 about our extra field rather than about the request itself?"""

    lowered = body.lower()
    return any(
        token in lowered
        for token in (
            THINKING_FIELD,
            "unknown parameter",
            "unrecognized",
            "unsupported parameter",
            "invalid_parameter",
            "extra fields",
        )
    )


def _output_budget(count: int) -> int:
    """Cap the reply length so a chatty model cannot stall the request."""

    return max(256, min(MAXIMUM_OUTPUT_TOKENS, 256 + 64 * int(count)))

SYSTEM_PROMPT = (
    "你是中文图书目录的校对助手。你只输出 JSON，不解释、不加注释、不用代码块。"
)

USER_TEMPLATE = """下面是从扫描件/文本层提取出的图书目录条目（共 {count} 条，顺序即书的顺序）。
请逐条修正标题：
1. 去掉标题里的引线点、省略号（...、……、⋯⋯）、页码残留、多余空格与首尾符号；
2. 修正明显的识别错字（例如“第-章”应为“第一章”）；中文数字与标点按书名习惯统一；
3. 给出层级 level：章/编/篇/部/卷＝1，节或“一、二、”＝2，更细一级＝3，最多 {maximum_level}；
4. **绝对不要增删条目、不要改动页码、不要调整顺序**，输出条数必须与输入完全相同。

输出格式（只输出这个 JSON 对象）：
{{"items": [{{"title": "第一章　绪论", "level": 1}}, ...]}}

输入条目：
{payload}"""


class TitleRepairError(RuntimeError):
    """Raised when the titles could not be repaired."""


def connection_hint(url: str) -> str:
    """Explain the network context so a failure is actionable, not just "失败"."""

    proxies = {
        key: value
        for key, value in os.environ.items()
        if key.lower() in {"all_proxy", "https_proxy", "http_proxy"} and value
    }
    lines = [f"目标地址：{url}"]
    if proxies:
        lines.append("当前环境代理：" + "；".join(f"{k}={v}" for k, v in sorted(proxies.items())))
        lines.append(
            "如果这些代理没有运行、或代理无法访问该地址，请关闭代理环境变量（或改用能访问的地址）后重试。"
        )
    else:
        lines.append("当前未设置代理环境变量；若本机需要代理才能访问外网，请设置 HTTPS_PROXY。")
    return "\n".join(lines)


@dataclass(frozen=True)
class RepairOutcome:
    """Repaired candidates plus a human summary of what changed."""

    candidates: tuple[TocCandidate, ...]
    notes: str
    raw: str


def build_repair_payload(
    candidates: Sequence[TocCandidate], *, model: str, disable_thinking: bool = True
) -> dict[str, object]:
    """Build the chat request: text-only, no images, no page numbers sent."""

    items = [{"index": index, "title": item.title} for index, item in enumerate(candidates)]
    payload = json.dumps(items, ensure_ascii=False)
    body: dict[str, object] = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": USER_TEMPLATE.format(
                    count=len(items),
                    maximum_level=MAXIMUM_LEVEL,
                    payload=payload,
                ),
            },
        ],
        "temperature": 0,
        "max_tokens": _output_budget(len(items)),
        "response_format": {"type": "json_object"},
    }
    if disable_thinking:
        body[THINKING_FIELD] = False
    return body


def parse_repair_reply(text: str, *, expected: int) -> tuple[dict[str, Any], ...]:
    """Read the model's ``items`` array, tolerating code fences and stray prose."""

    data = _load_json_object(text)
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise TitleRepairError("AI 返回的内容里没有 items 数组（标题未修改）")
    if expected and len(items) != expected:
        raise TitleRepairError(
            f"AI 返回了 {len(items)} 条，与输入的 {expected} 条不一致（标题未修改）——"
            "请重试，或改用另一条识别方式。"
        )
    return tuple(item for item in items if isinstance(item, dict))


def merge_repair(
    candidates: Sequence[TocCandidate],
    items: Sequence[dict[str, Any]],
) -> tuple[tuple[TocCandidate, ...], str]:
    """Apply the model's titles/levels to *candidates*, keeping our page numbers."""

    if len(items) != len(candidates):
        raise TitleRepairError("AI 条目数与原条目数不一致（标题未修改）")
    merged: list[TocCandidate] = []
    titles_changed = 0
    levels_changed = 0
    skipped = 0
    for index, (current, item) in enumerate(zip(candidates, items)):
        title = str(item.get("title") or "").strip()
        if not title:
            skipped += 1
            title = current.title
        level = _as_level(item.get("level"), current.level)
        if title != current.title:
            titles_changed += 1
        if level != current.level:
            levels_changed += 1
        changed = title != current.title or level != current.level
        merged.append(
            replace(
                current,
                title=title,
                level=level,
                # Rewritten rows must be re-confirmed by the user before writing.
                reviewed=False if changed else current.reviewed,
            )
        )
    notes = f"AI 修正了 {titles_changed} 条标题、{levels_changed} 条层级；页码未改动。"
    if skipped:
        notes += f"（{skipped} 条标题为空，已保留原值）"
    if not titles_changed and not levels_changed:
        notes = "AI 没有改动任何标题或层级（原文可能已经干净）。"
    return tuple(merged), notes


def repair_titles(
    candidates: Sequence[TocCandidate],
    *,
    settings: ProviderSettings,
    api_key: str,
    client: httpx.Client | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    on_progress: Callable[[str], None] | None = None,
) -> RepairOutcome:
    """Repair titles in batches so a long list cannot stall one request.

    A whole book's TOC can be 100+ entries; sending them at once makes chatty
    models slow enough to hit the read timeout.  Batches keep each request fast
    and report progress between them.
    """

    items = tuple(candidates)
    if not items:
        raise TitleRepairError("还没有可修正的条目")
    if not api_key:
        raise TitleRepairError("没有可用的 API 密钥；请在设置里重新保存密钥")
    if timeout_seconds <= 0:
        raise TitleRepairError("超时设置必须为正数")

    spans = _chunk_spans(len(items), max(1, int(chunk_size)))
    owned = client is None
    http = client or httpx.Client()
    repaired: list[TocCandidate] = []
    raws: list[str] = []
    titles_changed = 0
    levels_changed = 0
    disable_thinking = True
    try:
        for number, (start, end) in enumerate(spans, start=1):
            if on_progress is not None:
                on_progress(
                    f"正在修正第 {number}/{len(spans)} 批"
                    f"（第 {start + 1}-{end} 条，共 {end - start} 条）…"
                )
            chunk = items[start:end]
            while True:
                try:
                    raw = _post_for_repair(
                        http,
                        url=settings.chat_completions_url,
                        payload=build_repair_payload(
                            chunk, model=settings.model, disable_thinking=disable_thinking
                        ),
                        api_key=api_key,
                        timeout_seconds=timeout_seconds,
                        batch=f"第 {number}/{len(spans)} 批",
                    )
                except _ParameterRejected:
                    # 这个端点不认 enable_thinking：去掉它重来，并记住以后都不带。
                    disable_thinking = False
                    if on_progress is not None:
                        on_progress("该端点不支持关闭思考的参数，已自动改用默认设置重试…")
                    continue
                break
            reply = parse_repair_reply(raw, expected=len(chunk))
            merged, _notes = merge_repair(chunk, reply)
            titles_changed += sum(1 for old, new in zip(chunk, merged) if old.title != new.title)
            levels_changed += sum(1 for old, new in zip(chunk, merged) if old.level != new.level)
            repaired.extend(merged)
            raws.append(raw)
    finally:
        if owned:
            http.close()

    if not titles_changed and not levels_changed:
        notes = "AI 没有改动任何标题或层级（原文可能已经干净）。"
    else:
        notes = f"AI 修正了 {titles_changed} 条标题、{levels_changed} 条层级；页码未改动。"
    if len(spans) > 1:
        notes += f"（分 {len(spans)} 批完成）"
    return RepairOutcome(candidates=tuple(repaired), notes=notes, raw="\n".join(raws))


def _chunk_spans(count: int, size: int) -> list[tuple[int, int]]:
    """Half-open index spans for batching."""

    return [(start, min(count, start + size)) for start in range(0, count, size)]


def _post_for_repair(
    http: httpx.Client,
    *,
    url: str,
    payload: dict[str, object],
    api_key: str,
    timeout_seconds: float,
    batch: str,
) -> str:
    """POST one batch; retry once on a timeout (proxies stall occasionally)."""

    last_error: Exception | None = None
    for attempt in (1, 2):
        try:
            response = http.post(
                url,
                headers={"Authorization": f"Bearer {api_key}"},
                json=payload,
                timeout=timeout_seconds,
            )
        except ImportError as exc:
            # httpx 需要 socksio 才能走 SOCKS 代理（本机常见 ALL_PROXY=socks5://…）。
            raise TitleRepairError(
                "无法建立 AI 请求：本机设置了 SOCKS 代理但缺少 socksio 组件。"
                "请执行 pip install \"httpx[socks]\"，或在系统环境变量中取消 ALL_PROXY 的 socks5 设置。"
            ) from exc
        except httpx.TimeoutException as exc:
            last_error = exc
            if attempt == 1:
                continue
        except httpx.HTTPError as exc:
            raise TitleRepairError(
                f"无法连接 AI 服务（{batch}）：{exc}\n\n{connection_hint(url)}"
            ) from exc
        else:
            if response.status_code >= 400:
                body = response.text[:200]
                if _looks_like_parameter_rejection(body):
                    raise _ParameterRejected(body)
                raise TitleRepairError(
                    f"AI 服务返回 HTTP {response.status_code}（{batch}）：{body}"
                )
            return _reply_content(response.json())
    raise TitleRepairError(
        f"读取 AI 响应超时（{batch}，已自动重试一次，每次 {timeout_seconds:.0f} 秒）：{last_error}\n\n"
        "可以试试：① 在设置里换一个更快的模型（例如 qwen-flash，而不是会长时间“思考”的型号）；"
        "② 条目很多时会自动分批，也可以先把目录拆成几段分别修正；"
        "③ 确认代理是否稳定（当前代理见下）。\n\n"
        f"{connection_hint(url)}"
    )


# --------------------------------------------------------------------- internals


def ping_endpoint(
    *,
    settings: ProviderSettings,
    api_key: str,
    client: httpx.Client | None = None,
    timeout_seconds: float = 30.0,
) -> str:
    """Send one tiny request to prove the endpoint + key work. Returns a summary.

    Used by the settings dialog's 「测试连接」 button so a failure is diagnosed
    before the user spends time on a big recognition run.
    """

    if not settings.model:
        raise TitleRepairError("还没有填写模型名")
    if not api_key:
        raise TitleRepairError("没有可用的 API 密钥；请粘贴密钥，或先保存一次再测试")
    payload = {
        "model": settings.model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
    }
    owned = client is None
    http = client or httpx.Client()
    try:
        response = http.post(
            settings.chat_completions_url,
            headers={"Authorization": f"Bearer {api_key}"},
            json=payload,
            timeout=timeout_seconds,
        )
    except ImportError as exc:
        raise TitleRepairError(
            "无法建立请求：本机设置了 SOCKS 代理但缺少 socksio 组件"
            "（pip install \"httpx[socks]\"）。"
        ) from exc
    except httpx.HTTPError as exc:
        raise TitleRepairError(
            f"无法连接：{exc}\n\n{connection_hint(settings.chat_completions_url)}"
        ) from exc
    finally:
        if owned:
            http.close()

    if response.status_code >= 400:
        detail = response.text[:200]
        extra = ""
        if response.status_code in (401, 403):
            extra = "\n（密钥被拒绝：请确认密钥正确、且属于这个服务）"
        elif response.status_code == 404:
            extra = "\n（地址可能不对：OpenAI 兼容接口通常以 /v1 结尾）"
        elif response.status_code == 400 and "model" in detail.lower():
            extra = "\n（模型名可能不对：请填该服务支持的模型，例如 qwen-flash / qwen-plus）"
        raise TitleRepairError(f"服务返回 HTTP {response.status_code}：{detail}{extra}")
    return f"连接成功（HTTP {response.status_code}）：模型 {settings.model} 可用。"


def _reply_content(response: object) -> str:
    try:
        return str(response["choices"][0]["message"]["content"])  # type: ignore[index]
    except (KeyError, IndexError, TypeError) as exc:
        raise TitleRepairError("AI 服务的响应里没有 message.content") from exc


def _load_json_object(text: str) -> dict[str, Any]:
    """Parse a JSON object out of a reply that may carry fences or prose."""

    cleaned = str(text).strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        _, _, cleaned = cleaned.partition("\n")
        cleaned = cleaned.rsplit("```", 1)[0]
    cleaned = cleaned.strip()
    candidates = [cleaned]
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start >= 0 and end > start:
        candidates.append(cleaned[start : end + 1])
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    raise TitleRepairError("AI 返回的内容不是合法 JSON（标题未修改）")


def _as_level(value: object, fallback: int) -> int:
    try:
        level = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return fallback
    if not 1 <= level <= MAXIMUM_LEVEL:
        return fallback
    return level
