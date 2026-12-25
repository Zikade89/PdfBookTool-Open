"""Run the user's verified TOC pipeline (pdf_toc_qwen.py) and read its entries.

The skill script already owns this host's OCR routes — local PaddleOCR-VL-1.6,
the PaddleOCR cloud API, the NDLOCR route for Japanese scans, the PyMuPDF text
layer and the page-offset/filter rules.  Instead of re-implementing OCR here, the
application drives that script in ``--dry-run-json`` mode, which recognises the
TOC pages and writes ``{"source", "entries", "toc"}`` without touching a PDF.

This module therefore adds no OCR dependency of its own: it builds the command,
streams it with cancellation, and converts the result into reviewable candidates.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from pdf_book_tool.domain.toc import TocCandidate, split_trailing_page_slash

from pdf_book_tool.services import bundled
from pdf_book_tool.services.ocr import local_engines


def _get_default_script() -> Path:
    """Search for pdf_toc_qwen.py in common skill directories."""
    skill_dirs = [
        Path.home() / ".cc-switch" / "skills" / "pdf-toc-qwen" / "scripts" / "pdf_toc_qwen.py",
        Path.home() / ".codex" / "skills" / "pdf-toc-qwen" / "scripts" / "pdf_toc_qwen.py",
    ]
    for script in skill_dirs:
        if script.is_file():
            return script
    return skill_dirs[0]


def _get_default_python() -> Path:
    """Search for Python interpreter in common skill directories."""
    skill_dirs = [
        Path.home() / ".cc-switch" / "skills" / "productivity" / "pdf-bw-batch-optimization" / ".venv-documents" / "Scripts" / "python.exe",
        Path.home() / ".codex" / "skills" / "pdf-bw-batch-optimization" / ".venv-documents" / "Scripts" / "python.exe",
    ]
    for python in skill_dirs:
        if python.is_file():
            return python
    return skill_dirs[0]


DEFAULT_SCRIPT = _get_default_script()
DEFAULT_PYTHON = _get_default_python()


def default_script() -> Path:
    """The script vendored in this build, falling back to the skill copy."""

    vendored = bundled.bundled_script(bundled.TOC_SCRIPT)
    return vendored if vendored is not None else DEFAULT_SCRIPT


FALLBACK_PYTHON = _get_default_python()


def _get_default_paddle_vl_python() -> Path:
    """Search for PaddleOCR-VL Python interpreter across drives."""
    import sys
    if sys.platform.startswith("win"):
        for drive in ("C:", "D:", "E:", "F:"):
            drive_path = Path(drive + "\\")
            if not drive_path.exists():
                continue
            candidate = drive_path / "OCR" / "environments" / "paddleocr-vl" / "Scripts" / "python.exe"
            if candidate.is_file():
                return candidate
    # Fallback
    return Path.home() / "Documents" / "OCR" / "environments" / "paddleocr-vl" / "Scripts" / "python.exe"


def _get_default_paddle_vl_pydeps() -> Path:
    """Search for PaddleOCR-VL site-packages across drives."""
    import sys
    if sys.platform.startswith("win"):
        for drive in ("C:", "D:", "E:", "F:"):
            drive_path = Path(drive + "\\")
            if not drive_path.exists():
                continue
            candidate = drive_path / "OCR" / "environments" / "paddleocr-vl" / "Lib" / "site-packages"
            if candidate.is_dir():
                return candidate
    # Fallback
    return Path.home() / "Documents" / "OCR" / "environments" / "paddleocr-vl" / "Lib" / "site-packages"


def _get_default_paddle_vl_model() -> Path:
    """Search for PaddleOCR-VL model across drives."""
    import sys
    if sys.platform.startswith("win"):
        for drive in ("C:", "D:", "E:", "F:"):
            drive_path = Path(drive + "\\")
            if not drive_path.exists():
                continue
            candidate = drive_path / "OCR" / "models" / "model-store" / "modelscope" / "PaddlePaddle" / "PaddleOCR-VL-1___6"
            if candidate.is_dir():
                return candidate
    # Fallback
    return Path.home() / "Documents" / "PdfBookTool" / "models" / "PaddleOCR-VL-1___6"


DEFAULT_PADDLE_VL_PYTHON = _get_default_paddle_vl_python()
DEFAULT_PADDLE_VL_PYDEPS = _get_default_paddle_vl_pydeps()
DEFAULT_PADDLE_VL_MODEL = _get_default_paddle_vl_model()

#: Route names as used by the settings dialog and the workbench.
ROUTE_AUTO = "auto"
ROUTE_JAPANESE = "japanese-ndlocr"
ROUTE_CLOUD = "cloud-api"
#: 只用本机 PaddleOCR-VL 模型：跳过文本层、不回落到云端 API。
ROUTE_LOCAL_VL = "local-paddleocr-vl"
#: 竖排/古籍：云端多模态模型 + 竖排专用提示词（见 services/ocr/vertical_toc.py）。
ROUTE_VERTICAL = "vertical-cloud"
ROUTE_LABEL = {
    ROUTE_AUTO: "自动（本机 PaddleOCR-VL → 云端 API）",
    ROUTE_JAPANESE: "日文/竖排优先走本地 NDLOCR",
    ROUTE_CLOUD: "只用云端 PaddleOCR API",
    ROUTE_LOCAL_VL: "只用本机 PaddleOCR-VL（不回落到云端）",
    ROUTE_VERTICAL: "竖排/古籍：云端视觉 OCR + 专用提示词",
    "local-text": "只用本地文本层（最快，不适合扫描件）",
    "vision-api": "视觉大模型 API（OpenAI 兼容，需在设置里绑定）",
}

#: Seconds allowed per TOC page before the subprocess is killed.
SECONDS_PER_PAGE = 600
MINIMUM_TIMEOUT = 900

ProgressCallback = Callable[[str], None]


class TocOcrError(RuntimeError):
    """Raised when the pipeline cannot produce usable entries."""


class TocOcrCancelled(RuntimeError):
    """Raised when the user cancelled a running recognition."""


@dataclass(frozen=True)
class ResolvedLocalVl:
    python: Path | None
    pydeps: Path | None
    device: str
    note: str


def _pydeps_for(python: Path) -> Path | None:
    environment = python.parent.parent
    candidates = [environment / "Lib" / "site-packages"]
    candidates.extend(sorted((environment / "lib").glob("python*/site-packages")) if (environment / "lib").is_dir() else [])
    return next((path for path in candidates if path.is_dir()), None)


@dataclass(frozen=True)
class SkillPaths:
    """Where the skill script and its interpreter live."""

    script: Path = field(default_factory=default_script)
    python: Path = DEFAULT_PYTHON
    paddle_vl_python: Path | None = None
    paddle_vl_pydeps: Path | None = None
    paddle_vl_model_dir: Path | None = None
    # "cpu" or "gpu:0"; resolve_for_run pairs GPU with a CUDA build.
    paddle_vl_device: str = "cpu"
    # A running inference service (vLLM/SGLang); empty means local weights.
    paddle_vl_server_url: str | None = None

    def resolved_script(self) -> Path:
        if self.script.is_file():
            return self.script
        return default_script()

    def resolved_python(self) -> Path:
        if self.python.is_file():
            return self.python
        # The build carries its own interpreter: the executable runs the
        # vendored scripts itself, so a migrated copy needs nothing on PATH.
        return bundled.interpreter()

    def resolved_pydeps(self) -> Path | None:
        """The PYTHONPATH the script should use, derived from the interpreter.

        The script hard-codes the *CPU* environment's ``site-packages`` as its
        default, which would shadow a different interpreter's own packages (e.g.
        a GPU environment's ``paddlepaddle-gpu``).  So derive
        ``<env>/Lib/site-packages`` from the chosen interpreter instead.
        """

        if self.paddle_vl_pydeps is not None:
            return self.paddle_vl_pydeps
        interpreter = self.paddle_vl_python or DEFAULT_PADDLE_VL_PYTHON
        return _pydeps_for(interpreter)

    def resolve_for_run(self) -> ResolvedLocalVl:
        python = self.paddle_vl_python or DEFAULT_PADDLE_VL_PYTHON
        pydeps = self.resolved_pydeps()
        device = self.paddle_vl_device or "cpu"
        if self.paddle_vl_server_url or not device.lower().startswith("gpu"):
            return ResolvedLocalVl(python, pydeps, device, "")
        resolved_python, resolved_device, note = local_engines.resolve_paddle_environment(python, device)
        if resolved_python != python:
            pydeps = _pydeps_for(resolved_python)
        return ResolvedLocalVl(resolved_python, pydeps, resolved_device, note)

    def resolved_model_dir(self) -> Path | None:
        """The model directory to pass, falling back to auto-detection.

        A leftover *empty* directory is the common failure mode (the weights were
        cleaned up or moved): passing it makes the pipeline fail after minutes,
        so prefer a directory that really contains a model.
        """

        if self.paddle_vl_model_dir is not None and local_engines._has_model_files(
            self.paddle_vl_model_dir
        ):
            return self.paddle_vl_model_dir
        return local_engines.check_local_ocr().paddle_vl_model_dir


@dataclass(frozen=True)
class TocExtraction:
    """Recognised entries plus what produced them."""

    candidates: tuple[TocCandidate, ...]
    source: str
    route: str
    command: tuple[str, ...] = ()
    output_tail: str = ""
    raw_entries: tuple[dict, ...] = field(default=())
    raw_text: str = ""


def build_command(
    *,
    pdf: Path,
    toc_pages: Sequence[int],
    first_page: int,
    dry_run_json: Path,
    route: str = ROUTE_AUTO,
    paths: SkillPaths | None = None,
    cloud_token: str | None = None,
    japanese_llm_cleanup: bool = False,
    llm_model: str | None = None,
    local_min_entries: int = 3,
    ndlocr_output_dir: Path | None = None,
) -> tuple[str, ...]:
    """Build the ``pdf_toc_qwen.py`` command line for one recognition run."""

    resolved = paths or SkillPaths()
    pages = ",".join(str(int(page)) for page in sorted({int(p) for p in toc_pages}))
    if not pages:
        raise TocOcrError("请先指定至少一个目录页")
    if int(first_page) < 1:
        raise TocOcrError("正文第一页的 PDF 页码必须 ≥ 1")

    command: list[str] = [
        str(resolved.resolved_python()),
        str(resolved.resolved_script()),
        str(Path(pdf)),
        "--toc-pages",
        pages,
        "--first-page",
        str(int(first_page)),
        "--dry-run-json",
        str(Path(dry_run_json)),
        "--local-min-entries",
        str(int(local_min_entries)),
    ]
    if route == ROUTE_JAPANESE:
        # 日文/竖排是本机路线：NDLOCR 在本机跑。**不能**在这里让脚本悄悄回落到云端
        # PaddleOCR API —— 软件对"把页面图片发到云端"一向要求先弹窗确认，而脚本自己会
        # 从 ~/.secrets/paddleocr.env 读到 Token 就直接上传（实测会发生）。
        command += ["--japanese-ndlocr-first", "--no-paddle-api"]
        ndlocr_python = local_engines.check_local_ocr(deep=True).ndlocr_python
        if ndlocr_python is not None:
            command += ["--ndlocr-python", str(ndlocr_python)]
        if japanese_llm_cleanup:
            # 只有用户在弹窗里同意过才会走到这里（发的是识别文本，不是页面图片）
            command.append("--ndlocr-text-llm-cleanup")
            if llm_model:
                command += ["--model", llm_model]
    elif route == ROUTE_CLOUD:
        # Force the cloud fallback: no local text pass, no local PaddleOCR-VL.
        command += ["--no-local", "--no-paddle-vl"]
        if cloud_token:
            command += ["--paddle-api-token", cloud_token]
    elif route == ROUTE_LOCAL_VL:
        # 只用本机模型：先跳过文本层，并禁掉云端回落（本机路线绝不偷偷上传页面图片）。
        command += ["--no-local", "--no-paddle-api"]
    local_vl = resolved.resolve_for_run()
    if local_vl.python is not None:
        command += ["--paddle-vl-python", str(local_vl.python)]
    if local_vl.pydeps is not None:
        command += ["--paddle-vl-pydeps", str(local_vl.pydeps)]
    model_dir = resolved.resolved_model_dir()
    if resolved.paddle_vl_server_url:
        # 走推理服务：模型在服务端，客户端不需要模型目录
        command += [
            "--paddle-vl-backend",
            "vllm-server",
            "--paddle-vl-server-url",
            str(resolved.paddle_vl_server_url),
        ]
    elif model_dir is not None:
        command += ["--paddle-vl-model-dir", str(model_dir)]
    if local_vl.device and local_vl.device != "cpu":
        command += ["--paddle-vl-device", local_vl.device]
    if ndlocr_output_dir is not None:
        command += ["--ndlocr-output-dir", str(Path(ndlocr_output_dir))]
    return tuple(command)


def parse_dry_run(payload: object, *, route: str) -> TocExtraction:
    """Convert a ``--dry-run-json`` payload into reviewable candidates."""

    if not isinstance(payload, dict):
        raise TocOcrError("识别结果格式不正确（不是 JSON 对象）")
    entries = payload.get("candidates")
    if not isinstance(entries, list):
        entries = payload.get("toc")
    if not isinstance(entries, list):
        entries = payload.get("entries")
    if not isinstance(entries, list) or not entries:
        raise TocOcrError("识别完成，但没有得到可用的目录条目")

    source = str(payload.get("source") or "unknown")
    candidates: list[TocCandidate] = []
    raw: list[dict] = []
    for item in entries:
        level, title, page = _as_triple(item)
        if level is None or title is None:
            continue
        page_missing = isinstance(item, dict) and item.get("status") == "page_missing"
        title, page = split_trailing_page_slash(title, page if not page_missing else 0)
        if not title:
            continue
        if page_missing:
            page = None
        if page is not None and page < 1:
            page = None
        raw.append({"level": level, "title": title.strip(), "page": page})
        candidates.append(
            TocCandidate(
                title=title.strip(),
                level=level,
                page=page,
                confidence=None,
                source=source,
            )
        )
    if not candidates:
        raise TocOcrError("识别完成，但没有得到可用的目录条目")
    return TocExtraction(
        candidates=tuple(candidates),
        source=source,
        route=route,
        raw_entries=tuple(raw),
        raw_text=str(payload.get("raw_text") or ""),
    )


def _as_triple(item: object) -> tuple[int | None, str | None, int | None]:
    """Accept both ``[level, title, page]`` lists and ``{title, level, page}`` dicts."""

    if isinstance(item, dict):
        try:
            raw_page = item.get("pdf_page", item.get("page"))
            try:
                page = int(raw_page)
            except (TypeError, ValueError):
                page = None
            return int(item.get("level", 1)), str(item["title"]), page
        except (KeyError, TypeError, ValueError):
            return None, None, None
    if isinstance(item, (list, tuple)) and len(item) >= 3:
        try:
            try:
                page = int(item[2])
            except (TypeError, ValueError):
                page = None
            return int(item[0]), str(item[1]), page
        except (TypeError, ValueError):
            return None, None, None
    return None, None, None


def _child_environment(log_path: Path, llm_api_key: str | None = None) -> dict[str, str]:
    """Child environment for a recognition run.

    The cloud key for the (explicitly consented) NDLOCR text cleanup rides in the
    environment — ``pdf_toc_qwen.py`` reads ``DASHSCOPE_API_KEY`` by default — so
    it never shows up in the child's command line / process list.
    """

    environment = bundled.child_environment(log_path)
    environment.pop("DASHSCOPE_API_KEY", None)
    if llm_api_key:
        environment["DASHSCOPE_API_KEY"] = llm_api_key
    return environment


def _terminate_process_tree(process: subprocess.Popen) -> None:
    """杀掉识别子进程及其派生的 paddle runner，绝不留下占显存的僵尸。"""
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                capture_output=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                check=False,
            )
        else:
            process.kill()
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        process.wait(timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass


def recognise(
    *,
    pdf: Path,
    toc_pages: Sequence[int],
    first_page: int,
    dry_run_json: Path,
    route: str = ROUTE_AUTO,
    paths: SkillPaths | None = None,
    cloud_token: str | None = None,
    japanese_llm_cleanup: bool = False,
    llm_api_key: str | None = None,
    llm_model: str | None = None,
    cancel: threading.Event | None = None,
    progress: ProgressCallback | None = None,
    ndlocr_output_dir: Path | None = None,
) -> TocExtraction:
    """Run the pipeline and return its entries.

    Output is streamed so a caller can show progress, and ``cancel`` (a
    ``threading.Event``) terminates the child process between output lines.

    ``japanese_llm_cleanup`` is the user's explicit consent for sending the
    NDLOCR *text* (never page images) to the cloud model when the local pass
    cannot cut entries; the key travels in the environment, not on the command
    line, so it stays out of the process list.
    """

    resolved_paths = paths or SkillPaths()
    local_vl = resolved_paths.resolve_for_run()
    command = build_command(
        pdf=pdf,
        toc_pages=toc_pages,
        first_page=first_page,
        dry_run_json=Path(dry_run_json),
        route=route,
        paths=resolved_paths,
        cloud_token=cloud_token,
        japanese_llm_cleanup=japanese_llm_cleanup,
        llm_model=llm_model,
        ndlocr_output_dir=ndlocr_output_dir,
    )
    if progress is not None:
        if resolved_paths.paddle_vl_server_url:
            url = resolved_paths.paddle_vl_server_url
            progress(f"本机识别：vLLM 服务（{url}）—— 图像不出本机，约 3–8 秒/页")
        else:
            device_name = "GPU" if local_vl.device.lower().startswith("gpu") else "CPU"
            progress(f"本机识别设备：{device_name}" + (f"（{local_vl.note}）" if local_vl.note else ""))
        progress("启动识别：" + Path(command[1]).name)

    timeout = max(MINIMUM_TIMEOUT, SECONDS_PER_PAGE * len(toc_pages))
    tail: list[str] = []
    # A windowed build has no console, so the script (running inside the app as
    # its own interpreter) prints into this log instead of the pipe.
    log_path = Path(dry_run_json).with_suffix(".log")
    try:
        log_path.unlink()
    except OSError:
        pass
    process = subprocess.Popen(  # noqa: S603 - fixed interpreter and script paths
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        env=_child_environment(log_path, llm_api_key if japanese_llm_cleanup else None),
    )
    started = time.monotonic()
    watcher_done = threading.Event()
    timed_out = threading.Event()

    def watch_cancel_and_timeout() -> None:
        while not watcher_done.wait(0.1):
            if process.poll() is not None:
                return
            if cancel is not None and cancel.is_set():
                _terminate_process_tree(process)
                return
            if time.monotonic() - started > timeout:
                timed_out.set()
                _terminate_process_tree(process)
                return

    watcher = threading.Thread(target=watch_cancel_and_timeout, daemon=True)
    watcher.start()
    try:
        assert process.stdout is not None
        for line in process.stdout:
            text = line.rstrip()
            if text:
                tail.append(text)
                del tail[:-40]
                if progress is not None:
                    progress(text)
            if cancel is not None and cancel.is_set():
                raise TocOcrCancelled("已取消识别")
            if time.monotonic() - started > timeout:
                raise TocOcrError(f"识别超时（超过 {timeout} 秒），已停止")
        return_code = process.wait(timeout=30)
        if cancel is not None and cancel.is_set():
            raise TocOcrCancelled("已取消识别")
        if timed_out.is_set():
            raise TocOcrError(f"识别超时（超过 {timeout} 秒），已停止")
    finally:
        watcher_done.set()
        if process.poll() is None:
            _terminate_process_tree(process)
        watcher.join(timeout=30)

    output_tail = "\n".join(tail[-12:]) or bundled.read_log_tail(log_path)
    if return_code != 0:
        raise TocOcrError(_failure_message(return_code, output_tail))

    try:
        payload = json.loads(Path(dry_run_json).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise TocOcrError(f"识别结果无法读取：{exc}") from exc
    extraction = parse_dry_run(payload, route=route)
    return TocExtraction(
        candidates=extraction.candidates,
        source=extraction.source,
        route=route,
        command=command,
        output_tail=output_tail,
        raw_entries=extraction.raw_entries,
        raw_text=extraction.raw_text,
    )


def _failure_message(return_code: int, tail: str) -> str:
    """Turn the pipeline's last lines into something a user can act on."""

    hint = ""
    lowered = tail.lower()
    if "cloud cleanup below threshold" in lowered:
        # 用户同意过、云端也整理了，但条目还是不够 —— 说明这页确实太糊
        hint = (
            "（已按你的同意把识别文本交给云端大模型整理，但可用条目仍然太少；"
            "可打开 NDLOCR 文本用「文本模式」逐行录入）"
        )
    elif "_ndlocr.txt" in tail or "NDLOCR 已经识别出文本" in tail:
        # 日文/竖排：环境是好的、NDLOCR 也跑通了，只是老印刷体切不出条目 ——
        # 提示语里已经带了文本路径，别再叠一句"本机环境检查"（会让人以为环境坏了）
        hint = "（按上面的路径打开 NDLOCR 文本，用「文本模式」逐行录入即可）"
    elif "no reliable toc entries" in lowered or "model dir not found" in lowered:
        check = local_engines.check_local_ocr()
        details = check.summary().replace("\n", " ")
        hint = (
            f"（本机 OCR 环境检查：{details} —— 可在「设置 → 目录识别」点"
            "「检测本机 OCR 环境」查看详情；本机模型不可用时请改用云端 API 或本地文本层）"
        )
    elif "paddocr_api_token" in lowered or "api token" in lowered:
        hint = "（可在设置里绑定云端 PaddleOCR Token，或改用本地识别）"
    elif "japanese" in lowered:
        hint = "（日文/竖排目录请把识别方式改成“日文/竖排优先走本地 NDLOCR”）"
    elif not tail:
        hint = "（没有任何输出，请检查设置里的脚本与解释器路径）"
    return f"识别失败（退出码 {return_code}）：{tail or '无输出'}{hint}"
