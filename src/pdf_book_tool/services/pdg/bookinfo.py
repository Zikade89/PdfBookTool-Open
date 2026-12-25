"""超星 ``bookinfo.dat`` / ``bookInfo.txt`` 解析。

这两个文件是纯文本（``bookinfo.dat`` 通常是 GBK；``bookInfo.txt`` 有时带
UTF-8 BOM），键值对形式：

```
[General Information]
书名=钢琴  考级曲集  （2010-2014版合集）  下册（8-10级）
SS号=14673739
```

书名与 SS 号就是输出 PDF 的文件名来源。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

#: 声明式别名表：文件里的键 → 内部字段名（键会先小写、去掉空格/下划线）。
ALIASES: dict[str, str] = {
    "书名": "title",
    "题名": "title",
    "title": "title",
    "bookname": "title",
    "ss号": "ssid",
    "ssid": "ssid",
    "ss": "ssid",
    "序号": "ssid",
    "作者": "author",
    "author": "author",
    "出版社": "publisher",
    "publisher": "publisher",
    "出版日期": "pubdate",
    "pubdate": "pubdate",
    "isbn": "isbn",
    "页数": "pages",
    "主题词": "keyword",
    "分类号": "clc",
    "价格": "price",
}

INFO_FILE_STEMS = ("bookinfo",)

_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_MAX_STEM = 150


@dataclass(frozen=True)
class BookInfo:
    """书名、SS 号等元数据，外加原样保留的键值对。"""

    title: str = ""
    ssid: str = ""
    author: str = ""
    publisher: str = ""
    isbn: str = ""
    fields: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    @property
    def has_metadata(self) -> bool:
        return bool(self.title or self.ssid)

    def describe(self) -> str:
        """Render the metadata with 超星's own field names, for the sidecar file."""

        labels = (
            ("title", "书名"),
            ("ssid", "SS号"),
            ("author", "作者"),
            ("publisher", "出版社"),
            ("pubdate", "出版日期"),
            ("isbn", "ISBN"),
            ("pages", "页数"),
            ("clc", "分类号"),
            ("keyword", "主题词"),
            ("price", "价格"),
        )
        known = {key for key, _ in labels}
        lines = [
            f"{label}={self.fields[key]}"
            for key, label in labels
            if self.fields.get(key)
        ]
        lines.extend(
            f"{key}={value}"
            for key, value in sorted(self.fields.items())
            if key not in known and value
        )
        return "\n".join(lines) + "\n"

    def output_stem(self, fallback: str) -> str:
        """Return the PDF file name stem, preferring ``书名_SS号``."""

        if self.title:
            parts = [self.title] + ([self.ssid] if self.ssid else [])
            return sanitize_filename("_".join(parts))
        return sanitize_filename(fallback)


def sanitize_filename(text: str, *, replacement: str = "#") -> str:
    """Replace characters Windows/macOS reject and trim trailing dots."""

    cleaned = _ILLEGAL.sub(replacement, text).strip()
    cleaned = cleaned.rstrip(". ")
    return cleaned[:_MAX_STEM]


def decode_book_info(data: bytes) -> str:
    """Decode 超星's metadata text, trying the encodings it actually uses.

    The BOM check comes first on purpose: GBK decoding "succeeds" on a UTF-8 BOM
    (``EF BB`` is a valid GBK pair), which silently turns ``ssid=…`` into a key
    nobody recognises.
    """

    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8", errors="replace")
    for encoding in ("gbk", "utf-8", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("gbk", errors="replace")


def parse_book_info(data: bytes) -> dict[str, str]:
    """Parse one metadata file into ``{field: value}`` (unknown keys kept raw)."""

    text = decode_book_info(data)
    parsed: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("[") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if not key or not value:
            continue
        normalized = key.lower().replace(" ", "").replace("_", "").replace("-", "")
        parsed[ALIASES.get(normalized, key)] = value
    return parsed


def read_book_info(entries: Mapping[str, bytes]) -> BookInfo:
    """Merge metadata from every ``bookinfo``-ish file found in an archive.

    ``bookinfo.dat`` is read first, so a value it carries wins over the same key
    in ``bookInfo.txt`` (which is where the SS id usually comes from).
    """

    merged: dict[str, str] = {}
    ordered = sorted(
        entries,
        key=lambda name: (0 if Path(name).name.lower() == "bookinfo.dat" else 1, name),
    )
    for name in ordered:
        if Path(name).stem.lower() not in INFO_FILE_STEMS:
            continue
        for key, value in parse_book_info(entries[name]).items():
            if value:
                merged.setdefault(key, value)
    return BookInfo(
        title=merged.get("title", ""),
        ssid=merged.get("ssid", ""),
        author=merged.get("author", ""),
        publisher=merged.get("publisher", ""),
        isbn=merged.get("isbn", ""),
        fields=MappingProxyType(merged),
    )
