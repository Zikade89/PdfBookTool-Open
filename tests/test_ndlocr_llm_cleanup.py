"""NDLOCR 文本 → 云端大模型整理（0.1.29）：只发文本、要用户同意、结果要筛。

覆盖三件事：条目筛选器（模型返回的垃圾不能进书签）、子进程环境里放密钥
（不进命令行）、同意开关的传递。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from pdf_book_tool.services.ocr import skill_toc
from pdf_book_tool.services.ocr.skill_toc import ROUTE_JAPANESE
from pdf_book_tool.tools import pdf_toc_qwen


def test_sanitize_keeps_only_usable_entries() -> None:
    cleaned = pdf_toc_qwen.sanitize_llm_toc_entries(
        [
            {"title": "第一章 序論", "page": 5, "level": 1},
            {"title": "節", "page": 7},  # 标题太短（单字碎片）
            {"title": "第二章", "page": "不是数字"},
            {"title": "第三章", "page": 0},
            {"title": "第四章", "page": 3, "level": "x"},  # level 坏值 → 退回 1
            "一整行字符串",
            None,
            {"page": 9},
        ]
    )

    assert cleaned == [
        {"title": "第一章 序論", "page": 5, "level": 1},
        {"title": "第四章", "page": 3, "level": 1},
    ]


def test_sanitize_tolerates_nothing() -> None:
    assert pdf_toc_qwen.sanitize_llm_toc_entries(None) == []
    assert pdf_toc_qwen.sanitize_llm_toc_entries([]) == []


def test_the_cleanup_flag_is_opt_in(tmp_path: Path) -> None:
    base = {
        "pdf": tmp_path / "book.pdf",
        "toc_pages": (1, 2),
        "first_page": 10,
        "dry_run_json": tmp_path / "entries.json",
        "route": ROUTE_JAPANESE,
        "paths": skill_toc.SkillPaths(script=Path("tool.py"), python=Path("python.exe")),
    }

    without = skill_toc.build_command(**base)
    assert "--ndlocr-text-llm-cleanup" not in without

    with_consent = skill_toc.build_command(
        **base, japanese_llm_cleanup=True, llm_model="qwen-flash"
    )
    assert "--ndlocr-text-llm-cleanup" in with_consent
    assert with_consent[with_consent.index("--model") + 1] == "qwen-flash"


def test_the_cloud_key_never_lands_on_the_command_line(tmp_path: Path) -> None:
    command = skill_toc.build_command(
        pdf=tmp_path / "book.pdf",
        toc_pages=(1,),
        first_page=5,
        dry_run_json=tmp_path / "entries.json",
        route=ROUTE_JAPANESE,
        paths=skill_toc.SkillPaths(script=Path("tool.py"), python=Path("python.exe")),
        japanese_llm_cleanup=True,
        llm_model="qwen-flash",
    )

    assert "sk-secret-value" not in command
    assert not any("sk-" in part for part in command)


def test_the_key_rides_in_the_child_environment(tmp_path: Path) -> None:
    environment = skill_toc._child_environment(tmp_path / "run.log", "sk-secret-value")

    assert environment["DASHSCOPE_API_KEY"] == "sk-secret-value"
    assert environment["PYTHONIOENCODING"] == "utf-8"


def test_no_key_means_no_cloud_variable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DASHSCOPE_API_KEY", "ambient-test-key")
    environment = skill_toc._child_environment(tmp_path / "run.log", None)

    assert "DASHSCOPE_API_KEY" not in environment


def test_the_failure_message_explains_a_failed_cloud_cleanup() -> None:
    message = skill_toc._failure_message(
        2, "   Cloud cleanup below threshold (1/3)."
    )

    assert "云端" in message
    assert "文本模式" in message


@pytest.mark.parametrize("level", ["3", 3.0, 3])
def test_levels_are_normalised_to_int(level: object) -> None:
    cleaned = pdf_toc_qwen.sanitize_llm_toc_entries(
        [{"title": "第二章", "page": 4, "level": level}]
    )

    assert cleaned[0]["level"] == 3
