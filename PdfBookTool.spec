# -*- mode: python ; coding: utf-8 -*-

from pathlib import Path

import re


PROJECT = Path(SPECPATH)
SOURCE = PROJECT / 'src' / 'pdf_book_tool'


a = Analysis(
    [str(SOURCE / 'app.py')],
    pathex=[str(PROJECT / 'src')],
    binaries=[],
    datas=[(str(SOURCE / 'assets'), 'pdf_book_tool/assets'), (str(SOURCE / 'tools'), 'pdf_book_tool/tools')],
    hiddenimports=['bs4', 'openai', 'requests', 'socksio', 'pymupdf', 'win32crypt', 'pythoncom', 'pywintypes'],

    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['lxml'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

# PyInstaller 6.22.3 + hooks-contrib 2026.8 开始把 Windows API-set 转发 DLL
# （api-ms-win-core-*.dll）、ucrtbase.dll 和一份 ICU（icudt78/icuuc）收进 _internal。
# 实测这些文件会遮蔽系统 DLL，冻结版启动即失败：
#   ImportError: DLL load failed while importing QtGui
# 0.1.49 的发行包没有这些文件且运行正常（ucrtbase/ICU 属系统组件），因此显式剔除。
_DROP_BINARY = re.compile(r"^(api-ms-win-|ext-ms-).*\.dll$|^(ucrtbase|icudt\d*|icuuc|icuin|icustubdata)\.dll$", re.I)
a.binaries = [entry for entry in a.binaries if not _DROP_BINARY.match(Path(entry[0]).name)]

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='PdfBookTool',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=[str(SOURCE / 'assets' / 'app.ico')],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='PdfBookTool',
)
