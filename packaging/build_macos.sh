#!/usr/bin/env bash
# Build the macOS app bundle and a .dmg installer.
#
# MUST run on macOS: PyInstaller cannot cross-compile, and the bundle has to be
# built (and ad-hoc signed) by the platform's own toolchain.  On a Mac:
#
#     chmod +x packaging/build_macos.sh && packaging/build_macos.sh
#
# Result: dist/PdfBookTool-macos.dmg; the loose .app is kept only when its
# signature survives the source folder's filesystem (iCloud may add xattrs).
set -euo pipefail

cd "$(dirname "$0")/.."
PYTHON="${PYTHON:-python3}"
APP_NAME="PDF 扫描书整理器"
APP_BUNDLE="dist/${APP_NAME}.app"
ICON="src/pdf_book_tool/assets/app.icns"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "只能在 macOS 上构建 .app；Windows 上请先完成测试并传输源码。" >&2
  exit 1
fi
"${PYTHON}" -c 'import sys; assert sys.version_info[:2] == (3, 12), "构建需要 Python 3.12"'
if [[ ! -f "${ICON}" ]]; then
  echo "缺少 ${ICON}；请先运行 ${PYTHON} packaging/make_icns.py。" >&2
  exit 1
fi

echo "== 1/4 安装依赖并运行测试 =="
"${PYTHON}" -m pip install -r packaging/requirements-macos.txt -e .
"${PYTHON}" -m pytest -q

echo "== 2/4 PyInstaller 打包 =="
rm -rf build dist
"${PYTHON}" -m PyInstaller packaging/PdfBookTool_macos.spec \
  --noconfirm --distpath dist --workpath build
cmp "${ICON}" "${APP_BUNDLE}/Contents/Resources/app.icns"

echo "== 3/4 在本机临时目录签名并验证 =="
# iCloud/File Provider can attach FinderInfo to nested Qt frameworks. Such a
# bundle fails strict verification even when codesign was invoked successfully.
STAGING_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/pdfbooktool-macos.XXXXXX")"
trap 'rm -rf "${STAGING_ROOT}"' EXIT
STAGED_APP="${STAGING_ROOT}/${APP_NAME}.app"
ditto --noextattr --norsrc "${APP_BUNDLE}" "${STAGED_APP}"
find "${STAGED_APP}" -print0 | while IFS= read -r -d '' entry; do
  xattr -d com.apple.FinderInfo "${entry}" 2>/dev/null || true
  xattr -d com.apple.ResourceFork "${entry}" 2>/dev/null || true
  xattr -d com.apple.quarantine "${entry}" 2>/dev/null || true
done
codesign --force --deep --sign - "${STAGED_APP}"
codesign --verify --deep --strict "${STAGED_APP}"
cmp "${ICON}" "${STAGED_APP}/Contents/Resources/app.icns"

echo "== 4/4 生成并验证 dmg =="
hdiutil create -volname "${APP_NAME}" -srcfolder "${STAGED_APP}" \
  -ov -format UDZO "dist/PdfBookTool-macos.dmg"
hdiutil verify "dist/PdfBookTool-macos.dmg"

if ! codesign --verify --deep --strict "${APP_BUNDLE}" >/dev/null 2>&1; then
  # The signed app inside the DMG is valid. Do not leave an invalid loose app
  # in dist where it might be installed by mistake.
  rm -rf "${APP_BUNDLE}"
  echo "源码目录的文件属性使散装 .app 签名无效；请使用已验证的 dmg 安装。"
fi

echo "完成：dist/PdfBookTool-macos.dmg"
