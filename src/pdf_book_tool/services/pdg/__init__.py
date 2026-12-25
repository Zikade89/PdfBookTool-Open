"""内置 PDG 引擎：明文页面直接转 PDF，加密页面如实报告。

模块分工：

* :mod:`~pdf_book_tool.services.pdg.archive` —— 压缩包/文件夹读取（含加密 zip 的密码本）
* :mod:`~pdf_book_tool.services.pdg.pages` —— 页面类型探测、超星页序、页尺寸归一
* :mod:`~pdf_book_tool.services.pdg.bookinfo` —— ``bookinfo.dat`` 元数据（书名、SS 号）
* :mod:`~pdf_book_tool.services.pdg.bookcontents` —— 包内目录 ``BookContents.dat``
* :mod:`~pdf_book_tool.services.pdg.converter` —— 组装 PDF（唯一会写文件的地方）
"""

from pdf_book_tool.services.pdg.archive import (
    ArchiveContents,
    ArchiveError,
    PDF_SUFFIXES,
    extract_members,
    is_pdf_member,
    list_members,
    pdf_extractor_name,
    read_entries,
)
from pdf_book_tool.services.pdg.bookcontents import (
    ContentsEntry,
    ContentsFormatError,
    parse_book_contents,
)
from pdf_book_tool.services.pdg.bookinfo import BookInfo, read_book_info
from pdf_book_tool.services.pdg.converter import (
    ConversionError,
    ConversionReport,
    PageInfo,
    SkippedPage,
    convert,
    describe_skipped,
)
from pdf_book_tool.services.pdg.pages import (
    DEFAULT_DPI,
    PageKind,
    group_pages,
    is_page_file,
    page_box,
    page_sort_key,
    sniff,
)
from pdf_book_tool.services.pdg.pdf_members import (
    EmbeddedPdf,
    embedded_pdf_members,
    extract_embedded_pdfs,
)

__all__ = [
    "ArchiveContents",
    "ArchiveError",
    "EmbeddedPdf",
    "BookInfo",
    "ContentsEntry",
    "ContentsFormatError",
    "ConversionError",
    "ConversionReport",
    "DEFAULT_DPI",
    "PDF_SUFFIXES",
    "PageInfo",
    "PageKind",
    "SkippedPage",
    "convert",
    "describe_skipped",
    "extract_embedded_pdfs",
    "extract_members",
    "embedded_pdf_members",
    "group_pages",
    "is_page_file",
    "is_pdf_member",
    "page_box",
    "page_sort_key",
    "pdf_extractor_name",
    "parse_book_contents",
    "read_book_info",
    "read_entries",
    "list_members",
    "sniff",
]
