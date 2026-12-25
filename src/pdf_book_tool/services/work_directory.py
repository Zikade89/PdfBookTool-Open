"""Relocation of the job folder to a user-selected work directory.

Job records keep absolute artifact paths, so moving the folder means moving the
records, moving the candidate files, and rewriting those paths.  The move never
overwrites anything already present at the destination: whichever copy exists
first wins, which makes an interrupted move safe to repeat.
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

ARTIFACTS_KEY = "artifacts"


@dataclass(frozen=True)
class MoveReport:
    """What a work-directory move actually changed on disk."""

    destination: Path
    moved_entries: tuple[str, ...]
    rewritten_records: tuple[str, ...]
    skipped_entries: tuple[str, ...]


def move_work_directory(source: Path, destination: Path) -> MoveReport:
    """Move every record and candidate from *source* into *destination*."""

    source = Path(source)
    destination = Path(destination)
    if source.resolve() == destination.resolve():
        return MoveReport(destination, (), (), ())
    if is_within(destination, source):
        raise ValueError("工作目录不能移动到它自己的子文件夹中")
    destination.mkdir(parents=True, exist_ok=True)

    moved: list[str] = []
    skipped: list[str] = []
    rewritten: list[str] = []
    for entry in sorted(source.iterdir()) if source.is_dir() else ():
        target = destination / entry.name
        if target.exists():
            skipped.append(entry.name)
            continue
        shutil.move(str(entry), str(target))
        moved.append(entry.name)

    for name in moved:
        target = destination / name
        if target.is_file() and target.suffix.lower() == ".json":
            if rewrite_artifact_paths(target, source, destination):
                rewritten.append(name)
    return MoveReport(
        destination=destination,
        moved_entries=tuple(moved),
        rewritten_records=tuple(rewritten),
        skipped_entries=tuple(skipped),
    )


def is_within(candidate: Path, root: Path) -> bool:
    """Return whether *candidate* is *root* itself or lives below it."""

    return relative_inside(candidate, root) is not None


def relative_inside(candidate: Path, root: Path) -> Path | None:
    """Return *candidate* relative to *root*, or ``None`` when outside it."""

    candidate = Path(candidate)
    root = Path(root)
    for left, right in ((candidate, root), (_resolve(candidate), _resolve(root))):
        if left == right:
            return Path()
        try:
            return left.relative_to(right)
        except ValueError:
            continue
    return None


def rewrite_artifact_paths(record: Path, old_root: Path, new_root: Path) -> bool:
    """Repoint a moved record's artifact paths from *old_root* to *new_root*.

    Returns ``True`` when the file was rewritten, ``False`` when it holds no
    artifact path inside *old_root* (or is not readable as a record).
    """

    record = Path(record)
    try:
        payload = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    artifacts = payload.get(ARTIFACTS_KEY)
    if not isinstance(artifacts, dict):
        return False

    changed = False
    updated: dict[str, object] = {}
    for name, value in artifacts.items():
        if isinstance(value, str):
            relative = relative_inside(Path(value), old_root)
            if relative is not None and str(relative):
                updated[str(name)] = str(Path(new_root) / relative)
                changed = True
                continue
        updated[str(name)] = value
    if not changed:
        return False

    payload[ARTIFACTS_KEY] = updated
    encoded = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    temporary = record.with_name(f"{record.name}.tmp")
    temporary.write_text(f"{encoded}\n", encoding="utf-8", newline="\n")
    os.replace(temporary, record)
    return True


def _resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path
