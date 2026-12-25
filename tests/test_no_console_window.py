"""The optimizer subprocess must never open a console window.

The application is a windowed build: when it starts a console-subsystem child
(``python.exe`` running a bundled helper) without flags, Windows gives
that child a console window of its own — the black box that used to flash up
during a black-and-white optimization.  ``CREATE_NO_WINDOW`` suppresses it, and
the helper subprocesses inherit the hidden console.
"""

from __future__ import annotations

import ctypes
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

import pytest

from pdf_book_tool.services import bw_pipeline

if sys.platform != "win32":
    pytest.skip("Windows console behaviour", allow_module_level=True)

WINDOWS_ONLY = pytest.mark.skipif(sys.platform != "win32", reason="Windows console behaviour")

user32 = ctypes.WinDLL("user32", use_last_error=True)
WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


def _window_class_names(pid: int) -> list[str]:
    """Return the class names of every top-level window owned by *pid*."""

    names: list[str] = []

    def callback(hwnd: int, _lparam: int) -> bool:
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid:
            buffer = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, buffer, 256)
            names.append(buffer.value)
        return True

    user32.EnumWindows(WNDENUMPROC(callback), 0)
    return names


def test_inhouse_helper_uses_hidden_flags() -> None:
    assert bw_pipeline._hidden_process_flags() == subprocess.CREATE_NO_WINDOW


@WINDOWS_ONLY
def test_window_detector_works_on_a_known_process() -> None:
    """Guard the detector itself: Explorer always owns top-level windows."""

    import subprocess as _subprocess

    listing = _subprocess.run(
        ("tasklist", "-FI", "IMAGENAME eq explorer.exe", "-NH"),
        capture_output=True,
        text=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    ).stdout
    pid_text = listing.split()[1] if listing.split() else ""
    if not pid_text.isdigit():
        pytest.skip("Explorer is not running; cannot self-check the detector")

    assert _window_class_names(int(pid_text)), "window enumeration returned nothing"


@WINDOWS_ONLY
def test_optimizer_child_has_no_console_window(tmp_path: Path) -> None:
    sleeper = tmp_path / "sleeper.py"
    sleeper.write_text("import time\ntime.sleep(4)\n", encoding="utf-8")

    process = subprocess.Popen(
        (sys.executable, str(sleeper)),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=bw_pipeline._hidden_process_flags(),
    )
    try:
        time.sleep(1.2)
        assert process.poll() is None, "the probe process died too early"
        windows = _window_class_names(process.pid)
    finally:
        process.kill()
        process.wait(timeout=10)

    console_windows = [name for name in windows if "ConsoleWindow" in name]
    assert not console_windows, f"子进程仍然带窗口: {windows}"
    assert not windows, f"子进程不应有任何窗口，实际: {windows}"
