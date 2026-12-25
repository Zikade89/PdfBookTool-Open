"""版本号只能有一个来源，任何一处漂移都要在这里炸掉。

真源是 ``src/pdf_book_tool/__init__.py`` 的 ``__version__``：

* ``pyproject.toml`` 用 ``dynamic = ["version"]`` + ``{attr = …}`` 从它取值；
* macOS 的 spec 通过 ``packaging/version_source.py`` 读同一个字符串；
* Windows 版冻结后就是 ``import pdf_book_tool`` 拿到的那个值；
* ``docs/使用说明书.md`` 开头写给人看的版本号也必须是它。

历史教训：``__init__.py`` 曾是 ``0.1.0`` 而 ``pyproject.toml`` 是 ``0.1.37``（两份各写各的）；
改成动态取值后，mac spec 里遗留的 ``…["project"]["version"]`` 又变成一个会抛
``KeyError: 'version'`` 的地雷——只有真正跑一次那段代码才看得见，纯文本断言抓不到。
"""

from __future__ import annotations

import importlib.util
import re
import sys
import tomllib
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parent.parent
PACKAGING = PROJECT / "packaging"
MANUAL = PROJECT / "docs" / "使用说明书.md"

from pdf_book_tool import __version__ as PACKAGE_VERSION  # noqa: E402


def _load_version_source():
    """按路径加载 ``packaging/version_source.py``（它不是已安装的包）。"""

    spec = importlib.util.spec_from_file_location(
        "packaging_version_source_under_test", PACKAGING / "version_source.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_package_version_is_a_plain_release_number() -> None:
    assert re.fullmatch(r"\d+\.\d+\.\d+(?:[.\-+][0-9A-Za-z.\-]+)?", PACKAGE_VERSION)


def test_version_helper_reads_the_same_version_as_the_package() -> None:
    helper = _load_version_source()

    assert helper.read_version(PROJECT) == PACKAGE_VERSION
    # 缺文件/缺变量时要报错，不要悄悄给出一个默认版本号。
    with pytest.raises(ValueError):
        helper.read_version(PROJECT / "does-not-exist")


def test_the_helper_fails_loudly_on_a_missing_assignment(tmp_path: Path) -> None:
    helper = _load_version_source()
    init = tmp_path / "src" / "pdf_book_tool" / "__init__.py"
    init.parent.mkdir(parents=True)
    init.write_text('"""no version here"""\n', encoding="utf-8")

    with pytest.raises(ValueError):
        helper.read_version(tmp_path)


def test_the_helper_rejects_empty_string_version(tmp_path: Path) -> None:
    """空字符串不是合法的版本号。"""
    helper = _load_version_source()
    init = tmp_path / "src" / "pdf_book_tool" / "__init__.py"
    init.parent.mkdir(parents=True)
    init.write_text('__version__ = ""\n', encoding="utf-8")

    with pytest.raises(ValueError, match="不是非空字符串字面量"):
        helper.read_version(tmp_path)


def test_the_helper_rejects_non_string_version(tmp_path: Path) -> None:
    """版本号必须是字符串，不能是整数或 None。"""
    helper = _load_version_source()
    init = tmp_path / "src" / "pdf_book_tool" / "__init__.py"
    init.parent.mkdir(parents=True)

    # 整数
    init.write_text("__version__ = 123\n", encoding="utf-8")
    with pytest.raises(ValueError, match="不是非空字符串字面量"):
        helper.read_version(tmp_path)

    # None
    init.write_text("__version__ = None\n", encoding="utf-8")
    with pytest.raises(ValueError, match="不是非空字符串字面量"):
        helper.read_version(tmp_path)


def test_the_helper_rejects_non_literal_version(tmp_path: Path) -> None:
    """版本号必须是字面量，不能是函数调用或变量引用。"""
    helper = _load_version_source()
    init = tmp_path / "src" / "pdf_book_tool" / "__init__.py"
    init.parent.mkdir(parents=True)

    # 函数调用
    init.write_text('__version__ = get_version()\n', encoding="utf-8")
    with pytest.raises(ValueError, match="不是非空字符串字面量"):
        helper.read_version(tmp_path)

    # 变量引用
    init.write_text('VERSION = "0.1.0"\n__version__ = VERSION\n', encoding="utf-8")
    with pytest.raises(ValueError, match="不是非空字符串字面量"):
        helper.read_version(tmp_path)


def test_pyproject_takes_the_version_from_the_package() -> None:
    """``pyproject.toml`` 里不能再有静态 ``version``（否则又变成两处各写各的）。"""

    project = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))["project"]

    assert project.get("dynamic") == ["version"]
    assert "version" not in project
    dynamic = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))
    assert (
        dynamic["tool"]["setuptools"]["dynamic"]["version"]["attr"]
        == "pdf_book_tool.__version__"
    )


def test_macos_spec_header_evaluates_to_the_package_version() -> None:
    """真正 exec 一遍 spec 的头部：这能抓到 ``KeyError: 'version'`` 这类地雷。"""

    text = (PACKAGING / "PdfBookTool_macos.spec").read_text(encoding="utf-8")
    parts = text.split("a = Analysis(", 1)
    assert len(parts) == 2, "spec 文件必须包含 'a = Analysis(' 才能正确分割出头部"
    header = parts[0]

    namespace: dict[str, object] = {"SPECPATH": str(PACKAGING)}
    exec(compile(header, str(PACKAGING / "PdfBookTool_macos.spec"), "exec"), namespace)

    assert namespace["VERSION"] == PACKAGE_VERSION


def test_manual_header_matches_the_package() -> None:
    assert MANUAL.is_file(), MANUAL
    first = MANUAL.read_text(encoding="utf-8").splitlines()[:5]
    match = next(
        (re.match(r"版本：(\d+\.\d+\.\d+(?:[.\-+][0-9A-Za-z.\-]+)?)", line) for line in first if line.startswith("版本：")),
        None,
    )
    assert match, "使用说明书.md 开头应当有一行「版本：X.Y.Z」"

    assert match.group(1) == PACKAGE_VERSION
