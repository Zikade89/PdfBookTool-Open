"""NDLOCR 助手脚本的定位。

0.1.25 修的是：旧默认路径写成 ``...\\skills\\productivity\\ndlocr-pdf-ocr\\...``，而技能
仓库是**平的**（一层一个技能目录），所以日文/竖排路线一定 "helper not found" 然后悄悄
掉到云端。现在优先用随程序发布的那一份（同目录）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from pdf_book_tool.services import bundled
from pdf_book_tool.tools import pdf_toc_qwen


def test_the_app_ships_its_own_helper() -> None:
    """自包含：助手脚本必须随程序发布，不能依赖用户的技能目录。"""

    assert bundled.bundled_script("ocr_pdf_with_ndlocr.py") is not None


def test_the_default_helper_path_is_bundled() -> None:
    """回归：默认路径不能带 ``productivity/`` 那一层（技能仓库是平的）。"""

    default = pdf_toc_qwen.DEFAULT_NDLOCR_HELPER
    assert "productivity" not in default
    assert Path(default).name == "ocr_pdf_with_ndlocr.py"
    assert pdf_toc_qwen.LEGACY_NDLOCR_HELPERS == ()


def test_the_copy_next_to_the_script_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pdf_toc_qwen, "__file__", str(tmp_path / "pdf_toc_qwen.py"), raising=False)
    sibling = tmp_path / "ocr_pdf_with_ndlocr.py"
    sibling.write_text("# helper", encoding="utf-8")

    assert pdf_toc_qwen.resolve_ndlocr_helper() == str(sibling)


def test_an_explicit_path_wins_but_a_broken_one_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pdf_toc_qwen, "__file__", str(tmp_path / "pdf_toc_qwen.py"), raising=False)
    sibling = tmp_path / "ocr_pdf_with_ndlocr.py"
    sibling.write_text("", encoding="utf-8")
    explicit = tmp_path / "custom_helper.py"
    explicit.write_text("", encoding="utf-8")

    assert pdf_toc_qwen.resolve_ndlocr_helper(str(explicit)) == str(explicit)
    # 指错的路径不能把后面的兜底挡住
    assert pdf_toc_qwen.resolve_ndlocr_helper(str(tmp_path / "missing.py")) == str(sibling)


def test_it_falls_back_to_the_skill_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pdf_toc_qwen, "__file__", str(tmp_path / "pdf_toc_qwen.py"), raising=False)
    skill_helper = Path(pdf_toc_qwen.DEFAULT_NDLOCR_HELPER)
    if not skill_helper.is_file():
        pytest.skip("技能目录里没有 NDLOCR 助手")

    assert pdf_toc_qwen.resolve_ndlocr_helper() == str(skill_helper)


def test_nothing_found_returns_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pdf_toc_qwen, "__file__", str(tmp_path / "pdf_toc_qwen.py"), raising=False)
    monkeypatch.setattr(pdf_toc_qwen, "DEFAULT_NDLOCR_HELPER", str(tmp_path / "nope.py"))
    monkeypatch.setattr(pdf_toc_qwen, "LEGACY_NDLOCR_HELPERS", (str(tmp_path / "old.py"),))

    assert pdf_toc_qwen.resolve_ndlocr_helper() is None
