"""Confirmation dialog for removing EPUB originals and intermediates."""

from collections.abc import Sequence

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QCheckBox, QDialog, QDialogButtonBox, QLabel, QListWidget, QVBoxLayout

from pdf_book_tool.services.workflow import EpubBookResult


from pdf_book_tool.ui.window_geometry import configure_resizable_window


class EpubFinishDialog(QDialog):
    def __init__(self, books: Sequence[EpubBookResult], *, parent=None) -> None:
        if not books:
            raise ValueError("至少需要一个已成功转换的 EPUB")
        super().__init__(parent)
        self.setWindowTitle("EPUB 完成处理")
        self.setMinimumWidth(680)
        self.setSizeGripEnabled(True)
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        layout = QVBoxLayout(self)
        pdf_count = sum(book.pdf is not None for book in books)
        summary = QLabel(f"将处理 {len(books)} 本已成功转换的 EPUB，其中 {pdf_count} 本生成了 A4 PDF")
        summary.setWordWrap(True)
        summary.setMinimumWidth(160)
        layout.addWidget(summary)
        self.list_widget = QListWidget()
        self.list_widget.setObjectName("epubFinishList")
        for book in books:
            facts = book.pdf_facts
            pdf = f"{book.pdf.name}（{facts.page_count if facts else '?'} 页 / 目录 {facts.toc_count if facts else '?'} 条）" if book.pdf else "无 PDF 成品"
            intermediate = f"中间文件：{book.normalized_epub.name}" if book.normalized_epub else "中间文件：无"
            self.list_widget.addItem(f"{book.source.name}　→　{pdf}\n删除：原 EPUB（备份到 backup/）　{intermediate}")
        layout.addWidget(self.list_widget)
        self.delete_original_check = QCheckBox("删除原 EPUB")
        self.delete_original_check.setObjectName("epubFinishDeleteOriginalCheck")
        self.delete_original_check.setChecked(True)
        self.keep_backup_check = QCheckBox("保留备份（原 EPUB 移到原目录的 backup 子文件夹，可随时恢复）")
        self.keep_backup_check.setObjectName("epubFinishKeepBackupCheck")
        self.keep_backup_check.setChecked(True)
        self.cleanup_check = QCheckBox("删除中间文件（整理后的 .normalized.epub）")
        self.cleanup_check.setObjectName("epubFinishCleanupCheck")
        self.cleanup_check.setChecked(True)
        for control in (self.delete_original_check, self.keep_backup_check, self.cleanup_check):
            layout.addWidget(control)
        self.hint_label = QLabel()
        self.hint_label.setObjectName("epubFinishHintLabel")
        self.hint_label.setWordWrap(True)
        self.hint_label.setMinimumWidth(160)
        layout.addWidget(self.hint_label)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("确认删除")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.delete_original_check.toggled.connect(self._update_hint)
        self.keep_backup_check.toggled.connect(self._update_hint)
        self.cleanup_check.toggled.connect(self._update_hint)
        self.delete_original_check.toggled.connect(self.keep_backup_check.setEnabled)
        self._update_hint()

        configure_resizable_window(self, key="epub_finish_dialog")

    def _update_hint(self) -> None:
        if not self.delete_original:
            text = "原 EPUB 保留不动；"
        elif self.keep_backup:
            text = "原 EPUB 会被移到 backup 子文件夹（可恢复）；"
        else:
            text = "原 EPUB 删除后无法恢复；"
        text += "中间文件会被删除；" if self.cleanup else "中间文件会保留；"
        text += "生成的 PDF 不会被删除。"
        self.hint_label.setText(text)
        button_box = self.findChild(QDialogButtonBox)
        if button_box:
            button_box.button(QDialogButtonBox.StandardButton.Ok).setText("确认删除" if self.delete_original or self.cleanup else "确认完成")

    @property
    def delete_original(self) -> bool:
        return self.delete_original_check.isChecked()

    @property
    def keep_backup(self) -> bool:
        return self.keep_backup_check.isChecked()

    @property
    def cleanup(self) -> bool:
        return self.cleanup_check.isChecked()
