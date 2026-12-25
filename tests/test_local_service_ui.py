"""Local inference service discovery and settings controls, without live I/O."""

from __future__ import annotations

import io
import json
import os
import subprocess
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pdf_book_tool.services.ocr import local_service, skill_toc  # noqa: E402
from pdf_book_tool.ui import settings_dialog  # noqa: E402


URL = "http://127.0.0.1:8118/v1"


@pytest.fixture(scope="module")
def application() -> QApplication:
    return QApplication.instance() or QApplication([])


def test_find_running_local_service_returns_first_ready_url() -> None:
    seen: list[str] = []

    def probe(url: str) -> bool:
        seen.append(url)
        return url == local_service.CANDIDATE_SERVICE_URLS[1]

    assert local_service.find_running_local_service(probe=probe) == local_service.CANDIDATE_SERVICE_URLS[1]
    assert seen == list(local_service.CANDIDATE_SERVICE_URLS[:2])


def test_find_running_local_service_returns_none_when_none_ready() -> None:
    seen: list[str] = []
    assert local_service.find_running_local_service(probe=lambda url: seen.append(url) or False) is None
    assert seen == list(local_service.CANDIDATE_SERVICE_URLS)


def test_dialog_open_does_not_probe_service(application, tmp_path, monkeypatch) -> None:
    def unexpected(*_args, **_kwargs):
        raise AssertionError("opening settings must not probe")

    monkeypatch.setattr(settings_dialog, "is_ready", unexpected)
    monkeypatch.setattr(settings_dialog, "find_running_local_service", unexpected)
    settings_dialog.SettingsDialog(tmp_path, default=tmp_path)


def test_detect_fills_a_running_service(application, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings_dialog, "find_running_local_service", lambda: URL)
    dialog = settings_dialog.SettingsDialog(tmp_path, default=tmp_path)
    dialog.detect_local_service_button.click()
    assert dialog.paddle_server_edit.text() == URL
    assert "已填入" in dialog.local_service_status.text()


def test_detect_keeps_a_ready_configured_url(application, tmp_path, monkeypatch) -> None:
    configured = "http://localhost:9000/v1"
    monkeypatch.setattr(settings_dialog, "is_ready", lambda url: url == configured)
    monkeypatch.setattr(settings_dialog, "find_running_local_service", lambda: pytest.fail("should not search"))
    dialog = settings_dialog.SettingsDialog(tmp_path, default=tmp_path)
    dialog.paddle_server_edit.setText(configured)
    dialog.detect_local_service_button.click()
    assert dialog.paddle_server_edit.text() == configured
    assert "已就绪" in dialog.local_service_status.text()


def test_detect_reports_no_service(application, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings_dialog, "find_running_local_service", lambda: None)
    dialog = settings_dialog.SettingsDialog(tmp_path, default=tmp_path)
    dialog.detect_local_service_button.click()
    assert "没检测到本机识别服务" in dialog.local_service_status.text()
    assert URL in dialog.local_service_status.text()
    assert "点「启动服务」会用它拉起来" in dialog.local_service_status.text()


def test_start_service_finishes_in_background(application, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings_dialog, "ensure_local_service_running", lambda url, **kw: local_service.ServiceOutcome(True, True, "本机识别服务已启动"))
    monkeypatch.setattr(settings_dialog, "is_ready", lambda url: True)
    dialog = settings_dialog.SettingsDialog(tmp_path, default=tmp_path)
    dialog.paddle_server_edit.setText(URL)
    dialog.start_local_service_button.click()
    assert dialog._local_service_worker.wait(3000)
    application.processEvents()
    assert "本机识别服务已启动" in dialog.local_service_status.text()
    assert dialog.start_local_service_button.isEnabled()


def test_start_service_uses_default_address_when_empty(application, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings_dialog, "find_running_local_service", lambda: None)
    monkeypatch.setattr(settings_dialog, "is_ready", lambda url: True)
    monkeypatch.setattr(
        settings_dialog,
        "ensure_local_service_running",
        lambda url, **kw: local_service.ServiceOutcome(True, True, "本机识别服务已启动"),
    )
    dialog = settings_dialog.SettingsDialog(tmp_path, default=tmp_path)
    dialog.start_local_service_button.click()
    assert dialog._local_service_worker.wait(3000)
    application.processEvents()
    assert dialog.paddle_server_edit.text() == URL
    assert "已按默认地址启动" in dialog.local_service_status.text()
    assert "本机识别服务已启动" in dialog.local_service_status.text()


def test_start_service_outcome_not_ready_shows_error_and_reenables_button(
    application, tmp_path, monkeypatch,
) -> None:
    monkeypatch.setattr(settings_dialog, "find_running_local_service", lambda: None)
    monkeypatch.setattr(
        settings_dialog,
        "ensure_local_service_running",
        lambda url, **kw: local_service.ServiceOutcome(False, False, "启动脚本输出：boom"),
    )
    dialog = settings_dialog.SettingsDialog(tmp_path, default=tmp_path)
    dialog.start_local_service_button.click()
    assert dialog._local_service_worker.wait(3000)
    application.processEvents()
    assert "boom" in dialog.local_service_status.text()
    assert dialog.start_local_service_button.isEnabled()


def test_failed_script_includes_stderr(monkeypatch) -> None:
    monkeypatch.setattr(local_service, "is_ready", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(
        local_service, "_run_hidden",
        lambda *_args, **_kwargs: subprocess.CompletedProcess([], 1, "starting", "boom"),
    )
    outcome = local_service.ensure_local_service_running(URL, start_script="/home/user/vllm-server/run-server.sh")
    assert not outcome.ready
    assert "启动脚本输出" in outcome.message
    assert "boom" in outcome.message


def test_service_readiness_timeout_includes_last_script_lines(monkeypatch) -> None:
    monkeypatch.setattr(local_service, "is_ready", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(
        local_service, "_run_hidden",
        lambda *_args, **_kwargs: subprocess.CompletedProcess([], 0, "old\none\ntwo", "three"),
    )
    ticks = iter((0.0, 6.0))
    monkeypatch.setattr(local_service.time, "monotonic", lambda: next(ticks))
    outcome = local_service.ensure_local_service_running(URL, ready_timeout=0.01, start_script="/home/user/vllm-server/run-server.sh")
    assert "启动脚本输出：one | two | three" in outcome.message
    assert "old" not in outcome.message
    assert "~/vllm-server.log" in outcome.message


@pytest.mark.parametrize("url, expected", [(URL, "vLLM 服务"), (None, "本机识别设备")])
def test_recognise_progress_names_the_selected_route(tmp_path, monkeypatch, url, expected) -> None:
    output = tmp_path / "out.json"

    class FakeProcess:
        stdout = io.StringIO("")

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    def fake_popen(*_args, **_kwargs):
        output.write_text(json.dumps({"entries": [{"level": 1, "title": "Chapter", "page": 1}]}), encoding="utf-8")
        return FakeProcess()

    monkeypatch.setattr(skill_toc.subprocess, "Popen", fake_popen)
    messages: list[str] = []
    skill_toc.recognise(
        pdf=tmp_path / "book.pdf", toc_pages=[1], first_page=1, dry_run_json=output,
        paths=skill_toc.SkillPaths(paddle_vl_server_url=url), progress=messages.append,
    )
    assert expected in messages[0]
    if url:
        assert "本机识别设备" not in messages[0]
