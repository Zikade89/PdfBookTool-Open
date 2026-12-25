"""按需启停本机 PaddleOCR-VL 推理服务（WSL 后端）。

软件在开始识别前调用 :func:`ensure_local_service_running`：如果服务没起来就悄悄拉起来
（WSL + 隐藏窗口），识别结束后用 :func:`stop_local_service` 关掉、把显存还回去。

只对**本机**地址（127.0.0.1 / localhost）做启停；远程地址一律不碰。
所有外部调用都带 ``errors="replace"``，避免子进程按系统码页输出时炸掉读取线程。
"""

from __future__ import annotations

import posixpath
import os
import subprocess
import time
import urllib.request
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urlparse

#: Optional WSL service configuration; users can set their own script path.
DEFAULT_DISTRO = os.environ.get("PDFBOOKTOOL_WSL_DISTRO", "Ubuntu")
DEFAULT_WSL_USER = os.environ.get("PDFBOOKTOOL_WSL_USER", "")
DEFAULT_START_SCRIPT = os.environ.get("PDFBOOKTOOL_OCR_START_SCRIPT", "")

#: 首次加载模型约 30–60 秒，留足余量
READY_TIMEOUT_SECONDS = 240.0
POLL_SECONDS = 3.0
PROBE_TIMEOUT_SECONDS = 3.0
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0", "[::1]"})
#: 本机常见的推理服务地址（vLLM/genai_server 默认端口）；顺序即优先级
CANDIDATE_SERVICE_URLS = ("http://127.0.0.1:8118/v1", "http://127.0.0.1:8000/v1", "http://127.0.0.1:8118")

#: 绕开系统代理：本机请求绝不能走 ALL_PROXY（实测会让 httpx/urllib 连 127.0.0.1 也走代理）
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

ProgressCallback = Callable[[str], None]


def is_local_endpoint(url: str | None) -> bool:
    """True 表示这是一个本机服务地址（才允许自动启停）。"""

    if not url:
        return False
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host in LOCAL_HOSTS


def models_url(url: str) -> str:
    """``http://127.0.0.1:8118/v1`` → ``http://127.0.0.1:8118/v1/models``。"""

    base = url.rstrip("/")
    return f"{base}/models" if base.endswith("/v1") else f"{base}/v1/models"


def is_ready(url: str | None, *, timeout: float = PROBE_TIMEOUT_SECONDS) -> bool:
    """服务是否已经在响应（不经过任何代理）。"""

    if not url or not is_local_endpoint(url):
        return False
    request = urllib.request.Request(models_url(url), method="GET")
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            return int(getattr(response, "status", 0) or 0) == 200
    except Exception:  # noqa: BLE001 - 连不上就是没就绪
        return False


def find_running_local_service(*, probe=is_ready) -> str | None:
    """探测本机有没有已经在跑的推理服务，返回第一个就绪的地址（没有就 None）。"""

    for url in CANDIDATE_SERVICE_URLS:
        if probe(url):
            return url
    return None


def sibling_stop_script(start_script: str) -> str:
    """启动脚本旁边的 ``stop-server.sh``。"""

    return posixpath.join(posixpath.dirname(start_script), "stop-server.sh")


def service_script_command(
    script: str,
    *,
    distro: str = DEFAULT_DISTRO,
    user: str = DEFAULT_WSL_USER,
) -> list[str]:
    """调用 WSL 里的脚本（不拼引号，避免命令行被 Windows 解析坏掉）。"""

    command = ["wsl.exe", "-d", distro]
    if user:
        command.extend(("-u", user))
    return [*command, "--", "bash", script]


def _run_hidden(command: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - 固定解释器与脚本路径
        command,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=max(1.0, timeout),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@dataclass(frozen=True)
class ServiceOutcome:
    """一次启停的结果。

    ``started_by_us`` 为 True 才应该由调用方在结束时停掉它（别关用户自己开的服务）。
    """

    ready: bool
    started_by_us: bool
    message: str


def ensure_local_service_running(
    url: str | None,
    *,
    distro: str = DEFAULT_DISTRO,
    user: str = DEFAULT_WSL_USER,
    start_script: str = DEFAULT_START_SCRIPT,
    ready_timeout: float = READY_TIMEOUT_SECONDS,
    poll_seconds: float = POLL_SECONDS,
    progress: ProgressCallback | None = None,
    cancel: object | None = None,
) -> ServiceOutcome:
    """服务没起来就拉起来，返回“是否就绪 / 是不是我们启动的”。"""

    if not url or not is_local_endpoint(url):
        return ServiceOutcome(False, False, "不是本机服务地址，不做启停")

    if is_ready(url, timeout=PROBE_TIMEOUT_SECONDS):
        return ServiceOutcome(True, False, "本机识别服务已在运行")

    if not start_script:
        return ServiceOutcome(False, False, "请在设置中指定本机识别服务的启动脚本")

    if progress is not None:
        progress(f"正在启动本机识别服务（首次加载模型约 30–60 秒）：{url}")
    try:
        result = _run_hidden(service_script_command(start_script, distro=distro, user=user), timeout=60.0)
    except subprocess.TimeoutExpired:
        return ServiceOutcome(False, True, "启动脚本超时（WSL 可能未运行）")
    except OSError as exc:
        return ServiceOutcome(False, True, f"无法调用 WSL：{exc}")

    output = "\n".join(
        line for line in (
            f"{getattr(result, 'stdout', '') or ''}\n{getattr(result, 'stderr', '') or ''}"
        ).splitlines() if line.strip()
    )
    output_tail = "；启动脚本输出：" + " | ".join(output.splitlines()[-3:]) if output else ""
    if getattr(result, "returncode", 0) != 0:
        return ServiceOutcome(False, True, f"启动脚本失败（退出码 {result.returncode}）{output_tail}")

    deadline = time.monotonic() + max(5.0, ready_timeout)
    while time.monotonic() < deadline:
        if cancel is not None and getattr(cancel, "is_set", lambda: False)():
            return ServiceOutcome(False, True, "已取消等待本机识别服务")
        if is_ready(url, timeout=PROBE_TIMEOUT_SECONDS):
            if progress is not None:
                progress("本机识别服务已就绪")
            return ServiceOutcome(True, True, "本机识别服务已启动")
        time.sleep(max(0.5, poll_seconds))

    return ServiceOutcome(
        False, True,
        "本机识别服务启动超时" + output_tail
        + "（首次加载模型约 30–60 秒；若一直不起，检查 WSL 里 ~/vllm-server.log）",
    )


def stop_local_service(
    *,
    distro: str = DEFAULT_DISTRO,
    user: str = DEFAULT_WSL_USER,
    start_script: str = DEFAULT_START_SCRIPT,
    progress: ProgressCallback | None = None,
) -> tuple[bool, str]:
    """停掉服务并确认端口已释放；返回 (是否已停, 说明)。"""

    if not start_script:
        return False, "未配置本机识别服务的启动脚本"

    if progress is not None:
        progress("正在关闭本机识别服务（释放显存）…")
    stop_script = sibling_stop_script(start_script)
    try:
        _run_hidden(service_script_command(stop_script, distro=distro, user=user), timeout=90.0)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"关闭服务时出错：{exc}"

    url = "http://127.0.0.1:8118/v1"
    for _ in range(10):
        if not is_ready(url, timeout=2.0):
            return True, "本机识别服务已关闭，显存已释放"
        time.sleep(1.5)
    return False, "服务仍在响应，可能稍后才完全退出"
