"""Every third-party module the vendored scripts import must ship with the app.

The scripts run inside the packaged executable, so an import they make at run
time is satisfied by the bundle — and only by the bundle.  This test parses each
vendored script and fails when a module it imports is neither a sibling script
nor available to the build environment, which is what ``ModuleNotFoundError``
inside a frozen build looks like (``requests`` was found this way).
"""

from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path

from pdf_book_tool.services import bundled

#: Consumed only by the external PaddleOCR-VL / NDLOCR environments, which the
#: scripts drive as subprocesses; the packaged app never imports these itself.
EXTERNAL_ONLY = frozenset({"paddleocr", "paddle", "paddlex", "torch"})

#: Scripts the packaged app only ever runs as a subprocess under the *other*
#: environment's interpreter, so their imports are satisfied there and must not
#: be expected in the bundle (``ocr_pdf_with_ndlocr.py`` needs ``pypdfium2``,
#: which lives in the NDLOCR venv and is invoked with that venv's Python).
EXTERNAL_SCRIPTS = frozenset({"ocr_pdf_with_ndlocr.py"})

WINDOWS_ONLY_SCRIPTS = frozenset()

STDLIB = frozenset(sys.stdlib_module_names)


def _vendored_scripts() -> list[Path]:
    directory = bundled.tools_directory()
    assert directory is not None
    return sorted(directory.glob("*.py"))


def _imported_names(script: Path) -> set[str]:
    tree = ast.parse(script.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                names.add(node.module.split(".")[0])
    return names


def test_no_vendored_script_imports_a_missing_module() -> None:
    scripts = _vendored_scripts()
    assert scripts, "no vendored scripts found"
    siblings = {script.stem for script in scripts}
    missing: dict[str, set[str]] = {}
    for script in scripts:
        if script.name in EXTERNAL_SCRIPTS or (sys.platform != "win32" and script.name in WINDOWS_ONLY_SCRIPTS):
            continue
        for name in sorted(_imported_names(script)):
            if name in STDLIB or name in EXTERNAL_ONLY or name in siblings:
                continue
            if name == "pdf_book_tool":
                continue
            if importlib.util.find_spec(name) is None:
                missing.setdefault(name, set()).add(script.name)
    assert not missing, (
        "these imports would fail inside the packaged app; add them to the "
        f"project dependencies and the PyInstaller hidden imports: {missing}"
    )


def test_child_scripts_are_forced_to_utf8(tmp_path: Path) -> None:
    """Regression: child ``print`` output was written in cp936 and read as mojibake."""

    from pdf_book_tool.services import bundled as bundled_module

    environment = bundled_module.child_environment(tmp_path / "run.log")

    assert environment["PYTHONIOENCODING"] == "utf-8"
    assert environment["PYTHONUTF8"] == "1"
    assert environment[bundled_module.RUN_LOG_ENV].endswith("run.log")


def test_bundle_spec_lists_every_runtime_dependency() -> None:
    # The spec's hidden imports are what pull pure-Python packages into the PYZ,
    # because the application itself only imports them indirectly.
    spec = Path(__file__).resolve().parents[1] / "PdfBookTool.spec"
    text = spec.read_text(encoding="utf-8")
    for name in ("openai", "requests", "pymupdf"):
        assert f"'{name}'" in text, f"{name} missing from hiddenimports"
