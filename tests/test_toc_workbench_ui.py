"""目录工作台与设置里的 OCR 绑定（offscreen Qt）。"""

from __future__ import annotations

import os
from pathlib import Path

import fitz
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox  # noqa: E402

from pdf_book_tool.domain.provider_settings import ProviderSettings  # noqa: E402
from pdf_book_tool.services.app_settings import AppSettings, AppSettingsStore, OcrSettings  # noqa: E402
from pdf_book_tool.services.job_manager import JobManager  # noqa: E402
from pdf_book_tool.services.job_store import JobStore  # noqa: E402
from pdf_book_tool.services.workflow import PdfWorkflow  # noqa: E402
from pdf_book_tool.ui.settings_dialog import SettingsDialog  # noqa: E402
from pdf_book_tool.ui.toc_workbench_dialog import TocWorkbenchDialog  # noqa: E402
from pdf_book_tool.ui.toc_editor import TocEditor  # noqa: E402
from pdf_book_tool.ui.series_split_dialog import SeriesSplitDialog  # noqa: E402
from pdf_book_tool.domain.toc import TocCandidate  # noqa: E402

TOC_TEXT = """目　录

第一章　导论 …………………………………… 1
第一节　问题的提出 …………………………… 3
第二章　文献综述 ……………………………… 12
第三章　研究方法 ……………………………… 25
"""


class _StubSecrets:
    """In-memory stand-in for the DPAPI store."""

    def __init__(self) -> None:
        self.saved: list[str] = []

    def save(self, secret: str) -> str:
        self.saved.append(secret)
        return f"ref-{len(self.saved)}"

    def load(self, reference: str) -> str:
        return f"secret-for-{reference}"


