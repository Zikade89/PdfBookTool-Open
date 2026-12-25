"""The macOS packaging assets must exist and stay macOS-specific.

The build itself cannot run here (PyInstaller does not cross-compile), so these
tests pin the things that would silently break the Mac build.
"""

from __future__ import annotations

import re
from pathlib import Path

from PIL import Image
import pytest

PROJECT = Path(__file__).resolve().parent.parent
PACKAGING = PROJECT / "packaging"
ASSETS = PROJECT / "src" / "pdf_book_tool" / "assets"


def test_packaging_files_exist() -> None:
    for name in (
        "build_macos.sh",
        "PdfBookTool_macos.spec",
        "requirements-macos.txt",
        "make_icns.py",
        "README-macos.md",
    ):
        assert (PACKAGING / name).is_file(), name


def test_icons_are_readable_and_consistent() -> None:
    with Image.open(ASSETS / "app.icns") as icon:
        assert icon.format == "ICNS"
    with Image.open(ASSETS / "app.ico") as icon:
        assert icon.format == "ICO"
    with Image.open(ASSETS / "app.png") as master:
        assert master.width == master.height  # icons must be square


def test_macos_spec_bundles_an_app_without_windows_only_hooks() -> None:
    text = (PACKAGING / "PdfBookTool_macos.spec").read_text(encoding="utf-8")
    assert "BUNDLE(" in text
    assert "app.icns" in text
    assert "bundle_identifier" in text
    # Only the real import list matters; comments may name the Windows stack.
    hidden = next(line for line in text.splitlines() if line.strip().startswith("hiddenimports="))
    for windows_only in ("comtypes", "win32crypt", "pythoncom"):
        assert windows_only not in hidden


def test_windows_spec_still_uses_the_windows_icon() -> None:
    text = (PROJECT / "PdfBookTool.spec").read_text(encoding="utf-8")
    assert "app.ico" in text
    assert "app.icns" not in text


@pytest.mark.parametrize(
    ("spec_path", "spec_dir"),
    [
        (PROJECT / "PdfBookTool.spec", PROJECT),
        (PACKAGING / "PdfBookTool_macos.spec", PACKAGING),
    ],
)
def test_specs_exclude_lxml(spec_path: Path, spec_dir: Path) -> None:
    """Execute each spec header and its Analysis call to inspect real kwargs."""
    text = spec_path.read_text(encoding="utf-8")
    parts = text.split("Analysis(", 1)
    assert len(parts) == 2, "spec 文件必须包含 Analysis("
    namespace: dict[str, object] = {
        "SPECPATH": str(spec_dir),
        "Analysis": lambda *args, **kwargs: kwargs,
    }
    header = parts[0].rsplit("a = ", 1)[0]
    exec(compile(header, str(spec_path), "exec"), namespace)
    call_args = parts[1].split("\n)\npyz", 1)[0]
    exec(compile("analysis_options = Analysis(" + call_args + ")", str(spec_path), "exec"), namespace)
    assert "lxml" in namespace["analysis_options"]["excludes"]


def test_pyproject_marks_windows_only_dependencies() -> None:
    """`pip install` on macOS must not try to build pywin32."""

    text = (PROJECT / "pyproject.toml").read_text(encoding="utf-8")

    assert "pywin32; sys_platform == 'win32'" in text
    assert "pywinauto" not in text


def test_macos_spec_reads_the_version_from_the_package() -> None:
    """The bundle version used to be hard-coded here and drifted behind.

    The real behaviour (spec + helper + 手册 + pyproject all agreeing on the
    package's ``__version__``) lives in ``tests/test_version_consistency.py``;
    this only pins the spec so a rewrite cannot silently go back to reading a
    static ``version`` key that no longer exists in ``pyproject.toml``.
    """

    text = (PACKAGING / "PdfBookTool_macos.spec").read_text(encoding="utf-8")
    code = "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )

    assert "version_source" in code
    assert "read_version" in code
    # 不能有任何形式的硬编码版本号（VERSION = "x.y.z" 这种字面量赋值）
    assert not re.search(r'VERSION\s*=\s*["\'][\d.]+', code), "VERSION 必须从 read_version 取值，不能硬编码"
    assert '["project"]' not in code


def test_build_script_builds_and_signs_a_dmg() -> None:
    text = (PACKAGING / "build_macos.sh").read_text(encoding="utf-8")
    assert "PyInstaller" in text
    assert "codesign" in text  # ad-hoc signature so the app can start
    assert "hdiutil" in text  # produces the .dmg
    assert "requirements-macos.txt" in text


def test_requirements_leave_out_windows_only_packages() -> None:
    requirements = (PACKAGING / "requirements-macos.txt").read_text(encoding="utf-8").lower()
    assert "pyside6" in requirements and "pymupdf" in requirements and "pyinstaller" in requirements
    for windows_only in ("comtypes", "pywin32"):
        assert windows_only not in requirements


def test_icns_generator_is_idempotent(tmp_path: Path, monkeypatch) -> None:
    """Running the generator twice must not rewrite a fresh .icns."""

    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location(
        "make_icns_under_test", PACKAGING / "make_icns.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

    assert module.main() == 0
    stamp = (ASSETS / "app.icns").stat().st_mtime_ns
    assert module.main() == 0
    assert (ASSETS / "app.icns").stat().st_mtime_ns == stamp


def test_icns_generator_preserves_existing_icon_when_png_is_newer(tmp_path: Path, monkeypatch) -> None:
    """A source transfer must not silently replace the chosen macOS icon."""

    import importlib.util
    import os
    import sys

    assets = tmp_path / "src" / "pdf_book_tool" / "assets"
    assets.mkdir(parents=True)
    (assets / "app.png").write_bytes((ASSETS / "app.png").read_bytes())
    (assets / "app.icns").write_bytes((ASSETS / "app.icns").read_bytes())
    original = (assets / "app.icns").read_bytes()
    newer = (assets / "app.icns").stat().st_mtime_ns + 1_000_000_000
    os.utime(assets / "app.png", ns=(newer, newer))

    spec = importlib.util.spec_from_file_location(
        "make_icns_preservation_test", PACKAGING / "make_icns.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "__file__", str(tmp_path / "packaging" / "make_icns.py"))

    assert module.main() == 0
    assert (assets / "app.icns").read_bytes() == original
