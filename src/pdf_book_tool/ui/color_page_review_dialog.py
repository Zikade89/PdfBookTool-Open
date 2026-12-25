"""Colour-page review: see what stayed colour, compare pages, and correct it.

The dialog lists the pages the optimizer kept as colour and the pages it
replaced with the monochrome rebuild, shows the source and candidate rendering
of the selected page side by side, and rebuilds the candidate from an explicit
decision when the user disagrees with the automatic one.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import fitz
from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices, QImage, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from pdf_book_tool.services.color_pages import PageDecision, describe_reason
from pdf_book_tool.services.workflow import ColorPageReview
from pdf_book_tool.ui.task_worker import WorkflowTask

THUMBNAIL_WIDTH = 250
THUMBNAIL_DPI = 120


from pdf_book_tool.ui.window_geometry import configure_resizable_window


class ColorPageReviewDialog(QDialog):
    """Show, compare and correct which pages of a candidate PDF stayed colour."""

    def __init__(
        self,
        review: ColorPageReview,
        workflow: object,
        *,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._workflow = workflow
        self._worker: WorkflowTask | None = None
        self._thumbnails: dict[tuple[str, int], QPixmap] = {}

        self.setWindowTitle("彩色页核对")
        self.resize(1000, 720)
        self.setSizeGripEnabled(True)
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        layout = QVBoxLayout(self)

        self.summary_label = QLabel(self)
        self.summary_label.setObjectName("colorPageSummary")
        self.summary_label.setWordWrap(True)
        layout.addWidget(self.summary_label)

        self.note_label = QLabel(self)
        self.note_label.setObjectName("colorPageNote")
        self.note_label.setWordWrap(True)
        layout.addWidget(self.note_label)

        columns = QHBoxLayout()
        columns.addWidget(self._build_kept_column(), 1)

        transfers = QVBoxLayout()
        transfers.addStretch(1)
        self.keep_button = QPushButton("◀ 改为保留彩色", self)
        self.keep_button.setObjectName("keepColorButton")
        self.keep_button.setToolTip("把选中页改为保留原页（彩色）")
        self.keep_button.clicked.connect(self._mark_keep)
        transfers.addWidget(self.keep_button)
        self.replace_button = QPushButton("改为替换黑白 ▶", self)
        self.replace_button.setObjectName("replaceColorButton")
        self.replace_button.setToolTip("把选中页改为使用黑白重建页")
        self.replace_button.clicked.connect(self._mark_replace)
        transfers.addWidget(self.replace_button)
        transfers.addStretch(1)
        columns.addLayout(transfers)

        columns.addWidget(self._build_replaced_column(), 1)
        layout.addLayout(columns, 1)

        self.preview_group = self._build_preview(layout)
        layout.addWidget(self.preview_group)

        controls = QHBoxLayout()
        self.suspicious_only = QCheckBox("只看可疑页", self)
        self.suspicious_only.setObjectName("suspiciousOnlyCheck")
        self.suspicious_only.setToolTip("只列出判定色度接近自动阈值的页")
        self.suspicious_only.toggled.connect(self._refresh_lists)
        controls.addWidget(self.suspicious_only)

        self.keep_all_button = QPushButton("全部保留彩色", self)
        self.keep_all_button.setObjectName("keepAllButton")
        self.keep_all_button.clicked.connect(lambda: self._set_all(keep=True))
        controls.addWidget(self.keep_all_button)
        self.replace_all_button = QPushButton("全部替换黑白", self)
        self.replace_all_button.setObjectName("replaceAllButton")
        self.replace_all_button.clicked.connect(lambda: self._set_all(keep=False))
        controls.addWidget(self.replace_all_button)
        self.reset_button = QPushButton("重置为原始判定", self)
        self.reset_button.setObjectName("resetColorPagesButton")
        self.reset_button.clicked.connect(self._reset_decisions)
        controls.addWidget(self.reset_button)

        self.open_candidate_button = QPushButton("打开候选 PDF", self)
        self.open_candidate_button.clicked.connect(self._open_candidate)
        controls.addWidget(self.open_candidate_button)
        controls.addStretch(1)
        layout.addLayout(controls)

        footer = QHBoxLayout()
        self.status_label = QLabel(self)
        self.status_label.setObjectName("colorPageStatus")
        self.status_label.setWordWrap(True)
        footer.addWidget(self.status_label, 1)

        self.apply_button = QPushButton("应用修正并重新核验", self)
        self.apply_button.setObjectName("applyColorCorrectionButton")
        self.apply_button.setToolTip("按当前决定重新生成候选 PDF（不会重新渲染黑白页）")
        self.apply_button.clicked.connect(self._apply_corrections)
        footer.addWidget(self.apply_button)

        self.button_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, parent=self)
        self.button_box.rejected.connect(self.reject)
        self.button_box.accepted.connect(self.accept)
        footer.addWidget(self.button_box)
        layout.addLayout(footer)

        self.set_review(review)

    # ------------------------------------------------------------------ layout

        configure_resizable_window(self, key="color_page_review_dialog")

    def _build_kept_column(self) -> QWidget:
        container = QGroupBox("保留彩色（原页）", self)
        box = QVBoxLayout(container)
        self.kept_list = QListWidget(container)
        self.kept_list.setObjectName("keptPageList")
        self.kept_list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self.kept_list.currentItemChanged.connect(lambda *_: self._update_preview())
        box.addWidget(self.kept_list)
        return container

    def _build_replaced_column(self) -> QWidget:
        container = QGroupBox("已替换为黑白（重建页）", self)
        box = QVBoxLayout(container)
        self.replaced_list = QListWidget(container)
        self.replaced_list.setObjectName("replacedPageList")
        self.replaced_list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self.replaced_list.currentItemChanged.connect(lambda *_: self._update_preview())
        box.addWidget(self.replaced_list)
        return container

    def _build_preview(self, layout: QVBoxLayout) -> QGroupBox:
        container = QGroupBox("选中页对照（左：源文件原页　右：当前候选页）", self)
        box = QHBoxLayout(container)
        self.source_preview = QLabel(container)
        self.source_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.candidate_preview = QLabel(container)
        self.candidate_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        box.addWidget(self.source_preview, 1)
        box.addWidget(self.candidate_preview, 1)
        layout.addWidget(container)
        return container

    # ------------------------------------------------------------------- state

    @property
    def review(self) -> ColorPageReview:
        """The decision currently shown, including any unsaved edits."""

        return self._review

    @property
    def changed(self) -> bool:
        """True when the pending decision differs from the saved candidate."""

        return self.kept_pages() != self._original_kept

    def kept_pages(self) -> set[int]:
        """Return the pages currently marked as kept in colour."""

        return {decision.page for decision in self._review.decisions if decision.kept}

    def set_review(self, review: ColorPageReview) -> None:
        """Display *review* as the new baseline and rebuild both lists."""

        self._base_review = review
        self._overrides: dict[int, bool] = {}
        self._review = review
        self._original_kept = set(review.kept_pages)
        self._thumbnails.clear()
        self.note_label.setText(review.note)
        self.preview_group.setTitle(
            "选中页对照（左：源文件原页　右：当前候选页 "
            f"{review.candidate.name}）"
        )
        self._refresh_lists()

    def _rebuild_review(self) -> None:
        """Fold the pending per-page overrides into the displayed review."""

        if not self._overrides:
            self._review = self._base_review
            return
        decisions = tuple(
            replace(
                decision,
                source="original"
                if self._overrides.get(decision.page, decision.kept)
                else "replacement",
                reason="manual-keep"
                if self._overrides.get(decision.page, decision.kept)
                else "manual-replace",
            )
            if decision.page in self._overrides
            else decision
            for decision in self._base_review.decisions
        )
        self._review = replace(self._base_review, decisions=decisions)

    def _refresh_lists(self) -> None:
        """Rebuild both lists, keeping the current decision visible and sorted."""

        suspicious_only = self.suspicious_only.isChecked()
        self.kept_list.clear()
        self.replaced_list.clear()
        kept = [item for item in self._review.decisions if item.kept and (item.suspicious or not suspicious_only)]
        replaced = [
            item for item in self._review.decisions if not item.kept and (item.suspicious or not suspicious_only)
        ]
        # Most doubtful first: kept pages with the lowest colour ratio, replaced
        # pages with the highest one.
        kept.sort(key=lambda item: (item.color_ratio if item.color_ratio is not None else 1.0))
        replaced.sort(key=lambda item: -(item.color_ratio or 0.0))
        for decision in kept:
            self._append(self.kept_list, decision)
        for decision in replaced:
            self._append(self.replaced_list, decision)
        self._update_summary()
        self._update_preview()
        self._update_apply_state()

    def _append(self, widget: QListWidget, decision: PageDecision) -> None:
        item = QListWidgetItem(self._describe(decision))
        item.setData(Qt.ItemDataRole.UserRole, decision.page)
        if decision.suspicious:
            item.setForeground(Qt.GlobalColor.darkYellow)
        item.setToolTip(describe_reason(decision.reason))
        widget.addItem(item)

    @staticmethod
    def _describe(decision: PageDecision) -> str:
        ratio = "—" if decision.color_ratio is None else f"{decision.color_ratio:.4f}"
        marker = "　⚠ 可疑" if decision.suspicious else ""
        origin = "　[手动]" if decision.manual else "　[推断]" if decision.inferred else ""
        return f"第 {decision.page} 页　　色度 {ratio}{marker}{origin}"

    @staticmethod
    def _page_of(item: QListWidgetItem | None) -> int:
        return -1 if item is None else int(item.data(Qt.ItemDataRole.UserRole))

    def _update_summary(self) -> None:
        decisions = self._review.decisions
        kept = sum(1 for item in decisions if item.kept)
        suspicious = sum(1 for item in decisions if item.suspicious)
        self.summary_label.setText(
            f"共 {len(decisions)} 页：保留彩色 {kept} 页，替换为黑白 {len(decisions) - kept} 页，"
            f"其中可疑 {suspicious} 页。当前列表显示 "
            f"{self.kept_list.count()} / {self.replaced_list.count()} 条。"
        )

    def _update_apply_state(self) -> None:
        changed = self.kept_pages() != self._original_kept
        self.apply_button.setEnabled(changed and self._review.correction_available)
        if not self._review.correction_available:
            self.status_label.setText("无法直接修正：" + self._review.note)
        elif changed:
            self.status_label.setText("已修改判定，点击右侧按钮重新生成候选 PDF。")
        else:
            self.status_label.setText("尚未修改判定。")

    # ---------------------------------------------------------------- editing

    def _selected_pages(self, widget: QListWidget) -> list[int]:
        return [self._page_of(item) for item in widget.selectedItems()]

    def _mark_keep(self) -> None:
        self._override_selection(self.replaced_list, self.kept_list, keep=True)

    def _mark_replace(self) -> None:
        self._override_selection(self.kept_list, self.replaced_list, keep=False)

    def _override_selection(
        self, source: QListWidget, destination: QListWidget, *, keep: bool
    ) -> None:
        """Re-decide the selected pages and move them to *destination*."""

        pages = self._selected_pages(source)
        if not pages:
            return
        for page in pages:
            self._overrides[page] = keep
        self._rebuild_review()
        self._refresh_lists()
        self._reload_selected(destination, pages)

    def _set_all(self, *, keep: bool) -> None:
        for decision in self._base_review.decisions:
            self._overrides[decision.page] = keep
        self._rebuild_review()
        self._refresh_lists()

    def _reset_decisions(self) -> None:
        self._overrides = {}
        self._rebuild_review()
        self._refresh_lists()

    def _reload_selected(self, widget: QListWidget, pages: list[int]) -> None:
        wanted = set(pages)
        for row in range(widget.count()):
            item = widget.item(row)
            if self._page_of(item) in wanted:
                item.setSelected(True)
                widget.setCurrentItem(item)
                break

    # --------------------------------------------------------------- preview

    def _update_preview(self) -> None:
        page_number = self._page_of(self.kept_list.currentItem())
        if page_number < 0:
            page_number = self._page_of(self.replaced_list.currentItem())
        if page_number < 0:
            self.source_preview.clear()
            self.candidate_preview.clear()
            return
        self.source_preview.setPixmap(self._thumbnail(self._base_review.source, page_number))
        self.candidate_preview.setPixmap(
            self._thumbnail(self._base_review.candidate, page_number)
        )

    def _thumbnail(self, pdf: Path, page_number: int) -> QPixmap:
        key = (str(pdf), page_number)
        cached = self._thumbnails.get(key)
        if cached is not None:
            return cached
        pixmap = render_page_thumbnail(pdf, page_number)
        if pixmap is not None:
            self._thumbnails[key] = pixmap
        return pixmap if pixmap is not None else QPixmap()

    def _open_candidate(self) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._base_review.candidate)))

    # ------------------------------------------------------------- correction

    def _apply_corrections(self) -> None:
        kept = self.kept_pages()
        self.apply_button.setEnabled(False)
        self.status_label.setText("正在按当前判定重新生成候选 PDF（不重新渲染黑白页）…")
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        self._worker = WorkflowTask(
            lambda: self._workflow.apply_color_page_corrections(
                self._base_review.job_id, kept
            ),
            parent=self,
        )
        self._worker.completed.connect(self._correction_succeeded)
        self._worker.failed.connect(self._correction_failed)
        self._worker.start()

    def _correction_succeeded(self, review: object) -> None:
        QApplication.restoreOverrideCursor()
        if not isinstance(review, ColorPageReview):
            return
        self.set_review(review)
        self.status_label.setText(
            f"已重新生成并核验通过：{review.candidate}\n"
            "请在 PDF 阅读器中确认后，再执行“识别并添加目录”。"
        )

    def _correction_failed(self, message: str) -> None:
        QApplication.restoreOverrideCursor()
        self.status_label.setText("修正失败。")
        self._update_apply_state()
        QMessageBox.warning(self, "修正失败", message)


def render_page_thumbnail(pdf: Path, page_number: int, *, width: int = THUMBNAIL_WIDTH) -> QPixmap | None:
    """Render one page of *pdf* as a scaled preview, or ``None`` when unavailable."""

    try:
        with fitz.open(Path(pdf)) as document:
            if not 1 <= page_number <= document.page_count:
                return None
            page = document.load_page(page_number - 1)
            scale = THUMBNAIL_DPI / 72
            pixmap = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
            image = QImage.fromData(pixmap.tobytes("png"), "PNG")
    except Exception:  # noqa: BLE001 - a missing preview must not break the dialog
        return None
    if image.isNull():
        return None
    return QPixmap.fromImage(image).scaledToWidth(
        width, Qt.TransformationMode.SmoothTransformation
    )
