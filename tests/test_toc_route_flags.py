"""路线参数：云端不能被"本机路线"偷偷调用（0.1.27）。

实测：`--japanese-ndlocr-first` 在 NDLOCR 切不出条目时会回落到云端 PaddleOCR API，
而脚本能从 `~/.secrets/paddleocr.env` 读到 Token 就直接上传页面图片 —— 软件对云端
调用一向要求先弹窗确认，所以日文路线必须显式带 `--no-paddle-api`。
"""

from __future__ import annotations

from pathlib import Path
import sys
import subprocess

import pytest

from pdf_book_tool.services.ocr import skill_toc
from pdf_book_tool.services.ocr.local_engines import LocalOcrCheck
from pdf_book_tool.services.ocr.skill_toc import ROUTE_AUTO, ROUTE_CLOUD, ROUTE_JAPANESE
from pdf_book_tool.tools import pdf_toc_qwen


def _command(route: str, tmp_path: Path) -> tuple[str, ...]:
    return skill_toc.build_command(
        pdf=tmp_path / "book.pdf",
        toc_pages=(1, 2),
        first_page=10,
        dry_run_json=tmp_path / "entries.json",
        route=route,
        paths=skill_toc.SkillPaths(script=Path("tool.py"), python=Path("python.exe")),
    )


def test_the_japanese_route_never_falls_back_to_the_cloud(tmp_path: Path) -> None:
    command = _command(ROUTE_JAPANESE, tmp_path)

    assert "--japanese-ndlocr-first" in command
    assert "--no-paddle-api" in command, "本机日文路线不能悄悄上传页面"


def test_the_cloud_route_still_allows_the_cloud(tmp_path: Path) -> None:
    command = _command(ROUTE_CLOUD, tmp_path)

    assert "--no-paddle-api" not in command
    assert "--no-local" in command and "--no-paddle-vl" in command


def test_the_auto_route_keeps_the_cloud_fallback(tmp_path: Path) -> None:
    """自动路线本来就允许云端（识别前会弹窗确认），保持原样。"""

    assert "--no-paddle-api" not in _command(ROUTE_AUTO, tmp_path)


def test_the_script_really_knows_that_flag() -> None:
    """软件加的开关必须真的存在，否则脚本会直接报参数错误退出。"""

    import inspect

    source = inspect.getsource(pdf_toc_qwen.main)
    assert '"--no-paddle-api"' in source
    assert '"--japanese-ndlocr-first"' in source


def test_ndlocr_script_default_is_portable() -> None:
    assert Path(pdf_toc_qwen.DEFAULT_NDLOCR_PYTHON).is_file()


def test_japanese_route_passes_the_discovered_ndlocr_python(tmp_path: Path, monkeypatch) -> None:
    moved_python = tmp_path / "ndlocr-lite" / ".venv" / "bin" / "python"
    monkeypatch.setattr(
        skill_toc.local_engines,
        "check_local_ocr",
        lambda **_kwargs: LocalOcrCheck(ndlocr_python=moved_python),
    )

    command = _command(ROUTE_JAPANESE, tmp_path)

    assert command[command.index("--ndlocr-python") + 1] == str(moved_python)


def test_ndlocr_helper_uses_the_same_discovered_install(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "ndlocr-lite"
    python = home / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("python", encoding="utf-8")
    source = home / "ndlkotenocr-lite-src" / "src" / "ocr.py"
    source.parent.mkdir(parents=True)
    source.write_text("# ocr", encoding="utf-8")
    helper = tmp_path / "ocr_pdf_with_ndlocr.py"
    helper.write_text("# helper", encoding="utf-8")
    pdf = tmp_path / "book.pdf"
    pdf.write_bytes(b"%PDF")
    output = tmp_path / "text"
    output.mkdir()
    (output / "book_ndlocr.txt").write_text("recognized", encoding="utf-8")
    seen = {}

    def fake_run(_command, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess([], 0, stdout="", stderr="")

    monkeypatch.setattr(pdf_toc_qwen.subprocess, "run", fake_run)
    text, _ = pdf_toc_qwen.run_ndlocr_toc_aid(
        str(pdf), [1], output_dir=str(output), python_path=str(python), helper_path=str(helper)
    )

    assert text == "recognized"
    assert seen["env"]["NDLOCR_LITE_HOME"] == str(home)


@pytest.mark.parametrize("route", [ROUTE_JAPANESE, ROUTE_CLOUD, ROUTE_AUTO])
def test_every_route_still_asks_for_a_dry_run_json(route: str, tmp_path: Path) -> None:
    command = _command(route, tmp_path)

    assert "--dry-run-json" in command
    assert str(tmp_path / "entries.json") in command
