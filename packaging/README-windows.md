# Windows 构建

在项目根目录使用 Python 3.12 安装 `.[dev]` 与 PyInstaller，运行
`python -m pytest -q`，再使用 `PdfBookTool.spec` 构建应用。
构建脚本从当前项目目录读取源码，不依赖机器专属路径。
