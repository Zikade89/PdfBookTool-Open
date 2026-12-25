"""检测本机的本地 OCR 环境（PaddleOCR-VL / NDLOCR），并说明缺什么。

本地识别依赖两个外部东西：解释器与模型权重。用户的机器上这些路径会被搬动、
清理或换盘，而"模型目录存在但为空"是最隐蔽的情况——脚本只在真正跑 OCR 时才
发现，用户要等好几分钟才看到失败。所以这里做一次轻量体检：

* 解释器：给定路径 → 环境变量与用户目录中的 Python 候选；
* 模型目录：给定路径 → 名字含 PaddleOCR-VL 的目录，**必须真的含模型文件**；
* 返回可用的绝对路径 + 人类可读的问题清单（供设置窗口与识别前预检使用）。
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

#: 模型目录里应当出现的文件特征（PaddleOCR-VL 用 inference/config + 权重）。
MODEL_MARKERS = ("inference.json", "config.json", "model.pdparams")
MODEL_SUFFIXES = (".pdparams", ".safetensors", ".pdmodel", ".onnx")
_PADDLE_CUDA_CACHE: dict[tuple[Path, int], bool | None] = {}


def probe_paddle_cuda(python: Path | None, *, timeout: float = 60.0) -> bool | None:
    """Return whether this interpreter's Paddle build supports CUDA, if known."""
    if python is None:
        return None
    python = Path(python)
    try:
        key = (python.resolve(), python.stat().st_mtime_ns)
    except OSError:
        return None
    if key not in _PADDLE_CUDA_CACHE:
        try:
            result = subprocess.run(
                [str(python), "-c", "import paddle; print(paddle.device.is_compiled_with_cuda())"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            value = None
        else:
            output = (result.stdout or "").strip().lower()
            value = output == "true" if result.returncode == 0 and output in {"true", "false"} else None
        _PADDLE_CUDA_CACHE[key] = value
    return _PADDLE_CUDA_CACHE[key]


def find_cuda_paddle_environment(python: Path | None) -> Path | None:
    """Find a CUDA-capable PaddleOCR-VL interpreter beside the selected environment."""
    if python is None:
        return None
    path = Path(python)
    environment = path.parent.parent
    if environment.name == ".venv":
        environment = environment.parent
    root = environment.parent
    try:
        siblings = sorted(root.iterdir(), key=lambda item: item.name.lower())
    except OSError:
        return None
    for sibling in siblings:
        if sibling == environment or not sibling.is_dir() or "paddleocr-vl" not in sibling.name.lower():
            continue
        for candidate in _venv_pythons(sibling):
            if candidate.is_file() and probe_paddle_cuda(candidate) is True:
                return candidate
    return None


def resolve_paddle_environment(python: Path | None, device: str) -> tuple[Path | None, str, str]:
    """Pair a requested device with a usable Paddle interpreter when known."""
    requested = device or "cpu"
    if python is None or not requested.lower().startswith("gpu"):
        return python, requested, ""
    if probe_paddle_cuda(python) is not False:
        return python, requested, ""
    alternative = find_cuda_paddle_environment(python)
    if alternative is not None:
        return alternative, requested, f"已自动改用 GPU 环境：{alternative}"
    return (python, "cpu", "该环境里的 paddle 是 CPU 版，不能跑 gpu:0 —— "
            "已自动改用 CPU 识别（设置里可改回 CPU 免去这次探测）")


def _has_model_files(directory: Path, *, limit: int = 4000) -> bool:
    """Is there a real model in *directory* (not just an empty leftover folder)?"""

    if not directory.is_dir():
        return False
    checked = 0
    for root, _dirs, files in os.walk(directory):
        for name in files:
            checked += 1
            if name in MODEL_MARKERS or name.endswith(MODEL_SUFFIXES):
                return True
            if checked >= limit:
                return False
    return False


def _candidate_directories(roots: Iterable[Path]) -> list[Path]:
    found: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        try:
            children = sorted(root.iterdir(), key=lambda item: item.name.lower())
        except OSError:
            continue
        for child in children:
            if "paddleocr-vl" in child.name.lower():
                # 跟随符号链接：真正的模型可能在链接目标里。
                found.append(child.resolve() if child.is_symlink() else child)
    return found


def default_model_roots() -> tuple[Path, ...]:
    """Where this host keeps OCR models (plus the configured default's parents).

    Supports PDFBOOKTOOL_MODEL_HOME environment variable and searches across
    multiple drives on Windows.
    """
    roots: list[Path] = []

    # Environment variable override
    if model_home := os.environ.get("PDFBOOKTOOL_MODEL_HOME"):
        roots.append(Path(model_home).expanduser())

    # Standard user cache and application data locations.
    if sys.platform == "darwin":
        roots.append(Path.home() / "Library" / "Application Support" / "PdfBookTool" / "models")
    elif sys.platform.startswith("win"):
        roots.append(Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "PdfBookTool" / "models")

    # Cross-platform user locations
    roots.extend([
        Path.home() / "Documents" / "PdfBookTool" / "models",
        Path.home() / ".cache" / "modelscope" / "hub" / "models",
    ])

    return tuple(roots)


#: NDLkotenOCR-Lite 真正依赖的运行时（requirements.txt 的核心；不含 flet GUI 那套）。
#: 注意：**不能**去查 ``ndlocr_lite`` / ``cv2`` —— 这套官方 Lite 安装里根本没有这两个名字，
#: 查了会把完好的环境误报成"缺模块"（0.1.25 修的就是这个误报）。
NDLOCR_LITE_MODULES = ("numpy", "onnxruntime", "PIL", "pypdfium2", "yaml")
#: 另一套打包（ndlocr_lite）的标志模块：它的依赖与 Lite 不同，命中就别按 Lite 判
NDLOCR_PACKAGE_MODULES = ("ndlocr_lite",)


def find_ndlocr_ocr_script(python: Path) -> Path | None:
    """从解释器路径反查 NDLkotenOCR-Lite 的 ``src/ocr.py``。

    ``<user OCR directory>/ndlocr-lite/.venv/Scripts/python.exe``
    → ``<OCR 环境>/ndlocr-lite/ndlkotenocr-lite-src/src/ocr.py``
    """

    for parent in python.parents[:4]:
        try:
            candidates = sorted(parent.glob("*/src/ocr.py"))
        except OSError:
            continue
        for candidate in candidates:
            if candidate.is_file():
                return candidate
    return None


def _pick_ndlocr(
    candidates: Sequence[Path], *, deep: bool
) -> tuple[Path | None, Path | None, str | None]:
    """挑一个**真能用**的 NDLOCR 解释器。

    只看文件名会踩坑：这台机器上 ``ndlocr-full\\.venv`` 排在 ``ndlocr-lite`` 前面，
    而那个 venv 是残的（缺 numpy/onnxruntime/PIL/pypdfium2），于是好用的 Lite 永远
    被挡住、软件一直报"NDLOCR 缺失"。``deep=True`` 时逐个探，取第一个能用的。

    返回 ``(解释器, 源码, 都不行时的原因)``。
    """

    if not deep:
        first = _first_file(candidates)
        return first, (find_ndlocr_ocr_script(first) if first is not None else None), None

    reason: str | None = None
    for candidate in candidates:
        if not candidate.is_file():
            continue
        lite_missing = _probe_import(candidate, NDLOCR_LITE_MODULES)
        if not lite_missing:
            script = find_ndlocr_ocr_script(candidate)
            if script is not None:
                return candidate, script, None
            reason = (
                "NDLOCR 解释器在，但没找到配套源码 "
                "（…\\ndlocr-*\\ndlkotenocr-lite-src\\src\\ocr.py），日文/竖排路线会失败"
            )
            continue
        if not _probe_import(candidate, NDLOCR_PACKAGE_MODULES):
            # ndlocr_lite 那套自带安装：依赖与 Lite 不同，也不需要有 repo 源码
            return candidate, None, None
        reason = f"NDLOCR 解释器缺少模块 {', '.join(lite_missing)}（日文/竖排这条路线会失败）"
    return None, None, reason


def default_environment_roots() -> tuple[Path, ...]:
    """Where this host keeps OCR environments.

    Supports environment variables: PDFBOOKTOOL_OCR_HOME, OCR_HOME, NDLOCR_ROOT.
    Searches across multiple drives on Windows.
    """
    roots = [
        Path(value).expanduser()
        for name in ("PDFBOOKTOOL_OCR_HOME", "OCR_HOME", "NDLOCR_ROOT")
        if (value := os.environ.get(name))
    ]
    if sys.platform == "darwin":
        roots.extend(
            (
                Path.home() / ".local" / "share" / "ocr",
                Path.home() / "Documents" / "PdfBookTool" / "OCR",
                Path.home() / "Documents" / "OCR",
            )
        )
    elif sys.platform.startswith("win"):
        roots.extend((
            Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "PdfBookTool" / "OCR",
            Path.home() / "Documents" / "OCR",
            Path.home() / "OCR",
        ))
    else:
        # Linux and other Unix-like systems
        roots.extend(
            (
                Path.home() / ".local" / "share" / "ocr",
                Path.home() / "Documents" / "OCR",
                Path.home() / "OCR",
            )
        )
    return tuple(dict.fromkeys(roots))


@dataclass(frozen=True)
class LocalOcrCheck:
    """Result of one local-environment probe."""

    paddle_vl_python: Path | None = None
    paddle_vl_model_dir: Path | None = None
    ndlocr_python: Path | None = None
    ndlocr_script: Path | None = None
    issues: tuple[str, ...] = field(default=())
    paddle_vl_cuda: bool | None = None
    paddle_vl_device_in_use: str = "cpu"
    paddle_vl_python_in_use: Path | None = None

    @property
    def paddle_vl_ready(self) -> bool:
        return self.paddle_vl_python is not None and self.paddle_vl_model_dir is not None

    @property
    def ndlocr_ready(self) -> bool:
        return self.ndlocr_python is not None

    def summary(self) -> str:
        if self.paddle_vl_cuda is False:
            if self.paddle_vl_device_in_use.lower().startswith("gpu"):
                head = ("「PaddleOCR-VL Python」指向的是 CPU 版 paddle 环境；"
                        f"按「本机识别用 = GPU」会自动改用：{self.paddle_vl_python_in_use}")
            else:
                head = "本机 PaddleOCR-VL 的 GPU 设置与 CPU 版 paddle 不匹配。"
        elif self.paddle_vl_ready and self.ndlocr_ready:
            head = "本机 OCR 环境可用。"
        elif self.paddle_vl_ready:
            head = "本机 PaddleOCR-VL 可用（NDLOCR 缺失）。"
        elif self.ndlocr_ready:
            head = "本机 NDLOCR 可用（PaddleOCR-VL 缺失）。"
        else:
            head = "本机 OCR 不可用：下面的问题需要先解决。"
        if self.paddle_vl_device_in_use.lower().startswith("gpu"):
            device_line = f"本机识别设备：GPU（{self.paddle_vl_python_in_use}）"
        elif self.paddle_vl_cuda is False:
            device_line = ("本机识别设备：CPU（「PaddleOCR-VL Python」指向的是 CPU 版 paddle 环境，"
                           "本机也没找到可用的 CUDA 版 paddle 环境，只能用 CPU 识别；"
                           "装好 CUDA 版环境后把这一栏指过去即可用 GPU）")
        else:
            device_line = "本机识别设备：CPU"
        details = head + ("\n- " + "\n- ".join(self.issues) if self.issues else "")
        return details + "\n" + device_line


def _probe_import(python: Path, modules: Sequence[str], *, timeout: float = 30.0) -> tuple[str, ...]:
    """Ask an interpreter to import *modules*; return the ones it cannot import."""

    code = (
        "import importlib.util as u\n"
        f"print('|'.join(m for m in {list(modules)!r} if u.find_spec(m) is None))\n"
    )
    try:
        result = subprocess.run(  # noqa: S603 - fixed interpreter, generated code
            [str(python), "-c", code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return tuple(modules)
    if result.returncode != 0:
        return tuple(modules)
    missing = [name for name in (result.stdout or "").strip().split("|") if name]
    return tuple(missing)


def check_local_ocr(
    *,
    configured_python: Path | None = None,
    configured_model_dir: Path | None = None,
    configured_ndlocr_python: Path | None = None,
    configured_device: str | None = None,
    model_roots: Sequence[Path] | None = None,
    environment_roots: Sequence[Path] | None = None,
    deep: bool = False,
) -> LocalOcrCheck:
    """Resolve the local OCR interpreter + model, and report what is wrong.

    ``deep=True`` additionally asks each interpreter to import its packages: an
    interpreter that exists but cannot import ``paddleocr`` / ``ndlocr_lite``
    looks "ready" to a file check while every run would still fail.
    """

    issues: list[str] = []

    roots = environment_roots if environment_roots is not None else default_environment_roots()

    # --- PaddleOCR-VL 解释器 -------------------------------------------------
    python = _first_file(
        [configured_python] if configured_python else [],
        _environment_pythons(roots, "paddleocr-vl"),
    )
    if python is None:
        issues.append("找不到 PaddleOCR-VL 的 Python 解释器；请在设置中指定环境路径")
    elif deep:
        missing = _probe_import(python, ("paddleocr", "paddlex"))
        if missing:
            issues.append(
                f"PaddleOCR-VL 解释器缺少模块 {', '.join(missing)}（该环境不完整，本机识别会失败）"
            )
    cuda = None
    python_in_use, device_in_use, _note = resolve_paddle_environment(python, configured_device or "cpu")
    if python is not None and (configured_device or "").lower().startswith("gpu"):
        cuda = probe_paddle_cuda(python)
        if cuda is False:
            alternative = find_cuda_paddle_environment(python)
            advice = (f"同机找到的 GPU 环境路径：{alternative}" if alternative else "把本机识别用的设备改回 CPU")
            issues.append(f"该解释器是 CPU 版 paddle，用 gpu 会整页失败；{advice}。")

    # --- PaddleOCR-VL 模型 ---------------------------------------------------
    candidates = _candidate_directories(model_roots or default_model_roots())
    if configured_model_dir is not None and configured_model_dir not in candidates:
        candidates.insert(0, configured_model_dir)
    model_dir = next((path for path in candidates if _has_model_files(path)), None)
    if model_dir is None:
        if candidates:
            empties = "、".join(str(path) for path in candidates[:3])
            issues.append(
                f"PaddleOCR-VL 模型目录里没有模型文件（找到空目录：{empties}）——"
                "模型权重可能被清理或搬走了；本机识别会失败，请恢复模型或改用云端 API"
            )
        else:
            issues.append("找不到 PaddleOCR-VL 模型目录；请在设置中指定模型路径")

    # --- NDLOCR --------------------------------------------------------------
    ndlocr_candidates = [configured_ndlocr_python] if configured_ndlocr_python else []
    if environment_roots is None:
        if python_override := os.environ.get("NDLOCR_PYTHON"):
            ndlocr_candidates.append(Path(python_override).expanduser())
        if home_override := os.environ.get("NDLOCR_LITE_HOME"):
            ndlocr_candidates.extend(_venv_pythons(Path(home_override).expanduser()))
    ndlocr_candidates.extend(_environment_pythons(roots, "ndlocr"))
    ndlocr, ndlocr_script, ndlocr_reason = _pick_ndlocr(ndlocr_candidates, deep=deep)
    if ndlocr is None:
        issues.append(
            ndlocr_reason
            or "找不到 NDLOCR 的 Python 解释器（请检查本机 ndlocr-lite 环境）"
        )

    return LocalOcrCheck(
        paddle_vl_python=python,
        paddle_vl_model_dir=model_dir,
        ndlocr_python=ndlocr,
        ndlocr_script=ndlocr_script,
        issues=tuple(issues),
        paddle_vl_cuda=cuda,
        paddle_vl_device_in_use=device_in_use,
        paddle_vl_python_in_use=python_in_use,
    )


def _environment_pythons(roots: Sequence[Path], keyword: str) -> list[Path]:
    """Find Windows and macOS virtualenv interpreters under matching folders."""

    found: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        if keyword in root.name.lower():
            found.extend(_venv_pythons(root))
        try:
            children = sorted(root.iterdir(), key=lambda item: item.name.lower())
        except OSError:
            continue
        for child in children:
            if keyword not in child.name.lower():
                continue
            found.extend(_venv_pythons(child))
    return found


def _venv_pythons(environment: Path) -> tuple[Path, ...]:
    return (
        environment / "Scripts" / "python.exe",
        environment / ".venv" / "Scripts" / "python.exe",
        environment / "bin" / "python",
        environment / ".venv" / "bin" / "python",
    )


def _first_file(*groups: Sequence[Path | None]) -> Path | None:
    for group in groups:
        for path in group:
            if path is not None and Path(path).is_file():
                return Path(path)
    return None
