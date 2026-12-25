"""Review per-volume offsets before exporting or writing a split series TOC."""

from __future__ import annotations

from pathlib import Path
from collections.abc import Sequence

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QFileDialog, QHBoxLayout, QLabel, QMessageBox,
    QPushButton, QSpinBox, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from pdf_book_tool.domain.toc import TocCandidate
from pdf_book_tool.services.series_toc import (
    SeriesSplitResult, apply_series_bookmarks, export_series_toc_texts,
    sort_volume_paths, split_master_toc,
)


_SOURCE_LABELS = {"master": "首册", "title": "标题匹配", "page-number": "页码匹配",
                  "estimated": "估算", "manual": "手动"}


class SeriesSplitDialog(QDialog):
    """Show editable offsets and the resulting TOC coverage for every PDF."""

    def __init__(self, master_pdf: Path, master_first_page: int,
                 master_entries: Sequence[TocCandidate], volume_pdfs: Sequence[Path],
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("套书分册拆分")
        self.resize(1120, 520)
        self.master_pdf = Path(master_pdf)
        self.master_first_page = int(master_first_page)
        self.master_entries = tuple(master_entries)
        self.volume_pdfs = sort_volume_paths(volume_pdfs)
        self.offset_overrides: dict[Path, int] = {}
        self.result: SeriesSplitResult = split_master_toc(
            self.master_entries, master_pdf=self.master_pdf,
            master_first_page=self.master_first_page, volume_pdfs=self.volume_pdfs,
        )

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("校对每册偏移和首尾条目；修改偏移会立即重算分册目录。", self))
        self.table = QTableWidget(self)
        self.table.setObjectName("seriesSplitTable")
        self.table.setColumnCount(7)
        self.table.setHorizontalHeaderLabels(
            ("选择", "文件名", "总页数", "偏移来源", "偏移值", "切分条数", "首尾条目预览")
        )
        self.table.setRowCount(len(self.result.volumes))
        self.table.setColumnWidth(0, 58)
        self.table.setColumnWidth(1, 260)
        self.table.setColumnWidth(2, 76)
        self.table.setColumnWidth(3, 95)
        self.table.setColumnWidth(4, 95)
        self.table.setColumnWidth(5, 80)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.offset_spins: dict[Path, QSpinBox] = {}
        for row, volume in enumerate(self.result.volumes):
            checkbox = QTableWidgetItem()
            checkbox.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
            checkbox.setCheckState(Qt.CheckState.Checked)
            self.table.setItem(row, 0, checkbox)
            spin = QSpinBox(self.table)
            spin.setRange(-1_000_000, 1_000_000)
            spin.setObjectName(f"seriesOffsetSpin{row}")
            spin.setValue(volume.offset or 0)
            spin.valueChanged.connect(
                lambda value, pdf=volume.pdf: self._offset_changed(pdf, value)
            )
            self.offset_spins[volume.pdf] = spin
            self.table.setCellWidget(row, 4, spin)
        layout.addWidget(self.table)
        self.keep_backup_check = QCheckBox("替换原文件时保留备份到 backup/ 文件夹", self)
        self.keep_backup_check.setObjectName("seriesKeepBackupCheck")
        self.keep_backup_check.setChecked(True)
        layout.addWidget(self.keep_backup_check)
        buttons = QHBoxLayout()
        self.export_text_button = QPushButton("导出各册目录文本…", self)
        self.export_text_button.setObjectName("seriesExportTextButton")
        self.export_text_button.clicked.connect(self.export_texts)
        buttons.addWidget(self.export_text_button)
        self.write_bookmarks_button = QPushButton("写入所选分册书签并核验", self)
        self.write_bookmarks_button.setObjectName("seriesWriteBookmarksButton")
        self.write_bookmarks_button.clicked.connect(self.write_bookmarks)
        buttons.addWidget(self.write_bookmarks_button)
        buttons.addStretch(1)
        close_button = QPushButton("关闭", self)
        close_button.clicked.connect(self.reject)
        buttons.addWidget(close_button)
        layout.addLayout(buttons)
        self.status_label = QLabel("", self)
        self.status_label.setObjectName("seriesSplitStatus")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        self._refresh_table()

    def _offset_changed(self, pdf: Path, value: int) -> None:
        self.offset_overrides[pdf] = value
        try:
            self.result = split_master_toc(
                self.master_entries, master_pdf=self.master_pdf,
                master_first_page=self.master_first_page, volume_pdfs=self.volume_pdfs,
                offset_overrides=self.offset_overrides,
            )
        except Exception as exc:
            self.status_label.setText(f"重算失败：{exc}")
            return
        self._refresh_table()

    def _refresh_table(self) -> None:
        for row, volume in enumerate(self.result.volumes):
            preview = (f"{volume.entries[0].title} → {volume.entries[-1].title}"
                       if volume.entries else "无条目")
            values = {1: volume.pdf.name, 2: str(volume.page_count),
                      3: _SOURCE_LABELS.get(volume.offset_source, volume.offset_source),
                      5: str(len(volume.entries)), 6: preview}
            for column, value in values.items():
                item = self.table.item(row, column)
                if item is None:
                    item = QTableWidgetItem()
                    item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                    self.table.setItem(row, column, item)
                item.setText(value)
                item.setToolTip(volume.notes or preview)
            spin = self.offset_spins[volume.pdf]
            if spin.value() != volume.offset:
                spin.blockSignals(True)
                spin.setValue(volume.offset or 0)
                spin.blockSignals(False)
        self.status_label.setText(
            f"共 {len(self.result.volumes)} 册；未分配 {len(self.result.unassigned)} 条。"
        )

    def _selected(self) -> list[Path]:
        return [volume.pdf for row, volume in enumerate(self.result.volumes)
                if self.table.item(row, 0).checkState() == Qt.CheckState.Checked
                and volume.entries]

    def export_texts(self) -> None:
        selected = self._selected()
        if not selected:
            self.status_label.setText("请先勾选至少一册有条目的 PDF。")
            return
        directory = QFileDialog.getExistingDirectory(
            self, "选择各册目录文本的导出目录", str(self.master_pdf.parent)
        )
        if not directory:
            return
        try:
            paths = export_series_toc_texts(self.result, Path(directory), selected_pdfs=selected)
        except Exception as exc:
            self.status_label.setText(f"导出失败：{exc}")
            QMessageBox.warning(self, "导出失败", str(exc))
            return
        message = f"已导出 {len(paths)} 册目录文本到 {directory}。"
        self.status_label.setText(message)
        QMessageBox.information(self, "导出完成", message)

    def write_bookmarks(self) -> None:
        selected = self._selected()
        if not selected:
            self.status_label.setText("请先勾选至少一册有条目的 PDF。")
            return
        answer = QMessageBox.question(
            self, "确认写入分册书签",
            f"将替换 {len(selected)} 册原 PDF 的书签。请确认偏移和首尾条目已核对。继续吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            self.status_label.setText("已取消写入。")
            return
        successes, failures = apply_series_bookmarks(
            self.result, selected_pdfs=selected, keep_backup=self.keep_backup_check.isChecked()
        )
        backups = ", ".join(str(backup) for _pdf, _count, backup in successes if backup)
        detail = "; ".join(f"{pdf.name}：{error}" for pdf, error in failures)
        message = f"写入成功 {len(successes)} 册，失败 {len(failures)} 册。"
        if backups:
            message += f" 备份位置：{backups}。"
        if detail:
            message += f" 失败详情：{detail}"
        self.status_label.setText(message)
        QMessageBox.information(self, "分册书签写入结果", message)
