"""Read-only presentation of persisted PDF jobs."""

from __future__ import annotations

from collections.abc import Iterable

from PySide6.QtCore import Signal, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QAbstractItemView, QHeaderView, QTableWidget, QTableWidgetItem

from pdf_book_tool.domain.models import PdfJob
from pdf_book_tool.ui.drop_import import accepts_drop, dropped_paths


class JobTable(QTableWidget):
    """A queue view that is refreshed from :class:`JobManager` job records.

    It doubles as the drop target for importing PDFs: Explorer hands the dropped
    files over as URLs, which are forwarded to the window so that the policy
    (folder expansion, dedupe, user messages) lives in exactly one place.
    """

    #: Emitted with the dropped local paths (``list[Path]``).
    pathsDropped = Signal(list)

    _HEADERS = ("书名 / 文件", "当前状态", "文件大小")
    _STAGES = {
        "analysis": ("已导入", "#2563eb"),
        "imported": ("已导入", "#2563eb"),
        "optimization": ("已黑白优化", "#0f766e"),
        "optimized": ("已黑白优化", "#0f766e"),
        "toc_review": ("目录已校对", "#7c3aed"),
        "toc_reviewed": ("目录已校对", "#7c3aed"),
        "bookmark_write": ("已写书签", "#7c3aed"),
        "toc_written": ("已写书签", "#7c3aed"),
        "verify": ("正在核验", "#b45309"),
        "complete": ("已完成", "#15803d"),
        "completed": ("已完成", "#15803d"),
        "failed": ("处理失败", "#dc2626"),
    }

    def __init__(self) -> None:
        super().__init__(0, len(self._HEADERS))
        self.setObjectName("jobTable")
        self.setHorizontalHeaderLabels(self._HEADERS)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.verticalHeader().setVisible(False)
        self.verticalHeader().setDefaultSectionSize(34)
        self.setAlternatingRowColors(True)
        self.setShowGrid(False)
        header = self.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        # Without this the drag is rejected before it reaches the window; the
        # viewport is the widget actually under the cursor.
        self.setAcceptDrops(True)
        self.viewport().setAcceptDrops(True)

    def display_jobs(self, jobs: Iterable[PdfJob]) -> None:
        """Replace all displayed rows with the supplied persisted jobs."""

        ordered_jobs = list(jobs)
        self.setRowCount(len(ordered_jobs))
        for row, job in enumerate(ordered_jobs):
            name = QTableWidgetItem(job.source.name)
            name.setToolTip(str(job.source))
            self.setItem(row, 0, name)
            value = job.stage.value
            label, color = self._STAGES.get(value, (value, "#475569"))
            status = QTableWidgetItem(label)
            status.setForeground(QColor(color))
            self.setItem(row, 1, status)
            try:
                size = job.source.stat().st_size
            except OSError:
                size_label = "—"
            else:
                size_label = _format_size(size)
            size_item = QTableWidgetItem(size_label)
            size_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.setItem(row, 2, size_item)

    def dragEnterEvent(self, event: object) -> None:  # noqa: N802 (Qt naming)
        """Accept a drag carrying PDFs or folders, reject anything else."""

        if accepts_drop(dropped_paths(_mime(event))):
            self._set_drop_indicator(True)
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event: object) -> None:  # noqa: N802 (Qt naming)
        if accepts_drop(dropped_paths(_mime(event))):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event: object) -> None:  # noqa: N802 (Qt naming)
        self._set_drop_indicator(False)
        event.accept()

    def dropEvent(self, event: object) -> None:  # noqa: N802 (Qt naming)
        """Forward the dropped paths; the window decides what to import."""

        self._set_drop_indicator(False)
        paths = dropped_paths(_mime(event))
        if not accepts_drop(paths):
            event.ignore()
            return
        event.acceptProposedAction()
        self.pathsDropped.emit(paths)

    def _set_drop_indicator(self, active: bool) -> None:
        """Highlight the list lightly while a valid payload hovers over it."""

        if active:
            self.setStyleSheet("QTableWidget { border: 2px dashed #2563eb; background-color: #eff6ff; }")
        else:
            self.setStyleSheet("")


def _mime(event: object) -> object:
    """The MIME payload of a drag/drop event (``None`` when there is none)."""

    getter = getattr(event, "mimeData", None)
    return getter() if callable(getter) else None


def _format_size(size: int) -> str:
    amount = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if amount < 1024 or unit == "TB":
            return f"{amount:.0f} B" if unit == "B" else f"{amount:.1f} {unit}"
        amount /= 1024
    return "—"
