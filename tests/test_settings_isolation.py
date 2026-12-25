"""验证测试与用户应用数据目录隔离，并保护设置覆盖前的备份。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from pdf_book_tool.services import app_settings, secrets
from pdf_book_tool.services.app_settings import AppSettings, AppSettingsStore, OcrSettings, ToolSettings


def test_obsolete_tool_fields_are_silently_ignored() -> None:
    settings = ToolSettings.from_dict({"old_engine": "unsupported", "unknown_path": "C:/legacy/app.exe"})
    assert settings == ToolSettings()
    assert "unknown_path" not in settings.to_dict()


def test_default_settings_and_secrets_use_isolated_directory() -> None:
    store = AppSettingsStore()
    target = Path(os.environ["PDFBOOKTOOL_APP_DIR"])

    assert store.path.parent == target
    assert str(store.path).lower().find("localappdata") == -1

    secret_store = secrets.default_secret_store()
    reference = secret_store.save("k")
    assert (target / "secrets").is_dir()
    assert (target / "secrets" / f"{reference}.bin").exists()


def test_save_backs_up_previous_settings_and_keeps_five(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "settings.json"
    store = AppSettingsStore(path)
    original = AppSettings(
        work_directory=Path(r"C:\ExampleBooks"),
        ocr=OcrSettings(vision_api_base_url="https://example.test/v1"),
    )
    store.save(original)

    class _IncreasingDatetime:
        value = 0

        @classmethod
        def now(cls):
            current = cls.value
            cls.value += 1
            return type("Stamp", (), {"strftime": lambda _self, _format: f"20260101-0000{current:02d}"})()

    monkeypatch.setattr(app_settings, "datetime", _IncreasingDatetime)
    for index in range(7):
        store.save(AppSettings(ocr=OcrSettings(vision_model=f"model-{index}")))

    backups = sorted(path.parent.glob("settings.json.bak-*"))
    assert len(backups) == 5


def test_save_backup_contains_the_settings_before_overwrite(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    store = AppSettingsStore(path)
    store.save(
        AppSettings(
            work_directory=Path(r"C:\ExampleBooks"),
            ocr=OcrSettings(vision_api_base_url="https://example.test/v1"),
        )
    )
    store.save(AppSettings())

    backup_payload = json.loads(next(path.parent.glob("settings.json.bak-*" )).read_text(encoding="utf-8"))
    assert backup_payload["ocr"]["vision_api_base_url"] == "https://example.test/v1"
    assert backup_payload["work_directory"] == r"C:\ExampleBooks"


def test_real_default_path_is_rejected_when_a_module_bypasses_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_path = Path.home() / ".pdfbooktool-test-real" / "settings.json"
    monkeypatch.setattr(app_settings, "application_data_directory", lambda: real_path.parent)

    with pytest.raises(RuntimeError, match="测试进程不允许写用户的真实配置文件"):
        AppSettingsStore().save(AppSettings())


def test_nonmatching_temporary_default_path_is_not_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    temporary_path = tmp_path / "settings.json"
    monkeypatch.setattr(app_settings, "default_settings_path", lambda: temporary_path)
    monkeypatch.setenv("PDFBOOKTOOL_APP_DIR", str(tmp_path))

    AppSettingsStore().save(AppSettings())
    assert temporary_path.exists()
