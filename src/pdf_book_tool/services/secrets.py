"""Per-user secret storage: Windows DPAPI, macOS login keychain.

The store deliberately returns opaque references.  Callers persist those
references in configuration and ask the store for the plaintext only when a
provider request is about to be made.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Protocol
from uuid import UUID, uuid4

from pdf_book_tool.services.platform_paths import (
    application_data_directory,
    is_macos,
)


class SecretProtector(Protocol):
    """Protect bytes for the current user and reverse that protection."""

    def protect(self, plaintext: bytes) -> bytes: ...

    def unprotect(self, protected: bytes) -> bytes: ...


class WindowsDpapiProtector:
    """DPAPI implementation whose encrypted data is tied to this user.

    pywin32 has shipped two return shapes: older builds return
    ``(description, data)``, newer ones hand back the ciphertext directly.
    Indexing ``[1]`` blindly turned the ciphertext into a single ``int`` on the
    newer builds, so every save failed with a ``TypeError`` deep inside
    ``write_bytes``; both shapes are accepted here.
    """

    DESCRIPTION = "PdfBookTool API key"

    @staticmethod
    def _payload(result: object) -> bytes:
        """Return the ciphertext/plaintext bytes from either pywin32 shape."""

        if isinstance(result, tuple):
            return bytes(result[1])
        return bytes(result)  # type: ignore[arg-type]

    def protect(self, plaintext: bytes) -> bytes:
        import win32crypt

        return self._payload(
            win32crypt.CryptProtectData(plaintext, self.DESCRIPTION, None, None, None, 0)
        )

    def unprotect(self, protected: bytes) -> bytes:
        import win32crypt

        return self._payload(win32crypt.CryptUnprotectData(protected, None, None, None, 0))


class DpapiSecretStore:
    """Persist DPAPI-protected API keys without ever exposing them in config."""

    def __init__(
        self,
        directory: Path | None = None,
        *,
        protector: SecretProtector | None = None,
    ) -> None:
        self._directory = directory or self.default_directory()
        self._protector = protector or WindowsDpapiProtector()

    @staticmethod
    def default_directory() -> Path:
        return application_data_directory() / "secrets"

    def save(self, secret: str) -> str:
        if not secret:
            raise ValueError("secret must not be empty")
        reference = str(uuid4())
        protected = self._protector.protect(secret.encode("utf-8"))
        self._directory.mkdir(parents=True, exist_ok=True)
        target = self._path_for(reference)
        temporary = target.with_suffix(".tmp")
        temporary.write_bytes(protected)
        temporary.replace(target)
        return reference

    def load(self, reference: str) -> str:
        protected = self._path_for(reference).read_bytes()
        return self._protector.unprotect(protected).decode("utf-8")

    def _path_for(self, reference: str) -> Path:
        try:
            # UUID parsing also prevents path separators and other file names.
            normalized = str(UUID(reference))
        except (AttributeError, ValueError) as error:
            raise ValueError("secret reference must be a UUID") from error
        return self._directory / f"{normalized}.bin"


class MacKeychainSecretStore:
    """Store API keys in the macOS login keychain instead of a file.

    The reference kept in ``settings.json`` is a fresh UUID used as the keychain
    item's service name, so configuration never contains the secret itself.  The
    value is handed to ``/usr/bin/security`` as an argument: for a single-user
    desktop this is the usual trade-off (it is briefly visible to ``ps`` for the
    same user, which the keychain ACL restricts anyway).
    """

    ACCOUNT = "PdfBookTool"

    def __init__(
        self,
        *,
        account: str = ACCOUNT,
        run: Callable[[Sequence[str]], str] | None = None,
    ) -> None:
        self._account = account
        self._run = run or _security_command

    def save(self, secret: str) -> str:
        if not secret:
            raise ValueError("secret must not be empty")
        reference = str(uuid4())
        self._run(
            [
                "add-generic-password",
                "-a", self._account,
                "-s", reference,
                "-w", secret,
                "-U",
            ]
        )
        return reference

    def load(self, reference: str) -> str:
        try:
            normalized = str(UUID(reference))
        except (AttributeError, ValueError) as error:
            raise ValueError("secret reference must be a UUID") from error
        return self._run(
            ["find-generic-password", "-a", self._account, "-s", normalized, "-w"]
        ).strip()

    def delete(self, reference: str) -> None:
        """Remove a stored secret (used when a user clears a key)."""

        try:
            normalized = str(UUID(reference))
        except (AttributeError, ValueError):
            return
        try:
            self._run(["delete-generic-password", "-a", self._account, "-s", normalized])
        except RuntimeError:
            # Nothing stored under that reference: nothing to remove.
            pass


def _security_command(arguments: Sequence[str]) -> str:
    """Run the macOS ``security`` CLI and return its stdout."""

    import subprocess

    completed = subprocess.run(
        ["/usr/bin/security", *arguments],
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        raise RuntimeError(completed.stderr.strip() or completed.stdout.strip() or "keychain access failed")
    return completed.stdout


def default_secret_store() -> DpapiSecretStore | MacKeychainSecretStore:
    """Return the secret store for this platform."""

    if is_macos():
        return MacKeychainSecretStore()
    return DpapiSecretStore()
