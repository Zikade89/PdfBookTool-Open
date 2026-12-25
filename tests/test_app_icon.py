"""The bundled application icon must be a usable multi-size Windows icon."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from PIL import Image

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pdf_book_tool import app as application_module  # noqa: E402

ASSETS = Path(application_module.__file__).resolve().parent / "assets"


def test_icon_asset_exists_and_is_square() -> None:
    icon = ASSETS / "app.ico"
    master = ASSETS / "app.png"

    assert icon.is_file(), "Icon asset missing: src/pdf_book_tool/assets/app.ico"
    assert master.is_file()
    with Image.open(master) as image:
        assert image.width == image.height


def test_icon_contains_the_windows_taskbar_sizes() -> None:
    with Image.open(ASSETS / "app.ico") as icon:
        sizes = {size[0] for size in icon.info["sizes"]}

    assert {16, 32, 48, 256} <= sizes, f"missing icon sizes: {sorted(sizes)}"


def test_application_window_icon_loads() -> None:
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    application = QApplication.instance() or QApplication([])
    icon = application_module._application_icon()

    assert icon is not None
    assert not icon.isNull()
    assert icon.availableSizes(), "Qt could not read any icon size"
    application.setWindowIcon(icon)
    assert not application.windowIcon().isNull()


def test_icon_probe_finds_the_frozen_bundle_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """In a frozen app the asset sits under _MEIPASS/pdf_book_tool/assets."""

    bundle = tmp_path / "MEIPASS"
    assets = bundle / "pdf_book_tool" / "assets"
    assets.mkdir(parents=True)
    (assets / "app.ico").write_bytes((ASSETS / "app.ico").read_bytes())
    monkeypatch.setattr(application_module.sys, "_MEIPASS", str(bundle), raising=False)
    monkeypatch.setattr(application_module, "__file__", str(bundle / "app.py"))

    assert application_module.application_icon_path() == assets / "app.ico"


def test_icon_probe_reports_a_missing_asset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(application_module.sys, "_MEIPASS", str(tmp_path / "empty"), raising=False)
    monkeypatch.setattr(application_module, "__file__", str(tmp_path / "app.py"))

    assert application_module.application_icon_path() is None
