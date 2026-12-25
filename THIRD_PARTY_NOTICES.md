# Third-Party Notices / 第三方开源组件与外部工具声明

PdfBookTool（PDF 扫描书整理器）自身代码以 **AGPL-3.0** 协议发布，依赖并致谢以下优秀开源项目。本仓库**不分发**任何第三方闭源程序、OCR 模型权重或商业字体文件。

## 1. 核心 Python 开源依赖

| 组件 | 协议 | 项目主页 |
| :--- | :--- | :--- |
| **PySide6** (Qt for Python) | LGPL-3.0 | https://doc.qt.io/qtforpython-6/ |
| **PyMuPDF** (MuPDF) | AGPL-3.0 | https://github.com/pymupdf/PyMuPDF |
| **Pillow** | HPND (MIT-CMU) | https://github.com/python-pillow/Pillow |
| **BeautifulSoup4** | MIT | https://www.crummy.com/software/BeautifulSoup/ |
| **httpx** | BSD-3-Clause | https://github.com/encode/httpx |
| **pydantic** | MIT | https://github.com/pydantic/pydantic |
| **openai-python** | Apache-2.0 | https://github.com/openai/openai-python |
| **requests** | Apache-2.0 | https://github.com/psf/requests |
| **socksio** | MIT | https://github.com/sethmlarson/socksio |
| **PyInstaller** | GPL-2.0 with Bootloader Exception | https://github.com/pyinstaller/pyinstaller |
| **pytest** | MIT | https://github.com/pytest-dev/pytest |

## 2. 可选外部开源工具与模型（由用户自行安装，不随本软件分发）

| 组件 | 协议 | 用途 | 官方地址 |
| :--- | :--- | :--- | :--- |
| **PaddleOCR-VL-1.6** | Apache-2.0 | 本机离线目录 OCR | https://github.com/PaddlePaddle/PaddleOCR |
| **NDLOCR-Lite** | CC-BY-4.0 | 日文/竖排古籍目录 OCR | https://github.com/ndl-lab/ndlocr-lite |
| **Calibre** (`ebook-convert`) | GPL-3.0 | EPUB 转 A4 学术 PDF | https://calibre-ebook.com/ |
| **Noto CJK / LXGW WenKai** | SIL OFL 1.1 | 推荐开源免费中文字体 | https://github.com/notofonts/noto-cjk |
