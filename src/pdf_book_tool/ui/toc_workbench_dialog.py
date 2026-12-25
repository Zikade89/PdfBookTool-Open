"""目录工作台：识别目录页与正文首页，跑本地/远程 OCR，校对后写入书签。

流程与“彩色页核对”一致：打开一个窗口 → 自动给出建议（目录页、正文第一页）→
允许人工指定与修正 → 识别结果进入可编辑表格 → 全部确认后才写入书签。
识别方式在这里可以临时切换，默认值来自「设置」。
"""

from __future__ import annotations

import shutil
import json
import tempfile
import threading
import time
from datetime import datetime
from dataclasses import replace
from pathlib import Path

import fitz
from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QAbstractSpinBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from pdf_book_tool.domain.provider_settings import ProviderSettings, is_loopback_url
from pdf_book_tool.domain.toc import TocCandidate
from pdf_book_tool.services.app_settings import AppSettings, AppSettingsStore, OcrSettings
from pdf_book_tool.services.ocr import skill_toc
from pdf_book_tool.services.ocr.run_lock import OcrBusyError, RunLock, acquire_run_lock
from pdf_book_tool.services.ocr.openai_compatible import (
    OpenAICompatibleOcrProvider,
    build_request_manifest,
)
from pdf_book_tool.services.ocr.skill_toc import (
    ROUTE_AUTO,
    ROUTE_CLOUD,
    ROUTE_JAPANESE,
    ROUTE_LOCAL_VL,
    ROUTE_VERTICAL,
    SkillPaths,
    TocOcrCancelled,
    TocOcrError,
)
from pdf_book_tool.services.ocr.local_engines import check_local_ocr
from pdf_book_tool.services.ocr.local_service import (
    DEFAULT_START_SCRIPT,
    ensure_local_service_running,
    stop_local_service,
)
from pdf_book_tool.services.ocr.toc_audit import AuditOutcome, apply_pending, audit_toc
from pdf_book_tool.services.ocr.vertical_toc import (
    DEFAULT_VERTICAL_MODEL,
    correct_entries,
    recognise_vertical_toc,
    structure_transcript,
)
from pdf_book_tool.services.toc_pages import detect_toc_pages, read_text_layer_entries
from pdf_book_tool.services.series_toc import sort_volume_paths
from pdf_book_tool.services.toc_status import (
    StatusTracker,
    StatusUpdate,
    describe_engine,
)
from pdf_book_tool.ui.ocr_consent_dialog import OcrConsentDialog
from pdf_book_tool.ui.page_viewer import PageViewer
from pdf_book_tool.ui.task_worker import WorkflowTask
from pdf_book_tool.ui.toc_audit_dialog import TocAuditDialog
from pdf_book_tool.ui.toc_text_editor import TocTextEditor, parse_entries
from pdf_book_tool.ui.toc_editor import TocEditor
from pdf_book_tool.ui.series_split_dialog import SeriesSplitDialog

ENGINE_ORDER = (
    ROUTE_AUTO,
    ROUTE_LOCAL_VL,
    ROUTE_JAPANESE,
    ROUTE_VERTICAL,
    ROUTE_CLOUD,
    "local-text",
    "vision-api",
)
ENGINE_LABEL = {
    ROUTE_AUTO: "自动：本机 PaddleOCR-VL，失败再用云端 API",
    ROUTE_LOCAL_VL: "本机 PaddleOCR-VL（只用本机模型，不回落到云端）",
    ROUTE_JAPANESE: "日文/竖排/多栏：优先本机 NDLOCR",
    ROUTE_VERTICAL: "竖排/古籍：云端视觉 OCR + 专用提示词整理",
    ROUTE_CLOUD: "云端 PaddleOCR API（需要 Token）",
    "local-text": "本地文本层（最快，扫描件无效）",
    "vision-api": "视觉大模型 API（OpenAI 兼容）",
}
REMOTE_ENGINES = (ROUTE_CLOUD, "vision-api", ROUTE_VERTICAL)
VISION_OUTPUT_DPI = 150
LIST_SCAN_LIMIT = 40


from pdf_book_tool.ui.window_geometry import configure_resizable_window


