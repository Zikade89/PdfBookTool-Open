# -*- coding: utf-8 -*-
"""Add PDF bookmarks from table-of-contents pages.

Prefer caller-provided entries or fast PyMuPDF text extraction. For scanned
TOC pages, try the installed local PaddleOCR-VL-1.6 model before falling back
to the PaddleOCR cloud API. The older local PaddleOCR path is explicit opt-in
only.
"""

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from openai import OpenAI

import fitz  # PyMuPDF
import requests


BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_MODEL = "qwen-vl-plus"
LEVEL_FIX_MODEL = "qwen-plus"
DEFAULT_PADDLE_VL_PYTHON = os.environ.get("PDFBOOKTOOL_PADDLE_PYTHON", sys.executable)
DEFAULT_PADDLE_VL_PYDEPS = os.environ.get("PDFBOOKTOOL_PADDLE_PYDEPS", "")
DEFAULT_PADDLE_VL_MODEL_DIR = os.environ.get("PDFBOOKTOOL_MODEL_HOME", str(Path.home() / ".cache" / "modelscope"))
DEFAULT_PADDLE_VL_TIMEOUT = 900
DEFAULT_PADDLE_VL_ZOOM = 1.5
DEFAULT_PADDLE_VL_MAX_NEW_TOKENS = 2048
DEFAULT_PADDLE_VL_DEVICE = "cpu"
DEFAULT_PADDLE_VL_BACKEND = "local"
DEFAULT_PADDLE_VL_CPU_THREADS = 8
PADDLE_API_URL = "https://paddleocr.aistudio-app.com/api/v2/ocr/jobs"
DEFAULT_PADDLE_API_MODEL = "PaddleOCR-VL-1.6"
DEFAULT_PADDLE_API_POLL_INTERVAL = 5.0
DEFAULT_PADDLE_API_TIMEOUT = 1200
DEFAULT_PADDLE_API_SECRET_FILE = Path.home() / ".secrets" / "paddleocr.env"
DEFAULT_NDLOCR_PYTHON = os.environ.get("PDFBOOKTOOL_NDLOCR_PYTHON", sys.executable)
#: 助手脚本的兜底路径。正常情况会和主脚本放在同一目录（随程序发布），自动优先用它。
#: 注意：技能仓库是**平的**（一层一个技能目录），旧版误写成 ...\skills\productivity\...。
DEFAULT_NDLOCR_HELPER = str(Path(__file__).with_name("ocr_pdf_with_ndlocr.py"))
LEGACY_NDLOCR_HELPERS = ()
DEFAULT_NDLOCR_TIMEOUT = 1800


def resolve_ndlocr_helper(configured=None):
    """Find the NDLOCR helper script.

    Order: explicit path → next to this script (the copy that ships with the
    application) → the skill directory → the old, wrong ``productivity/`` path.
    The per-directory copy is what keeps a migrated build working without the
    user's skill folders.
    """

    candidates = []
    if configured:
        candidates.append(configured)
    try:
        here = os.path.dirname(os.path.abspath(__file__))
    except NameError:  # pragma: no cover - only when exec'd without __file__
        here = ""
    if here:
        candidates.append(os.path.join(here, "ocr_pdf_with_ndlocr.py"))
    candidates.append(DEFAULT_NDLOCR_HELPER)
    candidates.extend(LEGACY_NDLOCR_HELPERS)
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    return None


def parse_pages(value):
    pages = []
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            start, end = [int(x.strip()) for x in part.split("-", 1)]
            if end < start:
                raise ValueError(f"Invalid page range: {part}")
            pages.extend(range(start, end + 1))
        else:
            pages.append(int(part))
    if not pages:
        raise ValueError("No TOC pages provided")
    return pages


def load_entries_json(path):
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if isinstance(data, dict):
        data = data.get("entries", data.get("toc", []))
    if not isinstance(data, list):
        raise ValueError("Entries JSON must be a list or contain an entries list.")
    entries = []
    for item in data:
        if isinstance(item, dict):
            entries.append(item)
        elif isinstance(item, list) and len(item) >= 3:
            entries.append({"level": item[0], "title": item[1], "page": item[2]})
    return entries


CHINESE_PAGE_DIGITS = "〇零一二三四五六七八九十廿卅拾壹贰叁肆伍陆柒捌玖"
PAGE_LABEL = rf"(?:\d{{1,4}}|[{CHINESE_PAGE_DIGITS}]{{1,6}})"
TOC_SEPARATOR = r"[\s/／.．·・。…⋯_＿\-—–─﹏]+"


def parse_explicit_page_label(raw, page_count=None, corroboration=None):
    """Decode a page label only when its complete text is numeric."""
    raw = str(raw).strip(" ・·.．")
    if re.fullmatch(r"\d{1,4}", raw):
        value = int(raw)
    elif re.fullmatch(rf"[{CHINESE_PAGE_DIGITS}]{{1,6}}", raw):
        if corroboration and raw.endswith("一") and raw[:-1] == corroboration:
            raw = corroboration
        value = parse_chinese_number(raw)
        if value and page_count and value > page_count and raw.endswith("一"):
            corrected = parse_chinese_number(raw[:-1])
            if corrected and corrected <= page_count:
                value = corrected
    else:
        return None
    return value if value and (page_count is None or value <= page_count) else None


def parse_title_page_pair(text, page_count=None, allow_leading=False):
    """Require a visible separator or enclosing parentheses around a page."""
    cleaned = " ".join(str(text).split()).strip()
    for pattern in (
        rf"^(?P<title>.+?)\s*[（(](?P<page>{PAGE_LABEL})[）)]$",
        rf"^(?P<title>.+?){TOC_SEPARATOR}(?P<page>{PAGE_LABEL})$",
    ):
        match = re.fullmatch(pattern, cleaned)
        if match:
            title = match.group("title").strip(" \t|/／.．·・。…⋯_＿-—–─﹏")
            page = parse_explicit_page_label(match.group("page"), page_count)
            if len(title) >= 1 and page is not None:
                return title, page
    if allow_leading:
        match = re.fullmatch(rf"(?P<page>{PAGE_LABEL}){TOC_SEPARATOR}(?P<title>.+)", cleaned)
        if match:
            title = match.group("title").strip(" \t|/／.．·・。…⋯_＿-—–─﹏")
            page = parse_explicit_page_label(match.group("page"), page_count)
            if len(title) >= 2 and page is not None:
                return title, page
    return None


def parse_toc_line(text, page_count=None):
    explicit = parse_title_page_pair(text, page_count)
    if explicit:
        return explicit
    cleaned = " ".join(text.split())
    cleaned = cleaned.strip(" \t.-—_·")
    match = re.search(r"^(?P<title>.+?)[\s/／.·_\-—]+(?P<page>\d{1,4})$", cleaned)
    if not match:
        match = re.search(r"^(?P<title>.+?[^\d\s])(?P<page>\d{1,4})$", cleaned)
    if not match:
        return None
    title = match.group("title").strip(" \t/／.·_-—")
    if not title or len(title) < 2:
        return None
    page = parse_explicit_page_label(match.group("page"), page_count)
    return (title, page) if page is not None else None


def parse_page_only_line(text, page_count=None):
    cleaned = " ".join(str(text).split()).strip(" \t/／.·・…_-—")
    return parse_explicit_page_label(cleaned, page_count)


def is_toc_heading_noise(text):
    compact = re.sub(r"\s+", "", str(text)).strip().lower()
    return compact in {"目录", "目錄", "口录", "口錄", "contents", "tableofcontents"}


def clean_toc_title(parts):
    title = " ".join(part.strip() for part in parts if part and part.strip())
    title = re.sub(r"\s+", " ", title).strip(" \t/／.·_-—")
    return title


def clean_paddle_vl_line(text):
    line = str(text).strip()
    if not line:
        return ""
    line = re.sub(r"!\[[^\]]*\]\([^)]+\)", " ", line)
    line = re.sub(r"\[[^\]]*\]\([^)]+\)", " ", line)
    line = re.sub(r"^#{1,6}\s*", "", line)
    line = re.sub(r"^[*\-+]\s*", "", line)
    line = re.sub(r"^\|", "", line).strip()
    line = re.sub(r"\|$", "", line).strip()
    line = re.sub(r"\s*\|\s*", " ", line)
    line = re.sub(r"\s+", " ", line)
    return line.strip()


def is_paddle_vl_noise_line(line):
    compact = re.sub(r"\s+", "", line).strip()
    if not compact:
        return True
    if compact in {"目录", "目次", "contents", "tableofcontents"}:
        return True
    if re.fullmatch(r"[-:：|+_=·.。…\s]+", line):
        return True
    if re.fullmatch(r"(\|?\s*:?-{2,}:?\s*)+\|?", line):
        return True
    return False


def parse_paddle_vl_entry_line(line, page_count=None):
    line = clean_paddle_vl_line(line)
    if is_paddle_vl_noise_line(line):
        return None

    # Parenthesized page number at end: "title (123)" or "title author(123)"
    # Must match ONLY trailing digits in parens to avoid internal parens like (1957—1979)
    paren_match = re.search(rf"^(?P<content>.+?)\s*\((?P<page>{PAGE_LABEL})\)$", line)
    if paren_match:
        content = paren_match.group("content").strip()
        page = parse_explicit_page_label(paren_match.group("page"), page_count)
        if page is None:
            return None

        # Try to strip author/editor names that appear at the end before the page
        # Common patterns: "title 作者名", "title 作者1、作者2 整理", "title 编者"
        # Look for Chinese names (2-4 chars) optionally with role words like 整理, 编, etc.
        # Be conservative: only strip if there's a clear role word or multiple names with 、
        title = content

        # Pattern 1: ends with name(s) + role word (整理, 编, etc.)
        # This is the most reliable indicator of authorship
        author_with_role = re.search(
            r"^(?P<title>.+?)\s+"
            r"(?P<author>[一-鿿]{2,4}(?:、[一-鿿]{2,4})*\s+"
            r"(?:整理|编|编辑|编著|著|译|校|注))$",
            content
        )
        if author_with_role:
            title = author_with_role.group("title").strip()
        else:
            # Pattern 2: ends with multiple names separated by 、 (without role word)
            # Multiple names is a strong indicator even without role word
            multiple_authors = re.search(
                r"^(?P<title>.+?)\s+"
                r"(?P<author>[一-鿿]{2,4}、[一-鿿]{2,4}(?:、[一-鿿]{2,4})*)$",
                content
            )
            if multiple_authors:
                title = multiple_authors.group("title").strip()
            else:
                # Pattern 3: Conservative single name stripping
                # Strip trailing name if there's a title before it (at least 2 chars)
                # Handles: "陈思和" (2-4 chars) OR "秋 石", "王 丹" (char + space + char)
                # BUT skip if content starts with chapter structure (第X章 subtitle)
                # to preserve "第一章 概论" type titles
                has_chapter_structure = re.search(r'^第[一二三四五六七八九十百千\d]+[章节部编篇卷]\s+', content)
                if not has_chapter_structure:
                    single_author = re.search(
                        r"^(?P<title>.{2,}?)\s+(?P<author>(?:[一-鿿]{2,4}|[一-鿿]{1,2}\s+[一-鿿]{1,2}))$",
                        content
                    )
                    if single_author:
                        title = single_author.group("title").strip()

        title = title.strip(" \t|/／.·。…_-—")
        if len(title) >= 1:
            return {"title": title, "page": page, "level": 2}

    # Original trailing digits pattern (no parentheses)
    pair = parse_title_page_pair(line, page_count, allow_leading=True)
    if pair:
        return {"title": pair[0], "page": pair[1], "level": 2}

    return None


