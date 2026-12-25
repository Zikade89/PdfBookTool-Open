"""The OCR bridge: command building, JSON parsing, cancellation, failures."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

from pdf_book_tool.services.app_settings import OcrSettings
from pdf_book_tool.services.ocr import skill_toc
from pdf_book_tool.services.ocr.skill_toc import (
    ROUTE_AUTO,
    ROUTE_CLOUD,
    ROUTE_JAPANESE,
    SkillPaths,
    TocOcrCancelled,
    TocOcrError,
)

WRITER = """
import json, sys
payload = {"source": "local-paddleocr-vl", "entries": [
    {"level": 1, "title": "第一章 导论", "page": 1},
    {"level": 2, "title": "第一节 背景", "page": 4},
], "toc": [[1, "第一章 导论", 3], [2, "第一节 背景", 6]]}
open(sys.argv[sys.argv.index("--dry-run-json") + 1], "w", encoding="utf-8").write(
    json.dumps(payload, ensure_ascii=False)
)
print("recognised 2 entries")
"""

FAILER = """
import sys
print("ERROR: PADDOCR_API_TOKEN is not set")
sys.exit(3)
"""

SLEEPER = """
import time
print("starting", flush=True)
time.sleep(30)
"""


def _script(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


def test_command_carries_pages_first_page_and_output(tmp_path: Path) -> None:
    command = skill_toc.build_command(
        pdf=tmp_path / "book.pdf",
        toc_pages=(5, 4, 5),
        first_page=12,
        dry_run_json=tmp_path / "out.json",
        paths=SkillPaths(script=tmp_path / "s.py", python=Path(sys.executable)),
    )

    assert command[0] == sys.executable
    assert "--toc-pages" in command and command[command.index("--toc-pages") + 1] == "4,5"
    assert command[command.index("--first-page") + 1] == "12"
    assert command[command.index("--dry-run-json") + 1] == str(tmp_path / "out.json")
    assert "--japanese-ndlocr-first" not in command


def test_command_routes(tmp_path: Path) -> None:
    base = {
        "pdf": tmp_path / "book.pdf",
        "toc_pages": (2,),
        "first_page": 5,
        "dry_run_json": tmp_path / "out.json",
        "paths": SkillPaths(script=tmp_path / "s.py", python=Path(sys.executable)),
    }
    japanese = skill_toc.build_command(**base, route=ROUTE_JAPANESE)
    cloud = skill_toc.build_command(**base, route=ROUTE_CLOUD, cloud_token="tok-123")
    auto = skill_toc.build_command(**base, route=ROUTE_AUTO)

    assert "--japanese-ndlocr-first" in japanese
    assert "--no-local" in cloud and "--no-paddle-vl" in cloud
    assert cloud[cloud.index("--paddle-api-token") + 1] == "tok-123"
    assert "--no-local" not in auto and "--paddle-api-token" not in auto


def test_command_includes_paddle_vl_overrides(tmp_path: Path) -> None:
    # 模型目录必须"真的像个模型"才会被传给脚本（空目录会被自动检测替换掉）
    model_dir = tmp_path / "models" / "PaddleOCR-VL-1.6"
    model_dir.mkdir(parents=True)
    (model_dir / "config.json").write_text("{}", encoding="utf-8")

    command = skill_toc.build_command(
        pdf=tmp_path / "book.pdf",
        toc_pages=(2,),
        first_page=5,
        dry_run_json=tmp_path / "out.json",
        paths=SkillPaths(
            script=tmp_path / "s.py",
            python=Path(sys.executable),
            paddle_vl_python=Path(r"C:\ExampleOCR\env\python.exe"),
            paddle_vl_model_dir=model_dir,
        ),
    )

    assert command[command.index("--paddle-vl-python") + 1] == r"C:\ExampleOCR\env\python.exe"
    assert command[command.index("--paddle-vl-model-dir") + 1] == str(model_dir)
    # 默认 CPU：不传设备参数（保持旧行为，避免无谓的差异）
    assert "--paddle-vl-device" not in command


def test_command_passes_gpu_device_only_when_selected(tmp_path: Path) -> None:
    """选了 GPU 才加 --paddle-vl-device gpu:0（脚本只认 cpu/gpu:0）。"""

    model_dir = tmp_path / "models" / "PaddleOCR-VL-1.6"
    model_dir.mkdir(parents=True)
    (model_dir / "config.json").write_text("{}", encoding="utf-8")

    command = skill_toc.build_command(
        pdf=tmp_path / "book.pdf",
        toc_pages=(2,),
        first_page=5,
        dry_run_json=tmp_path / "out.json",
        paths=SkillPaths(
            script=tmp_path / "s.py",
            python=Path(sys.executable),
            paddle_vl_python=Path(r"C:\ExampleOCR\env\python.exe"),
            paddle_vl_model_dir=model_dir,
            paddle_vl_device="gpu:0",
        ),
    )

    assert command[command.index("--paddle-vl-device") + 1] == "gpu:0"


def test_command_derives_pydeps_from_the_chosen_interpreter(tmp_path: Path) -> None:
    """PYTHONPATH 必须跟着解释器走，否则 GPU 环境会被 CPU 版 paddle 抢先加载。"""

    environment = tmp_path / "paddleocr-vl-gpu"
    interpreter = environment / "Scripts" / "python.exe"
    interpreter.parent.mkdir(parents=True)
    interpreter.write_bytes(b"stub")
    site_packages = environment / "Lib" / "site-packages"
    site_packages.mkdir(parents=True)

    command = skill_toc.build_command(
        pdf=tmp_path / "book.pdf",
        toc_pages=(2,),
        first_page=5,
        dry_run_json=tmp_path / "out.json",
        paths=SkillPaths(
            script=tmp_path / "s.py",
            python=Path(sys.executable),
            paddle_vl_python=interpreter,
        ),
    )

    assert command[command.index("--paddle-vl-pydeps") + 1] == str(site_packages)


def test_command_keeps_an_explicit_pydeps_override(tmp_path: Path) -> None:
    """显式填了 pydeps 就听用户的（老配置不回退）。"""

    environment = tmp_path / "env"
    interpreter = environment / "Scripts" / "python.exe"
    interpreter.parent.mkdir(parents=True)
    interpreter.write_bytes(b"stub")
    (environment / "Lib" / "site-packages").mkdir(parents=True)
    explicit = tmp_path / "elsewhere"

    command = skill_toc.build_command(
        pdf=tmp_path / "book.pdf",
        toc_pages=(2,),
        first_page=5,
        dry_run_json=tmp_path / "out.json",
        paths=SkillPaths(
            script=tmp_path / "s.py",
            python=Path(sys.executable),
            paddle_vl_python=interpreter,
            paddle_vl_pydeps=explicit,
        ),
    )

    assert command[command.index("--paddle-vl-pydeps") + 1] == str(explicit)


def test_ocr_settings_round_trip_the_device_choice() -> None:
    """设备是持久化设置：默认 cpu，加了 GPU 也要原样存回。"""

    assert OcrSettings().paddle_vl_device == "cpu"
    assert OcrSettings().to_dict()["paddle_vl_device"] == "cpu"

    restored = OcrSettings.from_dict({"engine": "auto", "paddle_vl_device": "gpu:0"})
    assert restored.paddle_vl_device == "gpu:0"
    assert restored.to_dict()["paddle_vl_device"] == "gpu:0"


@pytest.mark.parametrize("broken", ["cuda", "GPU:0", "", 7, None, ["gpu:0"]])
def test_ocr_settings_reject_unknown_devices(broken: object) -> None:
    """坏值不猜：一律退回 cpu（否则会在脚本里炸 argparse）。"""

    restored = OcrSettings.from_dict({"engine": "auto", "paddle_vl_device": broken})
    assert restored.paddle_vl_device == "cpu"


def test_command_switches_to_the_local_inference_service(tmp_path: Path) -> None:
    """填了服务地址就走 vllm-server：不再传本地模型目录。"""

    model_dir = tmp_path / "models" / "PaddleOCR-VL-1.6"
    model_dir.mkdir(parents=True)
    (model_dir / "config.json").write_text("{}", encoding="utf-8")

    command = skill_toc.build_command(
        pdf=tmp_path / "book.pdf",
        toc_pages=(8,),
        first_page=18,
        dry_run_json=tmp_path / "out.json",
        paths=SkillPaths(
            script=tmp_path / "s.py",
            python=Path(sys.executable),
            paddle_vl_python=Path(r"C:\ExampleOCR\env\python.exe"),
            paddle_vl_model_dir=model_dir,
            paddle_vl_server_url="http://127.0.0.1:8118/v1",
        ),
    )

    assert command[command.index("--paddle-vl-backend") + 1] == "vllm-server"
    assert command[command.index("--paddle-vl-server-url") + 1] == "http://127.0.0.1:8118/v1"
    assert "--paddle-vl-model-dir" not in command


def test_ocr_settings_round_trip_the_service_url() -> None:
    """服务地址持久化；不是 http(s) 的坏值一律丢弃（宁可回退本地模型）。"""

    assert OcrSettings().paddle_vl_server_url is None
    assert "paddle_vl_server_url" not in OcrSettings().to_dict()

    stored = OcrSettings.from_dict(
        {"engine": "auto", "paddle_vl_server_url": " http://127.0.0.1:8118/v1 "}
    )
    assert stored.paddle_vl_server_url == "http://127.0.0.1:8118/v1"
    assert stored.to_dict()["paddle_vl_server_url"] == "http://127.0.0.1:8118/v1"

    for broken in ("127.0.0.1:8118", "ftp://x/v1", "", 7, None, ["http://x"]):
        assert (
            OcrSettings.from_dict({"paddle_vl_server_url": broken}).paddle_vl_server_url
            is None
        ), broken


def test_ocr_settings_round_trip_the_auto_start_flags() -> None:
    """"识别前自动启动 / 结束后自动关闭"默认开启，关掉后要存得住。"""

    default = OcrSettings()
    assert default.auto_start_local_service is True
    assert default.stop_local_service_after_use is True
    assert default.local_service_start_script is None

    stored = OcrSettings.from_dict(
        {
            "engine": "auto",
            "auto_start_local_service": False,
            "stop_local_service_after_use": False,
            "local_service_start_script": "  /mnt/c/custom/run-server.sh  ",
        }
    )
    assert stored.auto_start_local_service is False
    assert stored.stop_local_service_after_use is False
    assert stored.local_service_start_script == "/mnt/c/custom/run-server.sh"

    payload = stored.to_dict()
    assert payload["auto_start_local_service"] is False
    assert payload["stop_local_service_after_use"] is False
    assert payload["local_service_start_script"] == "/mnt/c/custom/run-server.sh"


@pytest.mark.parametrize("broken", ["yes", 1, 0, None, [], "true"])
def test_ocr_settings_ignore_non_boolean_flags(broken: object) -> None:
    """坏值不猜：布尔字段只认真正的布尔，其它一律回默认（开启）。"""

    restored = OcrSettings.from_dict({"auto_start_local_service": broken})
    assert restored.auto_start_local_service is True


def test_command_refuses_empty_pages_or_bad_first_page(tmp_path: Path) -> None:
    with pytest.raises(TocOcrError, match="至少一个目录页"):
        skill_toc.build_command(
            pdf=tmp_path / "b.pdf", toc_pages=(), first_page=1, dry_run_json=tmp_path / "o.json"
        )
    with pytest.raises(TocOcrError, match="必须 ≥ 1"):
        skill_toc.build_command(
            pdf=tmp_path / "b.pdf", toc_pages=(2,), first_page=0, dry_run_json=tmp_path / "o.json"
        )


def test_parse_dry_run_accepts_both_entry_shapes() -> None:
    from_lists = skill_toc.parse_dry_run(
        {"source": "s", "toc": [[1, "第一章", 7], [2, "第一节", 9]]}, route=ROUTE_AUTO
    )
    from_dicts = skill_toc.parse_dry_run(
        {"source": "s", "entries": [{"level": 1, "title": "第一章", "page": 7}]}, route=ROUTE_AUTO
    )

    assert [(c.title, c.level, c.page) for c in from_lists.candidates] == [("第一章", 1, 7), ("第一节", 2, 9)]
    assert [c.page for c in from_dicts.candidates] == [7]
    assert from_lists.source == "s"


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"toc": []},
        {"toc": [[1, "", 3]]},
        {"entries": "not a list"},
    ],
)
def test_parse_dry_run_rejects_unusable_payloads(payload: object) -> None:
    with pytest.raises(TocOcrError):
        skill_toc.parse_dry_run(payload, route=ROUTE_AUTO)


def test_recognise_runs_the_script_and_reads_its_json(tmp_path: Path) -> None:
    script = _script(tmp_path, "ok.py", WRITER)

    extraction = skill_toc.recognise(
        pdf=tmp_path / "book.pdf",
        toc_pages=(2,),
        first_page=3,
        dry_run_json=tmp_path / "entries.json",
        paths=SkillPaths(script=script, python=Path(sys.executable)),
    )

    assert [candidate.page for candidate in extraction.candidates] == [3, 6]
    assert extraction.source == "local-paddleocr-vl"
    assert "recognised 2 entries" in extraction.output_tail


def test_recognise_reports_a_failure_with_its_output(tmp_path: Path) -> None:
    script = _script(tmp_path, "bad.py", FAILER)

    with pytest.raises(TocOcrError) as error:
        skill_toc.recognise(
            pdf=tmp_path / "book.pdf",
            toc_pages=(2,),
            first_page=3,
            dry_run_json=tmp_path / "entries.json",
            paths=SkillPaths(script=script, python=Path(sys.executable)),
        )

    assert "退出码 3" in str(error.value)
    assert "PADDOCR_API_TOKEN" in str(error.value)
    assert "云端" in str(error.value), "失败信息里应给出可操作的提示"


def test_recognise_can_be_cancelled(tmp_path: Path) -> None:
    script = _script(tmp_path, "slow.py", SLEEPER)
    cancel = threading.Event()
    lines: list[str] = []

    def progress(line: str) -> None:
        lines.append(line)
        cancel.set()  # cancel as soon as the first output line arrives

    started = time.monotonic()
    with pytest.raises(TocOcrCancelled):
        skill_toc.recognise(
            pdf=tmp_path / "book.pdf",
            toc_pages=(2,),
            first_page=3,
            dry_run_json=tmp_path / "entries.json",
            paths=SkillPaths(script=script, python=Path(sys.executable)),
            cancel=cancel,
            progress=progress,
        )

    assert time.monotonic() - started < 20, "取消不应等满超时"
    assert any("starting" in line for line in lines)
