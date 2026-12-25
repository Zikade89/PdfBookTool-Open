"""CUDA/device matching uses probes without loading OCR models."""

import json
import subprocess

import fitz

from pdf_book_tool.services.ocr import local_engines, skill_toc
from pdf_book_tool.tools import pdf_toc_qwen


def _environments(tmp_path):
    root = tmp_path / "envs"
    cpu = root / "paddleocr-vl-cpu" / "Scripts" / "python.exe"
    gpu = root / "paddleocr-vl-gpu" / "Scripts" / "python.exe"
    for python in (cpu, gpu):
        python.parent.mkdir(parents=True)
        python.touch()
        (python.parent.parent / "Lib" / "site-packages").mkdir(parents=True)
    return cpu, gpu


def test_probe_paddle_cuda_uses_replace_decoding(tmp_path, monkeypatch):
    python = tmp_path / "python.exe"
    python.touch()

    def fake_run(argv, **kwargs):
        assert kwargs["encoding"] == "utf-8"
        assert kwargs["errors"] == "replace"
        return subprocess.CompletedProcess(argv, 0, "True\n", "\ufffd")

    monkeypatch.setattr(local_engines.subprocess, "run", fake_run)
    assert local_engines.probe_paddle_cuda(python) is True


def test_check_local_ocr_reports_cpu_paddle_for_gpu(tmp_path, monkeypatch):
    cpu, _ = _environments(tmp_path)
    model = tmp_path / "PaddleOCR-VL-model"
    model.mkdir()
    (model / "config.json").touch()
    monkeypatch.setattr(local_engines, "probe_paddle_cuda", lambda python: False)
    monkeypatch.setattr(local_engines, "find_cuda_paddle_environment", lambda python: None)
    check = local_engines.check_local_ocr(
        configured_python=cpu, configured_model_dir=model,
        configured_device="gpu:0", model_roots=[], environment_roots=[],
    )
    assert check.paddle_vl_cuda is False
    assert any("CPU 版 paddle" in issue and "gpu 会整页失败" in issue for issue in check.issues)
    assert not check.summary().startswith("本机 OCR 环境可用。")


def test_resolve_for_run_falls_back_to_cpu(tmp_path, monkeypatch):
    cpu, _ = _environments(tmp_path)
    monkeypatch.setattr(local_engines, "probe_paddle_cuda", lambda python: False)
    monkeypatch.setattr(local_engines, "find_cuda_paddle_environment", lambda python: None)
    resolved = skill_toc.SkillPaths(paddle_vl_python=cpu, paddle_vl_device="gpu:0").resolve_for_run()
    assert resolved.device == "cpu"
    assert resolved.note


def test_unknown_cuda_probe_preserves_gpu_device_and_command(tmp_path, monkeypatch):
    cpu, _ = _environments(tmp_path)
    monkeypatch.setattr(local_engines, "probe_paddle_cuda", lambda python: None)

    def forbidden(_python):
        raise AssertionError("sibling environment probed for unknown CUDA capability")

    monkeypatch.setattr(local_engines, "find_cuda_paddle_environment", forbidden)
    paths = skill_toc.SkillPaths(paddle_vl_python=cpu, paddle_vl_device="gpu:0")
    resolved = paths.resolve_for_run()
    assert resolved.python == cpu
    assert resolved.device == "gpu:0"
    assert resolved.note == ""

    command = skill_toc.build_command(
        pdf=tmp_path / "book.pdf", toc_pages=[1], first_page=1,
        dry_run_json=tmp_path / "result.json", paths=paths,
    )
    index = command.index("--paddle-vl-device")
    assert command[index + 1] == "gpu:0"


def test_resolve_for_run_selects_sibling_gpu(tmp_path, monkeypatch):
    cpu, gpu = _environments(tmp_path)
    monkeypatch.setattr(local_engines, "probe_paddle_cuda", lambda python: python == gpu)
    resolved = skill_toc.SkillPaths(paddle_vl_python=cpu, paddle_vl_device="gpu:0").resolve_for_run()
    assert resolved.python == gpu
    assert resolved.pydeps == gpu.parent.parent / "Lib" / "site-packages"
    assert resolved.device == "gpu:0"


def test_build_command_omits_device_after_cpu_fallback(tmp_path, monkeypatch):
    cpu, _ = _environments(tmp_path)
    monkeypatch.setattr(local_engines, "probe_paddle_cuda", lambda python: False)
    monkeypatch.setattr(local_engines, "find_cuda_paddle_environment", lambda python: None)
    command = skill_toc.build_command(
        pdf=tmp_path / "book.pdf", toc_pages=[1], first_page=1,
        dry_run_json=tmp_path / "result.json",
        paths=skill_toc.SkillPaths(paddle_vl_python=cpu, paddle_vl_device="gpu:0", paddle_vl_model_dir=tmp_path),
    )
    assert "--paddle-vl-device" not in command


def test_server_does_not_probe_cuda(tmp_path, monkeypatch):
    cpu, _ = _environments(tmp_path)
    def forbidden(_python):
        raise AssertionError("CUDA probe called for server")
    monkeypatch.setattr(local_engines, "probe_paddle_cuda", forbidden)
    result = skill_toc.SkillPaths(paddle_vl_python=cpu, paddle_vl_device="gpu:0",
                                  paddle_vl_server_url="http://localhost:8118/v1").resolve_for_run()
    assert result.device == "gpu:0"


def test_script_passes_cpu_after_failed_cuda_probe(tmp_path, monkeypatch):
    cpu, _ = _environments(tmp_path)
    model = tmp_path / "model"
    model.mkdir()
    pdf = tmp_path / "one.pdf"
    with fitz.open() as doc:
        doc.new_page()
        doc.save(pdf)
    seen = []
    monkeypatch.setattr(local_engines, "probe_paddle_cuda", lambda python: False)
    monkeypatch.setattr(pdf_toc_qwen, "render_page_pngs", lambda *args, **kwargs: [{"page": 1, "path": "unused.png"}])
    def fake_run(argv, **kwargs):
        payload = json.loads(open(argv[2], encoding="utf-8").read())
        seen.append(payload["pipeline_kwargs"]["device"])
        return subprocess.CompletedProcess(argv, 0, '__PADDLE_VL_JSON__{"pages": []}', "")
    monkeypatch.setattr(pdf_toc_qwen.subprocess, "run", fake_run)
    pdf_toc_qwen.paddle_vl_parse_directory(str(pdf), [1], python_path=str(cpu),
                                           pydeps=str(cpu.parent.parent / "Lib" / "site-packages"),
                                           model_dir=str(model), device="gpu:0")
    assert seen == ["cpu"]
