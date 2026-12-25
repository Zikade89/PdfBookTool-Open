"""Modal human-review gate for writing OCR or text-layer bookmarks."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Protocol

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QMessageBox, QVBoxLayout

from pdf_book_tool.domain.toc import TocCandidate
from pdf_book_tool.ui.toc_editor import TocEditor


class TocWriteWorkflow(Protocol):
    """The minimum workflow contract required after a human reviews entries."""

    def write_reviewed_toc(self, job_id: str, candidates: object) -> object: ...


from pdf_book_tool.ui.window_geometry import configure_resizable_window


class TocReviewDialog(QDialog):
    """Keep candidate review and irreversible output creation in separate clicks."""

    def __init__(
        self,
        job_id: str,
        candidates: Iterable[TocCandidate],
        workflow: TocWriteWorkflow,
        parent: QDialog | None = None,
    ) -> None:
        super().__init__(parent)
        self._job_id = job_id
        self._workflow = workflow
        self.setWindowTitle("校对目录")
        self.resize(780, 500)
        self.setSizeGripEnabled(True)
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        layout = QVBoxLayout(self)
        self.editor = TocEditor(candidates, self)
        self.editor.write_bookmarks_button.setText("写入并核验书签")
        self.editor.write_bookmarks_button.clicked.connect(self._write_reviewed)
        layout.addWidget(self.editor)

        configure_resizable_window(self, key="toc_review_dialog")

    def _write_reviewed(self) -> None:
        try:
            self._workflow.write_reviewed_toc(self._job_id, self.editor.candidates())
        except Exception as exc:
            QMessageBox.warning(self, "书签未写入", str(exc))
            return
        QMessageBox.information(self, "书签已写入", "候选 PDF 已通过页数和书签跳转核验。")
        self.accept()
