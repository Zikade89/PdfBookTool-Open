"""跨窗口/跨实例的"同一时间只跑一个识别任务"锁。"""

from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from pdf_book_tool.services import platform_paths


class OcrBusyError(RuntimeError):
    """另一个识别任务正在运行。"""


@dataclass(frozen=True)
class RunLock:
    path: Path
    _pid: int = field(repr=False)
    _started: str = field(repr=False)

    def release(self) -> None:
        """Only remove the lock this acquisition wrote."""
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            if payload.get("pid") == self._pid and payload.get("started") == self._started:
                self.path.unlink(missing_ok=True)
        except (OSError, ValueError, AttributeError):
            pass


def _windows_pid_alive(pid: int) -> bool:
    """Check a process without os.kill, which fails in windowed frozen builds."""
    import ctypes
    from ctypes import wintypes

    process_query_limited_information = 0x1000
    still_active = 259
    error_access_denied = 5
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        return ctypes.get_last_error() == error_access_denied
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True
        return code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def _pid_alive(pid: object) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            return _windows_pid_alive(pid)
        except OSError:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def acquire_run_lock(label: str, *, directory: Path | None = None) -> RunLock:
    """Atomically claim the single recognition slot, replacing stale claims."""
    base = Path(directory) if directory is not None else platform_paths.application_data_directory()
    base.mkdir(parents=True, exist_ok=True)
    path = base / "ocr-run.lock"
    now = datetime.now().astimezone()
    started = now.isoformat()
    payload = {"pid": os.getpid(), "started": started, "label": label}
    for _ in range(60):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                existing = json.loads(path.read_text(encoding="utf-8"))
                previous = datetime.fromisoformat(existing["started"])
                if previous.tzinfo is None:
                    previous = previous.astimezone()
                active = (
                    _pid_alive(existing.get("pid"))
                    and timedelta(0) <= now - previous < timedelta(hours=6)
                )
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                # Another instance may have created the file but not finished
                # writing its JSON yet. Let that writer finish before takeover.
                try:
                    if time.time() - path.stat().st_mtime < 1:
                        time.sleep(0.05)
                        continue
                except FileNotFoundError:
                    continue
                active = False
                existing = {}
            if active:
                time_text = previous.astimezone().strftime("%H:%M")
                raise OcrBusyError(
                    f"已经有一个识别任务正在运行（{existing.get('label', '识别任务')} · {time_text} 开始）。"
                    "同时跑两个会把显卡显存占满、两个都会卡住——请等它结束，"
                    "或先在那个窗口点「取消识别」。"
                )
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            continue
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=False)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return RunLock(path, payload["pid"], started)
    raise OcrBusyError("识别任务锁正在被其他窗口更新，请稍后重试。")
