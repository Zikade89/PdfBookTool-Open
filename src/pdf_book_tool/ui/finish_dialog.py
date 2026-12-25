"""Finishing jobs: publish the candidates, replace or save them, then clean up.

Handles one job or a whole multi-selection, so a batch is finished with the same
choices.  All file operations happen in the workflow afterwards; this dialog only
collects decisions and never moves files itself.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QLabel,
    QListWidget,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from pdf_book_tool.services.workflow import FinishPreview


from pdf_book_tool.ui.window_geometry import configure_resizable_window


class FinishDialog(QDialog):
    """Ask what "done" means, for one job or several, and report the choices back."""

    def __init__(
        self,
        previews: FinishPreview | Sequence[FinishPreview],
        *,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._previews = (
            (previews,) if isinstance(previews, FinishPreview) else tuple(previews)
        )
        if not self._previews:
            raise ValueError("至少需要一个已生成候选 PDF 的任务")
        self._save_as: Path | None = None
        self._save_folder: Path | None = None

        self.setWindowTitle("完成处理")
        self.setMinimumWidth(680)
        self.setSizeGripEnabled(True)
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        layout = QVBoxLayout(self)

        if self.batch:
            self._build_batch_summary(layout)
        else:
            self._build_single_summary(layout)

        self.replace_radio = QRadioButton(
            "替换原文件（推荐；每本书的上一版会保留为原文件同级的 backup 子文件夹）"
            if self.batch
            else "替换原文件（推荐；原文件内容会保留在原文件同级的 backup 子文件夹）"
        )
        self.replace_radio.setObjectName("finishReplaceRadio")
        self.replace_radio.setChecked(True)
        self.save_as_radio = QRadioButton(
            "另存到指定文件夹（原文件不动，每本存为 原文件名.completed.pdf）"
            if self.batch
            else "另存为新文件（原文件不动）"
        )
        self.save_as_radio.setObjectName("finishSaveAsRadio")
        choices = QButtonGroup(self)
        choices.addButton(self.replace_radio)
        choices.addButton(self.save_as_radio)
        choices.buttonToggled.connect(self._update_hint_label)
        layout.addWidget(self.replace_radio)
        layout.addWidget(self.save_as_radio)

        self.keep_backup_check = QCheckBox(
            "替换原文件时保留备份（保存在原文件同级的 backup 子文件夹，可随时回退）"
        )
        self.keep_backup_check.setObjectName("finishKeepBackupCheck")
        self.keep_backup_check.setChecked(True)
        self.keep_backup_check.toggled.connect(self._update_hint_label)
        layout.addWidget(self.keep_backup_check)

        self.cleanup_check = QCheckBox(
            "完成后删除这些任务的中间文件（候选 PDF、彩色页判定、optimization-work）"
            if self.batch
            else "完成后删除该任务的中间文件（候选 PDF、彩色页判定、optimization-work）"
        )
        self.cleanup_check.setObjectName("finishCleanupCheck")
        self.cleanup_check.setChecked(True)
        layout.addWidget(self.cleanup_check)

        self.remove_check = QCheckBox(
            "完成后从任务列表移除这些任务" if self.batch else "完成后从任务列表移除该任务"
        )
        self.remove_check.setObjectName("finishRemoveCheck")
        self.remove_check.setChecked(True)
        layout.addWidget(self.remove_check)

        self.hint_label = QLabel(self)
        self.hint_label.setObjectName("finishHintLabel")
        self.hint_label.setWordWrap(True)
        layout.addWidget(self.hint_label)
        self._update_hint_label()

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        self.confirm_button = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.confirm_button.setText(
            f"确认完成这 {len(self._previews)} 个任务" if self.batch else "确认完成"
        )
        self.buttons.accepted.connect(self._accept_if_ready)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

        configure_resizable_window(self, key="finish_dialog")

    # ------------------------------------------------------------------ layout

    def _build_single_summary(self, layout: QVBoxLayout) -> None:
        preview = self._previews[0]
        origin = "已写入书签的候选" if preview.uses_bookmarks else "黑白优化候选"
        summary = QLabel(f"将作为成品的文件（{origin}）：\n{preview.candidate}")
        summary.setWordWrap(True)
        summary.setObjectName("finishCandidateLabel")
        layout.addWidget(summary)

        details = QFormLayout()
        details.addRow("原文件：", QLabel(str(preview.source)))
        details.addRow("替换后成品：", QLabel(str(preview.replace_destination)))
        details.addRow(
            "页数核验：",
            QLabel(f"{preview.report.candidate_page_count} 页，与原文件一致（核验通过）"),
        )
        details.addRow("书签数量：", QLabel(str(preview.report.bookmark_count)))
        details.addRow(
            "无效跳转：",
            QLabel(
                "无"
                if not preview.report.invalid_targets
                else ", ".join(map(str, preview.report.invalid_targets))
            ),
        )
        layout.addLayout(details)

    def _build_batch_summary(self, layout: QVBoxLayout) -> None:
        pages = sum(preview.report.candidate_page_count for preview in self._previews)
        bookmarked = sum(1 for preview in self._previews if preview.uses_bookmarks)
        summary = QLabel(
            f"将完成 {len(self._previews)} 个任务，共 {pages} 页"
            f"（其中 {bookmarked} 个使用已写入书签的候选）："
        )
        summary.setObjectName("finishBatchSummary")
        summary.setWordWrap(True)
        layout.addWidget(summary)

        self.preview_list = QListWidget(self)
        self.preview_list.setObjectName("finishPreviewList")
        self.preview_list.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        for preview in self._previews:
            self.preview_list.addItem(
                f"{preview.source.name}　→　{preview.candidate.name}"
                f"　（{preview.report.candidate_page_count} 页 / 书签 "
                f"{preview.report.bookmark_count} 条）"
            )
        layout.addWidget(self.preview_list)

    # ------------------------------------------------------------------ state

    @property
    def previews(self) -> tuple[FinishPreview, ...]:
        return self._previews

    @property
    def preview(self) -> FinishPreview:
        """The single preview, for the one-job case."""

        return self._previews[0]

    @property
    def batch(self) -> bool:
        return len(self._previews) > 1

    @property
    def replace_source(self) -> bool:
        return self.replace_radio.isChecked()

    @property
    def save_as(self) -> Path | None:
        """The chosen file when saving one copy, otherwise ``None``."""

        return self._save_as

    @property
    def save_folder(self) -> Path | None:
        """The chosen folder when saving several copies, otherwise ``None``."""

        return self._save_folder

    @property
    def cleanup(self) -> bool:
        return self.cleanup_check.isChecked()

    @property
    def remove_from_queue(self) -> bool:
        return self.remove_check.isChecked()

    @property
    def keep_backup(self) -> bool:
        return self.keep_backup_check.isChecked()

    def _update_hint_label(self, *_args: object) -> None:
        """Update hint label based on current selections."""
        if self.replace_radio.isChecked():
            self.keep_backup_check.setEnabled(True)
            if self.keep_backup_check.isChecked():
                self.hint_label.setText(
                    "替换是最后一步：先核验、替换后再核验一次，失败会自动回滚；"
                    "上一版内容保留在原文件目录的 backup 子文件夹里。"
                )
            else:
                self.hint_label.setText(
                    "不保留备份：替换成功后原文件内容会被删除"
                    "（仍会先核验、替换后再核验，失败自动回滚）；某一本失败不影响其余任务。"
                )
        else:
            self.keep_backup_check.setEnabled(False)
            self.hint_label.setText(
                "另存模式：原文件不动，候选 PDF 被复制到指定位置，不产生备份文件。"
            )

    def _accept_if_ready(self) -> None:
        """Ask where the copies go when saving instead of replacing."""

        if self.replace_source:
            self._save_as = None
            self._save_folder = None
            self.accept()
            return
        first = self._previews[0].source
        if self.batch:
            folder = QFileDialog.getExistingDirectory(
                self, "选择成品保存文件夹", str(first.parent)
            )
            if not folder:
                return
            self._save_folder = Path(folder)
            self.accept()
            return
        suggested = first.with_name(f"{first.stem}.completed.pdf")
        name, _ = QFileDialog.getSaveFileName(
            self, "另存成品 PDF", str(suggested), "PDF 文件 (*.pdf)"
        )
        if not name:
            return
        self._save_as = Path(name)
        self.accept()