def flatten_paddle_vl_markdown(raw_pages):
    lines = []
    ignored = []
    for page_result in raw_pages:
        page_number = page_result.get("page")
        for block in page_result.get("blocks", []):
            _record_recognized_text(block)
            for raw_line in str(block).splitlines():
                line = clean_paddle_vl_line(raw_line)
                if not line:
                    continue
                # Markdown tables often contain multiple useful cells on one row;
                # the cleaned line keeps those cells separated by spaces.
                lines.append({"source_page": page_number, "text": line})
    return lines, ignored


HEADING_STRUCTURE_RE = re.compile(
    r"^\s*(?:第\s*[0-9〇零一二三四五六七八九十百千两廿卅]+\s*[章节編编部卷輯辑篇节節]"
    r"|导\s*论|導\s*論|绪\s*论|緒\s*論|引\s*言|结\s*语|結\s*語"
    r"|结\s*论|結\s*論|附\s*录|附\s*錄|参考文献|參考文獻|后\s*记"
    r"|後\s*記|代\s*序|译\s*后\s*记|譯\s*後\s*記|年\s*表|索\s*引"
    r"|前\s*言|序|跋|补\s*跋|補\s*跋)"
)
HEADING_LEVEL_ONE_RE = re.compile(
    r"^\s*(?:第\s*[0-9〇零一二三四五六七八九十百千两廿卅]+\s*[編编部卷輯辑篇]"
    r"|导\s*论|導\s*論|绪\s*论|緒\s*論|结\s*语|結\s*語|结\s*论|結\s*論"
    r"|附\s*录|附\s*錄|参考文献|參考文獻|后\s*记|後\s*記|代\s*序"
    r"|译\s*后\s*记|譯\s*後\s*記|序|跋|补\s*跋|補\s*跋)"
)


def looks_like_heading_without_page(text, *, neighbour_is_entry=False):
    """Whether an unnumbered line resembles a TOC heading rather than prose."""
    title = str(text).strip()
    structural = bool(HEADING_STRUCTURE_RE.match(title))
    if not title or len(title) > 40 or (len(title) < 2 and not structural):
        return False
    if is_paddle_vl_noise_line(title) or is_toc_heading_noise(title):
        return False
    if any(mark in title for mark in "。！？；：，、"):
        return False
    return structural or (neighbour_is_entry and len(title) <= 20)


def _pending_level(title):
    return 1 if HEADING_LEVEL_ONE_RE.match(title) else 2


def parse_paddle_vl_markdown(raw_pages, page_count=None):
    """Parse explicit title/page pairs from PaddleOCR-VL markdown blocks.

    Keep likely unnumbered headings for review. Lines beginning with an em dash
    are treated as subtitles for the previous numbered title.
    """
    lines, ignored = flatten_paddle_vl_markdown(raw_pages)
    entries = []
    seen = set()
    pending_heading = None
    pending_title_line = None
    consumed = set()
    parsed_line_indices = set()
    heading_re = re.compile(
        r"^(?:第[一二三四五六七八九十百千0-9]+[章节编部卷辑]|导论|绪论|结语|附录|参考文献|后记)"
    )
    adjacent_title_re = re.compile(
        r"^(?:第[一二三四五六七八九十百千〇零廿卅0-9]+[章节編编部卷輯辑篇节節]\s*\S+"
        r"|[一二三四五六七八九十百千〇零廿卅0-9]+[、．.]\s*\S+"
        r"|附[录錄]|补跋|補跋|跋|后记|後記|结语|結語|参考文献|參考文獻)"
    )

    for index, item in enumerate(lines):
        line = item["text"]

        # Check if this is a subtitle line (starts with em-dash)
        subtitle = re.match(r"^[—–-]{2,}\s*(?P<subtitle>.+)$", line)
        if subtitle:
            extra = subtitle.group("subtitle").strip()
            # Try to parse the subtitle line itself - it might have the page number
            parsed_subtitle = parse_paddle_vl_entry_line(extra, page_count)

            if parsed_subtitle:
                # Subtitle line has a page number
                if pending_title_line:
                    # Merge with pending title from previous line
                    parsed_subtitle["title"] = f"{pending_title_line} -- {parsed_subtitle['title']}"
                    consumed.add(index - 1)
                    pending_title_line = None
                    parsed = parsed_subtitle
                elif entries:
                    # Merge with previous entry
                    entries[-1]["title"] = f"{entries[-1]['title']} -- {parsed_subtitle['title']}"
                    entries[-1]["page"] = parsed_subtitle["page"]
                    consumed.add(index)
                    continue
                else:
                    # No previous context, treat as standalone entry
                    parsed = parsed_subtitle

                # Add the entry (either standalone or merged with pending_title_line)
                key = (parsed["title"], parsed["page"])
                if key not in seen:
                    seen.add(key)
                    entries.append(parsed)
                parsed_line_indices.add(index)
                continue
            elif entries and not re.search(r"\d{1,4}$", extra):
                # Subtitle without page - append to previous entry
                entries[-1]["title"] = f"{entries[-1]['title']} -- {extra}"
                consumed.add(index)
                continue
            else:
                # Subtitle with no page and no previous entry - ignore
                if not is_paddle_vl_noise_line(extra):
                    ignored.append({"source_page": item["source_page"], "text": line})
                continue

        parsed = parse_paddle_vl_entry_line(line, page_count)
        if not parsed and adjacent_title_re.match(line) and not is_toc_heading_noise(line):
            # Paddle may emit a vertical TOC's title and page as separate lines.
            # Only use the immediately following label on the same source page.
            if index + 1 < len(lines) and lines[index + 1]["source_page"] == item["source_page"]:
                page = parse_page_only_line(lines[index + 1]["text"], page_count)
                if page is not None:
                    parsed = {"title": line, "page": page, "level": 2}
                    consumed.add(index + 1)
                    pending_heading = None
        if not parsed:
            if heading_re.match(line):
                pending_heading = {
                    "source_page": item["source_page"],
                    "text": line,
                }
                continue
            if not is_paddle_vl_noise_line(line):
                # This might be a title line without page, save it for potential subtitle merge
                if pending_title_line is None and len(line.strip()) >= 4:
                    pending_title_line = line.strip()
                else:
                    ignored.append({"source_page": item["source_page"], "text": line})
            continue

        # Successfully parsed an entry
        parsed_line_indices.add(index)
        if index > 0 and lines[index - 1]["source_page"] == item["source_page"]:
            previous = lines[index - 1]["text"]
            if (index - 1 not in parsed_line_indices and index - 1 not in consumed
                    and len(previous) > 16 and not HEADING_STRUCTURE_RE.match(previous)
                    and not is_paddle_vl_noise_line(previous)
                    and not previous.endswith(tuple("。！？；：，、"))
                    and len(parsed["title"]) < 16
                    and not HEADING_STRUCTURE_RE.match(parsed["title"])):
                parsed["title"] = previous + parsed["title"]
                consumed.add(index - 1)
        # Clear any pending title since this line had its own page
        pending_title_line = None

        pending_heading = None

        key = (parsed["title"], parsed["page"])
        if key in seen:
            continue
        seen.add(key)
        entries.append(parsed)

    pending_count = 0
    for index, item in enumerate(lines):
        if index in parsed_line_indices or index in consumed:
            continue
        title = item["text"]
        if parse_page_only_line(title, page_count) is not None:
            continue
        neighbour = any(
            0 <= adjacent < len(lines)
            and lines[adjacent]["source_page"] == item["source_page"]
            and adjacent in parsed_line_indices
            for adjacent in (index - 1, index + 1)
        )
        if looks_like_heading_without_page(title, neighbour_is_entry=neighbour) and pending_count < 40:
            key = (title, None)
            if key not in seen:
                seen.add(key)
                entries.append({"title": title, "page": None, "level": _pending_level(title),
                                "status": "page_missing"})
                pending_count += 1
        else:
            ignored.append(item)

    return entries, ignored


def resolve_paddle_api_token(explicit_token=None, secret_file=DEFAULT_PADDLE_API_SECRET_FILE):
    """Resolve PaddleOCR API token without embedding it in skill-owned files."""
    if explicit_token:
        return str(explicit_token).strip()
    env_token = os.environ.get("PADDOCR_API_TOKEN", "").strip()
    if env_token:
        return env_token
    path = Path(secret_file)
    if not path.exists():
        return ""
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        if name.strip() == "PADDOCR_API_TOKEN":
            return value.strip().strip('"').strip("'")
    return ""


def parse_paddle_api_jsonl(text):
    """Return every markdown text block from a PaddleOCR API JSONL result."""
    blocks = []
    for raw_line in str(text).splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        results = payload.get("result", {}).get("layoutParsingResults", [])
        for result in results:
            markdown_text = result.get("markdown", {}).get("text", "") or ""
            if markdown_text.strip():
                _record_recognized_text(markdown_text)
                blocks.append(markdown_text)
    return blocks


def paddle_api_recognize_file(
    file_path,
    api_token,
    model=DEFAULT_PADDLE_API_MODEL,
    job_url=PADDLE_API_URL,
    poll_interval=DEFAULT_PADDLE_API_POLL_INTERVAL,
    timeout=DEFAULT_PADDLE_API_TIMEOUT,
    http=None,
    sleep=time.sleep,
):
    """Submit one local image, poll the job, and return markdown blocks."""
    http = http or requests
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(path)
    if not api_token:
        raise ValueError("PaddleOCR API token is required")

    headers = {"Authorization": f"bearer {api_token}"}
    optional_payload = {
        "useDocOrientationClassify": False,
        "useDocUnwarping": False,
        "useChartRecognition": False,
    }
    with path.open("rb") as handle:
        response = http.post(
            job_url,
            headers=headers,
            data={
                "model": model,
                "optionalPayload": json.dumps(optional_payload),
            },
            files={"file": (path.name, handle, "image/png")},
            timeout=min(120, max(1, int(timeout))),
        )
    response.raise_for_status()
    job_id = response.json().get("data", {}).get("jobId")
    if not job_id:
        raise RuntimeError("PaddleOCR API response did not include data.jobId")

    deadline = time.monotonic() + max(1, float(timeout))
    while True:
        if time.monotonic() >= deadline:
            raise TimeoutError(f"PaddleOCR API job {job_id} timed out after {timeout}s")
        status_response = http.get(
            f"{job_url}/{job_id}", headers=headers, timeout=30
        )
        status_response.raise_for_status()
        status_data = status_response.json().get("data", {})
        state = status_data.get("state")
        if state == "done":
            result_url = status_data.get("resultUrl", {}).get("jsonUrl")
            if not result_url:
                raise RuntimeError("PaddleOCR API completed without resultUrl.jsonUrl")
            result_response = http.get(result_url, timeout=60)
            result_response.raise_for_status()
            return parse_paddle_api_jsonl(result_response.text)
        if state == "failed":
            reason = status_data.get("errorMsg") or status_data.get("error") or "unknown error"
            raise RuntimeError(f"PaddleOCR API job failed: {reason}")
        if state not in {"pending", "running"}:
            raise RuntimeError(f"PaddleOCR API returned unknown job state: {state!r}")
        sleep(max(0, float(poll_interval)))


def paddle_api_parse_directory(
    pdf_path,
    toc_pages,
    api_token,
    model=DEFAULT_PADDLE_API_MODEL,
    zoom=3,
    job_url=PADDLE_API_URL,
    poll_interval=DEFAULT_PADDLE_API_POLL_INTERVAL,
    timeout=DEFAULT_PADDLE_API_TIMEOUT,
):
    """Recognize rendered TOC pages with PaddleOCR cloud and parse bookmarks."""
    print(f"Calling PaddleOCR API ({model})...")
    raw_pages = []
    with tempfile.TemporaryDirectory(prefix="paddle_api_toc_") as tmpdir:
        images = render_page_pngs(pdf_path, toc_pages, tmpdir, zoom=zoom)
        for index, image in enumerate(images, start=1):
            page_number = image["page"]
            print(
                f"   Recognizing PDF page {page_number} "
                f"({index}/{len(images)})..."
            )
            blocks = paddle_api_recognize_file(
                image["path"],
                api_token,
                model=model,
                job_url=job_url,
                poll_interval=poll_interval,
                timeout=timeout,
            )
            raw_pages.append({"page": page_number, "blocks": blocks})
    with fitz.open(pdf_path) as doc:
        entries, ignored = parse_paddle_vl_markdown(raw_pages, page_count=doc.page_count)
    print(
        f"   PaddleOCR API parsed {len(entries)} entries "
        f"({len(ignored)} no-page/noise lines ignored)"
    )
    return entries


