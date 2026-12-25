"""Bounded discovery of Calibre and the three academic font roles."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import os
import shutil


def detect_ebook_convert(configured: Path | None = None, *, search=(), which=shutil.which) -> Path | None:
    if configured and Path(configured).is_file():
        return Path(configured)
    found = which("ebook-convert")
    if found and Path(found).is_file():
        return Path(found)
    candidates = [*search]
    if os.name == "nt":
        candidates += [Path(p) for p in (r"C:\Program Files\Calibre2\ebook-convert.exe", r"C:\Program Files (x86)\Calibre2\ebook-convert.exe")]
        candidates.append(Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Calibre2" / "ebook-convert.exe")
    else:
        candidates += [Path(p) for p in ("/Applications/calibre.app/Contents/MacOS/ebook-convert", "/opt/homebrew/bin/ebook-convert", "/usr/local/bin/ebook-convert")]
        candidates.append(Path.home() / "Applications/calibre.app/Contents/MacOS/ebook-convert")
    return next((Path(p) for p in candidates if Path(p).is_file()), None)


@dataclass(frozen=True)
class EpubFonts:
    body: Path | None = None
    hei: Path | None = None
    kai: Path | None = None
    body_match: str = "未找到"
    hei_match: str = "未找到"
    kai_match: str = "未找到"


def detect_fonts(configured: EpubFonts | None = None, *, search_directories=()) -> EpubFonts:
    explicit_directories = [Path(p) for p in search_directories]
    directories = list(explicit_directories)
    if os.name == "nt":
        windir = Path(os.environ.get("WINDIR", r"C:\Windows"))
        directories += [windir / "Fonts", Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/Windows/Fonts"]
    else:
        directories += [Path("/Library/Fonts"), Path("/System/Library/Fonts"), Path("/System/Library/Fonts/Supplemental"), Path.home() / "Library/Fonts"]
    files: list[Path] = []
    for directory in directories:
        try:
            files.extend(p for p in directory.iterdir() if p.is_file() and p.suffix.lower() in {".ttf", ".ttc", ".otf"})
        except OSError:
            pass
    priorities = {
        "body": (("NotoSerifCJKsc", "Noto Serif CJK SC"), (("notoserifcjk", "sourcehanserif", "思源宋体", "song", "宋"),)),
        "hei": (("NotoSansCJKsc", "Noto Sans CJK SC"), (("notosanscjk", "sourcehansans", "黑", "hei", "sans"),)),
        "kai": (("LXGWWenKai", "LXGW WenKai"), (("lxgwwenkai", "楷", "kai", "fangsong"),)),
    }
    values: dict[str, object] = {}
    for role, (preset_stems, token_groups) in priorities.items():
        chosen = getattr(configured, role, None) if configured else None
        match = "手动设置" if chosen and Path(chosen).is_file() else "未找到"
        if not chosen or not Path(chosen).is_file():
            chosen = None
            # Caller-provided directories take precedence over machine-wide fonts.
            preset = next((p for stem in preset_stems for p in files if p.parent in explicit_directories and p.stem.lower() == stem.lower()), None)
            if preset:
                chosen, match = preset, f"预设字体：{preset.name}"
            else:
                candidates = []
                for tokens in token_groups:
                    candidates = sorted((p for p in files if p.parent in explicit_directories and any(token in p.stem.lower() for token in tokens)), key=lambda p: str(p).lower())
                    if candidates:
                        break
                if not candidates:
                    preset = next((p for stem in preset_stems for p in files if p.stem.lower() == stem.lower()), None)
                    if preset:
                        chosen, match = preset, f"预设字体：{preset.name}"
                    else:
                        for tokens in token_groups:
                            candidates = sorted((p for p in files if any(token in p.stem.lower() for token in tokens)), key=lambda p: str(p).lower())
                            if candidates:
                                break
                if candidates:
                    chosen, match = candidates[0], f"按文件名匹配：{candidates[0].name}"
        values[role], values[f"{role}_match"] = Path(chosen) if chosen else None, match
    return EpubFonts(**values)


def available_fonts(search_directories=()) -> tuple[Path, ...]:
    directories = [Path(p) for p in search_directories]
    if os.name == "nt":
        windir = Path(os.environ.get("WINDIR", r"C:\\Windows"))
        directories += [windir / "Fonts", Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/Windows/Fonts"]
    else:
        directories += [Path("/Library/Fonts"), Path("/System/Library/Fonts"), Path("/System/Library/Fonts/Supplemental"), Path.home() / "Library/Fonts"]
    found: dict[str, Path] = {}
    for directory in directories:
        try:
            for path in directory.iterdir():
                if path.is_file() and path.suffix.lower() in {".ttf", ".ttc", ".otf"}:
                    found[str(path.resolve()).lower()] = path.resolve()
        except OSError:
            continue
    return tuple(sorted(found.values(), key=lambda path: str(path).lower()))
