# macOS 构建

使用 Python 3.12 安装 `packaging/requirements-macos.txt` 和本项目，运行全量
`python3 -m pytest -q`，再使用 `packaging/PdfBookTool_macos.spec` 构建应用。
压缩包导入与黑白优化均使用内置实现。安装 Calibre 与 OCR 环境的说明见
`docs/OCR与依赖安装指南.md`。