def guess_level(title, x0, min_x):
    if re.match(r"^(第[一二三四五六七八九十百〇零]+编|绪论|结语|参考文献|附录)\b", title):
        return 1
    if re.match(r"^第[一二三四五六七八九十百〇零]+章\b", title):
        return 2
    indent = x0 - min_x
    if indent > 35:
        return 3
    return 2


def local_parse_directory(pdf_path, page_numbers):
    doc = fitz.open(pdf_path)
    candidates = []
    try:
        page_count = doc.page_count
        for page_number in page_numbers:
            if page_number < 1 or page_number > page_count:
                raise ValueError(f"TOC page {page_number} is outside PDF page range 1-{page_count}")
            page = doc[page_number - 1]
            _record_recognized_text(page.get_text("text"))
            blocks = page.get_text("blocks")
            for block in blocks:
                if len(block) < 5:
                    continue
                x0, y0, _x1, _y1, text = block[:5]
                pending_parts = []
                pending_x0 = float(x0)
                pending_y0 = float(y0)
                for line in str(text).splitlines():
                    line = " ".join(str(line).split()).strip()
                    if not line or is_toc_heading_noise(line):
                        continue
                    parsed = parse_toc_line(line, page_count)
                    if parsed:
                        title, printed_page = parsed
                        candidates.append((float(x0), float(y0), title, printed_page))
                        pending_parts = []
                        pending_x0 = float(x0)
                        pending_y0 = float(y0)
                        continue
                    page_only = parse_page_only_line(line, page_count)
                    if page_only is not None and pending_parts:
                        title = clean_toc_title(pending_parts)
                        if title and len(title) >= 2:
                            candidates.append((pending_x0, pending_y0, title, page_only))
                        pending_parts = []
                        pending_x0 = float(x0)
                        pending_y0 = float(y0)
                        continue
                    if page_only is None:
                        if not pending_parts:
                            pending_x0 = float(x0)
                            pending_y0 = float(y0)
                        pending_parts.append(line)
                if pending_parts:
                    title = clean_toc_title(pending_parts)
                    if looks_like_heading_without_page(title, neighbour_is_entry=True):
                        candidates.append((pending_x0, pending_y0, title, None))
    finally:
        doc.close()

    if not candidates:
        return []
    min_x = min(item[0] for item in candidates)
    candidates.sort(key=lambda item: (item[1], item[0]))
    entries = []
    seen = set()
    for x0, _y0, title, printed_page in candidates:
        key = (title, printed_page)
        if key in seen:
            continue
        seen.add(key)
        if printed_page is None:
            entries.append({"title": title, "page": None, "level": _pending_level(title),
                            "status": "page_missing"})
        else:
            entries.append({"title": title, "page": printed_page, "level": guess_level(title, x0, min_x)})
    return entries


def extract_page_images(pdf_path, page_numbers, zoom=2):
    doc = fitz.open(pdf_path)
    images_b64 = []
    try:
        page_count = doc.page_count
        for page_number in page_numbers:
            if page_number < 1 or page_number > page_count:
                raise ValueError(f"TOC page {page_number} is outside PDF page range 1-{page_count}")
            page = doc[page_number - 1]
            pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
            images_b64.append(base64.b64encode(pix.tobytes("png")).decode("utf-8"))
    finally:
        doc.close()
    return images_b64


def make_client(api_key):
    return OpenAI(api_key=api_key, base_url=BASE_URL)


def llm_parse_directory(client, image_b64, model):
    prompt = """你是一个专业的目录解析助手。给定一张图书目录页图片，请提取所有条目并返回JSON数组。
每个元素格式：{"title": "章节标题", "page": 页码(整数), "level": 层级(整数)}
规则：
- level=1 表示顶级标题（如第1章），level=2 表示缩进一级（如1.1），依此类推。
- 通过缩进空格数或字体大小判断层级。
- 页码是行末的数字（忽略前后的点、短横、括号、下划线），只取数字。
- 标题去除首尾空白，不要包含页码。
- 如果该条目没有页码（如仅标题），请跳过。
- 仅返回合法的JSON数组，不要包含任何其他文字和解释。
示例：
[{"title": "第一章 概述", "page": 1, "level": 1}, {"title": "1.1 背景", "page": 2, "level": 2}]
"""
    response = client.chat.completions.create(
        model=model,
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{image_b64}"}},
                ],
            }
        ],
        temperature=0.1,
        max_tokens=2000,
        response_format={"type": "json_object"},
    )
    content = response.choices[0].message.content
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        match = re.search(r"\[.*\]", content, re.DOTALL)
        if not match:
            return []
        data = json.loads(match.group())

    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for value in data.values():
            if isinstance(value, list):
                return value
    return []


def qwen_parse_directory(pdf_path, toc_pages, api_key, model, zoom):
    print(f"Calling {model}...")
    client = make_client(api_key)
    all_entries = []
    images_b64 = extract_page_images(pdf_path, toc_pages, zoom=zoom)
    for index, image_b64 in enumerate(images_b64, start=1):
        source_page = toc_pages[index - 1]
        print(f"   Recognizing PDF page {source_page} ({index}/{len(images_b64)})...")
        entries = llm_parse_directory(client, image_b64, model)
        print(f"      got {len(entries)} entries")
        all_entries.extend(entries)
    return all_entries


def llm_parse_ndlocr_toc_text(merged_text, api_key, model):
    """Parse noisy Japanese NDLOCR TOC text into conservative bookmark entries."""
    prompt = f"""You are cleaning noisy NDLOCR output from Japanese scanned table-of-contents pages.

Extract only reliable TOC bookmark entries and return a JSON object with an "entries" array.
Each entry must be: {{"title": "...", "page": printed_page_integer, "level": 1_or_higher}}.

Rules:
- Treat the OCR text as an extraction aid, not a final source.
- Keep readable Japanese titles. Reject bare numbers, one-character fragments, punctuation-only lines, and obvious OCR garbage.
- Use only explicit printed page numbers visible in the OCR evidence. Do not invent pages.
- For Japanese year headings such as "一九五一年（昭和二六年）", use level 1 only when a reliable page is present.
- Put article/work entries under headings as level 2. Use level 3 only when the TOC evidence clearly shows a subsection with its own page.
- Preserve TOC order. Do not include explanations.
- Output shape: {{"entries": [{{"title": "...", "page": 1, "level": 1}}]}}

NDLOCR merged text:
{merged_text}
"""
    client = OpenAI(api_key=api_key, base_url=BASE_URL)
    response = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        temperature=0.05,
        max_tokens=8192,
        response_format={"type": "json_object"},
    )
    content = response.choices[0].message.content
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        match = re.search(r"\[.*\]", content, re.DOTALL)
        if not match:
            return []
        data = json.loads(match.group())

    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for value in data.values():
            if isinstance(value, list):
                return value
    return []


def sanitize_llm_toc_entries(raw_entries):
    """Keep only entries the bookmark builder can trust.

    The cloud model is asked for ``{"title", "page", "level"}``, but it may still
    return bare numbers, fragments or strings for fields — drop anything that
    cannot become a bookmark instead of letting it poison the whole list.
    """
    cleaned = []
    for item in raw_entries or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if len(title) < 2:
            continue
        try:
            page = int(item.get("page"))
        except (TypeError, ValueError):
            continue
        if page < 1:
            continue
        try:
            level = int(item.get("level") or 1)
        except (TypeError, ValueError):
            level = 1
        cleaned.append({"title": title, "page": page, "level": max(1, level)})
    return cleaned


def ndlocr_toc_output_dir(pdf_path):
    path = Path(pdf_path)
    return str(path.with_name(f"{path.stem}_toc_ndlocr"))


def find_ndlocr_merged_text(pdf_path, output_dir, backend):
    path = Path(pdf_path)
    suffix = "_full_ndlocr.txt" if backend == "full" else "_ndlocr.txt"
    expected = Path(output_dir) / f"{path.stem}{suffix}"
    if expected.exists():
        return expected
    candidates = sorted(Path(output_dir).glob(f"*{suffix}"), key=lambda item: item.stat().st_mtime)
    return candidates[-1] if candidates else expected


def parse_chinese_number(text):
    """Parse Chinese digit strings like 一〇七, 二一九, 十七, 二十三, 廿三.

    Special-cases malformed OCR pattern 十一一+ (十 followed by 2+ 一) as page 1.
    """
    text = str(text).strip()
    if not text:
        return None

    # Direct mappings for digits
    digit_map = {
        '〇': 0, '零': 0, 'O': 0, 'o': 0,
        '一': 1, '二': 2, '三': 3, '四': 4, '五': 5,
        '六': 6, '七': 7, '八': 8, '九': 9,
        '壹': 1, '贰': 2, '叁': 3, '肆': 4, '伍': 5,
        '陆': 6, '柒': 7, '捌': 8, '玖': 9,
    }

    # Special case: 十一一一 or 十一一 (malformed OCR for page 1 in vertical text)
    if text.startswith('十') and len(text) >= 3:
        # Check if rest is all 一 (at least 2 of them)
        rest = text[1:]
        if len(rest) >= 2 and all(c == '一' for c in rest):
            return 1

    # Handle pure digit-by-digit strings like "一〇七" → 107, "二〇〇" → 200
    if all(c in digit_map for c in text):
        try:
            return int(''.join(str(digit_map[c]) for c in text))
        except (ValueError, KeyError):
            return None

    # Handle 十-based numbers like "十七", "二十三", "廿三"
    # 廿 = 20, 卅 = 30
    special = {'十': 10, '廿': 20, '卅': 30, '拾': 10}

    # Pattern: [digit]十[digit] or 十[digit] or [digit]十
    if '十' in text or '廿' in text or '卅' in text or '拾' in text:
        # Simple case: just "十" or "拾" alone = 10
        if text in special:
            return special[text]

        # Find the special character
        special_char = None
        for ch in ['廿', '卅', '十', '拾']:
            if ch in text:
                special_char = ch
                break

        if special_char:
            parts = text.split(special_char, 1)
            tens_part = parts[0]
            ones_part = parts[1] if len(parts) > 1 else ""

            # Reject malformed patterns: tens part should be empty or single digit
            if tens_part and (len(tens_part) > 1 or tens_part not in digit_map):
                return None

            # Reject malformed patterns: ones part should be empty or single digit
            if ones_part and (len(ones_part) > 1 or ones_part not in digit_map):
                return None

            # Get tens value
            if not tens_part:
                # "十七" → 17
                tens = special[special_char] if special_char in special else 10
            else:
                # "二十" → 20
                tens = digit_map.get(tens_part, 1) * (special[special_char] if special_char in special else 10)

            # Get ones value
            ones = digit_map.get(ones_part, 0) if ones_part else 0

            return tens + ones

    return None


def trim_page_number_junk(page_num, page_count):
    """If page > page_count, conservatively trim trailing digits."""
    if page_num <= page_count:
        return page_num

    # Convert to string and try removing digits from right
    text = str(page_num)
    for length in range(len(text) - 1, 0, -1):
        candidate = int(text[:length])
        if candidate <= page_count and candidate > 0:
            return candidate

    return None


