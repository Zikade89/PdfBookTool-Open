"""按需启停本机推理服务（local_service）的单元测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from pdf_book_tool.services.ocr import local_service


def test_is_local_endpoint_only_accepts_this_machine() -> None:
    for url in (
        "http://127.0.0.1:8118/v1",
        "http://localhost:8118/v1",
        "http://[::1]:8118/v1",
    ):
        assert local_service.is_local_endpoint(url) is True, url
    for url in (None, "", "http://192.168.1.9:8118/v1", "https://ocr.example.com/v1", "not a url"):
        assert local_service.is_local_endpoint(url) is False, url


def test_models_url_normalises_both_forms() -> None:
    assert local_service.models_url("http://127.0.0.1:8118/v1") == "http://127.0.0.1:8118/v1/models"
    assert local_service.models_url("http://127.0.0.1:8118/v1/") == "http://127.0.0.1:8118/v1/models"
    assert local_service.models_url("http://127.0.0.1:8118") == "http://127.0.0.1:8118/v1/models"


def test_stop_script_is_the_sibling_of_the_start_script() -> None:
    assert (
        local_service.sibling_stop_script("/home/user/vllm-server/run-server.sh")
        == "/home/user/vllm-server/stop-server.sh"
    )


def test_wsl_command_has_no_shell_quoting() -> None:
    """引号会被 Windows 解析坏掉（实测过），所以必须是纯参数形式。"""

    command = local_service.service_script_command("/home/user/vllm-server/run-server.sh", user="ocr")
    assert command == [
        "wsl.exe",
        "-d",
        "Ubuntu",
        "-u",
        "ocr",
        "--",
        "bash",
        "/home/user/vllm-server/run-server.sh",
    ]
    assert not any('"' in part for part in command)


def test_already_running_service_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """已经在跑就不启动、也不能标记成"是我们启动的"。"""

    def boom(*_args, **_kwargs):
        raise AssertionError("已经在跑就不该再调用启动脚本")

    monkeypatch.setattr(local_service, "is_ready", lambda *_a, **_k: True)
    monkeypatch.setattr(local_service, "_run_hidden", boom)

    outcome = local_service.ensure_local_service_running("http://127.0.0.1:8118/v1")

    assert outcome.ready is True
    assert outcome.started_by_us is False


def test_starts_then_waits_until_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    """没起来就调用启动脚本，并轮询到就绪。"""

    calls: list[list[str]] = []
    probes = iter([False, False, True])

    monkeypatch.setattr(local_service, "_run_hidden", lambda cmd, timeout: calls.append(cmd) or None)
    monkeypatch.setattr(local_service, "is_ready", lambda *_a, **_k: next(probes, True))
    monkeypatch.setattr(local_service.time, "sleep", lambda *_a: None)

    messages: list[str] = []
    outcome = local_service.ensure_local_service_running(
        "http://127.0.0.1:8118/v1", progress=messages.append, start_script="/home/user/vllm-server/run-server.sh"
    )

    assert outcome.ready is True
    assert outcome.started_by_us is True
    assert calls and calls[0][-1].endswith("run-server.sh")
    assert any("启动" in message for message in messages)


def test_timeout_is_reported_and_still_marked_as_started(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(local_service, "_run_hidden", lambda *a, **k: None)
    monkeypatch.setattr(local_service, "is_ready", lambda *_a, **_k: False)
    monkeypatch.setattr(local_service.time, "sleep", lambda *_a: None)

    outcome = local_service.ensure_local_service_running(
        "http://127.0.0.1:8118/v1", ready_timeout=0.01, poll_seconds=0.01, start_script="/home/user/vllm-server/run-server.sh"
    )

    assert outcome.ready is False
    assert outcome.started_by_us is True  # 已经拉起过，失败了也要负责收尾
    assert "超时" in outcome.message


def test_remote_endpoint_is_never_touched(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_args, **_kwargs):
        raise AssertionError("远程地址不该被启停")

    monkeypatch.setattr(local_service, "_run_hidden", boom)
    outcome = local_service.ensure_local_service_running("https://ocr.example.com/v1")

    assert outcome.ready is False
    assert outcome.started_by_us is False


def test_stop_uses_the_stop_script_and_confirms(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(local_service, "_run_hidden", lambda cmd, timeout: calls.append(cmd) or None)
    monkeypatch.setattr(local_service, "is_ready", lambda *_a, **_k: False)

    stopped, message = local_service.stop_local_service(start_script="/home/user/vllm-server/run-server.sh")

    assert stopped is True
    assert calls and calls[0][-1].endswith("stop-server.sh")
    assert "已关闭" in message


def test_stop_reports_when_the_service_keeps_answering(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(local_service, "_run_hidden", lambda *a, **k: None)
    monkeypatch.setattr(local_service, "is_ready", lambda *_a, **_k: True)
    monkeypatch.setattr(local_service.time, "sleep", lambda *_a: None)

    stopped, message = local_service.stop_local_service(start_script="/home/user/vllm-server/run-server.sh")

    assert stopped is False
    assert "仍在响应" in message


def test_default_script_paths_are_documented_ones() -> None:
    assert local_service.DEFAULT_START_SCRIPT == ""
