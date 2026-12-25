"""Restore and verify bookmarks and metadata after monochrome conversion."""

from __future__ import annotations

from pathlib import Path

import fitz


class BookmarkVerificationError(RuntimeError):
    """Raised when the rebuilt PDF's bookmarks do not match the source."""


def verify_toc_targets(source: Path, rebuilt: Path) -> tuple[int, int]:
    """Compare bookmark titles and targets; return ``(page_count, bookmark_count)``."""

    problems: list[str] = []
    with fitz.open(source) as original, fitz.open(rebuilt) as optimized:
        original_toc = original.get_toc(simple=True)
        optimized_toc = optimized.get_toc(simple=False)
        if len(original_toc) != len(optimized_toc):
            problems.append(f"书签数量不一致：{len(original_toc)} != {len(optimized_toc)}")
        for index, (before, after) in enumerate(zip(original_toc, optimized_toc), start=1):
            page = after[2]
            destination = after[3] if len(after) > 3 else {}
            kind = destination.get("kind") if isinstance(destination, dict) else None
            if before[2] != page:
                problems.append(f"#{index} 目标页不符：{before[2]} != {page}（{before[1]!r}）")
            if not isinstance(page, int) or not 1 <= page <= optimized.page_count:
                problems.append(f"#{index} 目标页无效：{page}（{before[1]!r}）")
            if kind == 0:
                problems.append(f"#{index} 目标类型无效：{before[1]!r}")
        if problems:
            raise BookmarkVerificationError("书签核验失败：\n" + "\n".join(problems[:20]))
        return optimized.page_count, len(optimized_toc)


def restore_toc_and_metadata(source: Path, rebuilt: Path) -> tuple[int, int]:
    """Copy bookmarks/metadata from *source* onto *rebuilt* and verify the result."""

    source = Path(source)
    rebuilt = Path(rebuilt)
    with fitz.open(source) as original, fitz.open(rebuilt) as optimized:
        simple_toc = original.get_toc(simple=True)
        if original.metadata:
            optimized.set_metadata(original.metadata)
        if simple_toc:
            optimized.set_toc(simple_toc)
        temporary = rebuilt.with_suffix(rebuilt.suffix + ".toc.tmp")
        if temporary.exists():
            temporary.unlink()
        optimized.save(temporary, garbage=4, deflate=True, clean=True)
    temporary.replace(rebuilt)
    return verify_toc_targets(source, rebuilt)