def ndlocr_lite_home_from_python(python_path):
    """Find the Lite install belonging to the interpreter selected by the app."""
    python = Path(python_path).expanduser()
    if python.parent.name.lower() not in ("bin", "scripts"):
        return None
    environment = python.parent.parent
    home = environment.parent if environment.name.lower().startswith(".venv") else environment
    return home if (home / "ndlkotenocr-lite-src" / "src" / "ocr.py").is_file() else None


def parse_ndlocr_vertical_toc(output_dir, page_count, local_min_entries=3, toc_pages=None):
    """Parse vertical TOC from NDLOCR JSON outputs.

    Matches vertical chapter titles with bottom page-number blocks at same x.
    Columns are right-to-left. Returns entries list or empty if below threshold.

    Args:
        output_dir: NDLOCR output directory containing page_text/
        page_count: Total PDF page count for validation
        local_min_entries: Minimum entries required to accept results
        toc_pages: List of TOC page numbers to read (e.g. [17, 18]); if None, reads all JSON files
    """
    page_text_dir = Path(output_dir) / "page_text"
    if not page_text_dir.exists():
        return []

    # Filter to selected TOC pages if provided
    if toc_pages:
        json_files = []
        for page_num in sorted(toc_pages):
            json_path = page_text_dir / f"page_{page_num:04d}.json"
            if json_path.exists():
                json_files.append((page_num, json_path))
        if not json_files:
            return []
    else:
        json_files = []
        for json_path in sorted(page_text_dir.glob("page_*.json")):
            # Extract page number from filename
            match = re.match(r"page_(\d+)\.json", json_path.name)
            if match:
                json_files.append((int(match.group(1)), json_path))
        if not json_files:
            return []

    entries = []
    previous_accepted_page = 0
    furniture_positions = {}

    for source_page, json_file in json_files:
        try:
            with open(json_file, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, IOError):
            continue

        contents = data.get("contents", [[]])
        if not contents or not contents[0]:
            continue

        blocks = contents[0]
        imginfo = data.get("imginfo", {})
        img_height = imginfo.get("img_height", 3000)
        img_width = imginfo.get("img_width", 0)

        # Filter vertical blocks only
        vertical_blocks = [
            b for b in blocks
            if b.get("isVertical") == "true" and b.get("text")
        ]

        if not vertical_blocks:
            continue

        # boundingBox: [[x1,y1], [x2,y2], [x3,y3], [x4,y4]]
        positioned = []
        for block in vertical_blocks:
            bbox = block.get("boundingBox", [])
            if len(bbox) < 2:
                continue

            # Average x-coordinate for column identification
            x_avg = (bbox[0][0] + bbox[1][0]) // 2
            y_top = min(point[1] for point in bbox)
            y_bottom = max(point[1] for point in bbox)
            y_avg = (y_top + y_bottom) // 2

            positioned.append({
                "text": block["text"],
                "x": x_avg,
                "y": y_avg,
                "y_top": y_top,
                "y_bottom": y_bottom,
                "bbox": bbox,
            })

        digits = CHINESE_PAGE_DIGITS + "Oо"
        leader = r"[.．·・…⋯。＿_─—–﹏]{2,}"

        def embedded(block):
            match = re.search(rf"^(.*?){leader}\s*([{digits}]+)\s*$", block["text"].strip())
            if not match or len(match.group(0)) > 250:
                return None, None
            return match.group(1).strip(), match.group(2)

        def number(raw, corroboration=None):
            raw = raw.strip("・·.． ")
            if not raw or len(raw) > 6 or any(c not in digits for c in raw):
                return None
            if corroboration and raw.endswith("一") and raw[:-1] == corroboration:
                raw = corroboration
            value = parse_explicit_page_label(raw, page_count, corroboration)
            if value is None or value <= 0:
                return None
            if value > page_count:
                # A single trailing OCR stroke is common; longer noise is not evidence.
                if raw.endswith("一"):
                    value = trim_page_number_junk(value, page_count)
                if value is None or not 0 < value <= page_count:
                    return None
            return value

        def concatenated_footer(raw):
            """Recover a page followed by the preceding column's OCR page."""
            raw = raw.strip("・·.． ")
            if not previous_accepted_page or len(raw) > 6 or len(raw) < 2:
                return None
            if any(char not in CHINESE_PAGE_DIGITS for char in raw):
                return None
            if parse_chinese_number(raw) is None or parse_chinese_number(raw) <= page_count:
                return None
            splits = set()
            for offset in range(1, len(raw)):
                prefix = parse_chinese_number(raw[:offset])
                suffix = parse_chinese_number(raw[offset:])
                if (prefix is not None and previous_accepted_page < prefix <= page_count
                        and suffix == previous_accepted_page):
                    splits.add((offset, prefix))
            return next(iter(splits))[1] if len(splits) == 1 else None

        title_candidates = []
        for block in positioned:
            clean, suffix = embedded(block)
            title = (clean if clean is not None else block["text"].strip()).rstrip("・·.． ")
            title = title.lstrip("*＊ ").rstrip("…⋯・·.． ")
            numbered_title = re.match(r"^[一二三四五六七八九十〇零人]{1,3}[^一二三四五六七八九十〇零\W]", title)
            if (0 <= block["y"] < img_height * 0.65 and len(title) >= 2
                    and title not in {"目次", "目录", "目錄"}
                    and (any(marker in title for marker in
                             ["第", "章", "节", "編", "卷", "附録", "補跋", "後記", "序", "言"])
                         or numbered_title)):
                title_candidates.append((block, title, suffix))

        # NDLOCR often emits both a clean title and the same title with leaders.
        columns = {}
        for block, title, suffix in title_candidates:
            key = next((x for x in columns if abs(x - block["x"]) < 25), block["x"])
            column = columns.setdefault(key, {"titles": [], "suffixes": [], "footers": []})
            is_edge_header = (bool(img_width) and len(title) <= 8
                              and block["x"] >= img_width * 0.90
                              and block["y_top"] <= img_height * 0.20)
            column["titles"].append((title, suffix is None, block["y"], is_edge_header))
            if suffix:
                column["suffixes"].append(suffix)

        for block in positioned:
            if block["y_bottom"] < img_height * 0.82 or not columns:
                continue
            owner = min(columns, key=lambda x: abs(x - block["x"]))
            neighbors = sorted(columns, key=lambda x: abs(x - owner))
            gap = abs(owner - neighbors[1]) if len(neighbors) > 1 else 160
            if abs(owner - block["x"]) <= min(60, gap * 0.45):
                columns[owner]["footers"].append((block["text"], block["y_bottom"]))

        # The OCR sometimes isolates a dotted leader and its number in a
        # mid-page box. It is evidence only when aligned with a title column.
        for block in positioned:
            if not columns:
                continue
            match = re.fullmatch(rf"\s*{leader}\s*([{digits}]+)\s*", block["text"])
            if not match:
                continue
            owner = min(columns, key=lambda x: abs(x - block["x"]))
            neighbors = sorted(columns, key=lambda x: abs(x - owner))
            gap = abs(owner - neighbors[1]) if len(neighbors) > 1 else 160
            if abs(owner - block["x"]) <= min(60, gap * 0.45):
                columns[owner]["suffixes"].append(match.group(1))

        for col_x in sorted(columns, reverse=True):
            column = columns[col_x]
            title, _clean, _y, is_edge_header = sorted(
                column["titles"], key=lambda item: (not item[1], item[2], len(item[0])))[0]
            embedded_values = [number(s) for s in column["suffixes"]]
            embedded_values = [v for v in embedded_values if v is not None]
            candidates = []
            for footer, y in column["footers"]:
                for suffix in column["suffixes"] or [None]:
                    value = number(footer, suffix)
                    if value is None:
                        value = concatenated_footer(footer)
                    if value is not None:
                        candidates.append((value, y))
            corroborated = [item for item in candidates if item[0] in embedded_values]
            # A genuine TOC footer sits in the lowest aligned row. Numeric OCR
            # fragments above it can be valid numbers but are not page labels.
            ranked = sorted(corroborated or candidates, key=lambda item: -item[1])
            page_num = (ranked[0][0] if ranked else
                        embedded_values[0] if embedded_values else None)
            if page_num is None:
                print(f"   NDLOCR vertical TOC: skipping '{title}' (no reliable page number)")
                continue
            entries.append({"title": title, "page": page_num, "level": 2,
                            "source_page": source_page, "col_x": col_x,
                            "is_edge_header": is_edge_header})
            if is_edge_header:
                furniture_positions.setdefault(title, set()).add(source_page)
            if page_num > previous_accepted_page:
                previous_accepted_page = page_num

    repeated_furniture = {title for title, pages in furniture_positions.items()
                          if len(pages) >= 2}
    entries = [entry for entry in entries
               if not (entry["is_edge_header"]
                       and entry["title"] in repeated_furniture)]

    # Pick the longest increasing sequence in physical reading order. A single
    # high OCR outlier must not suppress several later, corroborating labels.
    # Equal-length alternatives keep the earlier entry (conservative on ties).
    lengths = [1] * len(entries)
    predecessors = [-1] * len(entries)
    for index, entry in enumerate(entries):
        for prior in range(index):
            if (entries[prior]["page"] < entry["page"]
                    and lengths[prior] + 1 > lengths[index]):
                lengths[index] = lengths[prior] + 1
                predecessors[index] = prior
    selected = set()
    if entries:
        index = max(range(len(entries)), key=lambda i: lengths[i])
        while index >= 0:
            selected.add(index)
            index = predecessors[index]
    filtered = [
        {"title": entry["title"], "page": entry["page"], "level": entry["level"]}
        for index, entry in enumerate(entries) if index in selected
    ]

    print(f"   NDLOCR vertical TOC parsed {len(filtered)} entries from {len(json_files)} JSON files")

    # Only return if meets minimum threshold
    if len(filtered) >= local_min_entries:
        return filtered

    return []


def run_ndlocr_toc_aid(
    pdf_path,
    toc_pages,
    backend="lite",
    output_dir=None,
    python_path=DEFAULT_NDLOCR_PYTHON,
    helper_path=None,
    timeout=DEFAULT_NDLOCR_TIMEOUT,
):
    """Run the existing NDLOCR PDF helper on selected TOC pages and return merged text."""
    if not python_path or not os.path.exists(python_path):
        print(f"   NDLOCR Python not found: {python_path}")
        return "", None
    helper_path = resolve_ndlocr_helper(helper_path)
    if not helper_path or not os.path.exists(helper_path):
        print(
            "   NDLOCR helper not found: ocr_pdf_with_ndlocr.py is neither next to "
            f"this script nor at {DEFAULT_NDLOCR_HELPER}"
        )
        return "", None

    output_dir = output_dir or ndlocr_toc_output_dir(pdf_path)
    pages = ",".join(str(page) for page in toc_pages)
    cmd = [
        python_path,
        helper_path,
        pdf_path,
        "--backend",
        backend,
        "--pages",
        pages,
        "--output-dir",
        output_dir,
    ]
    environment = dict(os.environ)
    lite_home = ndlocr_lite_home_from_python(python_path)
    if lite_home is not None:
        environment["NDLOCR_LITE_HOME"] = str(lite_home)
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(1, int(timeout)),
            env=environment,
        )
    except subprocess.TimeoutExpired:
        print(f"   NDLOCR timed out after {timeout}s")
        return "", None
    except Exception as exc:
        print(f"   NDLOCR failed: {exc}")
        return "", None

    combined = (result.stdout or "") + "\n" + (result.stderr or "")
    if result.returncode != 0:
        print(f"   NDLOCR error: {combined[-600:]}")
        return "", None

    merged_path = find_ndlocr_merged_text(pdf_path, output_dir, backend)
    if not merged_path.exists():
        print(f"   NDLOCR merged text not found: {merged_path}")
        return "", None

    text = merged_path.read_text(encoding="utf-8", errors="replace")
    print(f"   NDLOCR merged text aid: {merged_path}")
    return text, str(merged_path)


