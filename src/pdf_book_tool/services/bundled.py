"""Locate the helper scripts and the interpreter that ship inside the app.

The application is meant to be migrated by copying a single folder, so it must
not depend on the user's skill directories nor on a Python interpreter being on
PATH:

* the optimization pipeline and TOC OCR scripts are vendored under
  ``pdf_book_tool/tools`` and shipped in the bundle,
* the frozen executable doubles as their interpreter — PyInstaller's runtime can
  execute a ``.py`` file handed to it (``PdfBookTool.exe script.py args…``), so
  ``sys.executable`` is a valid interpreter in both a source run and a build.

Settings may still override either path for a machine laid out differently.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

TOOLS_DIRECTORY_NAME = "tools"
RUN_LOG_ENV = "PDFBOOKTOOL_RUN_LOG"

PIPELINE_SCRIPT = "replace_bw_pages.py"
TOC_SCRIPT = "pdf_toc_qwen.py"


def _roots() -> tuple[Path, ...]:
    """Candidate parents of the tools folder, most specific first."""

    roots = [Path(__file__).resolve().parent.parent]
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        roots += [Path(bundle) / "pdf_book_tool", Path(bundle)]
    return tuple(roots)


def tools_directory() -> Path | None:
    """Return the vendored tools folder, or ``None`` when it is absent."""

    for root in _roots():
        candidate = root / TOOLS_DIRECTORY_NAME
        if candidate.is_dir():
            return candidate
    return None


def bundled_script(name: str) -> Path | None:
    """Return a vendored helper script when it ships with this build."""

    directory = tools_directory()
    if directory is None:
        return None
    candidate = directory / name
    return candidate if candidate.is_file() else None


def interpreter() -> Path:
    """Return the interpreter used to run helper scripts.

    When frozen this is the application itself: the run-script mode in
    ``app.py`` gives it a Python-like command line, which is what makes the
    build self-contained.  In a source run it is the current interpreter.
    """

    return Path(sys.executable)


def interpreter_arguments(script: Path, *arguments: str) -> tuple[str, ...]:
    """Build ``[interpreter, script, *args]`` in the shape the scripts expect."""

    return (str(interpreter()), str(script), *arguments)


def run_log_path() -> Path | None:
    """Return the log file a helper script should print into, if any.

    Windowed builds have no usable stdout, so the parent sets this variable and
    reads the file afterwards for progress and error detail.
    """

    value = os.environ.get(RUN_LOG_ENV)
    return Path(value) if value else None


def child_environment(log_path: Path) -> dict[str, str]:
    """Environment for a helper-script child process, with its output log.

    Also forces the child's *output* encoding to UTF-8: the parent decodes
    child output as UTF-8, while a piped Windows child would otherwise print in
    the console code page (cp936 here) and every Chinese message came back as
    mojibake in the UI and in error dialogs.
    """

    environment = dict(os.environ)
    environment[RUN_LOG_ENV] = str(log_path)
    environment["PYTHONIOENCODING"] = "utf-8"
    environment["PYTHONUTF8"] = "1"
    return environment


def read_log_tail(path: Path, limit: int = 4000) -> str:
    """Return the last part of a helper script's log, for error messages."""

    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text[-limit:].strip()
