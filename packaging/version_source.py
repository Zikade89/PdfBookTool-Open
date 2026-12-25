"""版本号的唯一来源。

``src/pdf_book_tool/__init__.py`` 里的 ``__version__`` 是唯一真源：``pyproject.toml``
用 ``[tool.setuptools.dynamic] version = {attr = "pdf_book_tool.__version__"}`` 从它取值，
macOS 的 spec 也通过本模块读取，避免两处版本号各自漂移。

**不要再去读 ``pyproject.toml`` 的 ``version`` 键**：版本号改成动态取值后该键已经不存在
（``dynamic = ["version"]``），旧的 ``tomllib…["project"]["version"]`` 写法会抛
``KeyError: 'version'`` 直接中断 Mac 构建。

这里用 ``ast`` 解析赋值语句而不是 ``import pdf_book_tool``：spec 在 PyInstaller 里运行时
不保证 ``src`` 在 ``sys.path`` 上，也不需要为了读一个字符串把 PySide6 拉起来。
"""

from __future__ import annotations

import ast
from pathlib import Path

PACKAGE_INIT = Path("src") / "pdf_book_tool" / "__init__.py"
VARIABLE = "__version__"


def package_init(project_root: str | Path) -> Path:
    """返回版本来源文件（``<项目根>/src/pdf_book_tool/__init__.py``）。"""

    return Path(project_root) / PACKAGE_INIT


def read_version(project_root: str | Path) -> str:
    """读出 ``pdf_book_tool.__version__``；读不到就抛 ``ValueError``（不要静默兜底）。"""

    path = package_init(project_root)
    try:
        source = path.read_text(encoding="utf-8")
    except OSError as error:
        raise ValueError(f"找不到版本来源文件 {path}：{error}") from error

    tree = ast.parse(source, filename=str(path))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name) and target.id == VARIABLE:
                value = node.value
                if isinstance(value, ast.Constant) and isinstance(value.value, str) and value.value:
                    return value.value
                raise ValueError(f"{path} 里的 {VARIABLE} 不是非空字符串字面量")

    raise ValueError(f"{path} 里没有 {VARIABLE}")