def render_page_pngs(pdf_path, page_numbers, output_dir, zoom=3):
    doc = fitz.open(pdf_path)
    images = []
    try:
        page_count = doc.page_count
        for page_number in page_numbers:
            if page_number < 1 or page_number > page_count:
                raise ValueError(f"TOC page {page_number} is outside PDF page range 1-{page_count}")
            page = doc[page_number - 1]
            pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
            image_path = Path(output_dir) / f"toc_page_{page_number}.png"
            pix.save(str(image_path))
            images.append({"page": page_number, "path": str(image_path)})
    finally:
        doc.close()
    return images


def paddle_vl_parse_directory(
    pdf_path,
    page_numbers,
    zoom=DEFAULT_PADDLE_VL_ZOOM,
    python_path=DEFAULT_PADDLE_VL_PYTHON,
    pydeps=DEFAULT_PADDLE_VL_PYDEPS,
    model_dir=DEFAULT_PADDLE_VL_MODEL_DIR,
    timeout=DEFAULT_PADDLE_VL_TIMEOUT,
    max_new_tokens=DEFAULT_PADDLE_VL_MAX_NEW_TOKENS,
    device=DEFAULT_PADDLE_VL_DEVICE,
    cpu_threads=DEFAULT_PADDLE_VL_CPU_THREADS,
    backend=DEFAULT_PADDLE_VL_BACKEND,
    server_url="",
):
    """Run each TOC page in an isolated PaddleOCR-VL subprocess.

    ``backend="local"`` loads the weights in-process (CPU or GPU).  Any other
    value ("vllm-server"/"sglang-server"/"fastdeploy-server") talks to an
    already-running inference service instead, which is the route the official
    docs recommend for GPU throughput; then no local model directory is needed.
    """
    if not python_path or not os.path.exists(python_path):
        print(f"   PaddleOCR-VL Python not found: {python_path}")
        return []
    if not pydeps or not os.path.isdir(pydeps):
        print(f"   PaddleOCR-VL PYTHONPATH deps not found: {pydeps}")
        return []

    use_server = bool(backend) and backend != "local"
    if not use_server and str(device).lower().startswith("gpu"):
        try:
            from pdf_book_tool.services.ocr.local_engines import probe_paddle_cuda
        except ImportError:
            def probe_paddle_cuda(python, *, timeout=60.0):
                try:
                    result = subprocess.run(
                        [str(python), "-c", "import paddle; print(paddle.device.is_compiled_with_cuda())"],
                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                except (OSError, subprocess.SubprocessError):
                    return None
                output = (result.stdout or "").strip().lower()
                return output == "true" if result.returncode == 0 and output in {"true", "false"} else None
        if probe_paddle_cuda(Path(python_path)) is False:
            print(f"   PaddleOCR-VL 该环境的 paddle 未编译 CUDA，{device} 不能用，已自动改用 CPU。")
            device = "cpu"
    if use_server:
        if not server_url:
            print(
                "   PaddleOCR-VL 服务地址为空：请填「本机 vLLM 服务地址」"
                "（例如 http://127.0.0.1:8118/v1），或把后端改回 local。"
            )
            return []
        print(f"   PaddleOCR-VL 使用推理服务：{backend} @ {server_url}")
        pipeline_kwargs = {
            "pipeline_version": "v1.6",
            "vl_rec_backend": backend,
            "vl_rec_server_url": server_url,
            "use_doc_orientation_classify": False,
            "use_doc_unwarping": False,
            "use_layout_detection": False,
        }
    else:
        if not model_dir or not os.path.isdir(model_dir):
            print(f"   PaddleOCR-VL model dir not found: {model_dir}")
            return []
        pipeline_kwargs = {
            "pipeline_version": "v1.6",
            "vl_rec_model_dir": model_dir,
            "use_doc_orientation_classify": False,
            "use_doc_unwarping": False,
            "use_layout_detection": False,
            "device": device,
        }

    runner = r"""
import json
import os
import sys

payload_path = sys.argv[1]
with open(payload_path, "r", encoding="utf-8") as handle:
    payload = json.load(handle)

from paddleocr import PaddleOCRVL

# 构造参数由调用方给：本地模型（vl_rec_model_dir + device）或推理服务（vl_rec_backend + vl_rec_server_url）
pipeline = PaddleOCRVL(**payload["pipeline_kwargs"])
try:
    import paddle
    if paddle.device.is_compiled_with_cuda() and paddle.device.cuda.device_count() > 0:
        paddle.device.cuda.empty_cache()  # Return reserved VRAM before inference on 8 GB cards.
except Exception:
    pass

pages = []
for item in payload["images"]:
    blocks = []
    results = list(pipeline.predict(
        item["path"],
        format_block_content="markdown",
        max_new_tokens=payload["max_new_tokens"],
    ))
    for result in results:
        data = getattr(result, "json", None) or result
        if callable(data):
            data = data()
        if not isinstance(data, dict):
            continue
        for block in data.get("res", {}).get("parsing_res_list", []):
            text = block.get("block_content")
            if text:
                blocks.append(text)
    pages.append({"page": item["page"], "blocks": blocks})

print("__PADDLE_VL_JSON__" + json.dumps({"pages": pages}, ensure_ascii=False))
"""

    raw_pages = []
    with tempfile.TemporaryDirectory(prefix="paddle_vl_toc_") as tmpdir:
        runner_path = Path(tmpdir) / "paddle_vl_runner.py"
        runner_path.write_text(runner, encoding="utf-8")

        env = os.environ.copy()
        # 本机服务绝不能走代理：环境里的 ALL_PROXY=socks5://… 会把 127.0.0.1 也代理掉
        # （而且客户端环境通常没有 socksio，直接 ImportError）。
        no_proxy = env.get("NO_PROXY") or env.get("no_proxy") or ""
        local_bypass = "127.0.0.1,localhost,::1"
        env["NO_PROXY"] = f"{no_proxy},{local_bypass}" if no_proxy else local_bypass
        env["no_proxy"] = env["NO_PROXY"]
        existing_pythonpath = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(pydeps) + (os.pathsep + existing_pythonpath if existing_pythonpath else "")
        env.setdefault("PADDLEOCR_HOME", str(Path(model_dir).parent))
        thread_count = str(max(1, int(cpu_threads)))
        env["OMP_NUM_THREADS"] = thread_count
        env["MKL_NUM_THREADS"] = thread_count
        env["FLAGS_paddle_num_threads"] = thread_count

        total = len(page_numbers)
        cuda_retry_used = False
        for index, page_number in enumerate(page_numbers, start=1):
            print(
                f"   Local PaddleOCR-VL page {page_number} ({index}/{total}), "
                f"zoom={zoom:g}, max_new_tokens={max_new_tokens}..."
            )
            images = render_page_pngs(
                pdf_path, [page_number], tmpdir, zoom=zoom
            )
            payload = {
                "images": images,
                "pipeline_kwargs": pipeline_kwargs,
                "max_new_tokens": max(1, int(max_new_tokens)),
            }
            payload_path = Path(tmpdir) / f"payload_{page_number}.json"
            payload_path.write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )

            try:
                result = subprocess.run(
                    [python_path, str(runner_path), str(payload_path)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=max(1, int(timeout)),
                    env=env,
                )
            except subprocess.TimeoutExpired:
                print(
                    f"   PaddleOCR-VL page {page_number} timed out after {timeout}s"
                    "（显存被其它程序占用时 GPU 会非常慢；可关掉别的占 GPU 的程序，或把「本机识别用」改成 CPU）; "
                    "continuing with the next page."
                )
                continue
            except Exception as exc:
                print(f"   PaddleOCR-VL page {page_number} failed: {exc}")
                continue

            combined = (result.stdout or "") + "\n" + (result.stderr or "")
            if (index == 1 and not cuda_retry_used and not use_server
                    and str(device).lower().startswith("gpu") and result.returncode != 0
                    and "not compiled with cuda" in combined.lower()):
                cuda_retry_used = True
                device = "cpu"
                pipeline_kwargs["device"] = "cpu"
                payload["pipeline_kwargs"] = pipeline_kwargs
                payload_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                print("   PaddleOCR-VL GPU 环境不可用，已自动改用 CPU 重试本页。")
                try:
                    result = subprocess.run(
                        [python_path, str(runner_path), str(payload_path)],
                        capture_output=True, text=True, encoding="utf-8", errors="replace",
                        timeout=max(1, int(timeout)), env=env,
                    )
                    combined = (result.stdout or "") + "\n" + (result.stderr or "")
                except (OSError, subprocess.SubprocessError) as exc:
                    print(f"   PaddleOCR-VL page {page_number} CPU retry failed: {exc}")
                    continue
            if result.returncode != 0:
                print(
                    f"   PaddleOCR-VL page {page_number} error: {combined[-600:]}"
                )
                continue

            json_line = None
            for line in combined.splitlines():
                if line.startswith("__PADDLE_VL_JSON__"):
                    json_line = line[len("__PADDLE_VL_JSON__"):]
            if not json_line:
                print(
                    f"   PaddleOCR-VL page {page_number} returned no parseable JSON: "
                    f"{combined[-600:]}"
                )
                continue

            try:
                raw = json.loads(json_line)
            except json.JSONDecodeError as exc:
                print(f"   PaddleOCR-VL page {page_number} JSON parse failed: {exc}")
                continue
            raw_pages.extend(raw.get("pages", []))

    with fitz.open(pdf_path) as doc:
        entries, ignored = parse_paddle_vl_markdown(raw_pages, page_count=doc.page_count)
    print(f"   PaddleOCR-VL parsed {len(entries)} entries ({len(ignored)} no-page/noise lines ignored)")
    return entries


def valid_entry_count(entries):
    count = 0
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("title", "")).strip()
        page = entry.get("page")
        try:
            int(page)
        except (TypeError, ValueError):
            continue
        if title:
            count += 1
    return count


def enough_entries(entries, local_min_entries):
    numbered = valid_entry_count(entries)
    pendings = [entry for entry in entries or [] if isinstance(entry, dict)
                and entry.get("status") == "page_missing"]
    return numbered >= local_min_entries or (numbered == 0 and len(pendings) >= 3)


def _report_pending_only(entries):
    if valid_entry_count(entries) == 0:
        count = sum(isinstance(entry, dict) and entry.get("status") == "page_missing"
                    for entry in entries or [])
        print(f"   只认出 {count} 个没有页码的标题，已保留供你在软件里补页码。")


