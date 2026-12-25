"""Runnable entry point for the PDF scanning-book organizer."""

from __future__ import annotations

import os
import sys
import time
import traceback
from collections.abc import Callable
from pathlib import Path


def _prepare_pyside_runtime() -> None:
    """Make Qt's bundled DLL directory discoverable in a frozen Windows app.

    PyInstaller places the PySide extension modules and Qt DLLs under the
    ``PySide6`` directory inside ``sys._MEIPASS``.  Windows does not search a
    package subdirectory for a DLL dependency of an extension module, so add
    that directory before importing QtWidgets.  In a normal Python run,
    PySide6 performs its own equivalent setup and this function is a no-op.
    """

    bundle_root = getattr(sys, "_MEIPASS", None)
    if bundle_root and hasattr(os, "add_dll_directory"):
        os.add_dll_directory(str(bundle_root))
        os.add_dll_directory(str(Path(bundle_root) / "PySide6"))

_prepare_pyside_runtime()

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from pdf_book_tool.services import bundled
from pdf_book_tool.services.app_settings import AppSettings, AppSettingsStore, ensure_work_directory
from pdf_book_tool.services.job_manager import JobManager
from pdf_book_tool.services.job_store import JobStore
from pdf_book_tool.services.platform_paths import application_data_directory
from pdf_book_tool.services.optimizer.inhouse_adapter import InHouseOptimizerAdapter
from pdf_book_tool.services.workflow import PdfWorkflow
from pdf_book_tool.ui.main_window import MainWindow
from pdf_book_tool.ui.theme import apply_theme


def _default_toolchain() -> Path:
    """Return the bundled helper directory."""
    return bundled.tools_directory() or Path(__file__).parent / "tools"


def optimizer_factory() -> Callable[[AppSettings], object]:
    """Return a builder for the built-in optimizer."""

    def build(settings: AppSettings) -> object:
        return InHouseOptimizerAdapter(
            toolchain=_default_toolchain(),
            remove_watermarks=getattr(settings.tools, "remove_watermarks", True),
        )

    return build


def application_icon_path() -> Path | None:
    """Return the bundled ``app.ico``, checking source and frozen layouts.

    In a frozen build the entry script's ``__file__`` points at the bundle root,
    not at the package, so the package-relative path is not enough: the asset is
    unpacked under ``_MEIPASS/pdf_book_tool/assets`` (what ``--add-data`` sets
    up).  Both layouts are probed, which keeps the window icon working in a
    development run and in a packaged one.
    """

    roots = [Path(__file__).resolve().parent]
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        roots += [Path(bundle) / "pdf_book_tool", Path(bundle)]
    for root in roots:
        candidate = root / "assets" / "app.ico"
        if candidate.is_file():
            return candidate
    return None


def _application_icon() -> QIcon | None:
    """Return the bundled window icon, or ``None`` when the asset is absent."""

    path = application_icon_path()
    if path is None:
        return None
    icon = QIcon(str(path))
    return icon if not icon.isNull() else None


def _prepare_work_directory(store: AppSettingsStore) -> Path:
    """Resolve the configured work folder and create it before the UI opens.

    A folder that cannot be created (unplugged drive, permissions) is left as
    the user configured it, so the window still starts and the settings dialog
    can report the problem instead of the app dying at launch.
    """

    directory = store.load().resolved_work_directory()
    try:
        return ensure_work_directory(directory)
    except ValueError:
        return directory


def _script_arguments(argv: list[str]) -> tuple[Path, list[str]] | None:
    """Recognise a helper-script run: ``PdfBookTool.exe script.py args…``.

    This is what lets the frozen executable act as the interpreter for the
    vendored scripts (``--run-script`` is accepted explicitly as well), so a
    migration never needs a Python interpreter on PATH.
    """

    if len(argv) < 2:
        return None
    if argv[1] == "--run-script":
        if len(argv) < 3:
            return None
        return Path(argv[2]), list(argv[3:])
    if argv[1].lower().endswith(".py"):
        return Path(argv[1]), list(argv[2:])
    return None