class TocWorkbenchDialog(QDialog):
    """One window for TOC pages, recognition, correction and bookmark writing."""

    def __init__(
        self,
        job_id: str,
        pdf: Path,
        workflow: object,
        *,
        settings: AppSettings | None = None,
        secret_store: object | None = None,
        settings_store: AppSettingsStore | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._job_id = job_id
        self._pdf = Path(pdf)
        self._workflow = workflow
        self._settings = settings or AppSettings()
        self._settings_store = settings_store or AppSettingsStore()
        self._secrets = secret_store
        self._worker: WorkflowTask | None = None
        self._run_lock: RunLock | None = None
        self._audit_worker: WorkflowTask | None = None
        self._structure_worker: WorkflowTask | None = None
        self._correction_worker: WorkflowTask | None = None
        self._correction_snapshot: tuple[TocCandidate, ...] = ()
        self._correction_pages: tuple[int, ...] = ()
        # 用户在弹窗里同意过「切不出条目就把 NDLOCR 文本交给云端大模型」吗（默认不同意）
        self._japanese_llm_cleanup = False
        self._audit_snapshot: tuple = ()
        self._cancel = threading.Event()
        self._progress_line = ""
        # 云端「正在调用」期间用来显示已用秒数（并保证结束时把进度条文字换回来）
        self._busy_base = ""
        self._busy_since: float | None = None
        self._scans: list = []
        self._tracker: StatusTracker | None = None
        self._status: StatusUpdate | None = None
        self._syncing = False
        self._preview_page = 0
        self._preview_frozen = False
        self._page_count = 0
        self._ocr_pending_cleanup: set[Path] = set()
        self._latest_text_run: Path | None = None
        self._first_page_user_edited = False
        self._applying_first_page = False
        self._detected_first_page: int | None = None
        self._recognition_first_page: int | None = None

        self.setWindowTitle("识别并添加目录")
        # 窗口可自由拉伸/最大化，内部区域用分割条调整（见 _build_page_group）。
        self.setSizeGripEnabled(True)
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        layout = QVBoxLayout(self)

        self.header_label = QLabel(self)
        self.header_label.setObjectName("tocWorkbenchHeader")
        self.header_label.setWordWrap(True)
        layout.addWidget(self.header_label)
        # 中文换行标签的最小宽度会顶宽整个窗口，给个可收缩下限。
        for wrapped in (self.header_label,):
            wrapped.setMinimumWidth(160)

        # 左列：目录页/识别方式 + 校对编辑区；右列：整块预览（纵向占满）
        self.editor = TocEditor((), self)
        self.editor.write_bookmarks_button.setText("写入并核验书签")
        self.editor.write_bookmarks_button.clicked.connect(self._write_reviewed)
        self.editor.tree.itemSelectionChanged.connect(self._preview_selected_entry)
        # 表格内改印刷页/PDF 页后，当前条目的预览也必须跟着新的 PDF 页走。
        self.editor.tree.itemChanged.connect(lambda *_: self._preview_selected_entry())
        self.editor.reRecogniseRequested.connect(self._re_recognise_selected)
        self.reRecogniseEngineCombo = self.editor.re_recognise_engine_combo
        saved_recorrect = self.editor.re_recognise_engine_combo.findData(self._settings.ocr.recorrect_engine)
        self.editor.re_recognise_engine_combo.setCurrentIndex(max(0, saved_recorrect))
        self.editor.re_recognise_engine_combo.currentIndexChanged.connect(self._recorrect_engine_changed)
        self.editor.set_auto_sort_by_page(self._settings.ocr.auto_sort_by_page)
        self.editor.auto_sort_check.toggled.connect(self._auto_sort_by_page_changed)

        self.text_editor = TocTextEditor(self)
        self.text_editor.text.cursorPositionChanged.connect(self._preview_text_line)
        self.tabs = QTabWidget(self)
        self.tabs.setObjectName("tocModeTabs")
        self.tabs.addTab(self.editor, "表格模式（逐条核对）")
        self.tabs.addTab(self.text_editor, "文本模式（批量录入 / 页码整体调整）")
        self.tabs.currentChanged.connect(self._mode_changed)

        upper = QWidget(self)
        upper_layout = QVBoxLayout(upper)
        upper_layout.setContentsMargins(0, 0, 0, 0)
        upper_layout.addWidget(self._build_page_group())
        upper_layout.addWidget(self._build_engine_group())

        self.left_splitter = QSplitter(Qt.Orientation.Vertical, self)
        self.left_splitter.setChildrenCollapsible(False)
        self.left_splitter.addWidget(upper)
        self.left_splitter.addWidget(self.tabs)
        self.left_splitter.setStretchFactor(0, 1)
        self.left_splitter.setStretchFactor(1, 1)
        self.left_splitter.setSizes([360, 460])

        left_pane = QWidget(self)
        left_layout = QVBoxLayout(left_pane)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.addWidget(self.left_splitter, 1)

        self.page_splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.page_splitter.setChildrenCollapsible(False)
        self.page_splitter.addWidget(left_pane)
        self.page_splitter.addWidget(self._build_preview_panel())
        self.page_splitter.setStretchFactor(0, 1)
        self.page_splitter.setStretchFactor(1, 1)
        self.page_splitter.setSizes([680, 740])
        layout.addWidget(self.page_splitter, 1)

        layout.addLayout(self._build_footer())

        self._progress_timer = QTimer(self)
        self._progress_timer.setInterval(600)
        self._progress_timer.timeout.connect(self._flush_progress)
        self._describe_pdf()
        self.detect_pages()
        self._adopt_saved_first_page()

        configure_resizable_window(self, key="toc_workbench", default_size=(1440, 940),
                                   splitters={"left_splitter": self.left_splitter,
                                              "page_splitter": self.page_splitter})

    # ------------------------------------------------------------------ layout

    def _build_page_group(self) -> QGroupBox:
        group = QGroupBox("目录页与正文首页", self)
        left = QVBoxLayout(group)

        row = QHBoxLayout()
        self.detect_button = QPushButton("自动识别目录页", group)
        self.detect_button.setObjectName("detectTocPagesButton")
        self.detect_button.clicked.connect(self.detect_pages)
        row.addWidget(self.detect_button)

        self.extra_pages_edit = QLineEdit(group)
        self.extra_pages_edit.setObjectName("extraTocPagesEdit")
        self.extra_pages_edit.setPlaceholderText("补充目录页，例如 5,6 或 5-7")
        row.addWidget(self.extra_pages_edit, 1)
        left.addLayout(row)

        self.page_list = QListWidget(group)
        self.page_list.setObjectName("tocPageList")
        self.page_list.currentItemChanged.connect(lambda *_: self._update_preview())
        left.addWidget(self.page_list, 1)

        first_row = QHBoxLayout()
        first_row.addWidget(QLabel("正文第一页（印刷第 1 页）位于 PDF 第", group))
        self.first_page_spin = QSpinBox(group)
        self.first_page_spin.setObjectName("firstPageSpin")
        self.first_page_spin.setRange(1, 100000)
        self.first_page_spin.valueChanged.connect(self._first_page_changed)
        self.editor.set_first_page(self.first_page_spin.value())
        first_row.addWidget(self.first_page_spin)
        first_row.addWidget(QLabel("页", group))
        self.page_count_label = QLabel(group)
        self.page_count_label.setMinimumWidth(120)
        first_row.addWidget(self.page_count_label, 1)
        left.addLayout(first_row)

        self.notes_label = QLabel(group)
        self.notes_label.setObjectName("tocDetectionNotes")
        self.notes_label.setWordWrap(True)
        self.notes_label.setMinimumWidth(160)
        left.addWidget(self.notes_label)
        return group

    def _build_preview_panel(self) -> QGroupBox:
        """整块右侧：预览占满纵向高度，可缩放/拖动。"""

        panel = QGroupBox("页面预览", self)
        column = QVBoxLayout(panel)

        goto_row = QHBoxLayout()
        self.preview_prev_page_button = QPushButton("◀ 上一页", panel)
        self.preview_prev_page_button.setObjectName("previewPrevPageButton")
        self.preview_prev_page_button.clicked.connect(lambda: self._change_preview_page(-1))
        goto_row.addWidget(self.preview_prev_page_button)
        goto_row.addWidget(QLabel("预览 PDF 第", panel))
        self.goto_spin = QSpinBox(panel)
        self.goto_spin.setObjectName("tocPreviewPageSpin")
        self.goto_spin.setRange(1, 100000)
        self.goto_spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.goto_spin.setMinimumWidth(100)
        self.goto_spin.valueChanged.connect(self._goto_page)
        goto_row.addWidget(self.goto_spin)
        goto_row.addWidget(QLabel("页", panel))
        self.preview_next_page_button = QPushButton("下一页 ▶", panel)
        self.preview_next_page_button.setObjectName("previewNextPageButton")
        self.preview_next_page_button.clicked.connect(lambda: self._change_preview_page(1))
        goto_row.addWidget(self.preview_next_page_button)
        self.freeze_preview_button = QPushButton("固定此页", panel)
        self.freeze_preview_button.setObjectName("freezePreviewButton")
        self.freeze_preview_button.setCheckable(True)
        self.freeze_preview_button.toggled.connect(self._toggle_preview_freeze)
        goto_row.addWidget(self.freeze_preview_button)
        goto_row.addStretch()
        column.addLayout(goto_row)

        self.preview_caption = QLabel(
            "点左边的条目（或把光标移到文本模式的某一行），这里会跳到它对应的页。", panel
        )
        self.preview_caption.setObjectName("tocPreviewCaption")
        self.preview_caption.setWordWrap(True)
        self.preview_caption.setMinimumWidth(160)
        column.addWidget(self.preview_caption)

        self.viewer = PageViewer(panel)
        self.viewer.setObjectName("tocPageViewer")
        column.addWidget(self.viewer, 1)
        self._update_preview_nav_buttons()
        return panel

    def _mode_changed(self, index: int) -> None:
        """表格 ↔ 文本：把一边的编辑结果同步到另一边。"""

        if index == 1:
            candidates = self.editor.candidates()
            self.text_editor.set_entries(candidates)
            self.text_editor.status_label.setText(
                f"已从表格载入 {len(candidates)} 行；"
                "TAB / Shift+TAB 调级数，Ctrl+↑ / Ctrl+↓ 移行，改完切回表格即生效。"
            )
            return
        self._apply_text_edits()

    def _apply_text_edits(self) -> None:
        """Parse the text tab and push it into the table (no-op when unchanged)."""

        entries = self.text_editor.entries()
        if not entries:
            return
        previous = self.editor.candidates()
        if len(previous) == len(entries):
            # 行数一致时保留“已校对”状态：只把内容替换成文本模式的结果。
            merged = tuple(
                new
                if (new.title, new.level, new.page) != (old.title, old.level, old.page)
                else replace(new, reviewed=old.reviewed)
                for new, old in zip(entries, previous)
            )
        else:
            merged = entries
        self.editor.set_candidates(merged)
        self.status_label.setText(f"已应用文本修改：{len(merged)} 条。{self.text_editor.status_label.text()}")

    def _sync_active_mode(self) -> None:
        """Flush the text tab into the table before anything reads the table."""

        if getattr(self, "tabs", None) is not None and self.tabs.currentIndex() == 1:
            self._apply_text_edits()

    def _preview_text_line(self) -> None:
        """Text mode: moving the caret previews that line's page."""

        if getattr(self, "tabs", None) is None or self.tabs.currentIndex() != 1:
            return
        if self._syncing or self._preview_frozen:
            return
        cursor = self.text_editor.text.textCursor()
        parsed = parse_entries(cursor.block().text())
        if not parsed:
            return
        entry = parsed[0]
        if entry.page is None or not 1 <= entry.page <= max(1, getattr(self, "_page_count", 0)):
            return
        self._syncing = True
        try:
            caption = (
                f"文本第 {cursor.blockNumber() + 1} 行「{entry.title}」"
                f"→ PDF 第 {entry.page} 页（{self._entry_where(entry.page)}）"
            )
            current = self.viewer.page_number or self._preview_page
            if entry.page == current:
                self.preview_caption.setText(caption)
            else:
                self._show_page(entry.page, caption=caption)
        finally:
            self._syncing = False

    def _fixed_caption(self, page_number: int) -> str:
        return f"已固定在第 {int(page_number)} 页——取消「固定此页」后才会跟着跳转"

    def _toggle_preview_freeze(self, frozen: bool) -> None:
        self._preview_frozen = bool(frozen)
        page = self.viewer.page_number or self._preview_page or self.goto_spin.value()
        if frozen:
            self.preview_caption.setText(self._fixed_caption(page))
            return
        self.preview_caption.setText("已取消固定，预览恢复跟随当前条目。")
        if self.tabs.currentIndex() == 1:
            self._preview_text_line()
        else:
            self._preview_selected_entry()

    def _change_preview_page(self, delta: int) -> None:
        current = self.viewer.page_number or self.goto_spin.value()
        target = max(1, min(max(1, self._page_count), int(current) + int(delta)))
        self._syncing = True
        try:
            self._show_page(target, caption=f"PDF 第 {target} 页")
            if self._preview_frozen:
                self.preview_caption.setText(self._fixed_caption(target))
            else:
                self._select_page_in_list(target)
                self._select_entry_for_page(target)
        finally:
            self._syncing = False

    def _update_preview_nav_buttons(self) -> None:
        if not hasattr(self, "preview_prev_page_button"):
            return
        page = self.viewer.page_number or self.goto_spin.value()
        self.preview_prev_page_button.setEnabled(page > 1)
        self.preview_next_page_button.setEnabled(page < max(1, self._page_count))

    def _entry_where(self, page: int) -> str:
        printed = int(page) - self.first_page + 1
        return (
            f"= 印刷第 {printed} 页"
            if printed >= 1
            else f"在正文首页（PDF 第 {self.first_page} 页）之前"
        )

    def _build_engine_group(self) -> QGroupBox:
        group = QGroupBox("识别方式", self)
        outer = QVBoxLayout(group)
        row = QHBoxLayout()
        self.engine_combo = QComboBox(group)
        self.engine_combo.setObjectName("tocEngineCombo")
        for engine in ENGINE_ORDER:
            self.engine_combo.addItem(ENGINE_LABEL[engine], engine)
        default_engine = self._settings.ocr.engine or ROUTE_AUTO
        index = self.engine_combo.findData(default_engine)
        self.engine_combo.setCurrentIndex(index if index >= 0 else 0)
        row.addWidget(QLabel("本次使用：", group))
        row.addWidget(self.engine_combo, 1)

        self.start_button = QPushButton("开始识别", group)
        self.start_button.setObjectName("startTocRecognitionButton")
        self.start_button.clicked.connect(self.start_recognition)
        row.addWidget(self.start_button)

        self.cancel_button = QPushButton("取消识别", group)
        self.cancel_button.setObjectName("cancelTocRecognitionButton")
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self._request_cancel)
        row.addWidget(self.cancel_button)
        outer.addLayout(row)

        status_row = QHBoxLayout()
        self.engine_status_label = QLabel("尚未开始识别。", group)
        self.engine_status_label.setObjectName("tocEngineStatus")
        self.engine_status_label.setWordWrap(True)
        self.engine_status_label.setMinimumWidth(160)
        status_row.addWidget(self.engine_status_label, 1)
        self.progress_bar = QProgressBar(group)
        self.progress_bar.setObjectName("tocProgressBar")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(True)
        self.progress_bar.setFixedWidth(280)
        self.progress_bar.setVisible(False)
        status_row.addWidget(self.progress_bar)
        outer.addLayout(status_row)
        return group

    def _build_footer(self) -> QHBoxLayout:
        row = QHBoxLayout()
        self.add_row_button = QPushButton("手动添加一行", self)
        self.add_row_button.setObjectName("addTocRowButton")
        self.add_row_button.clicked.connect(self._add_row)
        row.addWidget(self.add_row_button)

        self.remove_row_button = QPushButton("删除选中行", self)
        self.remove_row_button.setObjectName("removeTocRowButton")
        self.remove_row_button.clicked.connect(self._remove_rows)
        row.addWidget(self.remove_row_button)

        self.audit_button = QPushButton("AI 校对目录…", self)
        self.audit_button.setObjectName("tocAuditButton")
        self.audit_button.setToolTip(
            "把整份目录交给 AI 校对标题、层级、页码与增删；"
            "页码建议先经本机页眉/页脚核验，改页码与增删都要你在下一步勾选"
        )
        self.audit_button.clicked.connect(self._audit_toc)
        row.addWidget(self.audit_button)

        self.undo_audit_button = QPushButton("撤销 AI 校对", self)
        self.undo_audit_button.setObjectName("tocUndoAuditButton")
        self.undo_audit_button.setEnabled(False)
        self.undo_audit_button.clicked.connect(self._undo_audit)
        row.addWidget(self.undo_audit_button)

        self.recognized_text_button = QPushButton("识别文本…", self)
        self.recognized_text_button.setObjectName("tocRecognizedTextButton")
        self.recognized_text_button.clicked.connect(self._show_recognized_text)
        row.addWidget(self.recognized_text_button)

        self.structure_text_button = QPushButton("整理识别文本…", self)
        self.structure_text_button.setObjectName("tocStructureTextButton")
        self.structure_text_button.setToolTip(
            "把这次识别留下的原文交给文本模型整理成条目（OCR 认出了文字、但程序切不出条目时用；"
            "本机 PaddleOCR-VL 与云端 PaddleOCR 的原文都适用）"
        )
        self.structure_text_button.clicked.connect(self._structure_recognized_text)
        row.addWidget(self.structure_text_button)

        self.series_split_button = QPushButton("套书分册拆分…", self)
        self.series_split_button.setObjectName("seriesSplitButton")
        self.series_split_button.clicked.connect(self._open_series_split)
        row.addWidget(self.series_split_button)

        self.status_label = QLabel(self)
        self.status_label.setObjectName("tocWorkbenchStatus")
        self.status_label.setWordWrap(True)
        row.addWidget(self.status_label, 1)

        self.close_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, parent=self)
        self.close_box.rejected.connect(self.reject)
        row.addWidget(self.close_box)
        return row

    def _open_series_split(self) -> None:
        entries = self.editor.candidates()
        if not any(not entry.page_pending for entry in entries):
            QMessageBox.warning(self, "无法拆分套书", "当前表格还没有有效页码的目录条目。")
            return
        selected, _filter = QFileDialog.getOpenFileNames(
            self, "选择同套书的其他分册 PDF", str(self._pdf.parent), "PDF 文件 (*.pdf)"
        )
        if not selected:
            return
        paths = sort_volume_paths((self._pdf, *(Path(path) for path in selected)))
        try:
            dialog = SeriesSplitDialog(self._pdf, self.first_page, entries, paths, self)
        except Exception as exc:
            QMessageBox.warning(self, "分册拆分失败", str(exc))
            return
        dialog.exec()

    # ------------------------------------------------------------------- input

    def _describe_pdf(self) -> None:
        try:
            with fitz.open(self._pdf) as document:
                self._page_count = document.page_count
        except Exception as exc:  # noqa: BLE001 - reported in the header
            self._page_count = 0
            self.header_label.setText(f"无法打开 PDF：{exc}")
            return
        self.header_label.setText(
            f"源文件：{self._pdf}\n共 {self._page_count} 页。"
            "先确认目录页与“正文第一页”的位置，再选择识别方式。"
        )
        self.goto_spin.setRange(1, max(1, self._page_count))
        self.editor.set_page_ceiling(self._page_count)

    def _first_page_changed(self, value: int) -> None:
        if not self._applying_first_page:
            self._first_page_user_edited = True
        self.editor.set_first_page(value)
        self._update_page_count_label()
        self._preview_selected_entry()

    def detect_pages(self) -> None:
        """Fill the page list and the first-page box with the detector's proposal."""

        try:
            detection = detect_toc_pages(self._pdf, scan_limit=LIST_SCAN_LIMIT)
        except Exception as exc:  # noqa: BLE001 - shown to the user
            self.notes_label.setText(f"目录页自动识别失败：{exc}")
            return
        self._scans = list(detection.scans)
        self.page_list.clear()
        for scan in self._scans:
            item = QListWidgetItem(f"第 {scan.page} 页　{scan.snippet}")
            item.setData(Qt.ItemDataRole.UserRole, scan.page)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(
                Qt.CheckState.Checked
                if scan.page in detection.toc_pages
                else Qt.CheckState.Unchecked
            )
            self.page_list.addItem(item)
        self._detected_first_page = max(1, detection.first_page)
        if not self._first_page_user_edited:
            self._applying_first_page = True
            try:
                self.first_page_spin.setValue(self._detected_first_page)
            finally:
                self._applying_first_page = False
        self.notes_label.setText(detection.notes)
        self._update_page_count_label()
        if self.page_list.count():
            self.page_list.setCurrentRow(0)

    def _saved_first_page(self, run: Path | None = None) -> int | None:
        run = run or self._resolve_text_run()
        if run is None:
            return None
        try:
            payload = json.loads((run / "summary.json").read_text(encoding="utf-8"))
            value = int(payload.get("first_page"))
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            return None
        return value if value >= 1 else None

    def _adopt_saved_first_page(self) -> None:
        """Use the first-page anchor recorded by the recognition run when possible."""

        saved = self._saved_first_page()
        if saved is not None:
            self._adopt_recognition_first_page(saved)

    def _adopt_recognition_first_page(self, first_page: int) -> bool:
        """Adopt a run's anchor unless the user explicitly changed the spin box."""

        first_page = max(1, int(first_page))
        if self._first_page_user_edited:
            return False
        detected = self._detected_first_page
        self._applying_first_page = True
        try:
            self.first_page_spin.setValue(first_page)
        finally:
            self._applying_first_page = False
        note = self._recognition_first_page_note(first_page)
        self.engine_status_label.setText(note)
        self.status_label.setText(note)
        return True

    def _recognition_first_page_note(self, first_page: int) -> str:
        note = f"正文首页：识别用的 {int(first_page)}（已自动采用）"
        if self._detected_first_page is not None and self._detected_first_page != int(first_page):
            note += f"，本机检测曾给出 {self._detected_first_page}"
        return note

    def selected_toc_pages(self) -> tuple[int, ...]:
        """Checked pages plus any pages typed into the extra field."""

        pages = {
            int(self.page_list.item(row).data(Qt.ItemDataRole.UserRole))
            for row in range(self.page_list.count())
            if self.page_list.item(row).checkState() == Qt.CheckState.Checked
        }
        try:
            pages.update(_parse_pages(self.extra_pages_edit.text(), self._page_count))
        except ValueError as exc:
            raise TocOcrError(str(exc)) from exc
        if not pages:
            raise TocOcrError("请至少勾选或填写一个目录页")
        return tuple(sorted(page for page in pages if 1 <= page <= self._page_count))

    @property
    def first_page(self) -> int:
        return int(self.first_page_spin.value())

    def _update_page_count_label(self) -> None:
        printed_last = max(1, self._page_count - self.first_page + 1)
        self.page_count_label.setText(
            f"→ 印刷页 1 对应 PDF 第 {self.first_page} 页，印刷页最多到 {printed_last}"
        )

    def _update_preview(self) -> None:
        """Page list selection → preview that page, and mark its entry."""

        if self._syncing:
            return
        item = self.page_list.currentItem()
        page_number = 0 if item is None else int(item.data(Qt.ItemDataRole.UserRole))
        if not page_number:
            return
        if self._preview_frozen:
            self._select_entry_for_page(page_number)
            return
        self._syncing = True
        try:
            self._show_page(page_number, caption=f"目录页候选：PDF 第 {page_number} 页")
            self._select_entry_for_page(page_number)
        finally:
            self._syncing = False

    def _goto_page(self, page_number: int) -> None:
        """The '预览 PDF 第 N 页' box was edited by the user."""

        if self._syncing:
            return
        self._syncing = True
        try:
            self._show_page(int(page_number), caption=f"PDF 第 {int(page_number)} 页")
            if self._preview_frozen:
                self.preview_caption.setText(self._fixed_caption(int(page_number)))
        finally:
            self._syncing = False

    def _show_page(self, page_number: int, *, caption: str = "") -> None:
        """Show one page in the viewer (out-of-range input is safe)."""

        page_number = int(page_number or 0)
        if not 1 <= page_number <= max(1, self._page_count):
            self.viewer.clear_page()
            return
        if not self.viewer.set_page(self._pdf, page_number):
            self._syncing = False
            self.preview_caption.setText(f"无法渲染 PDF 第 {page_number} 页")
            return
        self._preview_page = page_number
        self._update_preview_nav_buttons()
        if caption:
            self.preview_caption.setText(caption)
        if self.goto_spin.value() != page_number:
            was_syncing = self._syncing
            self._syncing = True
            try:
                self.goto_spin.setValue(page_number)
            finally:
                self._syncing = was_syncing

    def _preview_selected_entry(self) -> None:
        """Clicking an entry row jumps the preview to that entry's PDF page."""

        if self._syncing or self._preview_frozen:
            return
        rows = self.editor.selected_rows
        if not rows:
            return
        index = rows[0]
        candidates = self.editor.candidates()
        if not 0 <= index < len(candidates):
            return
        candidate = candidates[index]
        page = int(candidate.page or 0)
        if not 1 <= page <= max(1, self._page_count):
            self.preview_caption.setText(
                f"第 {index + 1} 条「{candidate.title}」的 PDF 页码 {page} 超出本书共 "
                f"{self._page_count} 页的范围——请修正这一行的页码。"
            )
            return
        self._syncing = True
        try:
            self._show_page(page, caption=self._entry_caption(index, candidate))
            self._select_page_in_list(page)
        finally:
            self._syncing = False

    def _entry_caption(self, index: int, candidate: TocCandidate) -> str:
        """Say which PDF page an entry points at, and what that shows as printed."""

        page = int(candidate.page or 0)
        if candidate.page_pending:
            return f"第 {index + 1} 条「{candidate.title}」→ PDF 页待确认"
        printed = page - self.first_page + 1
        if printed < 1:
            where = f"在正文首页（PDF 第 {self.first_page} 页）之前"
        else:
            where = f"= 印刷第 {printed} 页"
        return (
            f"第 {index + 1} 条「{candidate.title}」→ PDF 第 {page} 页"
            f"（{where}；正文首页 = PDF 第 {self.first_page} 页）"
        )

    def _select_page_in_list(self, page_number: int) -> None:
        """Highlight *page_number* in the scanned page list when it is listed."""

        for row in range(self.page_list.count()):
            if int(self.page_list.item(row).data(Qt.ItemDataRole.UserRole)) == page_number:
                self.page_list.setCurrentRow(row)
                return

    def _select_entry_for_page(self, page_number: int) -> None:
        """Highlight the first entry pointing at *page_number*, if any."""

        for index, candidate in enumerate(self.editor.candidates()):
            if int(candidate.page or 0) == page_number:
                item = self.editor.tree.topLevelItem(index)
                if item is not None:
                    self.editor.tree.setCurrentItem(item)
                return

    def _re_recognise_selected(self) -> None:
        """Re-read all entries on the selected entries' PDF pages with correction context."""

        rows = self.editor.selected_rows
        if not rows:
            QMessageBox.information(self, "请先选择条目", "请先在表格里选中要重识别的条目")
            return
        candidates = self.editor.candidates()
        pages = tuple(sorted({int(candidates[row].page) for row in rows if candidates[row].page is not None}))
        if not pages:
            QMessageBox.warning(self, "无法重识别", "选中的条目没有有效的 PDF 页码")
            return
        if len(pages) > 8:
            QMessageBox.warning(self, "页数过多", "一次最多重识别 8 页，请分批选择。")
            return
        ocr = self._settings.ocr
        engine = str(self.editor.re_recognise_engine_combo.currentData() or ROUTE_VERTICAL)
        engine_name = {
            ROUTE_VERTICAL: "竖排/古籍视觉大模型",
            ROUTE_LOCAL_VL: "本机 PaddleOCR-VL",
            ROUTE_CLOUD: "云端 PaddleOCR API",
        }[engine]
        if engine == ROUTE_CLOUD and not (ocr.cloud_token_reference or "").strip():
            QMessageBox.warning(
                self,
                "未绑定云端 PaddleOCR Token",
                "请先在设置里绑定云端 PaddleOCR Token，再使用云端 PaddleOCR API 重识别。",
            )
            return
        address = (
            (ocr.vertical_api_base_url if engine == ROUTE_VERTICAL else ocr.paddle_vl_server_url)
            or ocr.vision_api_base_url
            or ""
        ).strip()
        if not address:
            QMessageBox.warning(self, "未配置识别接口", "请先在设置里填写对应的识别接口地址。")
            return
        model = (
            (ocr.vertical_model if engine == ROUTE_VERTICAL else ocr.vision_model)
            or DEFAULT_VERTICAL_MODEL
        ).strip()
        reference = (ocr.vision_secret_reference or "").strip()
        api_key = self._load_secret(reference) if reference else ""
        provider_settings = ProviderSettings(
            api_base_url=address, model=model, secret_reference=reference
        )
        self._cancel.clear()
        self._correction_snapshot = candidates
        self._correction_pages = pages
        self.editor.re_recognise_selected_button.setEnabled(False)
        self.cancel_button.setEnabled(True)
        self._correction_engine_name = engine_name
        self._busy(f"正在用 {engine_name} 重识别第 {', '.join(map(str, pages))} 页…")
        self._progress_timer.start()
        self._correction_worker = WorkflowTask(
            lambda report: self._run_recorrection(
                engine, pages, candidates, provider_settings, api_key or "", model, report
            ),
            parent=self,
            with_progress=True,
        )
        self._correction_worker.completed.connect(self._correction_done)
        self._correction_worker.failed.connect(self._correction_failed)
        self._correction_worker.start()

    def _correction_done(self, result: object) -> None:
        self._progress_timer.stop()
        self.editor.re_recognise_selected_button.setEnabled(True)
        self.cancel_button.setEnabled(False)
        self._finish_progress()
        corrected = tuple(result) if isinstance(result, tuple) else ()
        pages = set(self._correction_pages)
        original = self._correction_snapshot
        old_on_pages = [row for row in original if row.page in pages]
        old_keys = [(row.title, row.page) for row in old_on_pages]
        new_keys = [(row.title, row.page) for row in corrected]
        remaining = list(old_keys)
        added = 0
        for key in new_keys:
            if key in remaining:
                remaining.remove(key)
            else:
                added += 1
        deleted = len(remaining)
        corrected_by_page: dict[int, list[TocCandidate]] = {}
        pending_corrected: list[TocCandidate] = []
        for row in corrected:
            if row.page in pages:
                corrected_by_page.setdefault(int(row.page), []).append(row)
            else:
                pending_corrected.append(row)
        merged: list[TocCandidate] = []
        emitted_pages: set[int] = set()
        for row in original:
            if row.page not in pages:
                merged.append(row)
                continue
            page = int(row.page)
            if page in emitted_pages:
                continue
            emitted_pages.add(page)
            merged.extend(corrected_by_page.get(page, ()))
            if pending_corrected:
                merged.extend(pending_corrected)
                pending_corrected = []
        self.editor.set_candidates(merged)
        page_text = "、".join(str(page) for page in self._correction_pages)
        self.status_label.setText(
            f"已用 {self._correction_engine_name} 重识别第 {page_text} 页：{len(corrected)} 条（删除 {deleted} 条、新增 {added} 条）"
        )
        self._note_write_blockers()

    def _correction_failed(self, message: str) -> None:
        self._progress_timer.stop()
        self.editor.re_recognise_selected_button.setEnabled(True)
        self.cancel_button.setEnabled(False)
        self._finish_progress(failed=True)
        self.status_label.setText("AI 校正失败，条目未改动。")
        QMessageBox.warning(self, "AI 校正失败", message)

    def _recorrect_engine_changed(self, _index: int) -> None:
        """Persist the user's correction-route choice immediately."""

        engine = str(self.editor.re_recognise_engine_combo.currentData() or ROUTE_VERTICAL)
        self._settings = replace(
            self._settings, ocr=replace(self._settings.ocr, recorrect_engine=engine)
        )
        self._settings_store.save(self._settings)

    def _auto_sort_by_page_changed(self, enabled: bool) -> None:
        self._settings = replace(
            self._settings, ocr=replace(self._settings.ocr, auto_sort_by_page=enabled)
        )
        self._settings_store.save(self._settings)

    def _run_recorrection(
        self, engine: str, pages: tuple[int, ...], candidates: tuple[TocCandidate, ...],
        provider_settings: ProviderSettings, api_key: str, model: str, report,
    ) -> tuple[TocCandidate, ...]:
        """Run the selected correction route; Paddle routes OCR first, then structure text."""

        selected = tuple(row for row in candidates if row.page in pages)
        if engine == ROUTE_VERTICAL:
            return correct_entries(
                pdf=self._pdf, entries=selected, settings=provider_settings, api_key=api_key,
                model=model, page_count=int(self._page_count or 0) or None, first_page=self.first_page,
                cancel=self._cancel, progress=report,
            )

        ocr = self._settings.ocr
        token = self._load_secret(ocr.cloud_token_reference) if engine == ROUTE_CLOUD else None
        started = self._start_local_service_if_needed(ocr)
        work = Path(tempfile.mkdtemp(prefix="toc-recorrect-"))
        try:
            paths = SkillPaths(
                script=ocr.skill_script or skill_toc.default_script(),
                python=ocr.skill_python or skill_toc.DEFAULT_PYTHON,
                paddle_vl_python=ocr.paddle_vl_python,
                paddle_vl_model_dir=ocr.paddle_vl_model_dir,
                paddle_vl_device=ocr.paddle_vl_device,
                paddle_vl_server_url=ocr.paddle_vl_server_url,
            )
            extraction = skill_toc.recognise(
                pdf=self._pdf, toc_pages=pages, first_page=self.first_page,
                dry_run_json=work / "entries.json", route=engine, paths=paths,
                cloud_token=token, cancel=self._cancel, progress=report,
            )
            if not extraction.raw_text:
                raise TocOcrError("OCR 没有返回可供整理的原文")
            text_url = ocr.vision_api_base_url or provider_settings.api_base_url
            text_model = ocr.vision_model or model
            text_settings = ProviderSettings(
                api_base_url=text_url, model=text_model,
                secret_reference=ocr.vision_secret_reference or "",
            )
            structured = structure_transcript(
                extraction.raw_text, settings=text_settings,
                api_key=(self._load_secret(ocr.vision_secret_reference)
                         if ocr.vision_secret_reference else ""),
                model=text_model, first_page=self.first_page,
                page_count=int(self._page_count or 0) or None,
                correction_context=selected,
                source=(
                    f"paddleocr-vl-corrected:{text_model}"
                    if engine == ROUTE_LOCAL_VL else "paddleocr-cloud-corrected"
                ),
                cancel=self._cancel,
            )
            return structured
        finally:
            self._stop_local_service_if_needed(ocr, started)

    # -------------------------------------------------------------- recognition

    def start_recognition(self) -> None:
        """Ask for consent when needed, then run the selected engine off-thread."""

        try:
            pages = self.selected_toc_pages()
        except TocOcrError as exc:
            QMessageBox.warning(self, "无法识别", str(exc))
            return
        engine = str(self.engine_combo.currentData() or ROUTE_AUTO)
        if engine in REMOTE_ENGINES and not self._confirm_remote(engine, pages):
            return
        if engine in (ROUTE_AUTO, ROUTE_JAPANESE, ROUTE_CLOUD) and not self._confirm_local_ocr(
            engine
        ):
            return
        if engine == ROUTE_JAPANESE:
            self._ask_japanese_cleanup()

        try:
            self._run_lock = acquire_run_lock(
                f"《{self._pdf.stem}》· 第 {', '.join(map(str, pages))} 页"
            )
        except OcrBusyError as exc:
            QMessageBox.warning(self, "已有一个识别任务在运行", str(exc))
            return

        try:
            self._cancel.clear()
            self.start_button.setEnabled(False)
            self.cancel_button.setEnabled(True)
            self.status_label.setText(f"正在识别第 {', '.join(map(str, pages))} 页…")
            self._begin_progress(engine, len(pages))
            self._progress_timer.start()
            self._worker = WorkflowTask(lambda: self._recognise(engine), parent=self)
            self._worker.completed.connect(self._recognition_done)
            self._worker.failed.connect(self._recognition_failed)
            self._worker.start()
        except BaseException:
            self._release_run_lock()
            raise

    def _release_run_lock(self) -> None:
        lock, self._run_lock = self._run_lock, None
        if lock is not None:
            lock.release()

    def closeEvent(self, event) -> None:
        if self._run_lock is not None:
            self._cancel.set()
            if self._worker is not None and self._worker.isRunning():
                if not self._worker.wait(35000):
                    event.ignore()
                    return
            self._release_run_lock()
        super().closeEvent(event)

    def _recognise(self, engine: str) -> tuple[tuple[TocCandidate, ...], str, str]:
        """Run one engine and return (candidates, source label, detail)."""

        pages = self.selected_toc_pages()
        first_page = self.first_page
        self._recognition_first_page = first_page
        if engine == "local-text":
            candidates = read_text_layer_entries(self._pdf, pages, first_page=first_page)
            if not candidates:
                raise TocOcrError(
                    "文本层没有解析出条目（可能是扫描件）：请改用本机 OCR 或视觉 API"
                )
            with fitz.open(self._pdf) as document:
                raw_text = "\n".join(document.load_page(page - 1).get_text("text") for page in pages)
            self._retain_extraction(skill_toc.TocExtraction(candidates, "text-layer", engine,
                                                           raw_text=raw_text), pages, first_page)
            return candidates, "text-layer", f"文本层解析出 {len(candidates)} 条"
        if engine == "vision-api":
            result = self._recognise_with_vision(pages, first_page)
            self._retain_extraction(skill_toc.TocExtraction(result[0], result[1], engine), pages, first_page)
            return result
        if engine == ROUTE_VERTICAL:
            # 指向本机服务时顺带把服务拉起来（与脚本路线同一套起停逻辑）
            ocr = self._settings.ocr
            address = (ocr.vertical_api_base_url or ocr.vision_api_base_url or "").strip()
            local_service = is_loopback_url(address)
            service_started = False
            if local_service:
                service_started = self._start_local_service_if_needed(
                    replace(ocr, paddle_vl_server_url=address)
                )
            try:
                result = self._recognise_vertical(pages, first_page)
            finally:
                if local_service:
                    self._stop_local_service_if_needed(ocr, service_started)
            self._retain_extraction(
                skill_toc.TocExtraction(result[0], result[1], engine, raw_text=result[3]),
                pages,
                first_page,
            )
            return result[0], result[1], result[2]

        ocr = self._settings.ocr
        service_started = self._start_local_service_if_needed(ocr)
        work: Path | None = None
        try:
            paths = SkillPaths(
                script=ocr.skill_script or skill_toc.default_script(),
                python=ocr.skill_python or skill_toc.DEFAULT_PYTHON,
                paddle_vl_python=ocr.paddle_vl_python,
                paddle_vl_pydeps=None,
                paddle_vl_model_dir=ocr.paddle_vl_model_dir,
                paddle_vl_device=ocr.paddle_vl_device,
                paddle_vl_server_url=ocr.paddle_vl_server_url,
            )
            token = self._load_secret(ocr.cloud_token_reference)
            cleanup = engine == ROUTE_JAPANESE and bool(self._japanese_llm_cleanup)
            llm_key = self._load_secret(ocr.vision_secret_reference) if cleanup else None
            # 优先用 workflow 的任务目录，回退到临时目录（测试替身没有这个方法）
            if callable(getattr(self._workflow, "ocr_work_directory", None)):
                work = self._workflow.ocr_work_directory(self._job_id)
                shutil.rmtree(work, ignore_errors=True)
                work.mkdir(parents=True, exist_ok=True)
            else:
                work = Path(tempfile.mkdtemp(prefix="toc-ocr-"))
            extraction = skill_toc.recognise(
                pdf=self._pdf,
                toc_pages=pages,
                first_page=first_page,
                dry_run_json=work / "entries.json",
                route=engine,
                paths=paths,
                cloud_token=token,
                # 没拿到密钥就不启用（免得发一个必然失败的请求）
                japanese_llm_cleanup=cleanup and bool(llm_key),
                llm_api_key=llm_key,
                llm_model=ocr.vision_model if cleanup else None,
                cancel=self._cancel,
                progress=self._record_progress,
                ndlocr_output_dir=work / "ndlocr" if work else None,
            )
            if work is not None:
                self._ocr_pending_cleanup.add(work)
            self._retain_extraction(extraction, pages, first_page)
            return (
                extraction.candidates,
                extraction.source,
                f"{extraction.source} 识别出 {len(extraction.candidates)} 条",
            )
        except (TocOcrError, TocOcrCancelled) as exc:
            # 失败或取消：保留工作目录，其中的 NDLOCR 文本可用于文本模式录入。
            # 异常类型原样保留——用户主动取消不能被报成「识别失败」。
            if work is not None and work.exists():
                raise type(exc)(
                    f"{exc}\n\n（本次识别的中间文件保留在：{work}，"
                    "其中的 NDLOCR 文本可粘进「文本模式」）"
                ) from exc
            raise
        finally:
            # 只有"是我们启动的"才关掉：用户自己开着服务时不动它
            self._stop_local_service_if_needed(ocr, service_started)

    def _start_local_service_if_needed(self, ocr: OcrSettings) -> bool:
        """识别前按需拉起本机推理服务；返回 True 表示这次是我们启动的。"""

        url = ocr.paddle_vl_server_url
        if not url or not ocr.auto_start_local_service:
            return False
        try:
            outcome = ensure_local_service_running(
                url,
                start_script=ocr.local_service_start_script or DEFAULT_START_SCRIPT,
                progress=self._record_progress,
                cancel=self._cancel,
            )
        except Exception as exc:  # noqa: BLE001 - 启不动也要让识别继续（由脚本自己报错）
            self._record_progress(f"启动本机识别服务时出错（继续尝试识别）：{exc}")
            return False
        self._record_progress(outcome.message)
        return outcome.started_by_us

    def _stop_local_service_if_needed(self, ocr: OcrSettings, started_by_us: bool) -> None:
        """识别结束（含失败/取消）后关掉我们启动的服务，把显存还给系统。"""

        if not started_by_us or not ocr.stop_local_service_after_use:
            return
        try:
            stopped, message = stop_local_service(
                start_script=ocr.local_service_start_script or DEFAULT_START_SCRIPT,
                progress=self._record_progress,
            )
        except Exception as exc:  # noqa: BLE001 - 关不掉不该影响识别结果
            self._record_progress(f"关闭本机识别服务时出错：{exc}")
            return
        self._record_progress(message if stopped else f"提示：{message}")

    def _recognise_with_vision(
        self, pages: tuple[int, ...], first_page: int
    ) -> tuple[tuple[TocCandidate, ...], str, str]:
        """Send the rendered TOC pages to the configured OpenAI-compatible API."""

        ocr = self._settings.ocr
        if not (ocr.vision_api_base_url and ocr.vision_model and ocr.vision_secret_reference):
            raise TocOcrError("还没有在设置里绑定视觉 API（地址、模型、密钥）")
        provider_settings = ProviderSettings(
            api_base_url=ocr.vision_api_base_url,
            model=ocr.vision_model,
            secret_reference=ocr.vision_secret_reference,
        )
        manifest = build_request_manifest(provider_settings, pages)
        images = tuple(self._render_page(page) for page in pages)
        provider = OpenAICompatibleOcrProvider(
            provider_settings, api_key=self._load_secret(ocr.vision_secret_reference)
        )
        result = provider.extract(images, approved_manifest=manifest)
        # The model reads the numbers printed in the TOC, so map them the same way
        # the other engines do: pdf_page = printed + first_page - 1.
        # 越界与「没读出页码」的条目**都留着**：越界的页码原值进表格（用户正是靠它
        # 发现「正文第一页」填错了），没页码的标成「待确认」，绝不静默丢弃。
        mapped = tuple(
            TocCandidate(
                title=candidate.title,
                level=max(1, candidate.level),
                page=None if candidate.page is None else candidate.page + first_page - 1,
                confidence=candidate.confidence,
                source="vision-api",
            )
            for candidate in result.candidates
        )
        if not mapped:
            raise TocOcrError("视觉 API 没有返回可用条目")
        if _looks_like_unread_images(self._pdf, pages, mapped):
            raise TocOcrError(
                "视觉 API 返回的条目里一个中文都没有，而这几页目录是中文的——"
                "多半是这个模型不能读图（纯文本模型会凭空编一份目录，看着像成功其实是假的）。"
                "请在「设置 → 远程识别」把模型换成能看图的多模态模型（实测 qwen3-vl-plus 可用），"
                "或改用「竖排/古籍：云端视觉 OCR + 专用提示词」路线。"
            )
        pending = sum(1 for row in mapped if row.page_pending)
        detail = f"视觉 API 识别出 {len(mapped)} 条（已按正文首页换算页码）"
        if pending:
            detail += f"，其中 {pending} 条页码待确认"
        return mapped, "vision-api", detail

    def _recognise_vertical(
        self, pages: tuple[int, ...], first_page: int
    ) -> tuple[tuple[TocCandidate, ...], str, str, str]:
        """竖排/古籍：云端多模态模型逐页读图 + 竖排专用提示词。

        返回 ``(候选条目, 来源标签, 说明, 识别原文)``；识别原文会作为留存件写盘，
        换路线重新识别时旧的那份就不再显示（工作台只看最新一次）。
        """

        ocr = self._settings.ocr
        address = (ocr.vertical_api_base_url or ocr.vision_api_base_url or "").strip()
        if not address:
            raise TocOcrError(
                "「竖排/古籍」需要一个能看图的接口：在「设置 → 远程识别」填"
                "「竖排/古籍识别用地址」（云端 https 地址，或本机服务如 "
                "http://127.0.0.1:8118/v1）"
            )
        model = (ocr.vertical_model or DEFAULT_VERTICAL_MODEL).strip() or DEFAULT_VERTICAL_MODEL
        reference = (ocr.vision_secret_reference or "").strip()
        api_key = self._load_secret(reference) if reference else None
        if not api_key and not is_loopback_url(address):
            raise TocOcrError(
                "云端接口需要密钥：请在「设置 → 远程识别」保存视觉 API 密钥；"
                "指向本机服务（127.0.0.1）时可以不填"
            )
        provider_settings = ProviderSettings(
            api_base_url=address,
            model=model,
            secret_reference=reference,
        )
        result = recognise_vertical_toc(
            pdf=self._pdf,
            toc_pages=pages,
            first_page=first_page,
            settings=provider_settings,
            api_key=api_key,
            model=model,
            page_count=int(self._page_count or 0) or None,
            cancel=self._cancel,
            progress=self._record_progress,
        )
        pending = sum(1 for row in result.candidates if row.page_pending)
        detail = (
            f"{model} 逐页读图识别出 {len(result.candidates)} 条（竖排专用提示词）"
        )
        if pending:
            detail += f"，其中 {pending} 条页码待确认"
        return result.candidates, result.source, detail, result.raw_text

    def _render_page(self, page_number: int) -> bytes:
        with fitz.open(self._pdf) as document:
            page = document.load_page(page_number - 1)
            scale = VISION_OUTPUT_DPI / 72
            pixmap = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
            return pixmap.tobytes("png")

    def _record_progress(self, line: str) -> None:
        """Called from the worker thread; the GUI reads it on a timer."""

        self._progress_line = line
        if self._tracker is not None:
            update = self._tracker.feed(line)
            if update is not None:
                self._status = update

    def _busy(self, label: str) -> None:
        """Indeterminate bar for a one-shot remote call (no page counter)."""

        self.engine_status_label.setText(label)
        self._busy_base = label
        self._busy_since = time.monotonic()
        self.progress_bar.setVisible(True)
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setFormat("正在调用…")

    def _begin_progress(self, engine: str, page_count: int) -> None:
        """Show the engine label and arm the bar for this run."""

        self._tracker = StatusTracker(page_count, engine=engine)
        self._status = None
        self.engine_status_label.setText(
            f"当前引擎：{describe_engine(engine, total_pages=page_count)}"
        )
        self.progress_bar.setVisible(True)
        if engine in ("vision-api", ROUTE_VERTICAL):
            # 逐页调用云端模型：页码进度由状态栏文字给出，进度条用滚动条
            self._busy_base = self.engine_status_label.text()
            self._busy_since = time.monotonic()
            self.progress_bar.setRange(0, 0)
            self.progress_bar.setFormat("正在调用…")
        else:
            self._busy_base = ""
            self._busy_since = None
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(0)
            self.progress_bar.setFormat("%p%")

    def _finish_progress(self, *, failed: bool = False) -> None:
        """Leave the bar in a final state (used when a run ends)."""

        # 一定要把自定义文字换回来：Qt 的 setFormat 在改成确定范围后仍会照原样显示，
        # 于是「跑完」的进度条会满格写着「正在调用…」，看着像卡住了。
        self._busy_since = None
        self._busy_base = ""
        self.progress_bar.setFormat("%p%")
        if failed:
            self.progress_bar.setVisible(False)
            return
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)

    def _flush_progress(self) -> None:
        if self._progress_line:
            if self._busy_since is not None:
                self._busy_base = self._progress_line
            else:
                self.status_label.setText(self._progress_line)
            self._progress_line = ""
        if self._busy_since is not None:
            # 云端一次调用可能要一两分钟：状态栏给个「已用 N 秒」，免得看着像卡死
            elapsed = int(time.monotonic() - self._busy_since)
            self.status_label.setText(f"{self._busy_base}（已用 {elapsed} 秒）")
        update = self._status
        if update is None:
            return
        self._status = None
        engine = update.engine or describe_engine(
            str(self.engine_combo.currentData() or ROUTE_AUTO)
        )
        counted = (
            f"（第 {update.done}/{update.total} 页）" if update.done and update.total else ""
        )
        self.engine_status_label.setText(f"当前引擎：{engine}{counted}")
        if self.progress_bar.maximum() > 0:
            self.progress_bar.setValue(update.percent)

    def _load_secret(self, reference: str | None) -> str | None:
        """读一个已保存的密钥；``None`` 只表示"没配置"，不是错误。

        纯本机路线（本机 vLLM 服务 / 本地模型 / 文本层）根本不需要云端 Token，
        所以不能在没配 Token 时把整条识别流程挡住。
        """

        if not reference:
            return None
        if self._secrets is None:
            raise TocOcrError("没有可用的密钥；请在设置里重新保存 Token/API 密钥")
        return self._secrets.load(reference)  # type: ignore[attr-defined]

    def _ask_japanese_cleanup(self) -> bool:
        """Ask up front whether the NDLOCR *text* may go to the cloud model.

        NDLOCR runs locally; on noisy old-print pages it often produces text but
        no entries.  Sending that text to the cloud model fixes it, but it is a
        remote call, so it only ever happens with an explicit "yes" here
        (default button is "No").
        """

        ocr = self._settings.ocr
        self._japanese_llm_cleanup = False
        if not (ocr.vision_api_base_url and ocr.vision_model and ocr.vision_secret_reference):
            return False  # 没绑定云端大模型就没什么可问的
        answer = QMessageBox.question(
            self,
            "切不出条目时，要不要用云端大模型整理？",
            "「日文/竖排优先」先在本机跑 NDLOCR。\n\n"
            "老印刷体的目录页经常「能认出文字、但切不出条目」。遇到这种情况，"
            f"是否允许把 NDLOCR 识别出的**文本**（只有文字，不发送页面图片）"
            f"发给云端大模型（{ocr.vision_model}）整理成目录条目？\n\n"
            "选「否」＝只在本机处理：会给你 NDLOCR 文本文件，可用「文本模式」逐行录入。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        self._japanese_llm_cleanup = answer == QMessageBox.StandardButton.Yes
        return self._japanese_llm_cleanup

    def _confirm_local_ocr(self, engine: str) -> bool:
        """Warn up front when this machine's local OCR environment is broken.

        Better a question here than a ten-minute run that ends in
        "No reliable TOC entries were recognized".
        """

        ocr = self._settings.ocr
        check = check_local_ocr(
            configured_python=ocr.paddle_vl_python,
            configured_model_dir=ocr.paddle_vl_model_dir,
            deep=True,
        )
        problems: list[str] = []
        # 走本机推理服务时不检查本地模型/显卡，只在服务端准备就绪的前提下去连
        using_server = bool(ocr.paddle_vl_server_url)
        if engine in (ROUTE_AUTO, ROUTE_CLOUD, ROUTE_LOCAL_VL) and not check.paddle_vl_ready and not using_server:
            problems.extend(check.issues)
        if engine == ROUTE_JAPANESE and not check.ndlocr_ready:
            # 把真正的原因（缺模块 / 缺源码 / 没解释器）带出来，别一律说"解释器不存在"
            ndlocr_issues = [issue for issue in check.issues if "NDLOCR" in issue]
            problems.extend(ndlocr_issues or ["NDLOCR 不可用（未检测到可用的本机 NDLOCR 环境）"])
        if not problems:
            return True
        answer = QMessageBox.question(
            self,
            "本机 OCR 环境似乎不可用",
            "检测到：\n- "
            + "\n- ".join(problems)
            + "\n\n仍要开始识别吗？（很可能失败；也可以改用「云端 PaddleOCR API」"
            "（需在设置里绑定 Token）或「本地文本层」）",
        )
        return answer == QMessageBox.StandardButton.Yes

    def _confirm_remote(self, engine: str, pages: tuple[int, ...]) -> bool:
        """Show exactly what leaves the machine before a remote call."""

        ocr = self._settings.ocr
        if engine == ROUTE_VERTICAL:
            address = (ocr.vertical_api_base_url or ocr.vision_api_base_url or "").strip()
            if not address:
                QMessageBox.warning(
                    self,
                    "还没填接口地址",
                    "「竖排/古籍」需要一个能看图的接口：请在「设置 → 远程识别」填"
                    "「竖排/古籍识别用地址」（云端 https 地址，或本机服务 "
                    "http://127.0.0.1:8118/v1 这种）。",
                )
                return False
            loopback = is_loopback_url(address)
            if not loopback and not ocr.vision_secret_reference:
                QMessageBox.warning(
                    self,
                    "未绑定视觉 API",
                    "云端接口要在「设置 → 远程识别」里保存视觉 API 密钥。",
                )
                return False
            model = (ocr.vertical_model or DEFAULT_VERTICAL_MODEL).strip() or DEFAULT_VERTICAL_MODEL
            manifest = build_request_manifest(
                ProviderSettings(
                    api_base_url=address,
                    model=model,
                    secret_reference=(ocr.vision_secret_reference or ""),
                ),
                pages,
            )
            note = (
                "这一步用「竖排/古籍」专用提示词读图（照抄繁体标题、页码看不清就留空）。"
                "上面的地址是**本机推理服务**，图像不会离开这台电脑。"
                if loopback
                else "这一步用「竖排/古籍」专用提示词读图（照抄繁体标题、页码看不清"
                "就留空），图像与提示词都会发到上面的服务；不会发送整本书，只发列出的目录页。"
            )
            dialog = OcrConsentDialog(manifest, note=note, parent=self)
            return dialog.exec() == QDialog.DialogCode.Accepted
        if engine == "vision-api":
            if not (ocr.vision_api_base_url and ocr.vision_model):
                QMessageBox.warning(self, "未绑定视觉 API", "请先在设置里填写视觉 API 地址与模型。")
                return False
            manifest = build_request_manifest(
                ProviderSettings(
                    api_base_url=ocr.vision_api_base_url,
                    model=ocr.vision_model,
                    secret_reference=ocr.vision_secret_reference or "pending",
                ),
                pages,
            )
            dialog = OcrConsentDialog(manifest, parent=self)
            return dialog.exec() == QDialog.DialogCode.Accepted
        answer = QMessageBox.question(
            self,
            "确认使用云端识别",
            f"将把第 {', '.join(map(str, pages))} 页的渲染图片发送到云端 PaddleOCR API。\n"
            "继续吗？",
        )
        return answer == QMessageBox.StandardButton.Yes

    def _recognition_done(self, result: object) -> None:
        self._release_run_lock()
        self._progress_timer.stop()
        self.start_button.setEnabled(True)
        self.cancel_button.setEnabled(False)
        self._finish_progress()
        if not isinstance(result, tuple) or len(result) != 3:
            return
        candidates, source, detail = result
        saved_first_page = self._saved_first_page()
        recognition_first_page = saved_first_page or self._recognition_first_page
        anchor_note = ""
        if recognition_first_page is not None:
            if self._adopt_recognition_first_page(recognition_first_page):
                anchor_note = self._recognition_first_page_note(recognition_first_page)
        self.editor.set_candidates(candidates)
        self.engine_status_label.setText(
            f"识别完成（来源 {source}）" + (f"；{anchor_note}" if anchor_note else "")
        )
        self.status_label.setText(
            f"{detail}（来源 {source}）。请逐条校对：点击下表任意条目，"
            "上方预览会跳到它的对应页；改完勾选“已校对”，再写入书签。"
            + (f" {anchor_note}。" if anchor_note else "")
            + (f" 识别原文留存：{self._latest_text_run}" if self._latest_text_run else "")
        )
        self._note_write_blockers()
        if candidates:
            first = self.editor.tree.topLevelItem(0)
            if first is not None:
                self.editor.tree.setCurrentItem(first)

    def _note_write_blockers(self) -> None:
        """把「为什么还不能写入书签」写到底部状态栏，别让用户对着表格猜。"""

        blocked = self.editor.blocking_reasons
        if not blocked:
            return
        self.status_label.setText(
            self.status_label.text().rstrip() + " 还不能写入书签：" + "；".join(blocked)
        )

    def _recognition_failed(self, message: str) -> None:
        self._release_run_lock()
        self._progress_timer.stop()
        self.start_button.setEnabled(True)
        self.cancel_button.setEnabled(False)
        self._finish_progress(failed=True)
        self.engine_status_label.setText("识别失败。")
        self.status_label.setText("识别失败。")
        QMessageBox.warning(self, "识别失败", message)

    def _request_cancel(self) -> None:
        self._cancel.set()
        self.engine_status_label.setText("正在取消…（会在当前页处理完后停止）")
        if self._busy_since is not None:
            self._busy_base = "正在取消…（会在当前批处理完后停止）"
        self.status_label.setText("正在取消…（会在当前页处理完后停止）")

    # ------------------------------------------------------- AI 校对整份目录

    def _audit_toc(self) -> None:
        """本机核对页码 + 交 AI 校对标题/层级/页码/增删（页码与增删需人工点头）。"""

        self._sync_active_mode()
        candidates = self.editor.candidates()
        if not candidates:
            QMessageBox.information(self, "没有条目", "请先识别出目录条目，再用 AI 校对。")
            return
        ocr = self._settings.ocr
        if not (ocr.vision_api_base_url and ocr.vision_model and ocr.vision_secret_reference):
            QMessageBox.warning(
                self,
                "未绑定 AI 服务",
                "请在「设置 → 远程识别」里填写 API 地址、模型并保存密钥。"
                "AI 校对与「视觉大模型 API」用同一个 OpenAI 兼容接口，"
                "但它只发送目录的文字（标题 + 印刷页码 + 本机核对结论），不发送页面图像。",
            )
            return
        answer = QMessageBox.question(
            self,
            "确认调用 AI 校对目录",
            f"将把 {len(candidates)} 条目录（标题 + 书上印的页码 + 本机页眉/页脚核对结论；"
            f"纯文本，不含页面图像）发送到：\n{ocr.vision_api_base_url}\n"
            f"模型：{ocr.vision_model}\n\n"
            "AI 会修正标题与层级；页码只当作**建议**——本机页眉/页脚核验通过的默认勾选，"
            "其余连同「新增/删除条目」都要你在下一步的「AI 校对结果」里逐条确认，"
            "不会直接改动书签跳转。\n\n继续吗？",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        self._audit_snapshot = tuple(candidates)
        self.audit_button.setEnabled(False)
        self.undo_audit_button.setEnabled(False)
        self._busy(f"正在用 {ocr.vision_model} 校对 {len(candidates)} 条目录…")
        self._progress_timer.start()
        first_page = self.first_page
        page_count = int(getattr(self, "_page_count", 0) or 0)
        self._audit_worker = WorkflowTask(
            lambda: self._run_audit(tuple(candidates), first_page, page_count), parent=self
        )
        self._audit_worker.completed.connect(self._audit_done)
        self._audit_worker.failed.connect(self._audit_failed)
        self._audit_worker.start()

    def _run_audit(
        self, candidates: tuple[TocCandidate, ...], first_page: int, page_count: int
    ) -> object:
        """Worker body: 本机核对页码 + 网络调用都在 GUI 线程之外做。"""

        ocr = self._settings.ocr
        settings = ProviderSettings(
            api_base_url=ocr.vision_api_base_url,
            model=ocr.vision_model,
            secret_reference=ocr.vision_secret_reference,
        )
        return audit_toc(
            candidates,
            pdf=self._pdf,
            first_page=first_page,
            page_count=page_count or None,
            settings=settings,
            api_key=self._load_secret(ocr.vision_secret_reference),
            on_progress=self._record_progress,
        )

    def _audit_done(self, outcome: object) -> None:
        self.audit_button.setEnabled(True)
        self._progress_timer.stop()
        self._finish_progress()
        if not isinstance(outcome, AuditOutcome):
            return
        self.editor.set_candidates(outcome.candidates)
        self.engine_status_label.setText("AI 校对完成")
        notes = outcome.notes
        if outcome.pending:
            notes += " " + self._review_pending(outcome)
        self.status_label.setText(
            notes + "请逐条核对后再写入书签；不满意可点「撤销 AI 校对」。"
        )
        self._note_write_blockers()
        self.undo_audit_button.setEnabled(True)

    def _review_pending(self, outcome: AuditOutcome) -> str:
        """逐条让用户决定页码/增删建议；返回一句结果说明。"""

        dialog = TocAuditDialog(outcome.pending, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return f"「AI 校对结果」里的 {len(outcome.pending)} 项建议都没有应用。"
        accepted = dialog.accepted()
        if not accepted:
            return "你没有勾选任何建议，条目保持原样。"
        merged = apply_pending(outcome.candidates, accepted)
        self.editor.set_candidates(merged)
        return (
            f"已应用你勾选的 {len(accepted)} 项修改"
            f"（共 {len(outcome.pending)} 项建议）。"
        )

    def _audit_failed(self, message: str) -> None:
        self.audit_button.setEnabled(True)
        self._progress_timer.stop()
        self._finish_progress(failed=True)
        self.engine_status_label.setText("AI 校对失败")
        self.status_label.setText("AI 校对失败，条目未改动。")
        QMessageBox.warning(self, "AI 校对失败", message)

    def _undo_audit(self) -> None:
        if not self._audit_snapshot:
            return
        self.editor.set_candidates(self._audit_snapshot)
        self._audit_snapshot = ()
        self.undo_audit_button.setEnabled(False)
        self.status_label.setText("已撤销 AI 校对，恢复为校对前的条目。")

    # ------------------------------------------------------------------ actions

    def _add_row(self) -> None:
        try:
            page = self.selected_toc_pages()[0]
        except TocOcrError:
            page = self.first_page
        self.editor.add_entry(title="新条目（请编辑）", page=page)

    def _remove_rows(self) -> None:
        removed = self.editor.remove_selected()
        if not removed:
            QMessageBox.information(self, "未删除", "请先在表格里选中要删除的行。")

    def _write_reviewed(self) -> None:
        self._sync_active_mode()
        invalid = [
            f"第 {index} 条「{row.title}」：" + ("页码待确认" if row.page_pending else f"PDF 第 {row.page} 页越界")
            for index, row in enumerate(self.editor.candidates(), 1)
            if row.page_pending or (self._page_count and row.page > self._page_count)
        ]
        if invalid:
            QMessageBox.warning(self, "书签未写入", "请先处理这些条目：\n" + "\n".join(invalid[:6]))
            return
        try:
            self._workflow.write_reviewed_toc(self._job_id, self.editor.candidates())
        except Exception as exc:  # noqa: BLE001 - shown to the user
            QMessageBox.warning(self, "书签未写入", str(exc))
            return
        for work in self._ocr_pending_cleanup:
            shutil.rmtree(work, ignore_errors=True)
        self._ocr_pending_cleanup.clear()
        QMessageBox.information(self, "书签已写入", "候选 PDF 已通过页数与书签跳转核验。\n"
                                f"中间文件已删除；识别原文已留存：{self._latest_text_run or '这次识别没有留下文本'}")
        self.accept()

    def _retain_extraction(self, extraction, pages: tuple[int, ...], first_page: int) -> None:
        directory_method = getattr(self._workflow, "ocr_text_directory", None)
        if callable(directory_method):
            root = directory_method(self._job_id)
        else:
            work_method = getattr(self._workflow, "ocr_work_directory", None)
            root = (work_method(self._job_id).parent / "ocr-text" if callable(work_method)
                    else Path(tempfile.gettempdir()) / "pdfbooktool-ocr-text" / self._job_id)
        root.mkdir(parents=True, exist_ok=True)
        run = root / ("run-" + datetime.now().strftime("%Y%m%d-%H%M%S"))
        suffix = 1
        while run.exists():
            run = root / ("run-" + datetime.now().strftime("%Y%m%d-%H%M%S") + f"-{suffix}")
            suffix += 1
        run.mkdir()
        rows = []
        for candidate in extraction.candidates:
            printed = None if candidate.page_pending else candidate.page - first_page + 1
            status = "page_missing" if candidate.page_pending else (
                "out_of_range" if candidate.page > self._page_count else "ok"
            )
            rows.append({"level": candidate.level, "title": candidate.title,
                         "page": candidate.page, "printed_page": printed,
                         "status": status, "source": candidate.source})
        (run / "candidates.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
        if extraction.raw_text:
            (run / "recognized-text.txt").write_text(extraction.raw_text, encoding="utf-8")
        command = list(extraction.command)
        for index, argument in enumerate(command[:-1]):
            if argument == "--paddle-api-token":
                command[index + 1] = "[已隐藏]"
        summary = {"source": extraction.source, "route": extraction.route,
                   "toc_pages": list(pages), "first_page": first_page,
                   "page_count": self._page_count, "entry_count": len(rows),
                   "pending_count": sum(row["status"] == "page_missing" for row in rows),
                   "command": command}
        (run / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        self._latest_text_run = run
        for old in sorted(root.glob("run-*"), reverse=True)[3:]:
            shutil.rmtree(old, ignore_errors=True)

    def _structure_recognized_text(self) -> None:
        """把留存下来的识别原文交给文本模型整理成条目（OCR 认字、但切不出条目时用）。"""

        self._sync_active_mode()
        run = self._resolve_text_run()
        saved_first_page = self._saved_first_page(run)
        if saved_first_page is not None:
            self._adopt_recognition_first_page(saved_first_page)
        text_file = run / "recognized-text.txt" if run else None
        if text_file is None or not text_file.is_file():
            QMessageBox.information(
                self,
                "没有识别文本",
                "这一次识别没有留下原文，先跑一次识别（本机 PaddleOCR-VL、云端 PaddleOCR、"
                "NDLOCR 都会留下原文；纯读图的云端视觉路线不产生文本）。",
            )
            return
        ocr = self._settings.ocr
        if not (ocr.vision_api_base_url and ocr.vision_model):
            QMessageBox.warning(
                self,
                "没有可用的文本模型",
                "整理识别文本要用一个文本模型：请在「设置 → 远程识别」填写视觉 API 地址"
                "与模型（例如 qwen-flash），并保存密钥。",
            )
            return
        text = text_file.read_text(encoding="utf-8")
        answer = QMessageBox.question(
            self,
            "确认用模型整理识别文本",
            f"将把这次识别的原文（{len(text)} 个字符）发送到：\n"
            f"{ocr.vision_api_base_url}\n模型：{ocr.vision_model}\n\n"
            "模型只做一件事：把「标题」和「紧邻它的页码」配成条目（页码找不到就留空）。\n"
            "结果会替换当前表格里的条目，写入书签前仍要你逐条确认。\n\n继续吗？",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        settings = ProviderSettings(
            api_base_url=ocr.vision_api_base_url,
            model=ocr.vision_model,
            secret_reference=ocr.vision_secret_reference or "",
        )
        api_key = self._load_secret(ocr.vision_secret_reference) if ocr.vision_secret_reference else None
        self.structure_text_button.setEnabled(False)
        self._busy(f"正在用 {ocr.vision_model} 整理识别文本…")
        self._progress_timer.start()
        first_page = self.first_page
        page_count = int(self._page_count or 0)
        self._structure_worker = WorkflowTask(
            lambda: structure_transcript(
                text,
                settings=settings,
                api_key=api_key or "",
                model=str(ocr.vision_model),
                first_page=first_page,
                page_count=page_count or None,
            ),
            parent=self,
        )
        self._structure_worker.completed.connect(lambda result: self._structure_done(result, run))
        self._structure_worker.failed.connect(self._structure_failed)
        self._structure_worker.start()

    def _structure_done(self, result: object, run: Path | None) -> None:
        self.structure_text_button.setEnabled(True)
        self._progress_timer.stop()
        self._finish_progress()
        candidates = tuple(result) if isinstance(result, tuple) else ()
        if not candidates:
            return
        self.editor.set_candidates(candidates)
        if run is not None:
            try:
                (run / "structured.json").write_text(
                    json.dumps(
                        [
                            {"title": row.title, "level": row.level, "page": row.page,
                             "confidence": row.confidence}
                            for row in candidates
                        ],
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
            except OSError:
                pass
        pending = sum(1 for row in candidates if row.page_pending)
        self.engine_status_label.setText("识别文本已整理成条目")
        self.status_label.setText(
            f"已从识别文本整理出 {len(candidates)} 条"
            + (f"（其中 {pending} 条页码待确认）" if pending else "")
            + "。请逐条核对后再写入书签。"
        )
        self._note_write_blockers()

    def _structure_failed(self, message: str) -> None:
        self.structure_text_button.setEnabled(True)
        self._progress_timer.stop()
        self._finish_progress(failed=True)
        self.engine_status_label.setText("整理识别文本失败")
        self.status_label.setText("整理识别文本失败，条目未改动。")
        QMessageBox.warning(self, "整理识别文本失败", message)

    def _resolve_text_run(self) -> Path | None:
        """最新一次识别留下的留存目录（换路线后就是新路线的那一份）。

        本窗口里识别过就用刚写的那次；重开窗口时回落到磁盘上最新的 ``run-*``，
        这样「识别文本…」看到的永远是**当前这次识别**的文本，而不是更早的路线。
        """

        candidates: list[Path] = []
        if self._latest_text_run is not None:
            candidates.append(Path(self._latest_text_run))
        directory_method = getattr(self._workflow, "ocr_text_directory", None)
        if callable(directory_method):
            try:
                root = Path(directory_method(self._job_id))
            except Exception:  # noqa: BLE001 - 读不到留存目录不该让按钮失效
                root = None
            if root is not None and root.is_dir():
                candidates.extend(path for path in root.glob("run-*") if path.is_dir())
        existing = [path for path in candidates if path.is_dir()]
        return max(existing, key=lambda path: path.name) if existing else None

    def _show_recognized_text(self) -> None:
        from PySide6.QtWidgets import QPlainTextEdit

        run = self._resolve_text_run()
        text_file = run / "recognized-text.txt" if run else None
        if text_file is None or not text_file.is_file():
            QMessageBox.information(
                self,
                "识别文本",
                "这次识别没有留下文本（有的路线不产生文本，例如只读图的云端识别）。",
            )
            return
        summary = {}
        summary_file = run / "summary.json"
        if summary_file.is_file():
            try:
                summary = json.loads(summary_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                summary = {}
        dialog = QDialog(self)
        dialog.setWindowTitle("识别文本（当前这次识别）")
        dialog.resize(900, 700)
        dialog.setSizeGripEnabled(True)
        dialog.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        layout = QVBoxLayout(dialog)
        caption = f"{text_file}"
        if summary.get("route"):
            caption = f"识别方式：{summary['route']}｜来源：{summary.get('source', '?')}｜{caption}"
        label = QLabel(caption, dialog)
        label.setWordWrap(True)
        label.setMinimumWidth(160)
        layout.addWidget(label)
        viewer = QPlainTextEdit(dialog)
        viewer.setReadOnly(True)
        viewer.setPlainText(text_file.read_text(encoding="utf-8"))
        layout.addWidget(viewer)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, parent=dialog)
        open_button = buttons.addButton("打开所在文件夹", QDialogButtonBox.ButtonRole.ActionRole)
        open_button.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(run))))
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.exec()


def _has_cjk(text: str) -> bool:
    """Whether a string contains any CJK ideograph."""

    return any("\u4e00" <= char <= "\u9fff" for char in str(text))


def _looks_like_unread_images(pdf: Path, pages: tuple[int, ...], candidates) -> bool:  # noqa: ANN001
    """Detect the "model cannot see images" failure without trusting model names.

    纯文本模型收到图像时会**假装**读图：实测部分纯文本模型在竖排目录页上会返回一份
    英文的 Introduction/Background/Methodology 目录。判据是「这几页目录页的文字层
    里明明有中文，模型返回的标题却一个中文都没有」——比猜模型名可靠。
    """

    if not candidates or any(_has_cjk(row.title) for row in candidates):
        # 只要有一条标题带中文，就说明模型确实在看图，不做这个判断
        return False
    try:
        with fitz.open(Path(pdf)) as document:
            text = "".join(
                document.load_page(int(page) - 1).get_text("text")
                for page in pages
                if 1 <= int(page) <= document.page_count
            )
    except Exception:  # noqa: BLE001 - 读不到文本层就不做这个判断
        return False
    return _has_cjk(text)


def _parse_pages(text: str, page_count: int) -> set[int]:
    """Parse ``5,6`` / ``5-7`` style input into PDF page numbers."""

    pages: set[int] = set()
    for token in str(text).replace("，", ",").split(","):
        token = token.strip()
        if not token:
            continue
        if "-" in token:
            start_text, end_text = token.split("-", 1)
            try:
                start, end = int(start_text), int(end_text)
            except ValueError as exc:
                raise ValueError(f"目录页格式无法识别：{token}") from exc
            if end < start:
                raise ValueError(f"目录页范围写反了：{token}")
            pages.update(range(start, end + 1))
            continue
        try:
            pages.add(int(token))
        except ValueError as exc:
            raise ValueError(f"目录页格式无法识别：{token}") from exc
    return pages