@pytest.fixture(autouse=True)
def _no_real_modal_boxes(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("information", "warning", "critical", "question"):
        for module in ("pdf_book_tool.ui.main_window", "pdf_book_tool.ui.toc_workbench_dialog", "pdf_book_tool.ui.settings_dialog"):
            monkeypatch.setattr(f"{module}.QMessageBox.{name}", lambda *_a, **_k: None)


@pytest.fixture(scope="module")
def application() -> QApplication:
    return QApplication.instance() or QApplication([])


def _book(path: Path, body_pages: int = 30) -> Path:
    """Cover, TOC, then 30 body pages carrying printed 1..30."""

    with fitz.open() as document:
        document.new_page()
        toc = document.new_page()
        toc.insert_textbox(fitz.Rect(60, 60, 500, 500), TOC_TEXT, fontsize=11, fontname="china-s")
        for printed in range(1, body_pages + 1):
            page = document.new_page()
            page.insert_text((72, 90), "正文内容", fontsize=12, fontname="china-s")
            page.insert_text((300, 760), str(printed), fontsize=10)
        document.save(path)
    return path


def _job(tmp_path: Path, body_pages: int = 30):
    manager = JobManager(JobStore(tmp_path / "jobs"))
    source = _book(tmp_path / "book.pdf", body_pages=body_pages)
    job = manager.create(source)
    workflow = PdfWorkflow(manager, optimizer=None)
    return manager, workflow, job.id, source


def test_shift_pages_from_current_and_undo(application: QApplication) -> None:
    editor = TocEditor(tuple(TocCandidate(f"条目 {i}", 1, i + 1, None, "test", True)
                             for i in range(4)))
    try:
        editor.set_page_ceiling(20)
        editor.tree.topLevelItem(2).setSelected(True)
        assert editor.shift_pages_from_current(2) == 2
        assert [item.page for item in editor.candidates()] == [1, 2, 5, 6]
        assert editor.shift_pages_from_current(-1, start_row=2) == 2
        assert [item.page for item in editor.candidates()] == [1, 2, 4, 5]
        editor.undo()
        assert [item.page for item in editor.candidates()] == [1, 2, 5, 6]
        editor.undo()
        assert [item.page for item in editor.candidates()] == [1, 2, 3, 4]
        assert editor.shift_from_current_plus_button.objectName() == "shiftFromCurrentPlusButton"
    finally:
        editor.close()


def test_series_split_dialog_recalculates_exports_and_writes(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = tmp_path / "书（上）.pdf"
    second = tmp_path / "书（下）.pdf"
    with fitz.open() as document:
        for _ in range(4):
            document.new_page().insert_text((72, 90), "Body")
        document.save(first)
    with fitz.open() as document:
        for _ in range(3):
            document.new_page().insert_text((72, 90), "Text")
        document.save(second)
    entries = (TocCandidate("全书", 1, 1, None, "test"),
               TocCandidate("后篇", 2, 5, None, "test"))
    dialog = SeriesSplitDialog(first, 1, entries, [second, first])
    try:
        assert dialog.keep_backup_check.objectName() == "seriesKeepBackupCheck"
        assert dialog.result.volumes[1].offset_source == "estimated"
        assert len(dialog.result.volumes[1].entries) == 2
        dialog.offset_spins[second].setValue(-5)
        assert dialog.result.volumes[1].offset_source == "manual"
        assert len(dialog.result.volumes[1].entries) == 0
        assert dialog.table.item(1, 5).text() == "0"
        dialog.offset_spins[second].setValue(-4)
        monkeypatch.setattr("pdf_book_tool.ui.series_split_dialog.QFileDialog.getExistingDirectory",
                            lambda *_a, **_k: str(tmp_path / "export"))
        dialog.export_text_button.click()
        assert (tmp_path / "export" / "书（下）_目录.txt").exists()
        monkeypatch.setattr(QMessageBox, "question",
                            lambda *_a, **_k: QMessageBox.StandardButton.Yes)
        dialog.write_bookmarks_button.click()
        assert "写入成功 2 册，失败 0 册" in dialog.status_label.text()
        with fitz.open(second) as document:
            assert document.get_toc() == [[1, "全书", 1], [2, "后篇", 1]]
    finally:
        dialog.close()


def test_workbench_detects_pages_and_defaults_to_the_configured_engine(
    application: QApplication, tmp_path: Path
) -> None:
    _manager, workflow, job_id, source = _job(tmp_path)
    settings = AppSettings(ocr=OcrSettings(engine="local-text"))

    dialog = TocWorkbenchDialog(job_id, source, workflow, settings=settings)
    try:
        assert dialog.page_list.count() == 32
        checked = [
            dialog.page_list.item(row).data(Qt.ItemDataRole.UserRole)
            for row in range(dialog.page_list.count())
            if dialog.page_list.item(row).checkState() == Qt.CheckState.Checked
        ]
        assert checked == [2], "第 2 页应被勾选为目录页"
        assert dialog.first_page_spin.value() == 3
        assert "已找到目录页 2" in dialog.notes_label.text()
        assert dialog.engine_combo.currentData() == "local-text"
        assert dialog.editor.tree.topLevelItemCount() == 0
    finally:
        dialog.close()


def test_recorrect_engine_combo_has_three_options_and_persists_selection(
    application: QApplication, tmp_path: Path
) -> None:
    # 用户症状：重识别总是偷偷使用同一条 AI 路线，无法记住用户选择。
    _manager, workflow, job_id, source = _job(tmp_path)
    store = AppSettingsStore(tmp_path / "settings.json")
    store.save(AppSettings(ocr=OcrSettings(recorrect_engine="cloud-api")))
    dialog = TocWorkbenchDialog(
        job_id, source, workflow, settings=store.load(), settings_store=store
    )
    try:
        combo = dialog.reRecogniseEngineCombo
        assert combo.objectName() == "reRecogniseEngineCombo"
        assert [combo.itemData(i) for i in range(combo.count())] == [
            "vertical-cloud", "local-paddleocr-vl", "cloud-api"
        ]
        assert combo.currentData() == "cloud-api"
        combo.setCurrentIndex(1)
        assert store.load().ocr.recorrect_engine == "local-paddleocr-vl"
    finally:
        dialog.close()


def test_cloud_paddle_recorrect_without_token_gives_actionable_error(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 用户症状：云端 PaddleOCR 未绑定 Token 时只弹“未知错误”，用户不知道去哪补配置。
    from pdf_book_tool.domain.toc import TocCandidate

    _manager, workflow, job_id, source = _job(tmp_path)
    dialog = TocWorkbenchDialog(
        job_id,
        source,
        workflow,
        settings_store=AppSettingsStore(tmp_path / "settings.json"),
    )
    messages: list[str] = []
    monkeypatch.setattr(
        "pdf_book_tool.ui.toc_workbench_dialog.QMessageBox.warning",
        lambda _parent, _title, text: messages.append(text),
    )
    try:
        dialog.editor.set_candidates([TocCandidate("旧标题", 1, 3, None, "old")])
        dialog.editor.select_row(0)
        dialog.reRecogniseEngineCombo.setCurrentIndex(2)
        dialog._re_recognise_selected()
        assert messages and "请先在设置里绑定云端 PaddleOCR Token" in messages[-1]
    finally:
        dialog.close()


def test_workbench_recognises_with_the_text_layer_and_writes_bookmarks(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, workflow, job_id, source = _job(tmp_path)
    settings = AppSettings(ocr=OcrSettings(engine="local-text"))
    dialog = TocWorkbenchDialog(job_id, source, workflow, settings=settings)
    messages: list[str] = []
    monkeypatch.setattr(
        "pdf_book_tool.ui.toc_workbench_dialog.QMessageBox.information",
        lambda _parent, _title, text: messages.append(text),
    )
    try:
        dialog.start_recognition()
        assert dialog._worker is not None
        assert dialog._worker.wait(30000)
        application.processEvents()

        assert dialog.editor.tree.topLevelItemCount() == 4
        titles = [candidate.title for candidate in dialog.editor.candidates()]
        assert titles[0].startswith("第一章")
        assert [candidate.page for candidate in dialog.editor.candidates()] == [3, 5, 14, 27]

        dialog.editor.mark_all_reviewed()
        dialog._write_reviewed()

        bookmarked = manager.get(job_id).artifacts["bookmarked_pdf"]
        assert bookmarked.is_file()
        with fitz.open(bookmarked) as document:
            assert [entry[1] for entry in document.get_toc()] == titles
        assert messages and "核验" in messages[0]
    finally:
        dialog.close()


def test_workbench_can_add_and_remove_rows_manually(
    application: QApplication, tmp_path: Path
) -> None:
    _manager, workflow, job_id, source = _job(tmp_path)
    dialog = TocWorkbenchDialog(job_id, source, workflow)
    try:
        dialog._add_row()
        dialog._add_row()
        assert dialog.editor.tree.topLevelItemCount() == 2

        dialog.editor.tree.setCurrentItem(dialog.editor.tree.topLevelItem(0))
        dialog.editor.tree.topLevelItem(0).setSelected(True)
        dialog._remove_rows()

        assert dialog.editor.tree.topLevelItemCount() == 1
        assert dialog.editor.candidates()[0].source == "manual"
    finally:
        dialog.close()


def test_workbench_asks_before_a_remote_run(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _manager, workflow, job_id, source = _job(tmp_path)
    dialog = TocWorkbenchDialog(job_id, source, workflow)
    asked: list[tuple[str, tuple[int, ...]]] = []
    monkeypatch.setattr(
        dialog, "_confirm_remote", lambda engine, pages: asked.append((engine, pages)) or False
    )
    try:
        dialog.engine_combo.setCurrentIndex(dialog.engine_combo.findData("cloud-api"))
        dialog.start_recognition()

        assert asked and asked[0][0] == "cloud-api" and asked[0][1] == (2,)
        assert dialog._worker is None, "用户未同意时不应启动远程识别"
        assert dialog.start_button.isEnabled() is True
    finally:
        dialog.close()


def test_settings_dialog_binds_the_ocr_engine_and_saves_secrets(
    application: QApplication, tmp_path: Path
) -> None:
    secrets = _StubSecrets()
    dialog = SettingsDialog(
        tmp_path / "work",
        default=tmp_path / "work",
        settings=AppSettings(ocr=OcrSettings(engine="japanese-ndlocr")),
        secret_store=secrets,
    )
    try:
        assert dialog.engine_combo.currentData() == "japanese-ndlocr"
        dialog.cloud_token_edit.setText("cloud-token")
        dialog.vision_url_edit.setText("https://api.example.com/v1")
        dialog.vision_model_edit.setText("qwen-vl-max")
        dialog.vision_key_edit.setText("vision-key")

        dialog._accept_if_usable()

        assert dialog.result() == QDialog.DialogCode.Accepted
        settings = dialog.result_settings()
        assert settings.ocr.engine == "japanese-ndlocr"
        assert settings.ocr.vision_api_base_url == "https://api.example.com/v1"
        assert settings.ocr.cloud_token_reference == "ref-1"
        assert settings.ocr.vision_secret_reference == "ref-2"
        assert secrets.saved == ["cloud-token", "vision-key"]
        assert (tmp_path / "work").is_dir()
    finally:
        dialog.close()


def test_settings_dialog_requires_a_vision_endpoint_for_that_engine(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(
        "pdf_book_tool.ui.settings_dialog.QMessageBox.warning",
        lambda _parent, _title, text: warnings.append(text),
    )
    dialog = SettingsDialog(
        tmp_path / "work", default=tmp_path / "work", settings=AppSettings()
    )
    try:
        dialog.engine_combo.setCurrentIndex(dialog.engine_combo.findData("vision-api"))

        dialog._accept_if_usable()

        assert warnings and "视觉 API" in warnings[0]
        assert dialog.result() != QDialog.DialogCode.Accepted
    finally:
        dialog.close()


def test_ocr_settings_survive_a_store_round_trip(tmp_path: Path) -> None:
    store = AppSettingsStore(tmp_path / "settings.json")
    settings = AppSettings(
        work_directory=tmp_path / "jobs",
        ocr=OcrSettings(
            engine="cloud-api",
            skill_script=tmp_path / "skill.py",
            cloud_token_reference="ref-9",
            vision_api_base_url="https://api.example.com/v1",
            vision_model="qwen-vl-max",
        ),
    )

    store.save(settings)

    reloaded = store.load()
    assert reloaded.ocr.engine == "cloud-api"
    assert reloaded.ocr.skill_script == tmp_path / "skill.py"
    assert reloaded.ocr.cloud_token_reference == "ref-9"
    assert reloaded.ocr.vision_model == "qwen-vl-max"
    assert reloaded.work_directory == tmp_path / "jobs"


def test_settings_dialog_can_test_the_remote_connection(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """「测试连接」用已保存的密钥打一次请求，并把结果写回界面。"""

    secrets = _StubSecrets()
    dialog = SettingsDialog(
        tmp_path / "work",
        default=tmp_path / "work",
        settings=AppSettings(
            ocr=OcrSettings(
                vision_api_base_url="https://api.example.com/v1",
                vision_model="qwen-vl-max",
                vision_secret_reference="ref-7",
            )
        ),
        secret_store=secrets,
    )
    calls: list[tuple[str, str, str]] = []

    def fake_ping(*, settings, api_key):  # noqa: ANN001, ANN202
        calls.append((settings.chat_completions_url, settings.model, api_key))
        return "连接成功（HTTP 200）：模型 qwen-vl-max 可用。"

    monkeypatch.setattr("pdf_book_tool.ui.settings_dialog.ping_endpoint", fake_ping)
    try:
        dialog._test_connection()
        assert dialog._test_worker is not None
        assert dialog._test_worker.wait(15000)
        application.processEvents()

        assert calls[0][0] == "https://api.example.com/v1/chat/completions"
        assert calls[0][1] == "qwen-vl-max"
        assert calls[0][2] == "secret-for-ref-7", "留空时应沿用已保存的密钥"
        assert "连接成功" in dialog.test_connection_status.text()
        assert dialog.test_connection_button.isEnabled() is True
    finally:
        dialog.close()


def test_settings_dialog_reports_a_failed_connection_test(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dialog = SettingsDialog(
        tmp_path / "work",
        default=tmp_path / "work",
        settings=AppSettings(
            ocr=OcrSettings(
                vision_api_base_url="https://api.example.com/v1",
                vision_model="qwen-vl-max",
                vision_secret_reference="ref-7",
            )
        ),
        secret_store=_StubSecrets(),
    )

    def boom(*, settings, api_key):  # noqa: ANN001, ANN202
        raise RuntimeError("无法连接：ConnectError\n\n目标地址：https://api.example.com/v1")

    monkeypatch.setattr("pdf_book_tool.ui.settings_dialog.ping_endpoint", boom)
    try:
        dialog._test_connection()
        assert dialog._test_worker.wait(15000)
        application.processEvents()

        status = dialog.test_connection_status.text()
        assert "无法连接" in status and "目标地址" in status
        assert dialog.test_connection_button.isEnabled() is True
    finally:
        dialog.close()


def test_settings_dialog_needs_a_key_before_testing(
    application: QApplication, tmp_path: Path
) -> None:
    dialog = SettingsDialog(
        tmp_path / "work",
        default=tmp_path / "work",
        settings=AppSettings(
            ocr=OcrSettings(vision_api_base_url="https://api.example.com/v1", vision_model="m")
        ),
    )
    try:
        dialog._test_connection()

        assert "密钥" in dialog.test_connection_status.text()
        assert dialog._test_worker is None, "没有密钥时不应发起请求"
    finally:
        dialog.close()


def test_settings_dialog_rejects_a_plain_http_endpoint() -> None:
    """ProviderSettings 要求 https；测试连接应把这条规则讲清楚。"""

    settings = AppSettings(
        ocr=OcrSettings(
            vision_api_base_url="http://api.example.com/v1",
            vision_model="m",
            vision_secret_reference="ref-1",
        )
    )
    try:
        ProviderSettings(api_base_url="http://api.example.com/v1", model="m", secret_reference="r")
    except ValueError as exc:
        assert "https" in str(exc)
    else:  # pragma: no cover - 护栏若被移除，这条测试会失败
        raise AssertionError("非 https 的地址必须被拒绝")
    assert settings.ocr.vision_model == "m"


def test_loading_settings_without_an_ocr_block_is_fine(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text('{"work_directory": "C:\\\\ExampleBooks"}', encoding="utf-8")

    loaded = AppSettingsStore(path).load()

    assert loaded.ocr.engine == "auto"
    assert loaded.ocr.vision_api_base_url is None


# --------------------------------------------------------------- 进度与联动


def _reviewed_dialog(tmp_path: Path):
    """A workbench holding four candidates whose printed pages are 1/3/12/25."""

    from pdf_book_tool.domain.toc import TocCandidate

    _manager, workflow, job_id, source = _job(tmp_path)
    dialog = TocWorkbenchDialog(job_id, source, workflow)
    dialog.editor.set_candidates(
        [
            TocCandidate(title="第一章　导论", level=1, page=1, confidence=None, source="text-layer"),
            TocCandidate(title="第二节　方法", level=2, page=3, confidence=None, source="text-layer"),
            TocCandidate(title="第二章　综述", level=1, page=12, confidence=None, source="text-layer"),
            TocCandidate(title="第三章　结论", level=1, page=25, confidence=None, source="text-layer"),
        ]
    )
    return dialog


def test_recognition_shows_engine_name_and_a_percentage(
    application: QApplication, tmp_path: Path
) -> None:
    _manager, workflow, job_id, source = _job(tmp_path)
    dialog = TocWorkbenchDialog(job_id, source, workflow)
    try:
        assert dialog.progress_bar.isHidden() is True, "未开始时不该显示进度条"

        dialog._begin_progress("auto", 4)
        assert dialog.progress_bar.isHidden() is False
        assert dialog.progress_bar.maximum() == 100
        assert "PaddleOCR-VL" in dialog.engine_status_label.text()

        dialog._record_progress("Trying local PaddleOCR-VL-1.6 (scanned PDF)...")
        dialog._flush_progress()
        assert "本机 PaddleOCR-VL" in dialog.engine_status_label.text()

        dialog._record_progress("   Recognizing PDF page 9 (2/4)...")
        dialog._flush_progress()
        assert dialog.progress_bar.value() > 0
        assert "第 2/4 页" in dialog.engine_status_label.text()
        first_value = dialog.progress_bar.value()

        dialog._record_progress("   Recognizing PDF page 10 (4/4)...")
        dialog._flush_progress()
        assert dialog.progress_bar.value() > first_value

        dialog._finish_progress()
        assert dialog.progress_bar.value() == 100
    finally:
        dialog.close()


def test_the_vision_engine_shows_a_busy_bar_without_a_counter(
    application: QApplication, tmp_path: Path
) -> None:
    _manager, workflow, job_id, source = _job(tmp_path)
    dialog = TocWorkbenchDialog(job_id, source, workflow)
    try:
        dialog._begin_progress("vision-api", 3)

        assert dialog.progress_bar.minimum() == 0 and dialog.progress_bar.maximum() == 0
        assert "视觉大模型 API" in dialog.engine_status_label.text()
    finally:
        dialog.close()


def test_clicking_an_entry_previews_its_page(
    application: QApplication, tmp_path: Path
) -> None:
    dialog = _reviewed_dialog(tmp_path)
    try:
        # 表格里存的是 PDF 页码（识别结果已换算），预览必须直接跳该页、不再二次偏移。
        assert dialog.first_page_spin.value() == 3
        tree = dialog.editor.tree

        tree.setCurrentItem(tree.topLevelItem(2))
        application.processEvents()

        assert dialog.goto_spin.value() == 12, "跳转应使用表格里的 PDF 页码本身"
        assert "PDF 第 12 页" in dialog.preview_caption.text()
        assert "印刷第 10 页" in dialog.preview_caption.text(), "同时给出印刷页码供对照"
        assert "第二章　综述" in dialog.preview_caption.text()
        assert dialog.viewer.has_page() is True
        assert dialog.viewer.page_number == 12
        assert dialog.viewer.scale() > 0
        assert dialog.viewer.is_fit_mode() is True, "默认应整页适应窗口"
    finally:
        dialog.close()


def test_freeze_preview_and_left_right_navigation(application: QApplication, tmp_path: Path) -> None:
    # 用户症状：手工调整目录时预览跟着选中项乱跳，且页码输入框只有上下箭头。
    dialog = _reviewed_dialog(tmp_path)
    try:
        dialog.editor.select_row(2)
        application.processEvents()
        assert dialog.viewer.page_number == 12
        dialog.freeze_preview_button.setChecked(True)
        dialog.editor.select_row(3)
        dialog.page_list.setCurrentRow(0)
        application.processEvents()
        assert dialog.viewer.page_number == 12
        assert "已固定" in dialog.preview_caption.text()
        assert dialog.goto_spin.buttonSymbols().name == "NoButtons"
        dialog.preview_next_page_button.click()
        assert dialog.viewer.page_number == 13
        assert dialog.goto_spin.value() == 13
        dialog.freeze_preview_button.setChecked(False)
        dialog.editor.select_row(3)
        application.processEvents()
        assert dialog.viewer.page_number == 25
        dialog.goto_spin.setValue(dialog._page_count)
        assert not dialog.preview_next_page_button.isEnabled()
    finally:
        dialog.close()


def test_re_recognise_replaces_only_selected_pages(application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 用户症状：AI 校正某几页后，未选中的目录条目也被整批替换或清掉已校对状态。
    from pdf_book_tool.domain.toc import TocCandidate

    dialog = _reviewed_dialog(tmp_path)
    try:
        original = list(dialog.editor.candidates())
        original[1] = TocCandidate("旧标题", 1, 3, 0.2, "old", True)
        original[2] = TocCandidate("未选中保留", 1, 12, 0.8, "old", True)
        dialog.editor.set_candidates(original)
        dialog.editor.select_row(1)
        monkeypatch.setattr(
            "pdf_book_tool.ui.toc_workbench_dialog.correct_entries",
            lambda **_kwargs: (TocCandidate("校正标题", 1, 3, 0.9, "vertical-corrected:m"),
                               TocCandidate("新增", 2, 4, 0.7, "vertical-corrected:m")),
        )
        from dataclasses import replace
        dialog._settings = replace(
            dialog._settings,
            ocr=replace(
                dialog._settings.ocr,
                vertical_api_base_url="https://example.test/v1",
                vertical_model="m",
                vision_secret_reference="ref",
            ),
        )
        dialog._secrets = _StubSecrets()
        dialog._re_recognise_selected()
        assert dialog._correction_worker is not None
        assert dialog._correction_worker.wait(30000)
        application.processEvents()
        current = dialog.editor.candidates()
        assert [row.title for row in current] == ["第一章　导论", "校正标题", "新增", "未选中保留", "第三章　结论"]
        assert current[0].title == original[0].title and current[0].page == original[0].page
        assert current[3].reviewed is True and current[3].title == original[2].title
        assert current[1].reviewed is False
        assert "第 3 页" in dialog.status_label.text()
        assert "删除 1 条、新增 2 条" in dialog.status_label.text()
    finally:
        dialog.close()


def test_recognition_first_page_is_adopted_and_printed_page_edits_share_it(
    application: QApplication, tmp_path: Path
) -> None:
    # 用户症状：识别结果按正文首页 30 换算，工作台却仍按自动检测的 4 显示和反算。
    from pdf_book_tool.domain.toc import TocCandidate

    _manager, workflow, job_id, source = _job(tmp_path, body_pages=100)
    dialog = TocWorkbenchDialog(job_id, source, workflow)
    dialog.editor.set_candidates([TocCandidate("原条目", 1, 1, None, "test")])
    try:
        dialog.first_page_spin.blockSignals(True)
        dialog.first_page_spin.setValue(4)
        dialog.first_page_spin.blockSignals(False)
        dialog._first_page_user_edited = False
        run = dialog._workflow.ocr_text_directory(dialog._job_id) / "run-20261011-140715"
        run.mkdir(parents=True)
        (run / "summary.json").write_text('{"first_page": 30}', encoding="utf-8")

        dialog._recognition_done((
            (TocCandidate("第二章", 1, 50, None, "vertical-cloud"),),
            "vertical-cloud",
            "识别出 1 条",
        ))

        assert dialog.first_page == 30
        assert dialog.editor.tree.topLevelItem(0).text(3) == "21"
        assert "识别用的 30（已自动采用）" in dialog.status_label.text()
        assert "本机检测曾给出" in dialog.status_label.text()
        assert "正文首页 = PDF 第 30 页" in dialog.preview_caption.text()

        item = dialog.editor.tree.topLevelItem(0)
        item.setText(3, "50")
        assert dialog.editor.candidates()[0].page == 79
        assert dialog.viewer.page_number == 79
        item.setText(2, "50")
        assert dialog.editor.candidates()[0].page == 50
        assert dialog.viewer.page_number == 50
    finally:
        dialog.close()


def test_manual_first_page_is_not_overwritten_by_saved_recognition_result(
    application: QApplication, tmp_path: Path
) -> None:
    # 用户症状：已经手动校正正文首页后，新的识别结果不能悄悄改回自动值。
    from pdf_book_tool.domain.toc import TocCandidate

    dialog = _reviewed_dialog(tmp_path)
    try:
        dialog.first_page_spin.setValue(7)
        run = dialog._workflow.ocr_text_directory(dialog._job_id) / "run-20261011-140715"
        run.mkdir(parents=True)
        (run / "summary.json").write_text('{"first_page": 30}', encoding="utf-8")
        dialog._recognition_done((
            (TocCandidate("第二章", 1, 50, None, "vertical-cloud"),),
            "vertical-cloud",
            "识别出 1 条",
        ))
        assert dialog.first_page == 7
    finally:
        dialog.close()


def test_workbench_and_splitters_remain_user_resizable(
    application: QApplication, tmp_path: Path
) -> None:
    # 用户症状：工作台或左右分割区域被固定尺寸后，最大化也无法重新布局。
    dialog = _reviewed_dialog(tmp_path)
    try:
        assert dialog.minimumWidth() < 1440
        assert dialog.minimumHeight() < 940
        assert dialog.page_splitter.isEnabled()
        assert dialog.left_splitter.isEnabled()
    finally:
        dialog.close()


def test_an_out_of_range_entry_page_is_reported_instead_of_jumping(
    application: QApplication, tmp_path: Path
) -> None:
    from pdf_book_tool.domain.toc import TocCandidate

    dialog = _reviewed_dialog(tmp_path)
    try:
        dialog.editor.set_candidates(
            [TocCandidate(title="错页码", level=1, page=999, confidence=None, source="manual")]
        )
        dialog.editor.tree.setCurrentItem(dialog.editor.tree.topLevelItem(0))
        application.processEvents()

        assert "超出" in dialog.preview_caption.text()
        assert dialog.goto_spin.value() == 1, "越界时不应把预览跳走"
    finally:
        dialog.close()


def test_clicking_a_listed_page_highlights_its_entry(
    application: QApplication, tmp_path: Path
) -> None:
    dialog = _reviewed_dialog(tmp_path)
    try:
        # PDF 第 3 页 = 第 2 条（其 page 字段就是 3）
        target = next(
            row
            for row in range(dialog.page_list.count())
            if int(dialog.page_list.item(row).data(Qt.ItemDataRole.UserRole)) == 3
        )
        dialog.page_list.setCurrentRow(target)
        application.processEvents()

        assert dialog.editor.selected_rows == [1]
        assert dialog.goto_spin.value() == 3
        assert "目录页候选" in dialog.preview_caption.text()
    finally:
        dialog.close()


def test_bulk_level_and_page_adjustments(application: QApplication, tmp_path: Path) -> None:
    dialog = _reviewed_dialog(tmp_path)
    editor = dialog.editor
    try:
        editor.mark_all_reviewed()
        assert all(item.reviewed for item in editor.candidates())

        editor.bulk_level_spin.setValue(3)
        editor._bulk_level(selected=False)

        assert [item.level for item in editor.candidates()] == [3, 3, 3, 3]
        assert not any(item.reviewed for item in editor.candidates()), "批量改动后必须重新校对"
        assert "全部条目" in editor.bulk_status_label.text()

        editor.tree.clearSelection()
        for row in (0, 1):
            editor.tree.topLevelItem(row).setSelected(True)
        assert editor.selected_rows == [0, 1]

        editor.bulk_page_spin.setValue(1)
        editor._bulk_pages(1, selected=True)

        assert [item.page for item in editor.candidates()] == [2, 4, 12, 25]
        assert "2 条选中行" in editor.bulk_status_label.text()

        editor._bulk_pages(-1, selected=False)

        # 只有前两行被 +1 过，所以全部 −1 后是 [1, 3, 11, 24]。
        assert [item.page for item in editor.candidates()] == [1, 3, 11, 24]
    finally:
        dialog.close()


def test_bulk_actions_need_a_selection_and_respect_the_page_ceiling(
    application: QApplication, tmp_path: Path
) -> None:
    dialog = _reviewed_dialog(tmp_path)
    editor = dialog.editor
    try:
        editor.tree.clearSelection()

        editor._bulk_level(selected=True)
        assert "请先在表格里选中" in editor.bulk_status_label.text()

        # 书的页数上限（32）由工作台写进编辑器，越界的批量位移应被拒绝。
        assert editor.shift_pages(999) == 0
        assert [item.page for item in editor.candidates()] == [1, 3, 12, 25]
        assert editor.shift_pages(-1) == 3, "第 1 页不能再减（会变成 0）"
        assert [item.page for item in editor.candidates()] == [1, 2, 11, 24]
    finally:
        dialog.close()


def test_ai_audit_applies_titles_and_checked_pending_changes(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pdf_book_tool.domain.toc import TocCandidate
    from pdf_book_tool.services.ocr.toc_audit import AuditOutcome, PendingChange

    secrets = _StubSecrets()
    manager = JobManager(JobStore(tmp_path / "jobs"))
    source = _book(tmp_path / "book.pdf")
    job_id = manager.create(source).id
    workflow = PdfWorkflow(manager, optimizer=None)
    settings = AppSettings(
        ocr=OcrSettings(
            engine="local-text",
            vision_api_base_url="https://api.example.com/v1",
            vision_model="qwen-vl-max",
            vision_secret_reference="ref-1",
        )
    )
    dialog = TocWorkbenchDialog(
        job_id, source, workflow, settings=settings, secret_store=secrets
    )
    monkeypatch.setattr(
        "pdf_book_tool.ui.toc_workbench_dialog.QMessageBox.question",
        lambda *_a, **_k: QMessageBox.StandardButton.Yes,
    )
    calls: list[tuple] = []

    def fake_audit(  # noqa: ANN202
        candidates,
        *,
        pdf=None,
        first_page=1,
        page_count=None,
        settings,
        api_key,
        on_progress=None,
    ):
        calls.append((tuple(candidates), settings.model, api_key, first_page, pdf))
        if on_progress is not None:
            on_progress("正在本机核对页码（读每一页的页眉/页脚）…")
            on_progress("正在校对第 1/1 批（第 1-2 条，共 2 条）…")
        merged = tuple(
            TocCandidate(
                title=f"修正后的标题{index + 1}",
                level=item.level,
                page=item.page,
                confidence=None,
                source="ai-audit",
            )
            for index, item in enumerate(candidates)
        )
        pending = (
            PendingChange(
                kind="page",
                index=1,
                title=merged[1].title,
                current="PDF 第 5 页（印刷 3）",
                suggested="PDF 第 9 页（印刷 7）",
                reason="PDF 第 9 页的页眉/页脚确实印着 7。",
                verified=True,
                page=9,
            ),
            PendingChange(
                kind="remove",
                index=0,
                title=merged[0].title,
                current="PDF 第 3 页（印刷 1）",
                suggested="删除这一条",
                reason="AI 认为这条不是目录条目。",
            ),
        )
        return AuditOutcome(
            candidates=merged,
            anchors=(),
            pending=pending,
            notes="AI 修正了 2 条标题、0 条层级。另有 2 条页码建议（已勾选 1 条＝本机核验通过）。",
            raw="{}",
        )

    reviewed: list[tuple] = []

    class _StubAuditDialog:
        """替掉真实模态窗口：它只是把收到的建议交回来。"""

        def __init__(self, pending, parent=None) -> None:  # noqa: ANN001
            self.pending = tuple(pending)

        def exec(self):  # noqa: ANN201
            reviewed.append(self.pending)
            return QDialog.DialogCode.Accepted

        def accepted(self):  # noqa: ANN201
            return self.pending

    monkeypatch.setattr("pdf_book_tool.ui.toc_workbench_dialog.audit_toc", fake_audit)
    monkeypatch.setattr(
        "pdf_book_tool.ui.toc_workbench_dialog.TocAuditDialog", _StubAuditDialog
    )
    try:
        dialog.editor.set_candidates(
            [
                TocCandidate(title="第一章　导论 ⋯⋯", level=1, page=3, confidence=None, source="text-layer"),
                TocCandidate(title="一、问题的提出 ......", level=2, page=5, confidence=None, source="text-layer"),
            ]
        )

        dialog._audit_toc()
        assert dialog._audit_worker is not None
        assert dialog._audit_worker.wait(15000)
        application.processEvents()

        assert calls and calls[0][1] == "qwen-vl-max"
        assert calls[0][2] == "secret-for-ref-1", "密钥从密钥库按引用取"
        assert calls[0][3] == dialog.first_page and str(calls[0][4]).endswith("book.pdf")
        assert reviewed and len(reviewed[0]) == 2, "待确认建议要进审核窗口"
        # 已核验的页码被采纳、删除建议被采纳：剩下一条，页码 9。
        assert [item.title for item in dialog.editor.candidates()] == ["修正后的标题2"]
        assert [item.page for item in dialog.editor.candidates()] == [9]
        assert "已应用你勾选的 2 项" in dialog.status_label.text()
        assert "本机核验通过" in dialog.status_label.text()
        assert dialog.undo_audit_button.isEnabled() is True

        # 真实运行时计时器每 600ms 把分批进度刷到状态栏
        dialog._flush_progress()
        assert "第 1/1 批" in dialog.status_label.text(), "分批进度要显示出来"

        dialog._undo_audit()

        assert [item.title for item in dialog.editor.candidates()] == [
            "第一章　导论 ⋯⋯",
            "一、问题的提出 ......",
        ]
        assert dialog.undo_audit_button.isEnabled() is False
    finally:
        dialog.close()


def test_ai_audit_leaves_everything_alone_when_the_review_is_rejected(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pdf_book_tool.domain.toc import TocCandidate
    from pdf_book_tool.services.ocr.toc_audit import AuditOutcome, PendingChange

    _manager, workflow, job_id, source = _job(tmp_path)
    settings = AppSettings(
        ocr=OcrSettings(
            engine="local-text",
            vision_api_base_url="https://api.example.com/v1",
            vision_model="qwen-vl-max",
            vision_secret_reference="ref-1",
        )
    )
    dialog = TocWorkbenchDialog(
        job_id, source, workflow, settings=settings, secret_store=_StubSecrets()
    )
    monkeypatch.setattr(
        "pdf_book_tool.ui.toc_workbench_dialog.QMessageBox.question",
        lambda *_a, **_k: QMessageBox.StandardButton.Yes,
    )

    def fake_audit(candidates, **kwargs):  # noqa: ANN001, ANN003, ANN202
        return AuditOutcome(
            candidates=tuple(candidates),
            anchors=(),
            pending=(
                PendingChange(
                    kind="page",
                    index=0,
                    title=candidates[0].title,
                    current="PDF 第 3 页",
                    suggested="PDF 第 9 页",
                    reason="仅 AI 判断",
                ),
            ),
            notes="AI 没有改动任何标题或层级。另有 1 条页码建议。",
            raw="{}",
        )

    class _RejectingDialog:
        def __init__(self, pending, parent=None) -> None:  # noqa: ANN001
            self.pending = tuple(pending)

        def exec(self):  # noqa: ANN201
            return QDialog.DialogCode.Rejected

    monkeypatch.setattr("pdf_book_tool.ui.toc_workbench_dialog.audit_toc", fake_audit)
    monkeypatch.setattr(
        "pdf_book_tool.ui.toc_workbench_dialog.TocAuditDialog", _RejectingDialog
    )
    try:
        dialog.editor.set_candidates(
            [
                TocCandidate(title="第一章　导论", level=1, page=3, confidence=None, source="text-layer"),
                TocCandidate(title="第二章　综述", level=1, page=12, confidence=None, source="text-layer"),
            ]
        )
        before = dialog.editor.candidates()
        dialog._audit_toc()
        assert dialog._audit_worker is not None and dialog._audit_worker.wait(15000)
        application.processEvents()

        assert [item.page for item in dialog.editor.candidates()] == [item.page for item in before]
        assert "都没有应用" in dialog.status_label.text()
    finally:
        dialog.close()


def test_ai_audit_needs_a_bound_endpoint(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(
        "pdf_book_tool.ui.toc_workbench_dialog.QMessageBox.warning",
        lambda _parent, _title, text: warnings.append(text),
    )
    dialog = _reviewed_dialog(tmp_path)
    try:
        dialog._audit_toc()

        assert warnings and "远程识别" in warnings[0]
        assert dialog._audit_worker is None, "未绑定 API 时不应发起调用"
    finally:
        dialog.close()


def test_recognition_brackets_the_local_service(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Auto-start before recognition, auto-stop afterwards (only what we started)."""

    from pdf_book_tool.services.ocr import skill_toc as skill_toc_module
    from pdf_book_tool.services.ocr.skill_toc import ROUTE_AUTO, TocExtraction
    from pdf_book_tool.services.ocr.local_service import ServiceOutcome

    _manager, workflow, job_id, source = _job(tmp_path)
    settings = AppSettings(
        ocr=OcrSettings(
            engine="auto",
            paddle_vl_server_url="http://127.0.0.1:8118/v1",
            auto_start_local_service=True,
            stop_local_service_after_use=True,
        )
    )
    dialog = TocWorkbenchDialog(job_id, source, workflow, settings=settings)
    events: list[str] = []

    def fake_start(url, **_kwargs):
        events.append("start")
        return ServiceOutcome(True, True, "started")

    def fake_stop(**_kwargs):
        events.append("stop")
        return True, "stopped"

    def fake_recognise(**_kwargs):
        events.append("recognise")
        return TocExtraction(
            candidates=(), source="local-paddleocr-vl", route=ROUTE_AUTO
        )

    monkeypatch.setattr(
        "pdf_book_tool.ui.toc_workbench_dialog.ensure_local_service_running", fake_start
    )
    monkeypatch.setattr("pdf_book_tool.ui.toc_workbench_dialog.stop_local_service", fake_stop)
    monkeypatch.setattr(skill_toc_module, "recognise", fake_recognise)
    try:
        dialog._recognise(ROUTE_AUTO)
    finally:
        dialog.close()

    assert events == ["start", "recognise", "stop"]


def test_recognition_leaves_a_service_we_did_not_start(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Already running (or the toggle is off) -> never stop it."""

    from pdf_book_tool.services.ocr import skill_toc as skill_toc_module
    from pdf_book_tool.services.ocr.skill_toc import ROUTE_AUTO, TocExtraction
    from pdf_book_tool.services.ocr.local_service import ServiceOutcome

    _manager, workflow, job_id, source = _job(tmp_path)
    settings = AppSettings(
        ocr=OcrSettings(
            engine="auto",
            paddle_vl_server_url="http://127.0.0.1:8118/v1",
            auto_start_local_service=True,
            stop_local_service_after_use=True,
        )
    )
    dialog = TocWorkbenchDialog(job_id, source, workflow, settings=settings)
    events: list[str] = []

    monkeypatch.setattr(
        "pdf_book_tool.ui.toc_workbench_dialog.ensure_local_service_running",
        lambda url, **kwargs: ServiceOutcome(True, False, "already running"),
    )
    monkeypatch.setattr(
        "pdf_book_tool.ui.toc_workbench_dialog.stop_local_service",
        lambda **kwargs: (events.append("stop"), (True, "stopped"))[1],
    )
    monkeypatch.setattr(
        skill_toc_module,
        "recognise",
        lambda **kwargs: TocExtraction(candidates=(), source="local-paddleocr-vl", route=ROUTE_AUTO),
    )
    try:
        dialog._recognise(ROUTE_AUTO)
    finally:
        dialog.close()

    assert events == [], "a service the user started must be left running"


def test_recognition_skips_service_management_when_disabled(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """auto_start_local_service=False -> no start call at all."""

    from pdf_book_tool.services.ocr import skill_toc as skill_toc_module
    from pdf_book_tool.services.ocr.skill_toc import ROUTE_AUTO, TocExtraction

    _manager, workflow, job_id, source = _job(tmp_path)
    settings = AppSettings(
        ocr=OcrSettings(
            engine="auto",
            paddle_vl_server_url="http://127.0.0.1:8118/v1",
            auto_start_local_service=False,
        )
    )
    dialog = TocWorkbenchDialog(job_id, source, workflow, settings=settings)
    calls: list[str] = []

    monkeypatch.setattr(
        "pdf_book_tool.ui.toc_workbench_dialog.ensure_local_service_running",
        lambda url, **kwargs: calls.append("start"),
    )
    monkeypatch.setattr(
        skill_toc_module,
        "recognise",
        lambda **kwargs: TocExtraction(candidates=(), source="local-paddleocr-vl", route=ROUTE_AUTO),
    )
    try:
        dialog._recognise(ROUTE_AUTO)
    finally:
        dialog.close()

    assert calls == []


def test_the_japanese_route_asks_before_using_the_cloud_model(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Consent defaults to No; saying Yes enables the text cleanup."""

    _manager, workflow, job_id, source = _job(tmp_path)
    settings = AppSettings(
        ocr=OcrSettings(
            engine="auto",
            vision_api_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
            vision_model="qwen-flash",
            vision_secret_reference="vision-key",
        )
    )
    dialog = TocWorkbenchDialog(job_id, source, workflow, settings=settings)
    asked: list[str] = []

    def answer(_parent, title, text, *args, **kwargs):
        asked.append(title)
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", answer)
    try:
        assert dialog._japanese_llm_cleanup is False, "默认必须是不同意"
        assert dialog._ask_japanese_cleanup() is True
        assert dialog._japanese_llm_cleanup is True
    finally:
        dialog.close()

    assert asked, "应该弹过一次同意窗"


def test_no_vision_api_means_no_question(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _manager, workflow, job_id, source = _job(tmp_path)
    dialog = TocWorkbenchDialog(job_id, source, workflow, settings=AppSettings())

    def boom(*_args, **_kwargs):
        raise AssertionError("没绑定云端大模型就不该弹窗")

    monkeypatch.setattr(QMessageBox, "question", boom)
    try:
        assert dialog._ask_japanese_cleanup() is False
        assert dialog._japanese_llm_cleanup is False
    finally:
        dialog.close()


def test_consent_reaches_the_recognition_call(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With consent the run passes the flag + key; without it, neither."""

    from pdf_book_tool.services.ocr import skill_toc as skill_toc_module
    from pdf_book_tool.services.ocr.skill_toc import ROUTE_JAPANESE, TocExtraction

    seen: list[dict] = []

    def fake_recognise(**kwargs):
        seen.append(kwargs)
        return TocExtraction(candidates=(), source="ndlocr-text-llm", route=ROUTE_JAPANESE)

    monkeypatch.setattr(skill_toc_module, "recognise", fake_recognise)

    for consent, expected in ((True, True), (False, False)):
        _manager, workflow, job_id, source = _job(tmp_path)
        settings = AppSettings(
            ocr=OcrSettings(
                engine="auto",
                vision_api_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
                vision_model="qwen-flash",
                vision_secret_reference="vision-key",
            )
        )
        dialog = TocWorkbenchDialog(job_id, source, workflow, settings=settings)
        dialog._secrets = type(
            "Store", (), {"load": lambda _self, _reference: "sk-test"}
        )()
        dialog._japanese_llm_cleanup = consent
        try:
            dialog._recognise(ROUTE_JAPANESE)
        finally:
            dialog.close()
        assert seen[-1]["japanese_llm_cleanup"] is expected, seen[-1]
        assert seen[-1]["llm_model"] == ("qwen-flash" if expected else None)