def local_ocr_parse_directory(pdf_path, page_numbers, zoom=3, python_path=None):
    """Run PaddleOCR locally on TOC pages and return parsed entries.

    Uses an explicitly supplied PaddleOCR 2.x subprocess environment.
    Returns an empty list when no legacy environment was supplied.
    """
    import tempfile, subprocess, base64

    if not python_path:
        print("   Legacy PaddleOCR Python was not configured")
        return []

    if not os.path.exists(python_path):
        print(f"   PaddleOCR Python not found: {python_path}")
        return []

    # Extract TOC page images as base64
    doc = fitz.open(pdf_path)
    images = []
    try:
        for pn in page_numbers:
            if pn < 1 or pn > doc.page_count:
                continue
            page = doc[pn - 1]
            pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
            images.append((pn, pix.tobytes("png")))
    finally:
        doc.close()

    if not images:
        return []

    script = r"""
import sys, json, os, base64, tempfile, re
os.environ.setdefault('PADDLEOCR_HOME', str(Path.home() / '.cache' / 'paddleocr'))
from paddleocr import PaddleOCR
ocr = PaddleOCR(use_angle_cls=True, lang='ch', use_gpu=False, show_log=False)

image_data = {image_b64_list}
pages = []
for page_num, b64_data in image_data:
    with tempfile.NamedTemporaryFile(suffix='.png', delete=False) as f:
        f.write(base64.b64decode(b64_data))
        tmp_path = f.name
    try:
        result = ocr.ocr(tmp_path)
    except:
        result = None
    finally:
        os.unlink(tmp_path)
    if not result or not result[0]:
        continue

    texts = []
    for line in sorted(result[0], key=lambda x: x[0][0][1]):  # sort by y
        texts.append(line[1][0].strip())

    # Preserve OCR box boundaries for the caller's same-page pairing fallback.
    pages.append({'page': page_num, 'blocks': texts})

json.dump(pages, sys.stdout, ensure_ascii=False)
"""
    img_list = [[pn, base64.b64encode(img).decode()] for pn, img in images]
    script = script.replace("{image_b64_list}", json.dumps(img_list))

    with tempfile.TemporaryDirectory() as tmpdir:
        script_path = os.path.join(tmpdir, "_ocr_runner.py")
        with open(script_path, "w", encoding="utf-8") as f:
            f.write(script)
        try:
            result = subprocess.run(
                [python_path, script_path],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
            )
            if result.returncode != 0:
                print(f"   PaddleOCR error: {result.stderr[:300]}")
                return []
            raw_pages = json.loads(result.stdout)
            with fitz.open(pdf_path) as doc:
                entries = []
                seen = set()
                for page_result in raw_pages:
                    page_entries, _ = parse_paddle_vl_markdown(
                        [page_result], page_count=doc.page_count
                    )
                    blocks = page_result.get("blocks", [])
                    for index, block in enumerate(blocks):
                        if "\n" in str(block):
                            continue
                        page = parse_page_only_line(block, doc.page_count)
                        if page is None:
                            continue
                        candidates = []
                        for previous in blocks[max(0, index - 3):index]:
                            title = clean_paddle_vl_line(previous)
                            if ("\n" not in str(previous) and len(title) >= 2
                                    and not is_paddle_vl_noise_line(title)
                                    and parse_page_only_line(title, doc.page_count) is None
                                    and parse_paddle_vl_entry_line(title, doc.page_count) is None):
                                candidates.append(title)
                        if len(candidates) == 1:
                            page_entries.append({"title": candidates[0], "page": page, "level": 2})
                    for entry in page_entries:
                        key = (entry["title"], entry["page"])
                        if key not in seen:
                            seen.add(key)
                            entries.append(entry)
            # Sparse legacy OCR output is often a loose collection of prose and
            # OCR fragments. Retain unnumbered candidates when it supplies
            # enough evidence to meet either acceptance route.
            if not enough_entries(entries, 3):
                entries = [entry for entry in entries if entry.get("status") != "page_missing"]
            print(f"   Local PaddleOCR parsed {len(entries)} entries")
            return entries
        except Exception as e:
            print(f"   PaddleOCR failed: {e}")
            return []


def fix_levels_with_llm(entries, api_key, model=LEVEL_FIX_MODEL):
    """Use a text LLM (qwen-plus) to fix hierarchy levels in extracted TOC entries.

    OCR and Qwen VL may assign incorrect levels. This post-processing step
    analyzes title text patterns to correct: 第X章→L1, X、→L2, (X)→L3, etc.
    """
    if not entries or not api_key:
        return entries  # no-op if no API key

    prompt = f"""你是一个图书目录层级校正专家。修正以下JSON数组的level值。
规则：
- level=1：顶级章节标题（第X章、绪论、结语、参考文献、后记、附录）
- level=2：节标题（一、二、三、四... 或 一、二、等中文数字开头）
- level=3：子节标题（(一)(二)(三)...）
注意："绪论""结语""参考文献""后记" → level 1
只返回修正后的JSON数组，保持顺序和所有字段。不要任何解释。

{json.dumps([{"title": e["title"], "page": e["page"], "level": e["level"]} for e in entries], ensure_ascii=False, indent=2)}"""

    client = OpenAI(api_key=api_key, base_url=BASE_URL)
    response = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        temperature=0.05, max_tokens=4096,
        response_format={"type": "json_object"},
    )
    content = response.choices[0].message.content
    try:
        fixed = json.loads(content)
    except json.JSONDecodeError:
        match = re.search(r"\[.*\]", content, re.DOTALL)
        fixed = json.loads(match.group()) if match else entries

    if isinstance(fixed, dict):
        for v in fixed.values():
            if isinstance(v, list):
                fixed = v
                break

    if isinstance(fixed, list) and len(fixed) == len(entries):
        print(f"   Level correction applied: {len(fixed)} entries")
        return fixed
    return entries


_RECOGNIZED_TEXT = []


def _record_recognized_text(text):
    if text and str(text).strip():
        _RECOGNIZED_TEXT.append(str(text))


def build_candidates(entries, first_page, page_count=None):
    """Keep reviewable titles even when their page cannot be mapped."""
    candidates = []
    previous_level = 1
    for entry in entries:
        title = str(entry.get("title", "")).strip()
        if not title:
            continue
        try:
            level = max(1, int(entry.get("level", 1)))
        except (TypeError, ValueError):
            level = 1
        if not candidates:
            level = 1
        level = min(level, previous_level + 1)
        previous_level = level
        try:
            raw_printed = entry.get("page")
            printed = int(raw_printed) if raw_printed is not None else None
        except (TypeError, ValueError):
            printed = None
        try:
            absolute = entry.get("pdf_page", entry.get("absolute_page"))
            pdf_page = int(absolute) if absolute is not None else (
                printed + first_page - 1 if printed is not None else None
            )
        except (TypeError, ValueError):
            pdf_page = None
        status = "page_missing" if pdf_page is None else (
            "out_of_range" if pdf_page < 1 or (page_count is not None and pdf_page > page_count) else "ok"
        )
        candidates.append({"level": level, "title": title, "printed_page": printed,
                           "pdf_page": pdf_page, "status": status})
    return candidates


def build_toc(entries, first_pdf_page, page_count=None):
    return [[row["level"], row["title"], row["pdf_page"]]
            for row in build_candidates(entries, first_pdf_page, page_count)
            if row["status"] == "ok"]


def get_page_count(pdf_path):
    doc = fitz.open(pdf_path)
    try:
        return doc.page_count
    finally:
        doc.close()


def verify_bookmarks(pdf_path, expected_count=None):
    doc = fitz.open(pdf_path)
    try:
        toc = doc.get_toc()
        page_count = doc.page_count
    finally:
        doc.close()
    if expected_count is not None and len(toc) != expected_count:
        raise RuntimeError(f"Expected {expected_count} bookmarks, found {len(toc)}.")
    bad = [item for item in toc if item[2] < 1 or item[2] > page_count]
    if bad:
        raise RuntimeError(f"{len(bad)} bookmarks target pages outside 1-{page_count}.")
    return toc, page_count


def normalize_match_text(value):
    return re.sub(r"[\W_]+", "", str(value).lower(), flags=re.UNICODE)


def title_keywords(title, max_keywords=6):
    """Return conservative title fragments worth checking in page text."""
    text = re.sub(r"\d+", " ", str(title))
    text = re.sub(
        r"^(第[一二三四五六七八九十百千万〇零\d]+[章节编辑部篇卷]|[一二三四五六七八九十百千万〇零\d]+[、.．])\s*",
        "",
        text,
    )
    parts = re.split(r"[\s,，.．、:：;；!！?？()（）\[\]【】《》<>\"'“”‘’/／\\|_-]+", text)
    keywords = []
    for part in parts:
        normalized = normalize_match_text(part)
        if len(normalized) >= 2 and not normalized.isdigit():
            keywords.append(normalized)
    if not keywords:
        whole = normalize_match_text(title)
        if len(whole) >= 4:
            keywords.append(whole)
    return keywords[:max_keywords]


def page_contains_title(page_text, title):
    haystack = normalize_match_text(page_text)
    if not haystack:
        return False
    whole = normalize_match_text(title)
    if len(whole) >= 4 and whole in haystack:
        return True
    keywords = title_keywords(title)
    if not keywords:
        return False
    matches = sum(1 for keyword in keywords if keyword in haystack)
    required = 1 if len(keywords) == 1 else min(2, len(keywords))
    return matches >= required


def verify_bookmark_target_text(pdf_path, toc=None, nearby=1, exclude_pages=None):
    """Warn when a bookmark title is absent on its target page but present nearby.

    This is deliberately conservative. It only reports entries where PyMuPDF can
    extract text from at least one inspected page and an adjacent page has a
    better title match than the bookmark target. TOC pages can be excluded from
    nearby matches because they often contain every title and would create false
    positives for frontmatter bookmarks.
    """
    nearby = max(0, int(nearby))
    exclude_pages = set(exclude_pages or [])
    doc = fitz.open(pdf_path)
    warnings = []
    checked = 0
    skipped_no_text = 0
    page_text_cache = {}
    try:
        if toc is None:
            toc = doc.get_toc()
        page_count = doc.page_count

        def get_page_text(page_number):
            if page_number not in page_text_cache:
                page_text_cache[page_number] = doc[page_number - 1].get_text("text")
            return page_text_cache[page_number]

        for _level, title, target_page in toc:
            if target_page < 1 or target_page > page_count:
                continue
            candidate_pages = [
                page
                for page in range(target_page - nearby, target_page + nearby + 1)
                if 1 <= page <= page_count
            ]
            page_texts = {page: get_page_text(page) for page in candidate_pages}
            if not any(text.strip() for text in page_texts.values()):
                skipped_no_text += 1
                continue
            checked += 1
            if page_contains_title(page_texts.get(target_page, ""), title):
                continue
            nearby_matches = [
                page
                for page, text in page_texts.items()
                if page != target_page
                and page not in exclude_pages
                and page_contains_title(text, title)
            ]
            if nearby_matches:
                warnings.append(
                    {
                        "title": title,
                        "target_page": target_page,
                        "nearby_pages": nearby_matches,
                    }
                )
    finally:
        doc.close()
    return {
        "checked": checked,
        "skipped_no_text": skipped_no_text,
        "warnings": warnings,
    }


def print_target_text_report(report, max_warnings=20):
    warnings = report["warnings"]
    if not warnings:
        print(
            "Bookmark target text sanity check: "
            f"0 suspicious offsets ({report['checked']} checked, "
            f"{report['skipped_no_text']} skipped with no text layer)."
        )
        return
    print(
        "WARNING: Bookmark target text sanity check found "
        f"{len(warnings)} suspicious target(s) "
        f"({report['checked']} checked, {report['skipped_no_text']} skipped with no text layer):"
    )
    display_warnings = warnings[:max(0, int(max_warnings))]
    for item in display_warnings:
        nearby = ", ".join(str(page) for page in item["nearby_pages"])
        print(f"   target p{item['target_page']} -> nearby p{nearby}: {item['title']}")
    omitted = len(warnings) - len(display_warnings)
    if omitted > 0:
        print(f"   ... {omitted} more not printed (raise --target-text-max-warnings to show more).")


def write_bookmarks(pdf_path, toc, output_path):
    doc = fitz.open(pdf_path)
    try:
        doc.set_toc(toc)
        doc.save(output_path)
    finally:
        doc.close()


def replace_original(original_path, verified_output_path, keep_backup=False):
    original = Path(original_path)
    output = Path(verified_output_path)
    backup = original.with_suffix(original.suffix + ".toc-backup")
    if backup.exists():
        backup.unlink()
    try:
        original.replace(backup)
        output.replace(original)
        verify_bookmarks(original)
    except Exception:
        if original.exists():
            failed = original.with_suffix(original.suffix + ".failed-toc-output")
            if failed.exists():
                failed.unlink()
            original.replace(failed)
        if backup.exists():
            backup.replace(original)
        raise
    else:
        if not keep_backup and backup.exists():
            backup.unlink()


def default_output_path(pdf_path):
    path = Path(pdf_path)
    return str(path.with_name(f"{path.stem}_bookmarked{path.suffix}"))


