"""Work-directory settings: defaults, persistence and the environment override."""

from __future__ import annotations

from pathlib import Path

import pytest

from pdf_book_tool.services.app_settings import (
    ENV_WORK_DIRECTORY,
    AppSettings,
    AppSettingsStore,
    OcrSettings,
    default_work_directory,
    ensure_work_directory,
)
from pdf_book_tool.services import app_settings


def test_default_work_directory_follows_platform_data_directory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(app_settings, "application_data_directory", lambda: tmp_path / "PdfBookTool")

    assert default_work_directory() == tmp_path / "PdfBookTool" / "jobs"


def test_unset_setting_resolves_to_the_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(app_settings, "application_data_directory", lambda: tmp_path / "PdfBookTool")

    assert AppSettings().resolved_work_directory({}) == tmp_path / "PdfBookTool" / "jobs"


def test_environment_override_beats_the_stored_setting(tmp_path: Path) -> None:
    settings = AppSettings(work_directory=tmp_path / "stored")

    resolved = settings.resolved_work_directory({ENV_WORK_DIRECTORY: str(tmp_path / "from-env")})

    assert resolved == tmp_path / "from-env"


def test_settings_round_trip(tmp_path: Path) -> None:
    store = AppSettingsStore(tmp_path / "settings.json")

    store.save(AppSettings(work_directory=tmp_path / "library"))

    assert store.load().work_directory == tmp_path / "library"


def test_recorrect_engine_round_trips_and_old_settings_use_default(tmp_path: Path) -> None:
    # 用户症状：重开工作台后 AI 选择丢失，旧 settings.json 还会读成异常值。
    store = AppSettingsStore(tmp_path / "settings.json")
    store.save(AppSettings(ocr=OcrSettings(recorrect_engine="cloud-api")))
    assert store.load().ocr.recorrect_engine == "cloud-api"
    assert OcrSettings.from_dict({}).recorrect_engine == "vertical-cloud"


def test_saving_no_directory_clears_the_override(tmp_path: Path) -> None:
    store = AppSettingsStore(tmp_path / "settings.json")
    store.save(AppSettings(work_directory=tmp_path / "library"))

    store.save(AppSettings())

    assert store.load().work_directory is None


@pytest.mark.parametrize("content", ["{not json", "[]", '{"work_directory": 7}', '{"work_directory": "  "}'])
def test_broken_settings_fall_back_to_defaults(tmp_path: Path, content: str) -> None:
    path = tmp_path / "settings.json"
    path.write_text(content, encoding="utf-8")

    assert AppSettingsStore(path).load().work_directory is None


def test_missing_settings_file_is_not_an_error(tmp_path: Path) -> None:
    assert AppSettingsStore(tmp_path / "absent.json").load().work_directory is None


def test_ensure_work_directory_creates_nested_folders(tmp_path: Path) -> None:
    created = ensure_work_directory(tmp_path / "books" / "jobs")

    assert created.is_dir()
    assert not list(created.iterdir()), "the write probe must be removed"


def test_ensure_work_directory_rejects_a_file_path(tmp_path: Path) -> None:
    occupied = tmp_path / "not-a-folder.pdf"
    occupied.write_text("x", encoding="utf-8")

    with pytest.raises(ValueError, match="无法使用该工作目录"):
        ensure_work_directory(occupied)
