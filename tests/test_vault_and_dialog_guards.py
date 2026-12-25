"""Guards for two production failures: silent vault errors, unreachable buttons.

The API-key save used to abort with a ``TypeError`` inside ``write_bytes``
because the DPAPI call was read with the wrong pywin32 return shape, and the
dialog closed anyway — so the key was lost without a word.  The same dialog was
taller than the screen on a scaled display, which hid OK behind the taskbar.
Both are pinned here.
"""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtCore import QRect, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog, QScrollArea  # noqa: E402

from pdf_book_tool.services.secrets import (  # noqa: E402
    DpapiSecretStore,
    WindowsDpapiProtector,
)
from pdf_book_tool.ui.settings_dialog import SettingsDialog  # noqa: E402

WINDOWS_ONLY = pytest.mark.skipif(sys.platform != "win32", reason="DPAPI exists only on Windows")


@pytest.fixture(scope="module")
def application() -> QApplication:
    return QApplication.instance() or QApplication([])


class _ScreenStub:
    """Minimal stand-in for a QScreen with a fixed available geometry."""

    def __init__(self, rect: QRect) -> None:
        self._rect = rect

    def availableGeometry(self) -> QRect:
        return self._rect


# ----------------------------------------------------------------- secret vault


def test_protector_accepts_both_pywin32_shapes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Older pywin32 returns (description, data); newer returns the bytes alone."""

    for returns_tuple in (False, True):

        def protect(data: bytes, *_args, _tuple: bool = returns_tuple, **_kwargs) -> object:
            payload = b"CIPHER" + data
            return ("desc", payload) if _tuple else payload

        def unprotect(_data: bytes, *_args, _tuple: bool = returns_tuple, **_kwargs) -> object:
            return ("desc", b"PLAIN") if _tuple else b"PLAIN"

        fake = types.SimpleNamespace(CryptProtectData=protect, CryptUnprotectData=unprotect)
        monkeypatch.setitem(sys.modules, "win32crypt", fake)

        protector = WindowsDpapiProtector()
        protected = protector.protect(b"-x")
        assert protected == b"CIPHER-x", f"tuple shape={returns_tuple}"
        assert protector.unprotect(b"junk") == b"PLAIN", f"tuple shape={returns_tuple}"


@WINDOWS_ONLY
def test_real_dpapi_round_trip() -> None:
    """The real win32crypt call must return bytes that decode back."""

    protector = WindowsDpapiProtector()

    protected = protector.protect(b"hello-secret")

    assert isinstance(protected, bytes)
    assert len(protected) > 8
    assert protector.unprotect(protected) == b"hello-secret"


@WINDOWS_ONLY
def test_dpapi_store_writes_a_readable_secret(tmp_path: Path) -> None:
    """This is the exact call the settings dialog makes when saving a key."""

    store = DpapiSecretStore(directory=tmp_path / "secrets")

    reference = store.save("hello-secret")

    assert (tmp_path / "secrets" / f"{reference}.bin").is_file()
    assert store.load(reference) == "hello-secret"


# ----------------------------------------------------------------- settings dialog


def test_a_failing_vault_keeps_the_dialog_open(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A vault error must not close the dialog and silently drop the key."""

    warnings: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "pdf_book_tool.ui.settings_dialog.QMessageBox.warning",
        lambda _parent, title, text: warnings.append((title, text)),
    )

    class Boom:
        def save(self, _secret: str) -> str:
            raise TypeError("memoryview: a bytes-like object is required, not 'int'")

    dialog = SettingsDialog(tmp_path / "old", default=tmp_path / "default", secret_store=Boom())
    dialog.cloud_token_edit.setText("sk-test-token")

    dialog._accept_if_usable()

    assert dialog.result() != QDialog.DialogCode.Accepted
    assert dialog.cloud_token_edit.text() == "sk-test-token"
    assert warnings and warnings[0][0] == "密钥未保存"
    assert "TypeError" in warnings[0][1]


def test_dialog_opens_on_screen_and_stays_resizable(
    application: QApplication, tmp_path: Path
) -> None:
    """OK/Cancel must be reachable, and the window must be stretchable."""

    dialog = SettingsDialog(tmp_path / "old", default=tmp_path / "default")

    for height in (600, 1067, 2000):
        dialog.screen = lambda _h=height: _ScreenStub(QRect(0, 0, 1707, _h))  # type: ignore[method-assign]
        dialog._fit_to_screen()

        # Never bigger than the screen: that is what hid the buttons behind the
        # taskbar on the user's own 1707x1067 case.
        assert dialog.maximumHeight() == height
        assert dialog.maximumWidth() == 1707
        assert dialog.height() <= dialog.maximumHeight()
        # ...but the user can always stretch it out to the full screen.
        dialog.resize(1200, height)
        assert dialog.height() == height

    assert dialog.isSizeGripEnabled()
    assert dialog.windowFlags() & Qt.WindowType.WindowMaximizeButtonHint
    assert dialog.minimumHeight() >= 420

    # The groups scroll instead of pushing the button row off the screen.
    scroll = dialog.findChild(QScrollArea, "settingsScrollArea")
    assert scroll is not None
    assert scroll.widget() is not None
    assert dialog.buttons.parent() is dialog

    # When the screen is tall enough, the whole form is shown without scrolling.
    dialog.screen = lambda: _ScreenStub(QRect(0, 0, 1707, 2000))  # type: ignore[method-assign]
    dialog._fit_to_screen()

    assert dialog.height() >= scroll.widget().sizeHint().height()


def test_unhandled_errors_reach_a_log_file(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A windowed build has no console, so errors must be logged and shown."""

    from pdf_book_tool import app as app_module

    reported: list[tuple[str, str]] = []
    monkeypatch.setattr("pdf_book_tool.app.application_data_directory", lambda: tmp_path)
    monkeypatch.setattr(
        "PySide6.QtWidgets.QMessageBox.critical",
        lambda _parent, title, text: reported.append((title, text)),
    )

    previous = sys.excepthook
    try:
        app_module._install_error_hook()
        sys.excepthook(ValueError, ValueError("boom"), None)
    finally:
        sys.excepthook = previous

    log = (tmp_path / "error.log").read_text(encoding="utf-8")
    assert "ValueError: boom" in log
    assert reported and reported[0][0] == "内部错误"
    assert "boom" in reported[0][1]