def process_pdf(
    pdf_path,
    toc_pages,
    first_page,
    output_path,
    api_key,
    model,
    zoom,
    dry_run_json,
    entries_json,
    prefer_local,
    local_min_entries,
    overwrite_original,
    keep_backup,
    fix_levels=False,
    fix_levels_model=LEVEL_FIX_MODEL,
    use_paddle_vl=True,
    paddle_vl_python=DEFAULT_PADDLE_VL_PYTHON,
    paddle_vl_pydeps=DEFAULT_PADDLE_VL_PYDEPS,
    paddle_vl_model_dir=DEFAULT_PADDLE_VL_MODEL_DIR,
    paddle_vl_timeout=DEFAULT_PADDLE_VL_TIMEOUT,
    paddle_vl_zoom=DEFAULT_PADDLE_VL_ZOOM,
    paddle_vl_max_new_tokens=DEFAULT_PADDLE_VL_MAX_NEW_TOKENS,
    paddle_vl_device=DEFAULT_PADDLE_VL_DEVICE,
    paddle_vl_backend=DEFAULT_PADDLE_VL_BACKEND,
    paddle_vl_server_url="",
    paddle_vl_cpu_threads=DEFAULT_PADDLE_VL_CPU_THREADS,
    use_paddle_api=True,
    paddle_api_token=None,
    paddle_api_model=DEFAULT_PADDLE_API_MODEL,
    paddle_api_url=PADDLE_API_URL,
    paddle_api_poll_interval=DEFAULT_PADDLE_API_POLL_INTERVAL,
    paddle_api_timeout=DEFAULT_PADDLE_API_TIMEOUT,
    use_local_ocr=False,
    local_ocr_python=None,
    japanese_ndlocr_first=False,
    ndlocr_text_llm_cleanup=False,
    ndlocr_backend="lite",
    ndlocr_output_dir=None,
    ndlocr_python=DEFAULT_NDLOCR_PYTHON,
    ndlocr_helper=None,
    ndlocr_timeout=DEFAULT_NDLOCR_TIMEOUT,
    target_text_check=True,
    target_text_nearby=1,
    target_text_strict=False,
    target_text_max_warnings=20,
):
    _RECOGNIZED_TEXT.clear()
    page_count = get_page_count(pdf_path)
    entries = []
    source = None
    # 日文路线失败时用来指路：NDLOCR 的合并文本始终留在磁盘上，别让用户白跑一趟
    ndlocr_text_path = None
    paddle_api_token = resolve_paddle_api_token(paddle_api_token)

    if entries_json:
        print("Loading local entries JSON...")
        entries = load_entries_json(entries_json)
        source = "entries-json"
    elif japanese_ndlocr_first:
        print("Trying NDLOCR first for Japanese scanned/vertical TOC pages...")
        ndlocr_text, ndlocr_text_path = run_ndlocr_toc_aid(
            pdf_path,
            toc_pages,
            backend=ndlocr_backend,
            output_dir=ndlocr_output_dir,
            python_path=ndlocr_python,
            helper_path=ndlocr_helper,
            timeout=ndlocr_timeout,
        )
        _record_recognized_text(ndlocr_text)

        # Try vertical TOC parsing first from NDLOCR JSON outputs
        # Only attempt if NDLOCR actually ran and produced text
        if ndlocr_text_path and ndlocr_text:
            actual_output_dir = ndlocr_output_dir or ndlocr_toc_output_dir(pdf_path)
            print("Parsing vertical TOC from NDLOCR JSON outputs...")
            entries = parse_ndlocr_vertical_toc(actual_output_dir, page_count, local_min_entries, toc_pages=toc_pages)
            if entries and valid_entry_count(entries) >= local_min_entries:
                source = "ndlocr-vertical-toc"
            else:
                if entries:
                    print(
                        f"   NDLOCR vertical TOC entries below threshold "
                        f"({valid_entry_count(entries)}/{local_min_entries}); "
                        "trying text-aid fallback."
                    )
                else:
                    print("   NDLOCR vertical TOC parsing found no entries; trying text-aid fallback.")
                entries = []

        # Fallback to text-based parsing
        if not entries and ndlocr_text:
            print("Parsing explicit title/page pairs from NDLOCR text aid...")
            entries, _ignored = parse_paddle_vl_markdown(
                [{"page": toc_pages[0], "blocks": [ndlocr_text]}], page_count=page_count
            )
            if valid_entry_count(entries) >= local_min_entries:
                source = "ndlocr-text-aid"
            else:
                print(
                    f"   NDLOCR text-aid entries below threshold "
                    f"({valid_entry_count(entries)}/{local_min_entries}); "
                    "trying PaddleOCR API fallback."
                )
                entries = []
        elif not entries and not ndlocr_text:
            print(
                "   NDLOCR did not produce usable output; "
                "trying PaddleOCR API fallback if configured."
            )

        if not entries and ndlocr_text and ndlocr_text_llm_cleanup:
            # 只在用户明确同意后才走到这里：**发的是识别文本，不是页面图片**
            if not api_key:
                print(
                    "   NDLOCR text LLM cleanup was allowed, but no cloud API key is "
                    "configured; skipping."
                )
            else:
                print("Cleaning the NDLOCR text with the cloud model (user allowed it)...")
                cleaned = sanitize_llm_toc_entries(
                    llm_parse_ndlocr_toc_text(ndlocr_text, api_key, model)
                )
                print(f"   cloud cleanup returned {len(cleaned)} usable entries")
                if valid_entry_count(cleaned) >= local_min_entries:
                    entries = cleaned
                    source = "ndlocr-text-llm"
                else:
                    print(
                        f"   Cloud cleanup below threshold "
                        f"({valid_entry_count(cleaned)}/{local_min_entries})."
                    )
                    entries = []

        if not entries:
            if use_paddle_api and paddle_api_token:
                entries = paddle_api_parse_directory(
                    pdf_path,
                    toc_pages,
                    paddle_api_token,
                    model=paddle_api_model,
                    zoom=zoom,
                    job_url=paddle_api_url,
                    poll_interval=paddle_api_poll_interval,
                    timeout=paddle_api_timeout,
                )
                if valid_entry_count(entries) >= local_min_entries:
                    source = "paddleocr-api"
                else:
                    print(
                        f"   PaddleOCR API entries below threshold "
                        f"({valid_entry_count(entries)}/{local_min_entries})."
                    )
                    entries = []
            else:
                print(
                    "No PADDOCR_API_TOKEN found; skipping PaddleOCR API fallback."
                )

        if not entries:
            detail = ""
            if ndlocr_text_path:
                detail = (
                    "\nNDLOCR 已经识别出文本，保存在：" + ndlocr_text_path + "\n"
                    "老印刷体/竖排的自动切条目本来就容易失败：可以打开这份文本，"
                    "粘进软件的「文本模式（批量录入 / 页码整体调整）」逐行录入，再写入书签。"
                )
            raise RuntimeError(
                "No reliable Japanese TOC entries were recognized. "
                "--japanese-ndlocr-first does not run local PaddleOCR-VL or legacy PaddleOCR fallback. "
                "Clean the NDLOCR merged text into --entries-json, use manual correction, "
                "or provide PADDOCR_API_TOKEN/--paddle-api-token for cloud OCR fallback."
                + detail
            )
    elif prefer_local:
        print("Trying local PyMuPDF TOC extraction...")
        entries = local_parse_directory(pdf_path, toc_pages)
        print(f"   got {len(entries)} local entries")
        if valid_entry_count(entries) >= local_min_entries:
            source = "local-pymupdf"
        else:
            entries = []

    if not entries and use_paddle_vl:
        print("Trying local PaddleOCR-VL-1.6 (scanned PDF)...")
        entries = paddle_vl_parse_directory(
            pdf_path,
            toc_pages,
            zoom=paddle_vl_zoom,
            python_path=paddle_vl_python,
            pydeps=paddle_vl_pydeps,
            model_dir=paddle_vl_model_dir,
            timeout=paddle_vl_timeout,
            max_new_tokens=paddle_vl_max_new_tokens,
            device=paddle_vl_device,
            cpu_threads=paddle_vl_cpu_threads,
            backend=paddle_vl_backend,
            server_url=paddle_vl_server_url,
        )
        if enough_entries(entries, local_min_entries):
            source = "local-paddleocr-vl"
            _report_pending_only(entries)
        else:
            print(
                f"   PaddleOCR-VL entries below threshold "
                f"({valid_entry_count(entries)}/{local_min_entries}); trying fallback."
            )
            entries = []

    if not entries and use_paddle_api:
        if paddle_api_token:
            entries = paddle_api_parse_directory(
                pdf_path,
                toc_pages,
                paddle_api_token,
                model=paddle_api_model,
                zoom=zoom,
                job_url=paddle_api_url,
                poll_interval=paddle_api_poll_interval,
                timeout=paddle_api_timeout,
            )
            if enough_entries(entries, local_min_entries):
                source = "paddleocr-api"
                _report_pending_only(entries)
            else:
                print(
                    f"   PaddleOCR API entries below threshold "
                    f"({valid_entry_count(entries)}/{local_min_entries}); trying next fallback."
                )
                entries = []
        else:
            print("No PADDOCR_API_TOKEN found; skipping PaddleOCR API fallback.")

    if not entries and use_local_ocr:
        print("Trying legacy local PaddleOCR 2.x (explicit opt-in diagnostic fallback)...")
        entries = local_ocr_parse_directory(pdf_path, toc_pages, zoom=zoom, python_path=local_ocr_python)
        if enough_entries(entries, local_min_entries):
            source = "local-paddleocr-2x"
            _report_pending_only(entries)
        else:
            print(
                f"   Legacy PaddleOCR entries below threshold "
                f"({valid_entry_count(entries)}/{local_min_entries})."
            )
            entries = []

    if not entries:
        hint = ""
        if ndlocr_text_path:
            hint = (
                "\nNDLOCR 这次已经成功识别并把文本写到："
                f"{ndlocr_text_path}\n"
                "日文/竖排的老印刷体自动切条目本来就容易失败；可以把这份文本打开，"
                "粘进软件的「文本模式（批量录入 / 页码整体调整）」逐行录入再写书签。"
            )
        raise RuntimeError(
            "No reliable TOC entries were recognized. Check that PaddleOCR-VL paths are valid, "
            "set PADDOCR_API_TOKEN or pass --paddle-api-token for PaddleOCR API fallback, "
            "provide --entries-json, "
            "pass --japanese-ndlocr-first for Japanese scanned/vertical TOC pages, "
            "pass --try-legacy-local-ocr for diagnostic PaddleOCR 2.x fallback." + hint
        )

    if fix_levels and api_key:
        print("Fixing hierarchy levels with LLM...")
        entries = fix_levels_with_llm(entries, api_key, model=fix_levels_model)

    print(f"Building bookmarks from {source}...")
    candidates = build_candidates(entries, first_page, page_count=page_count)
    toc = [[row["level"], row["title"], row["pdf_page"]]
           for row in candidates if row["status"] == "ok"]
    print(f"   {len(toc)} valid bookmarks")
    if not toc and not dry_run_json:
        extra = ""
        if entries and first_page > 1 and page_count and first_page > page_count * 0.5:
            # 典型症状：识别出条目，但印页码 + 偏移全落到书外 —— 多半是"正文第一页"填错了
            extra = (
                f"（已识别出 {len(entries)} 条，但按「正文第一页 = 第 {first_page} 页」映射后"
                f"都超出这本 PDF 的范围——它一共只有 {page_count} 页，请检查「正文第一页」"
                "与目录页是否填对。）"
            )
        raise RuntimeError("Recognized entries did not produce valid bookmarks." + extra)

    if dry_run_json:
        raw_text = "\n".join(_RECOGNIZED_TEXT)
        if len(raw_text) > 200000:
            raw_text = raw_text[:200000] + "\n（识别文本已截断）"
        payload = {"source": source, "entries": entries, "toc": toc,
                   "candidates": candidates, "page_count": page_count,
                   "first_page": first_page, "raw_text": raw_text}
        with open(dry_run_json, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        print(f"Dry run saved to: {dry_run_json}")
        missing = sum(row["status"] == "page_missing" for row in candidates)
        print(f"识别出 {len(candidates)} 条，其中 {missing} 条页码没读清（已写出候选，请在软件里逐条补页码）")
        return None

    final_output = output_path or default_output_path(pdf_path)
    if overwrite_original:
        final_output = str(Path(pdf_path).with_suffix(Path(pdf_path).suffix + ".toc-tmp"))
    print("Writing PDF bookmarks...")
    write_bookmarks(pdf_path, toc, final_output)

    verified_toc, verified_pages = verify_bookmarks(final_output, expected_count=len(toc))
    print(f"Verified {len(verified_toc)} bookmarks in {verified_pages} pages.")
    if target_text_check:
        text_report = verify_bookmark_target_text(
            final_output,
            toc=verified_toc,
            nearby=target_text_nearby,
            exclude_pages=toc_pages,
        )
        print_target_text_report(text_report, max_warnings=target_text_max_warnings)
        if target_text_strict and text_report["warnings"]:
            raise RuntimeError(
                "Bookmark target text sanity check found suspicious adjacent-page matches."
            )

    if overwrite_original:
        replace_original(pdf_path, final_output, keep_backup=keep_backup)
        print(f"Overwrote original after verification: {pdf_path}")
        return pdf_path

    print(f"Done: {final_output}")
    return final_output


def main(argv=None):
    parser = argparse.ArgumentParser(description="Add bookmarks to PDFs from TOC pages.")
    parser.add_argument("pdf_path", help="Input PDF path")
    parser.add_argument("--toc-pages", required=True, help="TOC pages in PDF numbering, e.g. 2,3 or 2-4")
    parser.add_argument("--first-page", required=True, type=int, help="PDF page number where printed page 1 appears")
    parser.add_argument("--output", help="Output PDF path. Defaults to *_bookmarked.pdf")
    parser.add_argument("--entries-json", help="Use locally prepared entries JSON instead of OCR/model extraction")
    parser.add_argument("--api-key", default=os.environ.get("DASHSCOPE_API_KEY"), help="DashScope API key used only by explicit --fix-levels")
    parser.add_argument("--model", default=DEFAULT_MODEL, help=argparse.SUPPRESS)
    parser.add_argument("--zoom", default=3, type=float, help="Render zoom for TOC page images (3 recommended for scanned Chinese PDFs)")
    parser.add_argument("--dry-run-json", help="Write recognized entries/bookmarks JSON and do not modify a PDF")
    parser.add_argument("--local-min-entries", default=3, type=int, help="Minimum valid entries required to accept an automatic extraction source")
    parser.add_argument("--no-local", action="store_true", help="Skip fast local PyMuPDF text extraction")
    parser.add_argument("--overwrite-original", action="store_true", help="Replace source PDF after output verification")
    parser.add_argument("--keep-backup", action="store_true", help="Keep temporary original backup after overwrite")
    parser.add_argument("--fix-levels", action="store_true", help="Post-process entries with qwen-plus to correct hierarchy levels")
    parser.add_argument("--fix-levels-model", default=LEVEL_FIX_MODEL, help="Model for level correction (default: qwen-plus)")
    parser.add_argument("--no-paddle-vl", action="store_true", help="Skip local PaddleOCR-VL-1.6 scanned-TOC extraction")
    parser.add_argument("--paddle-vl-python", default=DEFAULT_PADDLE_VL_PYTHON, help=f"Python path for PaddleOCR-VL (default: {DEFAULT_PADDLE_VL_PYTHON})")
    parser.add_argument("--paddle-vl-pydeps", default=DEFAULT_PADDLE_VL_PYDEPS, help="PYTHONPATH directory for installed PaddleOCR-VL deps")
    parser.add_argument("--paddle-vl-model-dir", default=DEFAULT_PADDLE_VL_MODEL_DIR, help="Local PaddleOCR-VL-1.6 model directory")
    parser.add_argument("--paddle-vl-timeout", default=DEFAULT_PADDLE_VL_TIMEOUT, type=int, help="PaddleOCR-VL subprocess timeout in seconds")
    parser.add_argument("--paddle-vl-zoom", default=DEFAULT_PADDLE_VL_ZOOM, type=float, help=f"Local PaddleOCR-VL render zoom per page (default: {DEFAULT_PADDLE_VL_ZOOM})")
    parser.add_argument("--paddle-vl-max-new-tokens", default=DEFAULT_PADDLE_VL_MAX_NEW_TOKENS, type=int, help=f"Local PaddleOCR-VL output limit per page (default: {DEFAULT_PADDLE_VL_MAX_NEW_TOKENS})")
    parser.add_argument("--paddle-vl-device", default=DEFAULT_PADDLE_VL_DEVICE, choices=["cpu", "gpu:0"], help="本机 PaddleOCR-VL 设备；GPU 需要该环境的 paddle 是 CUDA 版，否则会自动降级到 CPU")
    parser.add_argument("--paddle-vl-backend", default=DEFAULT_PADDLE_VL_BACKEND, choices=["local", "vllm-server", "sglang-server", "fastdeploy-server"], help="local loads the weights in-process; *-server calls a running inference service (official GPU route)")
    parser.add_argument("--paddle-vl-server-url", default="", help="Inference service URL for --paddle-vl-backend *-server, e.g. http://127.0.0.1:8118/v1")
    parser.add_argument("--paddle-vl-cpu-threads", default=DEFAULT_PADDLE_VL_CPU_THREADS, type=int, help=f"CPU threads for local PaddleOCR-VL (default: {DEFAULT_PADDLE_VL_CPU_THREADS})")
    parser.add_argument("--no-paddle-api", action="store_true", help="Skip PaddleOCR cloud API fallback")
    parser.add_argument("--paddle-api-token", help="PaddleOCR API token; defaults to PADDOCR_API_TOKEN or ~/.secrets/paddleocr.env")
    parser.add_argument("--paddle-api-model", default=DEFAULT_PADDLE_API_MODEL, help=f"PaddleOCR cloud model (default: {DEFAULT_PADDLE_API_MODEL})")
    parser.add_argument("--paddle-api-url", default=PADDLE_API_URL, help=argparse.SUPPRESS)
    parser.add_argument("--paddle-api-poll-interval", default=DEFAULT_PADDLE_API_POLL_INTERVAL, type=float, help="PaddleOCR API polling interval in seconds")
    parser.add_argument("--paddle-api-timeout", default=DEFAULT_PADDLE_API_TIMEOUT, type=int, help="PaddleOCR API per-page timeout in seconds")
    parser.add_argument("--try-legacy-local-ocr", action="store_true", help="Opt in to legacy local PaddleOCR 2.x diagnostic fallback after local and cloud PaddleOCR-VL fail")
    parser.add_argument("--no-local-ocr", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--local-ocr-python", default="", help="Python path for optional legacy PaddleOCR 2.x fallback; no default is installed")
    parser.add_argument("--japanese-ndlocr-first", action="store_true", help="For Japanese scanned/vertical/multi-column TOCs, run NDLOCR first; if explicit pairs are too weak, use PaddleOCR cloud fallback when configured, never local PaddleOCR-VL or legacy PaddleOCR")
    parser.add_argument("--ndlocr-text-llm-cleanup", action="store_true", help="When NDLOCR text is too noisy to cut entries locally, send THAT TEXT (not images) to the cloud model to organise into entries. Off by default; the app asks the user first.")
    parser.add_argument("--ndlocr-backend", choices=["lite", "full"], default="lite", help="NDLOCR backend for --japanese-ndlocr-first (default: lite)")
    parser.add_argument("--ndlocr-output-dir", help="Output directory for TOC-only NDLOCR aid. Defaults to a sibling *_toc_ndlocr directory")
    parser.add_argument("--ndlocr-python", default=DEFAULT_NDLOCR_PYTHON, help=f"Python path for NDLOCR helper (default: {DEFAULT_NDLOCR_PYTHON})")
    parser.add_argument("--ndlocr-helper", default=None, help="Path to ocr_pdf_with_ndlocr.py (default: auto-discover next to this script, then the skill copy)")
    parser.add_argument("--ndlocr-timeout", default=DEFAULT_NDLOCR_TIMEOUT, type=int, help="NDLOCR helper subprocess timeout in seconds")
    parser.add_argument("--no-target-text-check", action="store_true", help="Skip post-write title-vs-target text sanity check")
    parser.add_argument("--target-text-nearby", default=1, type=int, help="Adjacent page radius for target text sanity check (default: 1)")
    parser.add_argument("--target-text-strict", action="store_true", help="Fail if target text sanity check finds suspicious adjacent-page matches")
    parser.add_argument("--target-text-max-warnings", default=20, type=int, help="Maximum suspicious targets to print (default: 20)")
    args = parser.parse_args(argv)

    process_pdf(
        pdf_path=args.pdf_path,
        toc_pages=parse_pages(args.toc_pages),
        first_page=args.first_page,
        output_path=args.output,
        api_key=args.api_key,
        model=args.model,
        zoom=args.zoom,
        dry_run_json=args.dry_run_json,
        entries_json=args.entries_json,
        prefer_local=not args.no_local,
        local_min_entries=args.local_min_entries,
        overwrite_original=args.overwrite_original,
        keep_backup=args.keep_backup,
        fix_levels=args.fix_levels,
        fix_levels_model=args.fix_levels_model,
        use_paddle_vl=not args.no_paddle_vl,
        paddle_vl_python=args.paddle_vl_python,
        paddle_vl_pydeps=args.paddle_vl_pydeps,
        paddle_vl_model_dir=args.paddle_vl_model_dir,
        paddle_vl_timeout=args.paddle_vl_timeout,
        paddle_vl_zoom=args.paddle_vl_zoom,
        paddle_vl_max_new_tokens=args.paddle_vl_max_new_tokens,
        paddle_vl_device=args.paddle_vl_device,
        paddle_vl_backend=args.paddle_vl_backend,
        paddle_vl_server_url=args.paddle_vl_server_url,
        paddle_vl_cpu_threads=args.paddle_vl_cpu_threads,
        use_paddle_api=not args.no_paddle_api,
        paddle_api_token=args.paddle_api_token,
        paddle_api_model=args.paddle_api_model,
        paddle_api_url=args.paddle_api_url,
        paddle_api_poll_interval=args.paddle_api_poll_interval,
        paddle_api_timeout=args.paddle_api_timeout,
        use_local_ocr=args.try_legacy_local_ocr and not args.no_local_ocr,
        local_ocr_python=args.local_ocr_python,
        japanese_ndlocr_first=args.japanese_ndlocr_first,
        ndlocr_text_llm_cleanup=args.ndlocr_text_llm_cleanup,
        ndlocr_backend=args.ndlocr_backend,
        ndlocr_output_dir=args.ndlocr_output_dir,
        ndlocr_python=args.ndlocr_python,
        ndlocr_helper=args.ndlocr_helper,
        ndlocr_timeout=args.ndlocr_timeout,
        target_text_check=not args.no_target_text_check,
        target_text_nearby=args.target_text_nearby,
        target_text_strict=args.target_text_strict,
        target_text_max_warnings=args.target_text_max_warnings,
    )


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except RuntimeError as failure:
        # 预期内的失败（例如日文路线切不出条目）：只给人话 + 路径，不刷 traceback，
        # 否则软件的错误框里会是一段 Python 回溯，看起来像程序坏了。
        print(f"\n{failure}")
        sys.exit(2)
    except Exception:  # noqa: BLE001 - 意外错误才留完整回溯（进日志）
        import traceback

        traceback.print_exc()
        sys.exit(2)
