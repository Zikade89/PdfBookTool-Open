"""Builders for synthetic 超星 PDG archives used by the pdg tests.

Everything here is deliberately hand-built from the formats the real samples
showed (a ``HH`` header for encrypted pages, an ``SSCNTS`` + zlib directory, a
GBK ``bookinfo.dat``), so the tests stay portable: no test needs the machine's
own book archives.
"""

from __future__ import annotations

import io
import struct
import zipfile
import zlib
import binascii
from pathlib import Path
import os

from PIL import Image

#: Optional local archive for extended integration checks.
ENCRYPTED_SAMPLE = Path(os.environ.get("PDFBOOKTOOL_PDG_TEST_ARCHIVE", "__no_sample__"))


def jpeg_bytes(size: tuple[int, int] = (600, 800), *, shade: int = 200, label: str = "") -> bytes:
    """A JPEG page with a distinct colour, so page order is checkable."""

    image = Image.new("RGB", size, (shade, 40, 40))
    if label:
        # 画一道竖条：不同页的图案位置不同，便于人工核对顺序。
        pixels = image.load()
        start = min(size[0] - 1, 40 + len(label) * 12)
        for x in range(start, min(start + 8, size[0])):
            for y in range(size[1]):
                pixels[x, y] = (20, 20, 20)
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=90)
    return buffer.getvalue()


def png_bytes(size: tuple[int, int] = (400, 600), *, shade: int = 120) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, (30, shade, 90)).save(buffer, format="PNG")
    return buffer.getvalue()


def bmp_bytes(size: tuple[int, int] = (300, 400)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, (200, 200, 60)).save(buffer, format="BMP")
    return buffer.getvalue()


def encrypted_pdg_bytes(
    *, width: int = 1120, height: int = 1568, type_char: str = "D", payload: bytes = b""
) -> bytes:
    """A page with the real ``HH`` header shape but no attempt at decryption."""

    body = payload or bytes(range(256)) * 4
    header = bytearray(140)
    header[0:2] = b"HH"
    header[2] = 0x02
    header[0x0E] = ord(type_char)
    header[0x0F] = 0x05
    struct.pack_into("<H", header, 0x10, width)
    struct.pack_into("<H", header, 0x12, height)
    struct.pack_into("<I", header, 0x14, 1)
    struct.pack_into("<I", header, 0x18, 140)
    struct.pack_into("<I", header, 0x1C, len(body))
    header[0x40:0x50] = b"SUPERSTAR4PDG2.0"
    return bytes(header) + body


def broken_html_bytes() -> bytes:
    """What 超星 returns when a page is missing — a real sample had exactly this."""

    return b'<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Transitional//EN">\r\n<html></html>'


def bookinfo_bytes(title: str, ssid: str, *, author: str = "编委会", encoding: str = "gbk") -> bytes:
    text = (
        "[General Information]\r\n"
        f"书名={title}\r\n"
        f"SS号={ssid}\r\n"
        f"作者={author}\r\n"
        "出版社=某出版社\r\n"
    )
    return text.encode(encoding)


def bookinfo_txt_bytes(ssid: str) -> bytes:
    return f"\ufeffssid={ssid}\r\nselected=1\r\n".encode("utf-8")


def bookcontents_bytes(entries: list[tuple[str, str, int]]) -> bytes:
    """``SSCNTS`` header + zlib(GBK text), exactly like the real files."""

    text = "".join(f"{title}|{code}|{page}|0|6|\r\n" for title, code, page in entries)
    raw = text.encode("gbk")
    header = bytearray(40)
    header[0:7] = b"SSCNTS\x01"
    struct.pack_into("<I", header, 0x14, len(raw))
    return bytes(header) + zlib.compress(raw)


def make_zip(path: Path, entries: dict[str, bytes], *, folder: str = "") -> Path:
    """Write a plain (unencrypted) zip; naming mirrors 超星's layout."""

    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(f"{folder}/{name}" if folder else name, data)
    return path


