"""竖排/古籍云端路线 + 本机 PaddleOCR-VL 单列路线（0.1.40）。

真实依据（2026-10-11，示例竖排目录三本竖排书）：
- 图像 + 竖排提示词 + qwen3-vl-plus → 条目与页码都对得上（18/10/36 条）；
- 同一提示词给纯文本模型 qwen-flash → 0 条或凭空编造的英文目录；
- 文本层文字交给文本模型 → 条目页码全是 null（竖排影印本的文本层是按字定位的）。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import fitz
import httpx
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from pdf_book_tool.domain.toc import TocCandidate  # noqa: E402
from pdf_book_tool.services.app_settings import OcrSettings  # noqa: E402
from pdf_book_tool.services.ocr import skill_toc, vertical_toc  # noqa: E402
from pdf_book_tool.services.ocr.openai_compatible import RequestManifest  # noqa: E402
from pdf_book_tool.services.ocr.providers import OcrProviderResult, ProviderSource  # noqa: E402
from pdf_book_tool.services.ocr.skill_toc import (  # noqa: E402
    ROUTE_LOCAL_VL,
    ROUTE_VERTICAL,
    TocOcrCancelled,
    TocOcrError,
)
from pdf_book_tool.ui import settings_dialog as settings_ui  # noqa: E402
from pdf_book_tool.ui import toc_workbench_dialog as workbench_ui  # noqa: E402
from pdf_book_tool.ui.settings_dialog import SettingsDialog  # noqa: E402
from pdf_book_tool.ui.toc_workbench_dialog import TocWorkbenchDialog  # noqa: E402

CHINESE_TOC_TEXT = "目　录\n第一章　导论 ………… 1\n第一节　问题的提出 ………… 3\n"


class _StubSecrets:
    """In-memory stand-in for the DPAPI store."""

    def __init__(self, secret: str = "test-key") -> None:
        self.secret = secret

    def save(self, secret: str) -> str:  # pragma: no cover - not used here
        self.secret = secret
        return "ref-vision"

    def load(self, reference: str | None) -> str | None:
        return self.secret if reference else None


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

    def write_reviewed_toc(self, job_id: str, candidates: Any) -> None:
        return None


@pytest.fixture(autouse=True)
def _no_real_modal_boxes(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("information", "warning", "critical", "question"):
        for module in ("pdf_book_tool.ui.toc_workbench_dialog", "pdf_book_tool.ui.settings_dialog"):
            monkeypatch.setattr(f"{module}.QMessageBox.{name}", lambda *_a, **_k: QMessageBox.StandardButton.No)


@pytest.fixture(scope="module")
def application() -> QApplication:
    return QApplication.instance() or QApplication([])


def _chinese_book(path: Path, pages: int = 4) -> Path:
    """A small book whose TOC page carries real Chinese text."""

    with fitz.open() as document:
        toc = document.new_page()
        toc.insert_textbox(fitz.Rect(60, 60, 500, 500), CHINESE_TOC_TEXT, fontsize=11, fontname="china-s")
        for _ in range(pages - 1):
            document.new_page()
        document.save(path)
    return path


def _blank_book(path: Path) -> Path:
    with fitz.open() as document:
        for _ in range(3):
            document.new_page()
        document.save(path)
    return path


# --------------------------------------------------------------- 路线本身


def test_local_vl_route_skips_text_layer_and_cloud(tmp_path: Path) -> None:
    command = skill_toc.build_command(
        pdf=tmp_path / "book.pdf",
        toc_pages=[2, 3],
        first_page=1,
        dry_run_json=tmp_path / "out.json",
        route=ROUTE_LOCAL_VL,
    )

    assert "--no-local" in command
    assert "--no-paddle-api" in command
    assert "--no-paddle-vl" not in command
    assert ROUTE_LOCAL_VL in skill_toc.ROUTE_LABEL


def test_new_routes_are_offered_by_workbench_and_settings(application: QApplication) -> None:
    assert ROUTE_LOCAL_VL in workbench_ui.ENGINE_ORDER
    assert ROUTE_VERTICAL in workbench_ui.ENGINE_ORDER
    assert ROUTE_VERTICAL in workbench_ui.REMOTE_ENGINES
    assert "竖排" in workbench_ui.ENGINE_LABEL[ROUTE_VERTICAL]
    assert ROUTE_LOCAL_VL in settings_ui.ENGINE_ORDER
    assert ROUTE_VERTICAL in settings_ui.ENGINE_ORDER


def test_baimiao_hint_is_gone_from_the_bundled_script() -> None:
    script = (
        Path(vertical_toc.__file__).resolve().parents[2] / "tools" / "pdf_toc_qwen.py"
    ).read_text(encoding="utf-8")

    assert "白描" not in script and "Baimiao" not in script


# --------------------------------------------------------- 解析与条目映射


def test_parse_entries_reply_tolerates_fences_and_chatter() -> None:
    reply = '好的，结果如下：\n```json\n{"entries":[{"title":"一甲","level":1,"page":12}, "x"]}\n```\n以上。'

    rows = vertical_toc.parse_entries_reply(reply)

    assert len(rows) == 1 and rows[0]["title"] == "一甲"
    assert vertical_toc.parse_entries_reply("没有 JSON") == ()
    assert vertical_toc.parse_entries_reply('{"entries": "不是数组"}') == ()


def test_candidate_from_row_maps_printed_page_and_keeps_pending() -> None:
    mapped = vertical_toc.candidate_from_row(
        {"title": "　一 略論孔學大體 …·", "level": 1, "page": "12", "confidence": 0.9},
        source="vertical-cloud:m",
        first_page=5,
        page_count=200,
    )
    pending = vertical_toc.candidate_from_row(
        {"title": "二", "level": 9, "page": None, "confidence": 3},
        source="vertical-cloud:m",
        first_page=5,
        page_count=200,
    )

    assert mapped is not None and mapped.page == 16 and mapped.title == "一 略論孔學大體"
    assert mapped.confidence == pytest.approx(0.9)
    assert pending is not None and pending.page is None and pending.page_pending
    assert pending.level == vertical_toc.MAXIMUM_LEVEL and pending.confidence is None
    assert vertical_toc.candidate_from_row(
        {"title": "  ", "page": 3}, source="s", first_page=1, page_count=9
    ) is None


# --------------------------------------------------- 云端调用的行为（打桩）


def _provider_settings() -> Any:
    from pdf_book_tool.domain.provider_settings import ProviderSettings

    return ProviderSettings(
        api_base_url="https://example.test/v1",
        model="qwen3-vl-plus",
        secret_reference="ref-vision",
    )


def _client(handler) -> httpx.Client:  # noqa: ANN001 - test helper
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_recognise_vertical_toc_reads_pages_in_one_batched_request(tmp_path: Path) -> None:
    book = _chinese_book(tmp_path / "book.pdf")
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        entries = [
            {"title": "一略論孔學大體", "level": 1, "page": 115, "confidence": 0.93},
            {"title": "二朱子讀書法", "level": 1, "page": "131", "confidence": 0.9},
        ]
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps({"entries": entries}, ensure_ascii=False)}}]},
        )

    result = vertical_toc.recognise_vertical_toc(
        pdf=book,
        toc_pages=[1, 2],
        first_page=13,
        settings=_provider_settings(),
        api_key="k",
        model="qwen3-vl-plus",
        page_count=4,
        client=_client(handler),
    )

    assert [row.title for row in result.candidates] == ["一略論孔學大體", "二朱子讀書法"]
    assert [row.page for row in result.candidates] == [127, 143]  # printed + 正文首页 - 1
    assert result.source == "vertical-cloud:qwen3-vl-plus"
    # 两页目录必须一次请求带过去（拆成两页两请求时实测会把 115 读成 15）
    assert len(seen) == 1, "两页目录应该只发一次请求"
    assert len(result.per_page) == 1 and result.per_page[0].entries == 2
    assert result.per_page[0].pages == (1, 2)
    assert "朱子讀書法" in result.raw_text
    content = seen[0]["messages"][0]["content"]
    assert content[0]["text"] == vertical_toc.VERTICAL_PROMPT
    images = [item for item in content if item["type"] == "image_url"]
    assert len(images) == 2
    assert images[0]["image_url"]["url"].startswith("data:image/png;base64,")
    assert "竖排" in vertical_toc.VERTICAL_PROMPT
    # 提示词的两条保险：页码不许猜、不许用模型自己对这本书的先验知识补写
    assert "猜测" in vertical_toc.VERTICAL_PROMPT and "null" in vertical_toc.VERTICAL_PROMPT
    assert "不要凭借你对这本书已知的内容" in vertical_toc.VERTICAL_PROMPT
    # 古籍「栏顶只印百位数」的读法要写进提示词（否则 115 会被读成 15）
    assert "百位" in vertical_toc.VERTICAL_PROMPT


def test_correct_entries_uses_detailed_previous_result_prompt_and_applies_drop(
    tmp_path: Path,
) -> None:
    # 用户症状：明显错字、错页码和正文行混进目录后，必须能带图重读并删除错误行。
    book = _chinese_book(tmp_path / "book.pdf")
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        reply = {
            "entries": [
                {"title": "改正标题", "level": 1, "page": 3, "confidence": 0.95},
                {"title": "正文误识别", "level": 1, "page": 4, "drop": True},
                {"title": "新增条目", "level": 2, "page": 5, "confidence": 0.8},
            ]
        }
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(reply, ensure_ascii=False)}}]})

    result = vertical_toc.correct_entries(
        pdf=book,
        entries=(TocCandidate("旧标题", 1, 3, 0.2, "old"),),
        settings=_provider_settings(),
        api_key="k",
        model="qwen3-vl-plus",
        page_count=4,
        first_page=1,
        client=_client(handler),
    )

    assert [row.title for row in result] == ["改正标题", "新增条目"]
    assert [row.page for row in result] == [3, 5]
    assert all(row.source == "vertical-corrected:qwen3-vl-plus" for row in result)
    prompt = seen[0]["messages"][0]["content"][0]["text"]
    assert "上一次的结果" in prompt
    assert "照抄原文汉字" in prompt and "绝不许猜" in prompt
    assert "drop" in prompt and "补上" in prompt


def test_correct_entries_deduplicates_same_entry_returned_by_two_pages(
    tmp_path: Path,
) -> None:
    # 用户症状：模型把邻页带出的同一行重复返回，表格里出现重复目录条目。
    book = _chinese_book(tmp_path / "book.pdf")

    def handler(request: httpx.Request) -> httpx.Response:
        reply = {"entries": [
            {"title": "前页条目", "level": 1, "page": 2},
            {"title": "邻页带出", "level": 2, "page": 3},
        ]}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(reply, ensure_ascii=False)}}]})

    result = vertical_toc.correct_entries(
        pdf=book,
        entries=(TocCandidate("旧一", 1, 2, None, "old"), TocCandidate("旧二", 1, 3, None, "old")),
        settings=_provider_settings(), api_key="k", page_count=4, first_page=1,
        client=_client(handler),
    )

    assert [(row.title, row.level, row.page) for row in result] == [
        ("前页条目", 1, 2), ("邻页带出", 2, 3)
    ]


def test_recognise_vertical_toc_sorts_all_batches_by_pdf_page_stably(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 用户症状：模型分批返回第一章、第四章、第三章、第二章，结果却按批次顺序拼接。
    monkeypatch.setattr(vertical_toc, "VERTICAL_BATCH_PAGES", 1)
    book = _chinese_book(tmp_path / "book.pdf")
    replies = iter([
        '{"entries":[{"title":"同页先","page":2},{"title":"后页","page":4}]}',
        '{"entries":[{"title":"同页后","page":2},{"title":"前页","page":1}]}',
    ])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": next(replies)}}]})

    result = vertical_toc.recognise_vertical_toc(
        pdf=book, toc_pages=[1, 2], first_page=1, settings=_provider_settings(),
        api_key="k", page_count=4, client=_client(handler)
    )
    assert [row.title for row in result.candidates] == ["前页", "同页先", "同页后", "后页"]


def test_recognise_vertical_toc_keeps_good_pages_when_one_batch_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(vertical_toc, "VERTICAL_BATCH_PAGES", 1)
    book = _chinese_book(tmp_path / "book.pdf")
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] <= 2:
            return httpx.Response(500, text="boom")
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"entries":[{"title":"第一章","page":2}]}'}}]})

    result = vertical_toc.recognise_vertical_toc(
        pdf=book,
        toc_pages=[1, 2],
        first_page=1,
        settings=_provider_settings(),
        api_key="k",
        page_count=4,
        client=_client(handler),
    )

    assert [row.title for row in result.candidates] == ["第一章"]
    assert result.per_page[0].error and result.per_page[1].entries == 1


def test_recognise_vertical_toc_reports_when_everything_fails(tmp_path: Path) -> None:
    book = _chinese_book(tmp_path / "book.pdf")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": {"message": "Model not exist."}})

    with pytest.raises(TocOcrError, match="竖排/古籍识别没有拿到条目"):
        vertical_toc.recognise_vertical_toc(
            pdf=book,
            toc_pages=[1],
            first_page=1,
            settings=_provider_settings(),
            api_key="k",
            model="qwen-vl-max",
            page_count=4,
            client=_client(handler),
        )


def test_model_404_and_401_messages_name_the_model() -> None:
    assert "qwen-vl-max" in vertical_toc._http_message(404, "{}", "qwen-vl-max")
    assert "qwen3-vl-plus" in vertical_toc._http_message(404, "{}", "qwen-vl-max")
    assert "密钥" in vertical_toc._http_message(401, "{}", "qwen3-vl-plus")


def test_recognise_vertical_toc_honours_cancel_and_missing_key(tmp_path: Path) -> None:
    book = _chinese_book(tmp_path / "book.pdf")
    cancel = threading.Event()
    cancel.set()

    with pytest.raises(TocOcrCancelled):
        vertical_toc.recognise_vertical_toc(
            pdf=book,
            toc_pages=[1],
            first_page=1,
            settings=_provider_settings(),
            api_key="k",
            cancel=cancel,
            client=_client(lambda request: httpx.Response(200, json={})),
        )
    with pytest.raises(TocOcrError, match="密钥"):
        vertical_toc.recognise_vertical_toc(
            pdf=book,
            toc_pages=[1],
            first_page=1,
            settings=_provider_settings(),
            api_key="",
        )


# ------------------------------------------------------------- 工作台接线


def test_workbench_vertical_route_returns_candidates_and_retains_text(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    book = _chinese_book(tmp_path / "book.pdf")
    workflow = _StubWorkflow(tmp_path / "jobs")
    settings = type("S", (), {})()
    settings.ocr = OcrSettings(
        engine=ROUTE_VERTICAL,
        vision_api_base_url="https://example.test/v1",
        vision_model="qwen-flash",
        vision_secret_reference="ref-vision",
        vertical_model="qwen3-vl-plus",
    )
    dialog = TocWorkbenchDialog(
        "job-v", book, workflow, settings=settings, secret_store=_StubSecrets(), parent=None
    )
    captured: dict = {}

    def fake_recognise(**kwargs: Any) -> vertical_toc.VerticalOcrResult:
        captured.update(kwargs)
        return vertical_toc.VerticalOcrResult(
            candidates=(TocCandidate("一略論孔學大體", 1, 6, 0.9, "vertical-cloud:qwen3-vl-plus"),),
            source="vertical-cloud:qwen3-vl-plus",
            model="qwen3-vl-plus",
            pages=(1,),
            raw_text="【模型原文】",
        )

    monkeypatch.setattr(workbench_ui, "recognise_vertical_toc", fake_recognise)
    dialog.page_list.item(0).setCheckState(workbench_ui.Qt.CheckState.Checked)

    candidates, source, detail = dialog._recognise(ROUTE_VERTICAL)

    assert [row.title for row in candidates] == ["一略論孔學大體"]
    assert source == "vertical-cloud:qwen3-vl-plus"
    assert "qwen3-vl-plus" in detail
    assert captured["model"] == "qwen3-vl-plus" and captured["first_page"] == dialog.first_page
    retained = sorted((tmp_path / "jobs" / "candidates" / "job-v" / "ocr-text").glob("run-*/recognized-text.txt"))
    assert retained and retained[0].read_text(encoding="utf-8") == "【模型原文】"
    dialog.close()


@pytest.mark.parametrize("route", [ROUTE_LOCAL_VL, "cloud-api"])
def test_workbench_paddle_recorrection_ocr_then_structures_with_old_context(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    # 用户症状：PaddleOCR 重识别只盲扫原文，丢掉了原表格中的标题和修订语境。
    book = _chinese_book(tmp_path / f"book-{route}.pdf")
    dialog = TocWorkbenchDialog("job-r", book, _StubWorkflow(tmp_path / "jobs"), parent=None)
    old = (TocCandidate("旧标题", 1, 1, None, "old"),)
    captured: dict[str, Any] = {}

    def fake_ocr(**kwargs: Any):
        captured["ocr"] = kwargs
        return skill_toc.TocExtraction(candidates=(), source="ocr", route=route, raw_text="OCR 原文")

    monkeypatch.setattr(workbench_ui.skill_toc, "recognise", fake_ocr)
    monkeypatch.setattr(workbench_ui, "correct_entries", lambda **kwargs: pytest.fail("不应调用 correct_entries"))

    def fake_structure(text: str, **kwargs: Any):
        captured["text"] = text
        captured.update(kwargs)
        return (TocCandidate("修正标题", 1, 1, None, kwargs["source"]),)

    monkeypatch.setattr(workbench_ui, "structure_transcript", fake_structure)
    settings = type("S", (), {})()
    settings.ocr = OcrSettings(
        vision_api_base_url="https://example.test/v1",
        vision_model="qwen-flash",
            vision_secret_reference="ref-vision",
        cloud_token_reference="ref-paddle" if route == "cloud-api" else None,
    )
    dialog._settings = settings
    dialog._secrets = _StubSecrets()
    result = dialog._run_recorrection(
        route, (1,), old, _provider_settings(), "k", "qwen-flash", lambda _line: None
    )

    assert result[0].source == (
        "paddleocr-cloud-corrected" if route == "cloud-api" else "paddleocr-vl-corrected:qwen-flash"
    )
    assert captured["text"] == "OCR 原文"
    assert captured["correction_context"] == old
    dialog.close()


def test_vision_route_keeps_out_of_range_and_pending_rows(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    book = _chinese_book(tmp_path / "book.pdf")
    dialog = TocWorkbenchDialog("job-x", book, _StubWorkflow(tmp_path / "jobs"), parent=None)

    class _Provider:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def extract(self, images: Any, *, approved_manifest: RequestManifest) -> OcrProviderResult:
            return OcrProviderResult(
                candidates=(
                    TocCandidate("第一章　导论", 1, 2, None, "openai-compatible"),
                    TocCandidate("第二章　方法", 1, None, None, "openai-compatible"),
                    TocCandidate("第三章　结论", 1, 500, None, "openai-compatible"),
                ),
                source=ProviderSource(provider="openai-compatible", model="m", toc_pages=(1,)),
            )

    monkeypatch.setattr(workbench_ui, "OpenAICompatibleOcrProvider", _Provider)
    monkeypatch.setattr(dialog, "_load_secret", lambda reference: "k")
    settings = type("S", (), {})()
    settings.ocr = OcrSettings(
        vision_api_base_url="https://example.test/v1",
        vision_model="qwen3-vl-plus",
        vision_secret_reference="ref",
    )
    dialog._settings = settings

    mapped, source, detail = dialog._recognise_with_vision((1,), 5)

    assert [row.page for row in mapped] == [6, None, 504]
    assert "待确认" in detail and source == "vision-api"
    dialog.close()


def test_vision_route_rejects_a_model_that_never_read_the_images(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    book = _chinese_book(tmp_path / "book.pdf")
    dialog = TocWorkbenchDialog("job-y", book, _StubWorkflow(tmp_path / "jobs"), parent=None)

    class _Provider:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def extract(self, images: Any, *, approved_manifest: RequestManifest) -> OcrProviderResult:
            # 实测 qwen-flash 收到图像时会这样"假装读图"
            return OcrProviderResult(
                candidates=(
                    TocCandidate("Introduction", 1, 1, 0.95, "openai-compatible"),
                    TocCandidate("Background and Objectives", 1, 2, 0.93, "openai-compatible"),
                ),
                source=ProviderSource(provider="openai-compatible", model="qwen-flash", toc_pages=(1,)),
            )

    monkeypatch.setattr(workbench_ui, "OpenAICompatibleOcrProvider", _Provider)
    monkeypatch.setattr(dialog, "_load_secret", lambda reference: "k")
    settings = type("S", (), {})()
    settings.ocr = OcrSettings(
        vision_api_base_url="https://example.test/v1",
        vision_model="qwen-flash",
        vision_secret_reference="ref",
    )
    dialog._settings = settings

    with pytest.raises(TocOcrError, match="不能读图"):
        dialog._recognise_with_vision((1,), 1)
    dialog.close()


def test_unread_image_detection_needs_chinese_titles_and_chinese_pages(tmp_path: Path) -> None:
    chinese_book = _chinese_book(tmp_path / "cn.pdf")
    blank_book = _blank_book(tmp_path / "blank.pdf")
    english = (TocCandidate("Introduction", 1, 1, None, "s"),)
    chinese = (TocCandidate("第一章", 1, 1, None, "s"),)

    assert workbench_ui._looks_like_unread_images(chinese_book, (1,), english) is True
    assert workbench_ui._looks_like_unread_images(chinese_book, (1,), chinese) is False
    assert workbench_ui._looks_like_unread_images(blank_book, (1,), english) is False
    assert workbench_ui._has_cjk("一") is True and workbench_ui._has_cjk("abc") is False


def test_text_run_resolution_prefers_the_newest_run_on_disk(
    application: QApplication, tmp_path: Path
) -> None:
    book = _chinese_book(tmp_path / "book.pdf")
    workflow = _StubWorkflow(tmp_path / "jobs")
    dialog = TocWorkbenchDialog("job-z", book, workflow, parent=None)
    root = workflow.ocr_text_directory("job-z")
    older = root / "run-20260101-000000"
    newer = root / "run-20260101-000001"
    for folder, text in ((older, "旧的路线文本"), (newer, "新的路线文本")):
        folder.mkdir()
        (folder / "recognized-text.txt").write_text(text, encoding="utf-8")
    dialog._latest_text_run = older

    assert dialog._resolve_text_run() == newer
    dialog.close()


# ------------------------------------------------------------------- 设置


def test_vertical_model_setting_round_trips() -> None:
    assert OcrSettings().vertical_model == vertical_toc.DEFAULT_VERTICAL_MODEL
    assert OcrSettings.from_dict({"vertical_model": "  qwen-vl-ocr  "}).vertical_model == "qwen-vl-ocr"
    assert OcrSettings.from_dict({"vertical_model": "   "}).vertical_model == "qwen3-vl-plus"
    assert OcrSettings(vertical_model="qwen-vl-ocr").to_dict()["vertical_model"] == "qwen-vl-ocr"


# ------------------------------------------------- 本机推理服务（http://127.0.0.1）


def test_provider_settings_allows_http_only_for_loopback() -> None:
    from pdf_book_tool.domain.provider_settings import ProviderSettings, is_loopback_url

    local = ProviderSettings("http://127.0.0.1:8118/v1", "PaddleOCR-VL-1.6-0.9B", "")
    assert local.chat_completions_url == "http://127.0.0.1:8118/v1/chat/completions"
    assert is_loopback_url("http://localhost:8118/v1") is True
    assert is_loopback_url("https://dashscope.aliyuncs.com/compatible-mode/v1") is False

    with pytest.raises(ValueError):
        ProviderSettings("http://example.com/v1", "m", "ref")  # 远程必须 https
    with pytest.raises(ValueError):
        ProviderSettings("https://example.com/v1", "m", "")  # 远程必须有密钥引用
    assert ProviderSettings("https://example.com/v1", "m", "ref").secret_reference == "ref"


def test_vertical_endpoint_setting_keeps_loopback_http_and_drops_remote_http() -> None:
    kept = OcrSettings.from_dict({"vertical_api_base_url": " http://127.0.0.1:8118/v1 "})
    assert kept.vertical_api_base_url == "http://127.0.0.1:8118/v1"
    assert OcrSettings.from_dict({"vertical_api_base_url": "http://evil.example.com/v1"}).vertical_api_base_url is None
    assert OcrSettings.from_dict({"vertical_api_base_url": "不是地址"}).vertical_api_base_url is None
    assert OcrSettings.from_dict({}).vertical_api_base_url is None
    assert (
        OcrSettings(vertical_api_base_url="http://127.0.0.1:8118/v1").to_dict()["vertical_api_base_url"]
        == "http://127.0.0.1:8118/v1"
    )


def test_vertical_route_talks_to_a_local_server_without_a_key(tmp_path: Path) -> None:
    book = _chinese_book(tmp_path / "book.pdf")
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append({"auth": request.headers.get("authorization"), "url": str(request.url)})
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"entries":[{"title":"一略論孔學大體","page":115}]}'}}]},
        )

    from pdf_book_tool.domain.provider_settings import ProviderSettings

    result = vertical_toc.recognise_vertical_toc(
        pdf=book,
        toc_pages=[1],
        first_page=13,
        settings=ProviderSettings("http://127.0.0.1:8118/v1", "PaddleOCR-VL-1.6-0.9B", ""),
        api_key="",
        model="PaddleOCR-VL-1.6-0.9B",
        page_count=4,
        client=_client(handler),
    )

    assert [row.page for row in result.candidates] == [127]
    assert seen[0]["url"] == "http://127.0.0.1:8118/v1/chat/completions"
    assert seen[0]["auth"] is None, "本机服务不该带 Authorization 头"


def test_local_endpoint_sends_one_image_per_request(tmp_path: Path) -> None:
    """本机 vLLM 服务合并多图会 400，所以本机地址自动退成一页一请求。"""

    from pdf_book_tool.domain.provider_settings import ProviderSettings

    book = _chinese_book(tmp_path / "book.pdf")
    images_per_request: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        content = json.loads(request.content)["messages"][0]["content"]
        images_per_request.append(sum(1 for item in content if item["type"] == "image_url"))
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"entries":[{"title":"一略論孔學大體","page":1}]}'}}]},
        )

    result = vertical_toc.recognise_vertical_toc(
        pdf=book,
        toc_pages=[1, 2],
        first_page=13,
        settings=ProviderSettings("http://127.0.0.1:8118/v1", "PaddleOCR-VL-1.6-0.9B", ""),
        api_key="",
        model="PaddleOCR-VL-1.6-0.9B",
        page_count=4,
        client=_client(handler),
    )

    assert images_per_request == [1, 1], "本机服务必须一页一请求"
    assert len(result.per_page) == 2 and [list(item.pages) for item in result.per_page] == [[1], [2]]


def test_workbench_vertical_route_accepts_a_local_endpoint(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    book = _chinese_book(tmp_path / "book.pdf")
    workflow = _StubWorkflow(tmp_path / "jobs")
    settings = type("S", (), {})()
    settings.ocr = OcrSettings(
        engine=ROUTE_VERTICAL,
        vertical_model="PaddleOCR-VL-1.6-0.9B",
        vertical_api_base_url="http://127.0.0.1:8118/v1",
        vision_api_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        vision_secret_reference=None,
    )
    dialog = TocWorkbenchDialog("job-local", book, workflow, settings=settings, parent=None)
    captured: dict = {}
    started: list[str] = []

    class _Outcome:
        ready = True
        started_by_us = True
        message = "本机识别服务已启动"

    monkeypatch.setattr(
        workbench_ui, "ensure_local_service_running", lambda url, **kwargs: started.append(url) or _Outcome()
    )
    monkeypatch.setattr(workbench_ui, "stop_local_service", lambda **kwargs: (True, "已关闭"))
    monkeypatch.setattr(
        workbench_ui,
        "check_local_ocr",
        lambda **kwargs: type("C", (), {"issues": [], "paddle_vl_ready": True, "ndlocr_ready": True})(),
    )

    def fake_recognise(**kwargs: Any) -> vertical_toc.VerticalOcrResult:
        captured.update(kwargs)
        return vertical_toc.VerticalOcrResult(
            candidates=(TocCandidate("一略論孔學大體", 1, 13, 0.9, "vertical-cloud:PaddleOCR-VL-1.6-0.9B"),),
            source="vertical-cloud:PaddleOCR-VL-1.6-0.9B",
            model="PaddleOCR-VL-1.6-0.9B",
            pages=(1,),
            raw_text="本机服务返回的原文",
        )

    monkeypatch.setattr(workbench_ui, "recognise_vertical_toc", fake_recognise)
    dialog.page_list.item(0).setCheckState(workbench_ui.Qt.CheckState.Checked)

    candidates, _source, detail = dialog._recognise(ROUTE_VERTICAL)

    assert captured["settings"].api_base_url == "http://127.0.0.1:8118/v1"
    assert captured["api_key"] is None and captured["model"] == "PaddleOCR-VL-1.6-0.9B"
    assert len(candidates) == 1 and "PaddleOCR-VL" in detail
    # 指向本机服务时，识别前会先把服务拉起来（与脚本路线同一套起停逻辑）
    assert started == ["http://127.0.0.1:8118/v1"]
    dialog.close()


def test_structure_transcript_turns_ocr_text_into_candidates(tmp_path: Path) -> None:
    """本机 PaddleOCR-VL 的原文是「标题一行、页码一行」，整理这一步负责把两者配上。"""

    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        reply = json.dumps(
            {"entries": [
                {"title": "一 略論孔學大體", "level": 1, "page": 115},
                {"title": "二 朱子讀書法", "level": 1, "page": None},
            ]},
            ensure_ascii=False,
        )
        return httpx.Response(200, json={"choices": [{"message": {"content": reply}}]})

    rows = vertical_toc.structure_transcript(
        "四 康有為\n一一五\n五 梁啟超\n一三一",
        settings=_provider_settings(),
        api_key="k",
        model="qwen-flash",
        first_page=13,
        page_count=261,
        client=_client(handler),
    )

    assert [row.page for row in rows] == [127, None]
    assert rows[0].title == "一 略論孔學大體"
    assert rows[0].source == "text-structured:qwen-flash"
    assert rows[1].page_pending
    sent = seen[0]["messages"][0]["content"]
    assert "康有為" in sent and vertical_toc.STRUCTURE_PROMPT.splitlines()[0] in sent
    assert "顺序号" in vertical_toc.STRUCTURE_PROMPT  # 序号不是页码这条保险
    assert "猜测" in vertical_toc.STRUCTURE_PROMPT


def test_structure_transcript_reports_empty_text_and_empty_reply() -> None:
    with pytest.raises(TocOcrError, match="没有可供整理的识别文本"):
        vertical_toc.structure_transcript(
            "   ",
            settings=_provider_settings(),
            api_key="k",
            model="qwen-flash",
            first_page=1,
            client=_client(lambda request: httpx.Response(200, json={})),
        )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "我不会整理"}}]})

    with pytest.raises(TocOcrError, match="没有从这份文本里整理出条目"):
        vertical_toc.structure_transcript(
            "一 甲\n二十",
            settings=_provider_settings(),
            api_key="k",
            model="qwen-flash",
            first_page=1,
            client=_client(handler),
        )


def test_workbench_structure_button_replaces_candidates(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    book = _chinese_book(tmp_path / "book.pdf")
    workflow = _StubWorkflow(tmp_path / "jobs")
    settings = type("S", (), {})()
    settings.ocr = OcrSettings(
        vision_api_base_url="https://example.test/v1",
        vision_model="qwen-flash",
        vision_secret_reference="ref-vision",
    )
    dialog = TocWorkbenchDialog(
        "job-structure", book, workflow, settings=settings, secret_store=_StubSecrets(), parent=None
    )
    run = workflow.ocr_text_directory("job-structure") / "run-20260101-000000"
    run.mkdir()
    (run / "recognized-text.txt").write_text("四 康有為\n一一五\n", encoding="utf-8")
    (run / "summary.json").write_text('{"route": "local-paddleocr-vl"}', encoding="utf-8")
    captured: dict = {}

    def fake_structure(text: str, **kwargs: Any):
        captured["text"] = text
        captured.update(kwargs)
        return (TocCandidate("四 康有為", 1, 127, 0.9, "text-structured:qwen-flash"),)

    monkeypatch.setattr(workbench_ui, "structure_transcript", fake_structure)
    monkeypatch.setattr(
        workbench_ui.QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes
    )

    dialog._structure_recognized_text()

    # 工作在后台线程里跑，等它结束（测试里线程很快，但要给它真实时间）
    for _ in range(300):
        if dialog.editor.candidates():
            break
        application.processEvents()
        time.sleep(0.02)
    assert captured["text"].strip() == "四 康有為\n一一五"
    assert captured["first_page"] == dialog.first_page and captured["model"] == "qwen-flash"
    assert [row.page for row in dialog.editor.candidates()] == [127]
    assert "整理出 1 条" in dialog.status_label.text()
    assert json.loads((run / "structured.json").read_text(encoding="utf-8"))[0]["title"] == "四 康有為"
    dialog.close()


def test_workbench_structure_button_needs_a_text_file(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    book = _chinese_book(tmp_path / "book.pdf")
    dialog = TocWorkbenchDialog("job-none", book, _StubWorkflow(tmp_path / "jobs"), parent=None)
    calls: list[str] = []
    monkeypatch.setattr(workbench_ui, "structure_transcript", lambda *a, **k: calls.append("called"))

    dialog._structure_recognized_text()

    assert calls == [], "没有识别文本时不该调用模型"
    dialog.close()


def test_settings_dialog_exposes_the_vertical_model(application: QApplication, tmp_path: Path) -> None:
    from pdf_book_tool.services.app_settings import AppSettings

    settings = AppSettings(ocr=OcrSettings(vertical_model="qwen-vl-ocr"))
    dialog = SettingsDialog(tmp_path, default=tmp_path / "jobs", settings=settings, parent=None)

    assert dialog.vertical_model_edit.text() == "qwen-vl-ocr"
    dialog.vertical_model_edit.setText("qwen3-vl-plus")
    assert dialog.ocr_settings().vertical_model == "qwen3-vl-plus"
    dialog.close()
