"""Final, verification-gated output choice for a processed PDF."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import (
    QButtonGroup,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QRadioButton,
    QVBoxLayout,
)

from pdf_book_tool.services.verifier import VerificationReport
from pdf_book_tool.services.file_transaction import (
    OutputVerificationError,
    Verifier,
    replace_with_backup,
    next_available_backup,
)
from pdf_book_tool.services.verifier import verify_output


from pdf_book_tool.ui.window_geometry import configure_resizable_window


class ExportDialog(QDialog):
    """Show validation facts and require an explicit output choice.

    Save As is the default.  Replacing the original becomes selectable only
    after a successful verification report, and always discloses the retained
    backup path before confirmation.
    """

    def __init__(
        self,
        source: Path,
        candidate: Path,
        report: VerificationReport,
        parent: QDialog | None = None,
    ) -> None:
        super().__init__(parent)
        self.source = Path(source)
        self.candidate = Path(candidate)
        self.report = report
        self.setWindowTitle("导出并核验 PDF")
        # 允许用户自由拉伸对话框
        self.setSizeGripEnabled(True)
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)

        layout = QVBoxLayout(self)
        self.summary_label = QLabel(self)
        self.summary_label.setWordWrap(True)
        layout.addWidget(self.summary_label)

        details = QFormLayout()
        self.source_pages_label = QLabel(self)
        self.candidate_pages_label = QLabel(self)
        self.bookmark_count_label = QLabel(self)
        self.invalid_targets_label = QLabel(self)
        details.addRow("原文件页数：", self.source_pages_label)
        details.addRow("候选文件页数：", self.candidate_pages_label)
        details.addRow("书签数量：", self.bookmark_count_label)
        details.addRow("无效跳转：", self.invalid_targets_label)
        layout.addLayout(details)

        self.save_as_radio = QRadioButton("另存为（推荐）", self)
        self.save_as_radio.setChecked(True)
        self.replace_original_radio = QRadioButton("替换原文件", self)
        choices = QButtonGroup(self)
        choices.addButton(self.save_as_radio)
        choices.addButton(self.replace_original_radio)
        layout.addWidget(self.save_as_radio)
        layout.addWidget(self.replace_original_radio)

        self.candidate_path_label = QLabel(self)
        self.candidate_path_label.setWordWrap(True)
        self.backup_path_label = QLabel(self)
        self.backup_path_label.setWordWrap(True)
        layout.addWidget(self.candidate_path_label)
        layout.addWidget(self.backup_path_label)

        self.button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Cancel | QDialogButtonBox.StandardButton.Save,
            parent=self,
        )
        self.confirm_button = self.button_box.button(QDialogButtonBox.StandardButton.Save)
        self.confirm_button.setText("确认导出")
        self.button_box.accepted.connect(self.accept)
        self.button_box.rejected.connect(self.reject)
        layout.addWidget(self.button_box)
        self.set_report(report)

        configure_resizable_window(self, key="export_dialog")

    @property
    def backup_path(self) -> Path:
        return next_available_backup(self.source)

    @property
    def replace_original(self) -> bool:
        return self.replace_original_radio.isChecked()

    def set_report(self, report: VerificationReport) -> None:
        """Refresh visible facts and gate all mutation choices on validation."""

        self.report = report
        self.source_pages_label.setText(str(report.source_page_count))
        self.candidate_pages_label.setText(str(report.candidate_page_count))
        self.bookmark_count_label.setText(str(report.bookmark_count))
        self.invalid_targets_label.setText(
            "无" if not report.invalid_targets else ", ".join(map(str, report.invalid_targets))
        )
        self.summary_label.setText("核验通过，可以导出。" if report.ok else "核验失败，不能导出或替换原文件。")
        self.candidate_path_label.setText(f"另存目标：{self.candidate}")
        self.backup_path_label.setText(
            f"替换原文件时将保留备份：{self.backup_path.parent / '*.backup.pdf'}"
        )
        self.replace_original_radio.setEnabled(report.ok)
        if not report.ok:
            self.save_as_radio.setChecked(True)
        self.confirm_button.setEnabled(report.ok)

    def export(self, *, verifier: Verifier = verify_output) -> Path:
        """Finish the selected safe export only after a fresh verification.

        A normal Save As leaves both the source and the prepared candidate in
        place.  Replacement delegates to the transaction service, which keeps
        a recoverable backup and verifies again after moving files.
        """

        fresh_report = verifier(self.source, self.candidate)
        self.set_report(fresh_report)
        if not fresh_report.ok:
            raise OutputVerificationError("候选文件未通过核验，不能导出")
        if self.replace_original:
            return replace_with_backup(self.source, self.candidate, verifier)
        return self.candidate