def _zipcrypto_keys(password: bytes) -> list[int]:
    keys = [0x12345678, 0x23456789, 0x34567890]
    table = [zipfile._gen_crc(index) for index in range(256)]

    def update(value: int) -> None:
        keys[0] = (keys[0] >> 8) ^ table[(keys[0] ^ value) & 0xFF]
        keys[1] = ((keys[1] + (keys[0] & 0xFF)) * 134775813 + 1) & 0xFFFFFFFF
        keys[2] = (keys[2] >> 8) ^ table[(keys[2] ^ (keys[1] >> 24)) & 0xFF]

    for value in password:
        update(value)
    return keys


def _zipcrypto_encrypt(data: bytes, password: bytes) -> bytes:
    keys = _zipcrypto_keys(password)
    table = [zipfile._gen_crc(index) for index in range(256)]
    encrypted = bytearray()
    for value in data:
        temp = keys[2] | 2
        encrypted.append(value ^ (((temp * (temp ^ 1)) >> 8) & 0xFF))
        keys[0] = (keys[0] >> 8) ^ table[(keys[0] ^ value) & 0xFF]
        keys[1] = ((keys[1] + (keys[0] & 0xFF)) * 134775813 + 1) & 0xFFFFFFFF
        keys[2] = (keys[2] >> 8) ^ table[(keys[2] ^ (keys[1] >> 24)) & 0xFF]
    return bytes(encrypted)


def zipcrypto_zip(
    path: Path, entries: dict[str, bytes], password: bytes, *, stored: bool = True
) -> Path:
    """Write a stored, traditional ZipCrypto archive without third-party tools."""

    if not stored:
        raise ValueError("ZipCrypto 夹具只支持存储压缩")
    path.parent.mkdir(parents=True, exist_ok=True)
    local = bytearray()
    central = bytearray()
    offset = 0
    for name, data in entries.items():
        encoded_name = name.encode("utf-8")
        crc = binascii.crc32(data) & 0xFFFFFFFF
        header = struct.pack(
            "<IHHHHHIIIHH",
            0x04034B50,
            20,
            0x0801,
            0,
            0,
            0,
            crc,
            len(data) + 12,
            len(data),
            len(encoded_name),
            0,
        )
        check = bytes(11) + bytes([(crc >> 24) & 0xFF])
        encrypted = _zipcrypto_encrypt(check + data, password)
        local.extend(header + encoded_name + encrypted)
        central.extend(
            struct.pack(
                "<IHHHHHHIIIHHHHHII",
                0x02014B50,
                20,
                20,
                0x0801,
                0,
                0,
                0,
                crc,
                len(data) + 12,
                len(data),
                len(encoded_name),
                0,
                0,
                0,
                0,
                0,
                offset,
            ) + encoded_name
        )
        offset = len(local)
    end = struct.pack(
        "<IHHHHIIH",
        0x06054B50,
        0,
        0,
        len(entries),
        len(entries),
        len(central),
        len(local),
        0,
    )
    path.write_bytes(bytes(local) + bytes(central) + end)
    with zipfile.ZipFile(path) as archive:
        for name, data in entries.items():
            with archive.open(name, pwd=password) as stream:
                assert stream.read() == data
    return path


def sample_book(
    path: Path,
    *,
    title: str = "测试书  第一册",
    ssid: str = "14673739",
    front_matter: tuple[str, ...] = ("cov001.pdg", "!00001.pdg"),
    body_pages: int = 3,
    trailing_cover: bool = True,
) -> Path:
    """A small but complete 超星-shaped book: front matter, body, cover, metadata."""

    entries: dict[str, bytes] = {}
    for index, name in enumerate(front_matter, start=1):
        entries[name] = jpeg_bytes(shade=100 + index, label=f"front{index}")
    for index in range(1, body_pages + 1):
        entries[f"{index:06d}.pdg"] = jpeg_bytes(shade=150 + index, label=f"body{index}")
    if trailing_cover:
        entries["cov002.pdg"] = jpeg_bytes(shade=90, label="back")
    entries["bookinfo.dat"] = bookinfo_bytes(title, ssid)
    entries["bookInfo.txt"] = bookinfo_txt_bytes(ssid)
    entries["BookContents.dat"] = bookcontents_bytes(
        [("第一章  起点", "00", 1), ("第二章  继续", "01", 2)]
    )
    return make_zip(path, entries)
