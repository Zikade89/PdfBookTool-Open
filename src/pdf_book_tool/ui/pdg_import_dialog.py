"""「压缩包/PDG → PDF」的结果窗口：只报告，不动文件。

The conversion itself already happened (in a worker thread); this dialog exists so
the user learns three things without digging through logs:

* which books became PDFs and what they are named,
* which pages were skipped and why (encrypted PDG cannot be decoded in-process),
* what the next step is — reviewing the archive's own directory; encrypted pages
  are skipped and reported to the user.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QPushButton,
    QTextEdit,
    QHBoxLayout,
    QVBoxLayout,
    QWidget,
)

from pdf_book_tool.services.pdg import describe_skipped
from pdf_book_tool.services.workflow import ArchiveImportBatchResult

SKIPPED_DETAIL_LIMIT = 6


from pdf_book_tool.ui.window_geometry import configure_resizable_window


class PdgImportDialog(QDialog):
    """Show what one batch of archive conversions produced."""

    def __init__(
        self,
        outcome: ArchiveImportBatchResult,
        *,
        decoder_hint: str = "",
        parent: object | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("压缩包/PDG 转换结果")
        self.setObjectName("pdgImportDialog")
        self.resize(780, 520)
        self.setSizeGripEnabled(True)
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        self._outcome = outcome
        self._outputs = tuple(result.report.output for result in outcome.results) + tuple(
            pdf.path for result in outcome.pdf_results for pdf in result.pdfs
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 16)
        layout.setSpacing(12)
        summary_bar = QWidget(self)
        summary_bar.setObjectName("pdgSummaryBar")
        summary_layout = QHBoxLayout(summary_bar)
        summary_layout.setContentsMargins(0, 0, 0, 0)
        summary_layout.setSpacing(8)
        converted = len(outcome.results) + sum(len(result.pdfs) for result in outcome.pdf_results)
        skipped = sum(len(result.report.skipped) for result in outcome.results)
        failed = outcome.failed_count
        for label, count, accent in (
            ("已转换", converted, "green"),
            ("跳过加密页", skipped, "amber" if skipped else "green"),
            ("失败", failed, "red" if failed else "green"),
        ):
            pill = QLabel(f"{label} {count} {'页' if label == '跳过加密页' else '本'}", summary_bar)
            pill.setStyleSheet({
                "green": "background: #dcfce7; color: #166534;",
                "amber": "background: #fef3c7; color: #92400e;",
                "red": "background: #fee2e2; color: #991b1b;",
            }[accent] + "border-radius: 11px; padding: 5px 12px; font-weight: 600;")
            summary_layout.addWidget(pill)
        summary_layout.addStretch(1)
        layout.addWidget(summary_bar)
        self.summary_edit = QTextEdit(self)
        self.summary_edit.setObjectName("pdgImportText")
        self.summary_edit.setReadOnly(True)
        self.summary_edit.setStyleSheet("QTextEdit { background: #ffffff; border: 1px solid #e2e8f0; "
                                        "border-radius: 8px; padding: 12px; color: #334155; font-size: 13px; }")
        self.summary_edit.setPlainText(describe_outcome(outcome))
        layout.addWidget(self.summary_edit, 1)

        if decoder_hint:
            self.hint_label = QLabel(decoder_hint, self)
            self.hint_label.setObjectName("pdgDecoderHintLabel")
            self.hint_label.setWordWrap(True)
            # 中文 wordWrap 标签会按最长不可断段要宽度，必须给一个下限。
            self.hint_label.setMinimumWidth(200)
            layout.addWidget(self.hint_label)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)

        self.open_folder_button = QPushButton("打开输出目录", self)
        self.open_folder_button.setObjectName("openOutputFolderButton")
        self.open_folder_button.setEnabled(bool(self._outputs))
        self.open_folder_button.clicked.connect(self._open_output_folder)
        buttons.addButton(self.open_folder_button, QDialogButtonBox.ButtonRole.ActionRole)

        layout.addWidget(buttons)

        configure_resizable_window(self, key="pdg_import_dialog")

    @property
    def outputs(self) -> tuple[Path, ...]:
        """The PDFs this run produced (used by the main window for reporting)."""

        return self._outputs

    def _open_output_folder(self) -> None:
        from PySide6.QtGui import QDesktopServices
        from PySide6.QtCore import QUrl

        if not self._outputs:
            return
        folder = self._outputs[0].parent
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def keyPressEvent(self, event: object) -> None:  # noqa: N802 - Qt naming
        """Escape closes the window (the standard button box already does)."""

        if getattr(event, "key", lambda: None)() == Qt.Key.Key_Escape:
            self.reject()
            return
        super().keyPressEvent(event)


def describe_outcome(outcome: ArchiveImportBatchResult) -> str:
    """Render the batch outcome as the dialog's plain text (pure, testable)."""

    lines: list[str] = []
    if outcome.results:
        lines.append(f"已转换 {len(outcome.results)} 本，输出 PDF 已加入任务列表：")
        lines.append("")
    for result in outcome.results:
        report = result.report
        lines.append(f"✔ {report.output.name}（{report.page_count} 页）")
        if report.password:
            lines.append("    压缩包密码：已用本机密码本解开（不再重复显示密码内容）")
        if report.contents:
            if report.first_body_page is None:
                lines.append(
                    f"    包内目录 {len(report.contents)} 条；未找到正文起始页，"
                    "需在“识别并添加目录”里设定「正文首页」后再用"
                )
            else:
                lines.append(
                    f"    包内目录 {len(report.contents)} 条，已按「正文首页 = PDF 第 "
                    f"{report.first_body_page} 页」换算；可点“识别并添加目录”校对后写入书签"
                )
        if report.skipped:
            lines.append(
                f"    ⚠ 含 {len(report.needs_decoder)} 页受加密保护的页面已跳过；另有 {len(report.skipped) - len(report.needs_decoder)} 页无法读取"
            )
            for detail in describe_skipped(report.skipped, limit=SKIPPED_DETAIL_LIMIT).splitlines():
                lines.append("      " + detail)
        lines.append("")
    if outcome.pdf_results:
        lines.append(f"已从 {outcome.embedded_archive_count} 个压缩包里解出现成 PDF，已加入任务列表：")
        lines.append("")
        for result in outcome.pdf_results:
            for pdf in result.pdfs:
                lines.append(
                    f"✔ {Path(pdf.path).name}（{pdf.pages} 页，{pdf.bookmarks} 条书签）"
                )
                lines.append(
                    f"    来自 {result.source.name}：包内本来就是排好的 PDF，无需转换"
                )
        lines.append("")
    if outcome.failures:
        lines.append(f"有 {outcome.failed_count} 本没有转换成功：")
        lines.extend(f"✘ {label}：{message}" for label, message in outcome.failures[:5])
        if outcome.failed_count > 5:
            lines.append(f"……另有 {outcome.failed_count - 5} 本失败")
    if not outcome.results and not outcome.pdf_results and not outcome.failures:
        lines.append("没有需要转换的压缩包。")
    return "\n".join(lines)
