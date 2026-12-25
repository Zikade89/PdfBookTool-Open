"""云端「正在调用…」这块的回归测试：进度条文字必须收得回来、超时不能干等。

用户在真机上看到的症状：竖排/古籍（云端逐页读图）跑完之后，进度条满格却仍写着
「正在调用…」——因为 Qt 的 QProgressBar.setFormat() 设了自定义文字后，改成确定范围
（0–100）也照样把那段文字画出来，看着就像卡死。这条测试盯死它。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import fitz
import httpx
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from pdf_book_tool.domain.provider_settings import ProviderSettings  # noqa: E402
from pdf_book_tool.domain.toc import TocCandidate  # noqa: E402
from pdf_book_tool.services.ocr import vertical_toc  # noqa: E402
from pdf_book_tool.services.ocr.skill_toc import TocOcrError  # noqa: E402
from pdf_book_tool.ui import toc_workbench_dialog as workbench_ui  # noqa: E402
from pdf_book_tool.ui.toc_workbench_dialog import ROUTE_VERTICAL, TocWorkbenchDialog  # noqa: E402

CHINESE_TOC_TEXT = (
    "目录\n"
    "第一章 秦漢之際\n"
    "第二章 兩漢經學\n"
    "第三章 南北朝隋唐\n"
    "第四章 宋明理學\n"
)


class _StubWorkflow:
    """Minimal workflow double: only the two directories the workbench asks for."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def ocr_work_directory(self, job_id: str) -> Path:
        folder = self.root / "candidates" / job_id / "ocr-work"
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def ocr_text_directory(self, job_id: str) -> Path:
        folder = self.root / "candidates" / job_id / "ocr-text"
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def write_reviewed_toc(self, job_id, candidates) -> None:  # noqa: ANN001
        return None


def _chinese_book(path: Path, pages: int = 4) -> Path:
    """A small book whose TOC page carries real Chinese text."""

    with fitz.open() as document:
        toc = document.new_page()
        toc.insert_textbox(
            fitz.Rect(60, 60, 500, 500), CHINESE_TOC_TEXT, fontsize=11, fontname="china-s"
        )
        for _ in range(pages - 1):
            document.new_page()
        document.save(path)
    return path


@pytest.fixture(autouse=True)
def _no_real_modal_boxes(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("information", "warning", "critical", "question"):
        monkeypatch.setattr(
            f"pdf_book_tool.ui.toc_workbench_dialog.QMessageBox.{name}",
            lambda *_a, **_k: QMessageBox.StandardButton.No,
        )


@pytest.fixture(scope="module")
def application() -> QApplication:
    return QApplication.instance() or QApplication([])


def test_finishing_a_cloud_run_clears_the_calling_text(
    application, tmp_path: Path
) -> None:
    book = _chinese_book(tmp_path / "book.pdf")
    dialog = TocWorkbenchDialog("job-text", book, _StubWorkflow(tmp_path / "jobs"), parent=None)

    dialog._begin_progress(ROUTE_VERTICAL, 2)
    assert dialog.progress_bar.format() == "正在调用…"
    assert dialog._busy_since is not None

    dialog._recognition_done((
        (TocCandidate("一 甲", 1, 11, 0.9, "vertical-cloud:qwen3-vl-plus"),),
        "vertical-cloud:qwen3-vl-plus",
        "识别出 1 条",
    ))

    assert dialog.progress_bar.format() == "%p%", "完成后不能还写着「正在调用…」"
    assert dialog.progress_bar.value() == 100
    assert dialog._busy_since is None
    assert "正在调用" not in dialog.progress_bar.text()
    assert "识别完成" in dialog.engine_status_label.text()
    dialog.close()


def test_failed_cloud_run_also_clears_the_calling_text(
    application, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    book = _chinese_book(tmp_path / "book.pdf")
    dialog = TocWorkbenchDialog("job-text2", book, _StubWorkflow(tmp_path / "jobs"), parent=None)
    monkeypatch.setattr(workbench_ui.QMessageBox, "warning", lambda *a, **k: None)

    dialog._begin_progress(ROUTE_VERTICAL, 2)
    dialog._recognition_failed("超时")

    assert dialog.progress_bar.format() == "%p%"
    assert dialog._busy_since is None
    assert not dialog.progress_bar.isVisible()
    dialog.close()


def test_cloud_call_shows_how_long_it_has_been_running(
    application, tmp_path: Path
) -> None:
    """一次云端调用可能一两分钟，状态栏得有「已用 N 秒」，否则看着像卡死。"""

    book = _chinese_book(tmp_path / "book.pdf")
    dialog = TocWorkbenchDialog("job-text3", book, _StubWorkflow(tmp_path / "jobs"), parent=None)

    dialog._begin_progress(ROUTE_VERTICAL, 2)
    dialog._record_progress("qwen3-vl-plus 正在读目录第 1/1 批（PDF 第 11–12 页）…")
    dialog._busy_since = time.monotonic() - 42  # 假装已经跑了 42 秒
    dialog._flush_progress()

    assert "正在读目录第 1/1 批" in dialog.status_label.text()
    assert "已用 42 秒" in dialog.status_label.text()

    # 点「取消」时不能被下一跳刷回原句
    dialog._request_cancel()
    dialog._flush_progress()
    assert "正在取消" in dialog.status_label.text()

    dialog._finish_progress(failed=True)
    assert dialog._busy_since is None and dialog._busy_base == ""
    dialog.close()


def test_ai_audit_busy_state_is_cleared_by_finish(
    application, tmp_path: Path
) -> None:
    book = _chinese_book(tmp_path / "book.pdf")
    dialog = TocWorkbenchDialog("job-text4", book, _StubWorkflow(tmp_path / "jobs"), parent=None)

    dialog._busy("正在用 qwen-flash 校对 3 条目录…")
    assert dialog.progress_bar.format() == "正在调用…"
    dialog._finish_progress()

    assert dialog.progress_bar.format() == "%p%"
    assert dialog.progress_bar.value() == 100
    assert dialog._busy_since is None
    dialog.close()


# ----------------------------------------------------------------- 超时行为


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), trust_env=False)


