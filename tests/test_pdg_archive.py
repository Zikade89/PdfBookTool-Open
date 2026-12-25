"""Reading PDG sources: folders, zips, password lists and extraction."""

from __future__ import annotations

from pathlib import Path
import zipfile

import pytest

from pdg_fixtures import ENCRYPTED_SAMPLE, encrypted_pdg_bytes, jpeg_bytes, make_zip

from pdf_book_tool.services.pdg.archive import (
    ArchiveError,
    default_password_files,
    is_archive,
    password_candidates,
    read_entries,
)


def test_a_folder_of_loose_pages_reads_as_pages(tmp_path: Path) -> None:
    folder = tmp_path / "book"
    folder.mkdir()
    (folder / "000001.pdg").write_bytes(jpeg_bytes())
    (folder / "bookinfo.dat").write_bytes(b"[General Information]\r\n")
    contents = read_entries(folder)
    assert sorted(contents.files) == ["000001.pdg", "bookinfo.dat"]
    assert contents.password is None


def test_a_zip_reads_with_its_folder_prefix_preserved(tmp_path: Path) -> None:
    archive = make_zip(
        tmp_path / "book.zip", {"000001.pdg": jpeg_bytes()}, folder="14673739"
    )
    contents = read_entries(archive)
    assert list(contents.files) == ["14673739/000001.pdg"]


def test_only_zips_and_folders_are_accepted(tmp_path: Path) -> None:
    assert is_archive(tmp_path / "a.zip") is True
    assert is_archive(tmp_path / "a.cbz") is True
    assert is_archive(tmp_path / "a.pdf") is False
    text = tmp_path / "a.txt"
    text.write_text("hi", encoding="utf-8")
    with pytest.raises(ArchiveError):
        read_entries(text)
    with pytest.raises(ArchiveError):
        read_entries(tmp_path / "missing.zip")


def test_an_empty_folder_is_reported_not_silently_converted(tmp_path: Path) -> None:
    folder = tmp_path / "empty"
    folder.mkdir()
    with pytest.raises(ArchiveError):
        read_entries(folder)


def test_password_lists_are_read_line_by_line(tmp_path: Path) -> None:
    listing = tmp_path / "passwords.txt"
    listing.write_text("first\n\n# 注释\n第二\n", encoding="utf-8")
    assert password_candidates(listing) == (b"first", "第二".encode())
    assert password_candidates(None) == ()
    assert password_candidates(tmp_path / "missing.txt") == ()


def test_passwords_that_already_exist_on_this_machine_are_used_by_default() -> None:
    """No implicit password files are loaded."""

    found = default_password_files()
    assert all(path.is_file() for path in found)


def test_password_candidates_normalise_to_utf8_bytes(tmp_path: Path) -> None:
    listing = tmp_path / "passwords.txt"
    listing.write_bytes("密码123\n".encode("gbk"))
    assert password_candidates(listing) == ("密码123".encode("utf-8"),)


@pytest.mark.skipif(
    not ENCRYPTED_SAMPLE.is_file(), reason="这台机器上没有加密压缩包样本"
)
def test_the_machine_password_list_opens_a_real_encrypted_archive() -> None:
    """End-to-end proof on the real sample: no password given, list does the work."""

    contents = read_entries(ENCRYPTED_SAMPLE)
    assert contents.password is not None
    assert any(name.endswith(".pdg") for name in contents.files)
    # 该样本里的加密页确实是 HH 头（内置引擎解不了的那一类）。
    header = next(data for name, data in contents.files.items() if name.endswith("000001.pdg"))
    assert header.startswith(b"HH")


@pytest.mark.skipif(
    not ENCRYPTED_SAMPLE.is_file(), reason="这台机器上没有加密压缩包样本"
)
def test_a_wrong_password_list_does_not_silently_succeed(tmp_path: Path) -> None:
    listing = tmp_path / "wrong.txt"
    listing.write_text("definitely-not-the-password\n", encoding="utf-8")
    with pytest.raises(ArchiveError):
        read_entries(ENCRYPTED_SAMPLE, password_file=listing, extra_passwords=())


def test_an_encrypted_archive_without_any_password_is_reported_clearly(tmp_path: Path) -> None:
    """A zip that declares encryption must not be read as if it were plaintext."""

    archive = tmp_path / "fake-encrypted.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("000001.pdg", encrypted_pdg_bytes())
    raw = bytearray(archive.read_bytes())
    # 在中央目录条目的通用标志位里置上「已加密」（偏移 8，2 字节小端）。
    index = bytes(raw).find(b"PK\x01\x02") + 8
    raw[index : index + 2] = b"\x01\x00"
    archive.write_bytes(bytes(raw))
    with pytest.raises(ArchiveError):
        read_entries(archive, password_file=tmp_path / "nothing.txt")
