"""Per-platform locations: Windows keeps its layout, macOS gets Application Support."""

from __future__ import annotations

from pathlib import Path

from pdf_book_tool.services import app_settings, platform_paths, secrets


def test_windows_data_directory_uses_local_app_data(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(platform_paths, "is_windows", lambda: True)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert platform_paths.application_data_directory() == tmp_path / "PdfBookTool"


def test_windows_data_directory_falls_back_to_home(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(platform_paths, "is_windows", lambda: True)
    monkeypatch.setattr(platform_paths, "Path", Path)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert platform_paths.application_data_directory() == tmp_path / "AppData" / "Local" / "PdfBookTool"


def test_macos_data_directory_uses_application_support(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(platform_paths, "is_windows", lambda: False)
    monkeypatch.setattr(platform_paths, "is_macos", lambda: True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert (
        platform_paths.application_data_directory()
        == tmp_path / "Library" / "Application Support" / "PdfBookTool"
    )


def test_linux_data_directory_uses_xdg(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(platform_paths, "is_windows", lambda: False)
    monkeypatch.setattr(platform_paths, "is_macos", lambda: False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    assert platform_paths.application_data_directory() == tmp_path / "PdfBookTool"


def test_work_directory_and_secrets_follow_the_platform(monkeypatch, tmp_path: Path) -> None:
    """The two callers must go through the platform helper, not %LOCALAPPDATA%."""

    monkeypatch.setattr(app_settings, "application_data_directory", lambda: tmp_path / "PdfBookTool")
    monkeypatch.setattr(secrets, "application_data_directory", lambda: tmp_path / "PdfBookTool")

    assert app_settings.default_work_directory() == tmp_path / "PdfBookTool" / "jobs"
    assert app_settings.default_settings_path() == tmp_path / "PdfBookTool" / "settings.json"
    assert secrets.DpapiSecretStore.default_directory() == tmp_path / "PdfBookTool" / "secrets"


