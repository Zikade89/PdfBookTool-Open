"""Per-platform locations and capabilities.

The application is meant to run on Windows and macOS from the same source, so
every path that used to be hard-wired to ``%LOCALAPPDATA%`` lives here instead.
Windows behaviour is unchanged: ``%LOCALAPPDATA%\\PdfBookTool``.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

APPLICATION_DIRECTORY_NAME = "PdfBookTool"


def is_windows() -> bool:
    return sys.platform.startswith("win")


def is_macos() -> bool:
    return sys.platform == "darwin"


def application_data_directory() -> Path:
    """Return the folder that holds settings, jobs and secrets.

    ``PDFBOOKTOOL_APP_DIR`` 非空时优先使用它，便于测试和探针把应用数据
    与用户的真实目录隔离。

    * Windows: ``%LOCALAPPDATA%\\PdfBookTool`` (home fallback when unset)
    * macOS: ``~/Library/Application Support/PdfBookTool``
    * other: ``$XDG_DATA_HOME/PdfBookTool`` or ``~/.local/share/PdfBookTool``
    """

    override = os.environ.get("PDFBOOKTOOL_APP_DIR", "").strip()
    if override:
        return Path(override)
    if is_windows():
        base = os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")
        return Path(base) / APPLICATION_DIRECTORY_NAME
    if is_macos():
        return Path.home() / "Library" / "Application Support" / APPLICATION_DIRECTORY_NAME
    base = os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")
    return Path(base) / APPLICATION_DIRECTORY_NAME


