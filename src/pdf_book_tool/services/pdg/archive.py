"""把「压缩包 / 文件夹」读成 ``{名字: 字节}``，供 PDG 转换使用。

支持 ``.zip`` / ``.cbz``（含加密包，密码来自可选的密码本）与文件夹（散装 PDG）。
``.pdz`` 不在支持范围内：那需要超星自己的解码器，不是纯 Python 能读的格式。
"""

from __future__ import annotations

import zipfile
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

ARCHIVE_SUFFIXES = frozenset({".zip", ".cbz"})
PDF_SUFFIXES = frozenset({".pdf"})
#: 超星阅读器的下载目录里常见的辅助文件，读取时一视同仁即可。
MAX_ENTRY_BYTES = 512 * 1024 * 1024


class ArchiveError(RuntimeError):
    """Raised when the input cannot be read at all (missing, locked, no password)."""


@dataclass(frozen=True)
class ArchiveContents:
    """Everything read from one archive/folder, plus the password that worked."""

    source: Path
    files: Mapping[str, bytes]
    password: bytes | None = None

    @property
    def count(self) -> int:
        return len(self.files)


def is_archive(path: Path) -> bool:
    """True for the archive formats this module can open."""

    return Path(path).suffix.lower() in ARCHIVE_SUFFIXES


def is_pdf_member(name: str) -> bool:
    """Return whether an archive member is an existing PDF file by suffix."""

    return Path(str(name).replace("\\", "/")).suffix.lower() in PDF_SUFFIXES


def list_members(source: Path) -> tuple[str, ...]:
    """List file members without reading their payloads."""

    source = Path(source)
    if source.is_dir():
        try:
            return tuple(
                item.relative_to(source).as_posix()
                for item in sorted(source.rglob("*"))
                if item.is_file()
            )
        except OSError as exc:
            raise ArchiveError(f"无法读取文件夹：{exc}") from exc
    if not source.is_file() or not is_archive(source):
        raise ArchiveError(f"找不到或不支持输入：{source}")
    try:
        with zipfile.ZipFile(source) as archive:
            return tuple(
                info.filename for info in archive.infolist() if not info.is_dir()
            )
    except (OSError, zipfile.BadZipFile) as exc:
        raise ArchiveError(f"无法打开压缩包：{exc}") from exc


def pdf_extractor_name() -> str | None:
    """Return the available silent encrypted-PDF extractor name, if any."""

    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    tar_path = Path(system_root) / "System32" / "tar.exe"
    if tar_path.is_file():
        return "bsdtar"
    for name in ("7z.exe", "7za.exe"):
        if shutil.which(name):
            return "7z"
    return None


def _pdf_extractor_path(name: str) -> str | None:
    if name == "bsdtar":
        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        path = Path(system_root) / "System32" / "tar.exe"
        return str(path) if path.is_file() else None
    candidates = ("7z.exe", "7za.exe")
    return next((shutil.which(item) for item in candidates if shutil.which(item)), None)


def external_unzipper() -> str | None:
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    if (Path(system_root) / "System32" / "tar.exe").is_file():
        return "bsdtar"
    if any(shutil.which(name) for name in ("7z.exe", "7za.exe")):
        return "7z"
    return None


