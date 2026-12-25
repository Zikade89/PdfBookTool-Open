"""Persist resizable top-level window dimensions and splitter positions."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import QApplication, QDialog, QSplitter, QWidget

from pdf_book_tool.services.platform_paths import application_data_directory


def window_state_path() -> Path:
    return application_data_directory() / "window_state.json"


def _isolated() -> bool:
    return bool((os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules)
                and not os.environ.get("PDFBOOKTOOL_APP_DIR"))


def _read() -> dict:
    if _isolated():
        return {}
    try:
        value = json.loads(window_state_path().read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _save(key: str, window: QWidget, splitters: Mapping[str, QSplitter]) -> None:
    if _isolated():
        return
    path = window_state_path()
    data = _read()
    data[key] = {
        "width": window.width(), "height": window.height(),
        "splitters": {name: splitter.sizes() for name, splitter in splitters.items()},
    }
    temporary: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                         prefix=".window_state-", suffix=".json", delete=False) as file:
            temporary = file.name
            json.dump(data, file, ensure_ascii=False)
        os.replace(temporary, path)
    except OSError:
        if temporary:
            try:
                os.unlink(temporary)
            except OSError:
                pass


class _GeometrySaver(QObject):
    def __init__(self, window: QWidget, key: str, splitters: Mapping[str, QSplitter]) -> None:
        super().__init__(window)
        self.key = key
        self.splitters = dict(splitters)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        if event.type() in (QEvent.Type.Close, QEvent.Type.Hide) and isinstance(watched, QWidget):
            _save(self.key, watched, self.splitters)
        return False


def configure_resizable_window(
    window: QWidget, *, key: str, default_size: tuple[int, int] | None = None,
    min_size: tuple[int, int] = (360, 260),
    splitters: Mapping[str, QSplitter] | None = None,
) -> None:
    """Enable resizing, restore a safe size, and save it on close or hide."""

    window.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
    window.setWindowFlag(Qt.WindowType.WindowMinimizeButtonHint, True)
    if isinstance(window, QDialog):
        window.setSizeGripEnabled(True)
    screen = window.screen() or QApplication.primaryScreen()
    available = screen.availableGeometry() if screen else None
    if available:
        window.setMinimumSize(min(min_size[0], available.width()),
                              min(min_size[1], available.height()))
    else:
        window.setMinimumSize(*min_size)
    state = _read().get(key, {})
    if not isinstance(state, dict):
        state = {}
    hint = window.sizeHint()
    fallback = default_size or (hint.width(), hint.height())
    width = state.get("width", fallback[0])
    height = state.get("height", fallback[1])
    if not isinstance(width, int) or width <= 0:
        width = fallback[0]
    if not isinstance(height, int) or height <= 0:
        height = fallback[1]
    if available:
        width = min(width, max(1, int(available.width() * .92)))
        height = min(height, max(1, int(available.height() * .92)))
    window.resize(max(window.minimumWidth(), width), max(window.minimumHeight(), height))
    active_splitters = dict(splitters or {})
    saved_splitters = state.get("splitters", {})
    if isinstance(saved_splitters, dict):
        for name, splitter in active_splitters.items():
            sizes = saved_splitters.get(name)
            if (isinstance(sizes, list) and len(sizes) == splitter.count()
                    and all(isinstance(value, int) and value >= 0 for value in sizes)
                    and any(sizes)):
                splitter.setSizes(sizes)
    saver = _GeometrySaver(window, key, active_splitters)
    window.installEventFilter(saver)
    window._geometry_saver = saver  # keep Python wrapper alive
