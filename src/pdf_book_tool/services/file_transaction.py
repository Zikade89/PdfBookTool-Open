"""Non-destructive replacement of verified PDF candidates."""

from collections.abc import Callable
from pathlib import Path

from pdf_book_tool.services.verifier import VerificationReport


class OutputVerificationError(RuntimeError):
    """Raised when a candidate does not pass an output integrity check."""


Verifier = Callable[[Path, Path], VerificationReport]

BACKUP_DIRECTORY_NAME = "backup"


def available_path(path: Path) -> Path:
    """Return *path*, or ``name-2.ext`` / ``name-3.ext`` … when it is taken."""

    path = Path(path)
    if not path.exists():
        return path
    counter = 2
    while True:
        candidate = path.with_name(f"{path.stem}-{counter}{path.suffix}")
        if not candidate.exists():
            return candidate
        counter += 1


def backup_directory(source: Path) -> Path:
    """Return the backup directory for *source* (``source.parent / backup``)."""
    return Path(source).parent / BACKUP_DIRECTORY_NAME


def next_available_backup(source: Path) -> Path:
    """Return ``backup/X.backup.pdf``, or ``backup/X.backup-2.pdf`` … when that name is taken.

    Finishing several rounds on the same document must not fail just because an
    earlier backup is still lying around.
    """

    source = Path(source)
    backup_dir = backup_directory(source)
    candidate = backup_dir / f"{source.stem}.backup{source.suffix}"
    suffix = 2
    while candidate.exists():
        candidate = backup_dir / f"{source.stem}.backup-{suffix}{source.suffix}"
        suffix += 1
    return candidate


def discard_backup(backup: Path) -> None:
    """Delete *backup* (no-op if missing); remove its parent if it is empty backup dir."""
    backup = Path(backup)
    backup.unlink(missing_ok=True)
    parent = backup.parent
    if parent.name == BACKUP_DIRECTORY_NAME:
        try:
            if not any(parent.iterdir()):
                parent.rmdir()
        except OSError:
            pass


def replace_with_backup(
    source: Path, candidate: Path, verifier: Verifier, *, backup: Path | None = None
) -> Path:
    """Replace *source* with a verified *candidate*, retaining its backup.

    The candidate is verified before any mutation and again after the move.  If
    the second check fails, both files are restored to their original paths.
    """

    source = Path(source)
    candidate = Path(candidate)
    if source.resolve() == candidate.resolve():
        raise ValueError("candidate path must differ from the source path")

    backup = Path(backup) if backup is not None else next_available_backup(source)
    if backup.exists():
        raise FileExistsError(f"backup already exists: {backup}")

    if not verifier(source, candidate).ok:
        raise OutputVerificationError("candidate failed preflight verification")

    backup.parent.mkdir(parents=True, exist_ok=True)
    source.replace(backup)
    try:
        candidate.replace(source)
    except Exception:
        backup.replace(source)
        raise

    try:
        verified = verifier(backup, source).ok
    except Exception:
        source.replace(candidate)
        backup.replace(source)
        raise

    if verified:
        return backup

    source.replace(candidate)
    backup.replace(source)
    raise OutputVerificationError("candidate failed post-replacement verification")