def password_candidates(password_file: Path | None) -> tuple[bytes, ...]:
    """Read a one-password-per-line file (GBK/UTF-8 both occur in the wild)."""

    if password_file is None:
        return ()
    path = Path(password_file)
    if not path.is_file():
        return ()
    try:
        raw = path.read_bytes()
    except OSError:
        return ()
    text = None
    for encoding in ("utf-8-sig", "gbk", "latin-1"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        return ()
    candidates: list[bytes] = []
    for line in text.splitlines():
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        candidates.append(value.encode("utf-8", errors="replace"))
    return tuple(candidates)


def default_password_files() -> tuple[Path, ...]:
    """No implicit password list is bundled or searched."""
    return ()


def read_entries(
    source: Path,
    *,
    password_file: Path | None = None,
    extra_passwords: Iterable[bytes] = (),
    temp_directory: Path | None = None,
) -> ArchiveContents:
    """Read every file of *source* (zip or folder) into memory.

    Passwords are only tried against an actually encrypted archive, and the one
    that worked is reported without exposing its contents.
    """

    source = Path(source)
    if source.is_dir():
        return ArchiveContents(source=source, files=_read_folder(source))
    if not source.is_file():
        raise ArchiveError(f"找不到输入：{source}")
    if not is_archive(source):
        raise ArchiveError(f"只支持 .zip / .cbz 压缩包或文件夹：{source.name}")
    return _read_zip(source, password_file=password_file, extra_passwords=extra_passwords, temp_directory=temp_directory)


def _read_folder(folder: Path) -> Mapping[str, bytes]:
    files: dict[str, bytes] = {}
    try:
        members = sorted(item for item in folder.rglob("*") if item.is_file())
    except OSError as exc:
        raise ArchiveError(f"无法读取文件夹：{exc}") from exc
    for member in members:
        try:
            if member.stat().st_size > MAX_ENTRY_BYTES:
                continue
            files[member.relative_to(folder).as_posix()] = member.read_bytes()
        except OSError:
            continue
    if not files:
        raise ArchiveError("文件夹里没有可读的文件")
    return MappingProxyType(files)


def _read_zip(
    path: Path,
    *,
    password_file: Path | None,
    extra_passwords: Iterable[bytes],
    temp_directory: Path | None = None,
) -> ArchiveContents:
    try:
        archive = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise ArchiveError(f"无法打开压缩包：{exc}") from exc

    with archive:
        members = [info for info in archive.infolist() if not info.filename.endswith("/")]
        if not members:
            raise ArchiveError("压缩包里没有文件")
        password: bytes | None = None
        if members[0].flag_bits & 0x1:  # 加密包：逐个密码试探
            password = _find_password(archive, members[0], password_file, extra_passwords)
            if password is None:
                raise ArchiveError(
                    "压缩包已加密，但没有可用的密码（可在设置里指定“压缩包密码本”）"
                )
            external = _read_zip_external(path, members, password, temp_directory)
            if external is not None:
                return ArchiveContents(source=path, files=MappingProxyType(external), password=password)
        files: dict[str, bytes] = {}
        for info in members:
            if info.file_size > MAX_ENTRY_BYTES:
                continue
            try:
                files[info.filename] = archive.read(info, pwd=password) if password else archive.read(info)
            except (RuntimeError, OSError, zipfile.BadZipFile):
                # 坏条目只跳过，让能用的页面照常转换。
                continue
        if not files:
            raise ArchiveError("压缩包里的文件都读不出来（可能已损坏）")
    return ArchiveContents(source=path, files=MappingProxyType(files), password=password)


def _find_password(
    archive: zipfile.ZipFile,
    probe: zipfile.ZipInfo,
    password_file: Path | None,
    extra_passwords: Iterable[bytes],
) -> bytes | None:
    candidates: list[bytes] = [candidate for candidate in extra_passwords if candidate]
    files = (password_file,) if password_file is not None else default_password_files()
    for candidate_file in files:
        candidates.extend(password_candidates(candidate_file))
    seen: set[bytes] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        try:
            with archive.open(probe, pwd=candidate):
                pass
        except (RuntimeError, OSError, zipfile.BadZipFile):
            continue
        return candidate
    return None


def extract_members(
    source: Path,
    members: Iterable[str],
    folder: Path,
    *,
    password_file: Path | None = None,
    extra_passwords: Iterable[bytes] = (),
    progress: Callable[[int, int], None] | None = None,
) -> tuple[Path, ...]:
    """Extract selected members by streaming them to safe basename targets."""

    source = Path(source)
    selected = tuple(str(member) for member in members)
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    if source.is_dir():
        written: list[Path] = []
        total = sum((source / Path(name.replace("\\", "/"))).stat().st_size for name in selected)
        done = 0
        for name in selected:
            source_path = source / Path(name.replace("\\", "/"))
            target = folder / Path(name.replace("\\", "/")).name
            try:
                size = source_path.stat().st_size
                if size > MAX_ENTRY_BYTES:
                    raise ArchiveError(f"文件过大，无法解出：{name}")
                with source_path.open("rb") as source_stream, target.open("wb") as target_stream:
                    shutil.copyfileobj(source_stream, target_stream, length=1024 * 1024)
                written.append(target)
                done += size
                if progress is not None:
                    progress(done, total)
            except ArchiveError:
                raise
            except OSError as exc:
                raise ArchiveError(f"无法解出文件 {name}：{exc}") from exc
        return tuple(written)
    if not source.is_file() or not is_archive(source):
        raise ArchiveError(f"找不到或不支持输入：{source}")

    try:
        with zipfile.ZipFile(source) as archive:
            infos = {info.filename: info for info in archive.infolist() if not info.is_dir()}
            chosen = [infos[name] for name in selected if name in infos]
            if len(chosen) != len(selected):
                missing = next(name for name in selected if name not in infos)
                raise ArchiveError(f"压缩包中找不到成员：{missing}")
            oversized = next((info for info in chosen if info.file_size > MAX_ENTRY_BYTES), None)
            if oversized is not None:
                raise ArchiveError(f"压缩包成员过大，无法解出：{oversized.filename}")
            encrypted = any(info.flag_bits & 0x1 for info in chosen)
            password = None
            if encrypted:
                password = _find_password(archive, chosen[0], password_file, extra_passwords)
                if password is None:
                    raise ArchiveError("压缩包已加密，但没有可用的密码")
                external = _extract_with_external(
                    source, chosen, folder, password, extractor=pdf_extractor_name()
                )
                if external is not None:
                    _report_progress(progress, sum(info.file_size for info in chosen), sum(info.file_size for info in chosen))
                    return external

            total = sum(info.file_size for info in chosen)
            done = 0
            written: list[Path] = []
            for info in chosen:
                target = folder / Path(info.filename.replace("\\", "/")).name
                try:
                    with archive.open(info, pwd=password) as source_stream, target.open("wb") as target_stream:
                        while True:
                            chunk = source_stream.read(1024 * 1024)
                            if not chunk:
                                break
                            target_stream.write(chunk)
                            done += len(chunk)
                            _report_progress(progress, done, total)
                    if target.stat().st_size != info.file_size:
                        raise ArchiveError(f"解出文件大小校验失败：{info.filename}")
                except ArchiveError:
                    target.unlink(missing_ok=True)
                    raise
                except (RuntimeError, OSError, zipfile.BadZipFile) as exc:
                    target.unlink(missing_ok=True)
                    raise ArchiveError(f"无法解出文件 {info.filename}：{exc}") from exc
                written.append(target)
            return tuple(written)
    except ArchiveError:
        raise
    except (OSError, zipfile.BadZipFile) as exc:
        raise ArchiveError(f"无法打开压缩包：{exc}") from exc


def _report_progress(progress: Callable[[int, int], None] | None, done: int, total: int) -> None:
    if progress is not None:
        progress(done, total)


def _extract_with_external(
    source: Path,
    infos: list[zipfile.ZipInfo],
    folder: Path,
    password: bytes,
    *,
    extractor: str | None,
) -> tuple[Path, ...] | None:
    """Try an external extractor, returning None after silent cleanup on failure."""

    if extractor is None:
        return None
    executable = _pdf_extractor_path(extractor)
    if executable is None:
        return None
    temp_path = Path(tempfile.mkdtemp(prefix="pdfbooktool-extract-", dir=folder))
    targets: list[Path] = []
    success = False
    try:
        password_text = password.decode("utf-8", errors="replace")
        names = [info.filename for info in infos]
        if extractor == "bsdtar":
            command = [executable, "-xf", str(source), "--passphrase", password_text, "-C", str(temp_path), *names]
        else:
            command = [executable, "x", "-y", f"-p{password_text}", f"-o{temp_path}", str(source), *names]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        completed = subprocess.run(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            creationflags=flags,
        )
        if completed.returncode != 0:
            return None
        outputs: list[Path] = []
        for info in infos:
            candidates = [item for item in temp_path.rglob(Path(info.filename.replace("\\", "/")).name) if item.is_file()]
            if len(candidates) != 1 or candidates[0].stat().st_size != info.file_size:
                return None
            target = folder / Path(info.filename.replace("\\", "/")).name
            targets.append(target)
            shutil.copyfile(candidates[0], target)
            if target.stat().st_size != info.file_size:
                return None
            outputs.append(target)
        success = True
        return tuple(outputs)
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        if not success:
            for target in targets:
                target.unlink(missing_ok=True)
        shutil.rmtree(temp_path, ignore_errors=True)


def _read_zip_external(path: Path, members: list[zipfile.ZipInfo], password: bytes,
                       temp_directory: Path | None) -> dict[str, bytes] | None:
    extractor = external_unzipper()
    if extractor is None:
        return None
    if temp_directory is None:
        root = Path(tempfile.mkdtemp(prefix="pdfbooktool-unzip-"))
        cleanup = True
    else:
        root = Path(temp_directory)
        root.mkdir(parents=True, exist_ok=True)
        root = Path(tempfile.mkdtemp(prefix="pdfbooktool-unzip-", dir=root))
        cleanup = True
    try:
        exe = _pdf_extractor_path(extractor)
        if not exe:
            return None
        pwd = password.decode("utf-8", errors="replace")
        names = [item.filename for item in members if item.file_size <= MAX_ENTRY_BYTES]
        # Windows 命令行上限 ~32K：成员太多/名字太长时干脆整包解出（后面一样逐个核验大小），
        # 否则 CreateProcess 会失败、悄悄退回慢的纯 Python 解密。
        if sum(len(name) + 3 for name in names) > 8000:
            names = []
        if extractor == "bsdtar":
            command = [exe, "-xf", str(path), "--passphrase", pwd, "-C", str(root), *names]
        else:
            command = [exe, "x", "-y", f"-p{pwd}", f"-o{root}", str(path), *names]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                check=False, creationflags=flags)
        if result.returncode:
            return None
        output: dict[str, bytes] = {}
        for item in members:
            if item.file_size > MAX_ENTRY_BYTES:
                continue
            target = root / Path(item.filename.replace("\\", "/"))
            if not target.is_file() or target.stat().st_size != item.file_size:
                return None
            output[item.filename] = target.read_bytes()
        return output
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        if cleanup:
            shutil.rmtree(root, ignore_errors=True)
