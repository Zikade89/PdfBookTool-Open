"""Device selection, environment resolution, and offscreen settings behavior."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pdf_book_tool.services.ocr import local_engines, skill_toc  # noqa: E402
from pdf_book_tool.ui import settings_dialog  # noqa: E402


@pytest.fixture(scope="module")
def application() -> QApplication:
    return QApplication.instance() or QApplication([])


@pytest.fixture
def interpreters(tmp_path: Path) -> tuple[Path, Path]:
    cpu = tmp_path / "paddleocr-vl" / "Scripts" / "python.exe"
    gpu = tmp_path / "paddleocr-vl-gpu" / "Scripts" / "python.exe"
    for python in (cpu, gpu):
        python.parent.mkdir(parents=True)
        python.touch()
    return cpu, gpu


def test_resolve_paddle_environment_selects_cuda_sibling(interpreters, monkeypatch):
    cpu, gpu = interpreters
    monkeypatch.setattr(local_engines, "probe_paddle_cuda", lambda python: python == gpu)
    assert local_engines.resolve_paddle_environment(cpu, "gpu:0") == (
        gpu, "gpu:0", f"已自动改用 GPU 环境：{gpu}"
    )


def test_resolve_paddle_environment_falls_back_to_cpu(interpreters, monkeypatch):
    cpu, _ = interpreters
    monkeypatch.setattr(local_engines, "probe_paddle_cuda", lambda python: False)
    monkeypatch.setattr(local_engines, "find_cuda_paddle_environment", lambda python: None)
    python, device, note = local_engines.resolve_paddle_environment(cpu, "gpu:0")
    assert (python, device) == (cpu, "cpu")
    assert note


def test_resolve_paddle_environment_preserves_unknown_probe(interpreters, monkeypatch):
    cpu, _ = interpreters
    monkeypatch.setattr(local_engines, "probe_paddle_cuda", lambda python: None)
    monkeypatch.setattr(local_engines, "find_cuda_paddle_environment",
                        lambda python: pytest.fail("must not search siblings"))
    assert local_engines.resolve_paddle_environment(cpu, "gpu:0") == (cpu, "gpu:0", "")


def test_check_local_ocr_reports_selected_gpu(interpreters, tmp_path, monkeypatch):
    cpu, gpu = interpreters
    monkeypatch.setattr(local_engines, "probe_paddle_cuda", lambda python: python == gpu)
    monkeypatch.setattr(local_engines, "default_model_roots", lambda: ())
    check = local_engines.check_local_ocr(
        configured_python=cpu, configured_device="gpu:0", environment_roots=[],
        configured_model_dir=tmp_path / "missing-model",
    )
    assert check.paddle_vl_device_in_use == "gpu:0"
    assert check.paddle_vl_python_in_use == gpu
    assert "本机识别设备：GPU" in check.summary()


def test_check_local_ocr_reports_cpu_fallback(interpreters, monkeypatch):
    cpu, _ = interpreters
    monkeypatch.setattr(local_engines, "probe_paddle_cuda", lambda python: False)
    monkeypatch.setattr(local_engines, "find_cuda_paddle_environment", lambda python: None)
    monkeypatch.setattr(local_engines, "default_model_roots", lambda: ())
    check = local_engines.check_local_ocr(configured_python=cpu, configured_device="gpu:0",
                                          environment_roots=[])
    assert check.paddle_vl_device_in_use == "cpu"
    assert "本机识别设备：CPU（" in check.summary()


def test_cpu_fallback_summary_has_no_missing_environment_placeholder():
    check = local_engines.LocalOcrCheck(paddle_vl_cuda=False, paddle_vl_device_in_use="cpu")
    summary = check.summary()
    assert "只能用 CPU 识别" in summary and "本机未发现" not in summary


def test_check_local_ocr_summary_for_selected_cpu(interpreters, monkeypatch):
    cpu, _ = interpreters
    monkeypatch.setattr(local_engines, "probe_paddle_cuda",
                        lambda python: pytest.fail("CPU choice must not probe CUDA"))
    monkeypatch.setattr(local_engines, "default_model_roots", lambda: ())
    check = local_engines.check_local_ocr(configured_python=cpu, configured_device="cpu",
                                          environment_roots=[])
    assert "本机识别设备：CPU" in check.summary()


def test_settings_detection_fills_gpu_python(application, interpreters, tmp_path, monkeypatch):
    cpu, gpu = interpreters
    dialog = settings_dialog.SettingsDialog(tmp_path / "work", default=tmp_path / "work")
    dialog.paddle_edit.setText(str(cpu))
    dialog.paddle_device_combo.setCurrentIndex(dialog.paddle_device_combo.findData("gpu:0"))
    check = local_engines.LocalOcrCheck(
        paddle_vl_python=cpu, paddle_vl_cuda=False, paddle_vl_python_in_use=gpu,
        paddle_vl_device_in_use="gpu:0",
    )
    monkeypatch.setattr(settings_dialog, "check_local_ocr", lambda **kwargs: check)
    dialog.detect_local_button.click()
    assert dialog.paddle_edit.text() == str(gpu)
    assert "已把 PaddleOCR-VL Python 换成 GPU 环境" in dialog.local_ocr_status.text()
    assert "将用 GPU 识别" in dialog.paddle_device_hint.text()
    dialog.close()


def test_settings_hint_does_not_probe_on_open(application, tmp_path, monkeypatch):
    monkeypatch.setattr(local_engines, "probe_paddle_cuda",
                        lambda python: pytest.fail("settings opened with a CUDA probe"))
    dialog = settings_dialog.SettingsDialog(tmp_path / "work", default=tmp_path / "work")
    assert dialog.findChild(type(dialog.paddle_device_hint), "paddleDeviceHintLabel") is not None
    assert "将用 CPU 识别" in dialog.paddle_device_hint.text()
    dialog.paddle_device_combo.setCurrentIndex(dialog.paddle_device_combo.findData("gpu:0"))
    assert "未探测" in dialog.paddle_device_hint.text() or "检测本机 OCR 环境" in dialog.paddle_device_hint.text()
    dialog.close()


@pytest.mark.parametrize("device,label", [("gpu:0", "GPU"), ("cpu", "CPU")])
def test_recognise_always_reports_device(device, label, interpreters, tmp_path, monkeypatch):
    cpu, gpu = interpreters
    python = gpu if device == "gpu:0" else cpu
    script = tmp_path / "script.py"
    script.touch()
    model = tmp_path / "model"
    model.mkdir()
    (model / "config.json").touch()
    monkeypatch.setattr(local_engines, "probe_paddle_cuda", lambda path: True)

    class FakeProcess:
        stdout = iter(())

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

    def fake_popen(command, **kwargs):
        result = Path(command[command.index("--dry-run-json") + 1])
        result.write_text(json.dumps({"source": "local-paddleocr-vl", "toc": [[1, "章", 1]]}),
                          encoding="utf-8")
        return FakeProcess()

    monkeypatch.setattr(skill_toc.subprocess, "Popen", fake_popen)
    lines: list[str] = []
    skill_toc.recognise(
        pdf=tmp_path / "book.pdf", toc_pages=[1], first_page=1,
        dry_run_json=tmp_path / "result.json",
        paths=skill_toc.SkillPaths(script=script, python=python, paddle_vl_python=python,
                                   paddle_vl_model_dir=model, paddle_vl_device=device),
        progress=lines.append,
    )
    assert any(f"本机识别设备：{label}" in line for line in lines)