def _redirect_output_to_log() -> None:
    """Point prints at the parent's log file; windowed builds have no stdout."""

    log_path = bundled.run_log_path()
    if log_path is None:
        return
    if sys.stdout is not None and sys.stderr is not None:
        return
    log_path.parent.mkdir(parents=True, exist_ok=True)
    # Line buffered: the parent may read the log while the script still runs.
    stream = open(log_path, "a", encoding="utf-8", errors="replace", buffering=1)
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


def _harden_streams(streams: tuple[object, ...]) -> None:
    """Make live output streams unencodable-proof (``errors="replace"``).

    A frozen run-script child launched from a console has a GBK stdout on this
    machine; printing a character that code page cannot represent raised
    ``UnicodeEncodeError`` and replaced the real message with an encoding
    traceback.  Reconfiguring keeps the console's encoding but degrades
    unrepresentable characters to ``?`` instead of dying.
    """

    for stream in streams:
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(errors="replace")
        except (ValueError, OSError):  # pragma: no cover - exotic stream
            continue


def _run_helper_script(script: Path, arguments: list[str]) -> int:
    """Execute a bundled helper script in this process, Python-CLI style."""

    import runpy

    _redirect_output_to_log()
    _harden_streams((sys.stdout, sys.stderr))
    script = script.resolve()
    if not script.is_file():
        print(f"helper script not found: {script}")
        return 2
    # Helper scripts may import their siblings.
    # and the vendored tools folder holds them all.
    for entry in (script.parent, str(bundled.tools_directory() or script.parent)):
        if entry and entry not in sys.path:
            sys.path.insert(0, str(entry))
    sys.argv = [str(script), *arguments]
    try:
        runpy.run_path(str(script), run_name="__main__")
    except SystemExit as exit_request:
        code = exit_request.code
        return code if isinstance(code, int) else (0 if code is None else 1)
    except BaseException:  # noqa: BLE001 - never let a child show a crash box
        # Without this, any traceback a helper script raises makes the windowed
        # executable pop PyInstaller's "Failed to execute script 'app' due to
        # unhandled exception" dialog, which reads as "the program is broken"
        # instead of "here is what went wrong".  The parent shows its own
        # dialog from the log tail instead.
        import traceback

        traceback.print_exc()
        return 2
    return 0


def _install_error_hook() -> None:
    """Surface unhandled errors instead of letting a windowed app swallow them.

    A frozen windowed build has no console, so an exception raised outside a Qt
    slot disappears and the user only sees a dialog that "did nothing" — which
    is exactly how a failing API-key save looked.  Errors are appended to
    ``error.log`` beside the settings and, when a window exists, shown.
    """

    def hook(exc_type, exc_value, exc_tb) -> None:
        text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        log_path: Path | None = application_data_directory() / "error.log"
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n{text}")
        except OSError:
            log_path = None
        try:
            from PySide6.QtWidgets import QApplication, QMessageBox

            if QApplication.instance() is not None:
                where = f"\n\n详情已写入：\n{log_path}" if log_path else ""
                QMessageBox.critical(
                    None, "内部错误", f"{exc_type.__name__}: {exc_value}{where}"
                )
        except Exception:  # noqa: BLE001 - the hook itself must never raise
            pass

    sys.excepthook = hook


def main() -> int:
    """Run a vendored helper script, or start the desktop application."""

    _install_error_hook()
    script_run = _script_arguments(list(sys.argv))
    if script_run is not None:
        script, arguments = script_run
        return _run_helper_script(script, arguments)

    settings_store = AppSettingsStore()
    settings = settings_store.load()
    work_directory = _prepare_work_directory(settings_store)

    application = QApplication(sys.argv)
    apply_theme(application)
    icon = _application_icon()
    if icon is not None:
        application.setWindowIcon(icon)
    manager = JobManager(JobStore(work_directory))
    # Build the startup optimizer through the same factory the window uses after a
    # settings save, so the engine chosen in settings applies from the first click
    # (not only after the dialog has been opened and saved once).
    build_optimizer = optimizer_factory()
    window = MainWindow(
        manager,
        workflow=PdfWorkflow(
            manager,
            optimizer=build_optimizer(settings),
            workers=getattr(settings.tools, "optimization_workers", 1),
        ),
        settings_store=settings_store,
        optimizer_factory=build_optimizer,
    )
    if icon is not None:
        window.setWindowIcon(icon)
    window.show()
    return application.exec()


if __name__ == "__main__":
    raise SystemExit(main())
