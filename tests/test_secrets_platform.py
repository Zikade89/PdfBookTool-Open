"""Secret storage per platform: Windows DPAPI files, macOS login keychain."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import pytest

from pdf_book_tool.services import secrets


class _FakeSecurity:
    """Stand-in for /usr/bin/security, recording the arguments it receives."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.stored: dict[str, str] = {}

    def __call__(self, arguments):
        arguments = list(arguments)
        self.calls.append(arguments)
        command = arguments[0]
        if command == "add-generic-password":
            self.stored[arguments[arguments.index("-s") + 1]] = arguments[arguments.index("-w") + 1]
            return ""
        if command == "find-generic-password":
            service = arguments[arguments.index("-s") + 1]
            if service not in self.stored:
                raise RuntimeError("not found")
            return self.stored[service] + "\n"
        if command == "delete-generic-password":
            self.stored.pop(arguments[arguments.index("-s") + 1], None)
            return ""
        raise AssertionError(f"unexpected command {command}")


def test_keychain_store_round_trip() -> None:
    fake = _FakeSecurity()
    store = secrets.MacKeychainSecretStore(run=fake)

    reference = store.save("sk-secret-value")
    assert str(UUID(reference)) == reference  # only an opaque reference is persisted
    assert fake.stored[reference] == "sk-secret-value"
    assert store.load(reference) == "sk-secret-value"

    store.delete(reference)
    assert fake.stored == {}


def test_keychain_store_rejects_bad_references() -> None:
    store = secrets.MacKeychainSecretStore(run=_FakeSecurity())
    with pytest.raises(ValueError):
        store.load("../../etc/passwd")
    with pytest.raises(ValueError):
        store.save("")


def test_default_store_follows_the_platform(monkeypatch) -> None:
    monkeypatch.setattr(secrets, "is_macos", lambda: True)
    assert isinstance(secrets.default_secret_store(), secrets.MacKeychainSecretStore)
    monkeypatch.setattr(secrets, "is_macos", lambda: False)
    assert isinstance(secrets.default_secret_store(), secrets.DpapiSecretStore)


def test_dpapi_store_still_writes_files(tmp_path: Path) -> None:
    class FakeProtector:
        def protect(self, plaintext: bytes) -> bytes:
            return plaintext[::-1]

        def unprotect(self, protected: bytes) -> bytes:
            return protected[::-1]

    store = secrets.DpapiSecretStore(tmp_path, protector=FakeProtector())
    reference = store.save("api-key")
    assert (tmp_path / f"{reference}.bin").is_file()
    assert store.load(reference) == "api-key"
