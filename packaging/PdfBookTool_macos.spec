# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the macOS build.

This must run on macOS (PyInstaller cannot cross-compile): see ``build_macos.sh``
in this folder.  It mirrors the Windows spec apart from what is genuinely
platform-specific:

* macOS-compatible hidden imports,
* the ``.icns`` icon instead of ``.ico``,
* a ``BUNDLE`` (``.app``) with an ``Info.plist`` (bundle id, version, PDF
  document type) so Finder and Gatekeeper see a normal application.
"""

from pathlib import Path
import sys

PACKAGING = Path(SPECPATH)
PROJECT = PACKAGING.parent
SOURCE = PROJECT / "src"
ASSETS = SOURCE / "pdf_book_tool" / "assets"
TOOLS = SOURCE / "pdf_book_tool" / "tools"

APP_NAME = "PdfBookTool"
DISPLAY_NAME = "PDF 扫描书整理器"
# 版本号只有一个来源：``src/pdf_book_tool/__init__.py`` 的 ``__version__``。
# ``pyproject.toml`` 用 ``dynamic = ["version"]`` 从同一个地方取值，Windows 版
# （直接 import 包）也是它，所以三处不可能漂移。
# 注意：pyproject.toml 里已经没有静态 ``version`` 键，不要改回去读
# ``tomllib…["project"]["version"]``——那会抛 KeyError 中断 Mac 构建。
sys.path.insert(0, str(PACKAGING))
from version_source import read_version  # noqa: E402

VERSION = read_version(PROJECT)
ICON = str(ASSETS / "app.icns")

a = Analysis(
    [str(SOURCE / "pdf_book_tool" / "app.py")],
    pathex=[str(SOURCE)],
    binaries=[],
    datas=[
        (str(ASSETS), "pdf_book_tool/assets"),
        (str(TOOLS), "pdf_book_tool/tools"),
    ],
    # Cross-platform helper dependencies.
    hiddenimports=["bs4", "pymupdf", "openai", "requests", "PIL", "httpx", "pydantic"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['lxml'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,  # UPX breaks macOS code signing
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=ICON,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name=APP_NAME,
)

app = BUNDLE(
    coll,
    name=f"{DISPLAY_NAME}.app",
    icon=ICON,
    bundle_identifier="com.pdfbooktool.app",
    info_plist={
        "CFBundleName": DISPLAY_NAME,
        "CFBundleDisplayName": DISPLAY_NAME,
        "CFBundleShortVersionString": VERSION,
        "CFBundleVersion": VERSION,
        "NSHighResolutionCapable": True,
        "LSMinimumSystemVersion": "11.0",
        "LSApplicationCategoryType": "public.app-category.productivity",
        "CFBundleDocumentTypes": [
            {
                "CFBundleTypeName": "PDF 文档",
                "CFBundleTypeRole": "Viewer",
                "LSItemContentTypes": ["com.adobe.pdf"],
            }
        ],
    },
)