def _settings(url: str = "https://example.test/v1") -> ProviderSettings:
    return ProviderSettings(url, "qwen3-vl-plus", "ref-vision")


def test_read_timeout_is_not_retried_and_says_what_to_do(tmp_path: Path) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(TocOcrError) as excinfo:
        vertical_toc.recognise_vertical_toc(
            pdf=_chinese_book(tmp_path / "book.pdf"),
            toc_pages=(1,),
            first_page=2,
            settings=_settings("https://example.test/v1"),
            api_key="k",
            client=_client(handler),
        )

    assert len(calls) == 1, "超时不该重试（会让人多等一倍，看着像卡死）"
    message = str(excinfo.value)
    assert "超时" in message and "网络/代理" in message
    assert "120" in message  # 云端默认超时秒数写进错误里


def test_connect_error_is_retried_once_then_raised(tmp_path: Path) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ConnectError("no route", request=request)

    with pytest.raises(TocOcrError, match="连不上视觉 API"):
        vertical_toc.recognise_vertical_toc(
            pdf=_chinese_book(tmp_path / "book.pdf"),
            toc_pages=(1,),
            first_page=2,
            settings=_settings("https://example.test/v1"),
            api_key="k",
            client=_client(handler),
        )

    assert len(calls) == 2, "连不上这种便宜错误可以再试一次"


def test_server_error_is_retried_and_then_reported(tmp_path: Path) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503, text="busy")

    with pytest.raises(TocOcrError, match="HTTP 503"):
        vertical_toc.recognise_vertical_toc(
            pdf=_chinese_book(tmp_path / "book.pdf"),
            toc_pages=(1,),
            first_page=2,
            settings=_settings("https://example.test/v1"),
            api_key="k",
            client=_client(handler),
        )

    assert len(calls) == 2


def test_cloud_timeout_is_shorter_than_local_one() -> None:
    assert vertical_toc.REQUEST_TIMEOUT == 120.0
    assert vertical_toc.LOCAL_REQUEST_TIMEOUT > vertical_toc.REQUEST_TIMEOUT


def test_local_endpoint_gets_the_longer_timeout(tmp_path: Path) -> None:
    seen: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(float(request.extensions.get("timeout", {}).get("read", 0)))
        reply = json.dumps({"entries": [{"title": "一 甲", "level": 1, "page": 11, "confidence": 0.9}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": reply}}]})

    vertical_toc.recognise_vertical_toc(
        pdf=_chinese_book(tmp_path / "book.pdf"),
        toc_pages=(1,),
        first_page=2,
        settings=_settings("http://127.0.0.1:8118/v1"),
        api_key="",
        client=_client(handler),
    )

    assert seen and seen[0] == vertical_toc.LOCAL_REQUEST_TIMEOUT
