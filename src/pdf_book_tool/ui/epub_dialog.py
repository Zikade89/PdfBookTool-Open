"""EPUB normalization and academic A4 PDF batch dialog."""

from __future__ import annotations

from pathlib import Path
from time import monotonic
from dataclasses import replace

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget, QMessageBox, QProgressBar, QPushButton, QScrollArea, QSpinBox, QDoubleSpinBox, QVBoxLayout, QWidget)

from pdf_book_tool.services.app_settings import EpubSettings
from pdf_book_tool.services.epub.detection import EpubFonts, available_fonts, detect_ebook_convert, detect_fonts
from pdf_book_tool.services.epub.styles import STYLE_PRESETS, preset_by_key, recommended_preset, describe_recommendation, calibre_px, real_pt
from pdf_book_tool.ui.epub_finish_dialog import EpubFinishDialog
from pdf_book_tool.ui.drop_import import collect_epubs, dropped_paths
from pdf_book_tool.ui.task_worker import WorkflowTask


from pdf_book_tool.ui.window_geometry import configure_resizable_window


class EpubDialog(QDialog):
    def __init__(self, workflow: object, sources=(), *, settings: EpubSettings | None = None, settings_store=None, parent=None) -> None:
        super().__init__(parent)
        self.workflow = workflow
        self.settings = settings or EpubSettings()
        self.settings_store = settings_store
        self._last_batch = None
        self.worker: WorkflowTask | None = None
        self._started = 0.0
        self.setWindowTitle("EPUB 脚注整理 / A4 学术 PDF")
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        self.setMinimumSize(640, 480)
        self.resize(760, 650)
        self.setSizeGripEnabled(True)
        self.setAcceptDrops(True)
        outer = QVBoxLayout(self)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.addWidget(QLabel("EPUB 文件（可拖入文件或文件夹）"))
        self.files = QListWidget()
        self.files.setMinimumHeight(110)
        layout.addWidget(self.files)
        row = QHBoxLayout()
        self.add_button = QPushButton("添加 EPUB…")
        self.remove_button = QPushButton("移除选中")
        self.add_button.clicked.connect(self._browse_files)
        self.remove_button.clicked.connect(lambda: [self.files.takeItem(self.files.row(item)) for item in self.files.selectedItems()])
        row.addWidget(self.add_button)
        row.addWidget(self.remove_button)
        row.addStretch()
        layout.addLayout(row)
        self.normalize_check = QCheckBox("将脚注移至各章文末并重新编号")
        self.pdf_check = QCheckBox("生成 A4 学术 PDF")
        self.queue_check = QCheckBox("将生成的 PDF 加入任务列表")
        self.page_numbers_check = QCheckBox("添加 PDF 页码")
        for control, checked in ((self.normalize_check, self.settings.normalize_notes), (self.pdf_check, self.settings.to_pdf), (self.queue_check, self.settings.add_to_queue), (self.page_numbers_check, self.settings.page_numbers)):
            control.setChecked(checked)
            layout.addWidget(control)
        form = QFormLayout()
        self.output_edit = self._path_row(form, "输出目录", self.settings.output_directory, False)
        self.calibre_edit = self._path_row(form, "Calibre ebook-convert", self.settings.ebook_convert, True)
        self.font_combos = {}
        self.body_edit = self._font_row(form, "正文字体", "body", self.settings.body_font)
        self.hei_edit = self._font_row(form, "标题/黑体角色字体（替换 EPUB 里的黑体类样式）", "hei", self.settings.hei_font)
        self.kai_edit = self._font_row(form, "仿宋/楷体角色字体（替换楷体/仿宋/引文类样式）", "kai", self.settings.kai_font)
        self.style_combo = QComboBox()
        self.style_combo.setObjectName("epubStylePresetCombo")
        for preset in STYLE_PRESETS:
            self.style_combo.addItem(preset.label, preset.key)
        self.style_combo.setCurrentIndex(max(0, self.style_combo.findData(self.settings.style_preset if preset_by_key(self.settings.style_preset) else "academic-a4")))
        form.addRow("样式预设", self.style_combo)
        self.font_size_spin = QDoubleSpinBox()
        self.font_size_spin.setObjectName("epubFontSizeSpin")
        self.font_size_spin.setDecimals(2); self.font_size_spin.setSingleStep(0.75)
        self.font_size_spin.setRange(4.5, 54.0); self.font_size_spin.setSuffix(" pt")
        self.font_size_spin.setValue(self.settings.font_size_pt)
        form.addRow("字号（pt，成品实际大小）", self.font_size_spin)
        self.font_size_spin.setToolTip("pt 是成品里真正量到的字号；Calibre 只认整数 px，程序按 pt ÷ 0.75 换算（16.5pt = 22px）。")
        self.font_size_hint_label = QLabel()
        self.font_size_hint_label.setObjectName("epubFontSizeHintLabel")
        self.font_size_hint_label.setWordWrap(True); self.font_size_hint_label.setMinimumWidth(160)
        form.addRow(self.font_size_hint_label)
        self.font_size_spin.valueChanged.connect(self._update_font_size_hint)
        self._update_font_size_hint(self.font_size_spin.value())
        self.line_height_spin = self._spin(form, "行高（%）", self.settings.line_height, 80, 400)
        self.margin_spin = self._spin(form, "页边距（pt）", self.settings.margin_pt, 0, 200)
        self.indent_spin = QDoubleSpinBox()
        self.indent_spin.setObjectName("epubIndentSpin")
        self.indent_spin.setRange(0, 4)
        self.indent_spin.setSingleStep(.5)
        self.indent_spin.setSuffix(" em")
        self.indent_spin.setValue(self.settings.indent_em)
        form.addRow("首行缩进", self.indent_spin)
        self.justify_check = QCheckBox("两端对齐")
        self.justify_check.setObjectName("epubJustifyCheck")
        self.justify_check.setChecked(self.settings.justify)
        form.addRow(self.justify_check)
        self.split_mode_combo = QComboBox()
        self.split_mode_combo.setObjectName("epubSplitModeCombo")
        for label, value in (("自动（推荐）", "auto"), ("总是分卷", "always"), ("不分卷", "never")):
            self.split_mode_combo.addItem(label, value)
        self.split_mode_combo.setCurrentIndex(max(0, self.split_mode_combo.findData(self.settings.split_mode)))
        form.addRow("分卷模式", self.split_mode_combo)
        self.split_threshold_spin = QSpinBox()
        self.split_threshold_spin.setObjectName("epubSplitThresholdSpin")
        self.split_threshold_spin.setRange(10, 500); self.split_threshold_spin.setSingleStep(10)
        self.split_threshold_spin.setValue(self.settings.documents_per_volume)
        form.addRow("每卷正文文件数", self.split_threshold_spin)
        self.split_note_label = QLabel("正文文件超过该数量时，按原书目录分卷转换再合并，保留封面与书签")
        self.split_note_label.setWordWrap(True); self.split_note_label.setMinimumWidth(160)
        form.addRow(self.split_note_label)
        self.split_mode_combo.currentIndexChanged.connect(self._sync_split_controls)
        self._sync_split_controls()
        self.style_combo.currentIndexChanged.connect(self._apply_selected_preset)
        for control in (self.font_size_spin, self.line_height_spin, self.margin_spin, self.indent_spin, self.justify_check, self.page_numbers_check):
            control.valueChanged.connect(self._mark_custom) if hasattr(control, "valueChanged") else control.toggled.connect(self._mark_custom)
        self.recommendation_label = QLabel()
        self.recommendation_label.setObjectName("epubRecommendationLabel")
        self.recommendation_label.setWordWrap(True)
        self.recommendation_label.setMinimumWidth(160)
        self.use_recommended_button = QPushButton("用推荐配置")
        self.use_recommended_button.setObjectName("epubUseRecommendedButton")
        self.use_recommended_button.clicked.connect(self._use_recommended)
        form.addRow(self.recommendation_label)
        form.addRow(self.use_recommended_button)
        layout.addLayout(form)
        self.detect_button = QPushButton("自动检测 Calibre 和字体")
        self.detect_button.clicked.connect(self._detect)
        layout.addWidget(self.detect_button)
        self.detect_status = QLabel("")
        self.detect_status.setWordWrap(True)
        layout.addWidget(self.detect_status)
        self.results = QListWidget()
        self.results.setMinimumHeight(90)
        layout.addWidget(self.results)
        scroll.setWidget(content)
        outer.addWidget(scroll, 1)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        outer.addWidget(self.progress_bar)
        self.status_label = QLabel("就绪")
        self.status_label.setWordWrap(True)
        outer.addWidget(self.status_label)
        buttons = QHBoxLayout()
        self.start_button = QPushButton("开始")
        self.cancel_button = QPushButton("取消")
        self.open_button = QPushButton("打开输出目录")
        self.start_button.clicked.connect(self.start)
        self.cancel_button.clicked.connect(self.cancel)
        self.open_button.clicked.connect(self.open_output_directory)
        buttons.addWidget(self.start_button)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.open_button)
        self.finish_button = QPushButton("完成处理…")
        self.finish_button.setObjectName("epubFinishButton")
        self.finish_button.setEnabled(False)
        self.finish_button.clicked.connect(self._finish_epubs)
        buttons.addWidget(self.finish_button)
        outer.addLayout(buttons)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._update_elapsed)
        self.add_sources(sources)
        self._detect()

        configure_resizable_window(self, key="epub_dialog")

    def _font_row(self, form, label, role, selected):
        combo = QComboBox()
        combo.setObjectName({"body": "epubBodyFontCombo", "hei": "epubHeiFontCombo", "kai": "epubKaiFontCombo"}[role])
        combo.setEditable(False)
        self.font_combos[role] = combo
        chosen = Path(selected).resolve() if selected else None
        suggested = getattr(detect_fonts(), role)
        paths = []
        for candidate in (chosen, suggested, *available_fonts()):
            if candidate and (candidate == chosen or candidate.is_file()) and candidate not in paths:
                paths.append(candidate)
        for candidate in paths:
            combo.addItem(candidate.name, str(candidate.resolve()))
        if chosen:
            combo.setCurrentIndex(combo.findData(str(chosen)))
        browse = QPushButton("浏览…")
        browse.clicked.connect(lambda: self._browse_font(role))
        row = QHBoxLayout()
        row.addWidget(combo, 1)
        row.addWidget(browse)
        holder = QWidget()
        holder.setLayout(row)
        caption = QLabel(label)
        caption.setWordWrap(True)
        caption.setMinimumWidth(160)
        form.addRow(caption, holder)
        return combo

    def font_path(self, role):
        value = self.font_combos[role].currentData()
        return Path(value) if value else None

    def set_font(self, role, path):
        combo = self.font_combos[role]
        candidate = Path(path).resolve() if path else None
        index = combo.findData(str(candidate)) if candidate else -1
        if candidate and index < 0:
            combo.addItem(candidate.name, str(candidate))
            index = combo.count() - 1
        if index >= 0:
            combo.setCurrentIndex(index)

    def _browse_font(self, role):
        chosen = QFileDialog.getOpenFileName(self, "选择字体文件", "", "字体文件 (*.ttf *.ttc *.otf)")[0]
        if chosen:
            self.set_font(role, chosen)

    def _apply_selected_preset(self):
        preset = preset_by_key(self.style_combo.currentData())
        if not preset or preset.key == "custom":
            return
        for control, value in ((self.font_size_spin, preset.font_size_pt), (self.line_height_spin, preset.line_height), (self.margin_spin, preset.margin_pt), (self.indent_spin, preset.indent_em), (self.justify_check, preset.justify), (self.page_numbers_check, preset.page_numbers)):
            control.blockSignals(True)
            (control.setChecked(value) if isinstance(control, QCheckBox) else control.setValue(value))
            control.blockSignals(False)
        self._update_font_size_hint(self.font_size_spin.value())

    def _update_font_size_hint(self, value):
        px = calibre_px(value)
        actual = real_pt(value)
        if not getattr(self, "_snapping_font_size", False) and abs(self.font_size_spin.value() - actual) > 1e-9:
            self._snapping_font_size = True
            self.font_size_spin.blockSignals(True)
            self.font_size_spin.setValue(actual)
            self.font_size_spin.blockSignals(False)
            self._snapping_font_size = False
            value = actual
            px = calibre_px(actual)
        self.font_size_hint_label.setText(f"成品正文字号 = {actual:g}pt（Calibre 参数 {px}px；Calibre 只认整数 px，所以每档相差 0.75pt）")

    def _mark_custom(self, *_):
        if self.style_combo.currentData() != "custom":
            self.style_combo.blockSignals(True)
            self.style_combo.setCurrentIndex(self.style_combo.findData("custom"))
            self.style_combo.blockSignals(False)

    def _sync_split_controls(self, *_):
        self.split_threshold_spin.setEnabled(self.split_mode_combo.currentData() == "auto")

    def _refresh_recommendation(self):
        self.recommendation_label.setText(describe_recommendation(detect_fonts(), recommended_preset()))

    def _use_recommended(self):
        self.style_combo.setCurrentIndex(self.style_combo.findData("academic-a4"))
        self._apply_selected_preset()
        fonts = detect_fonts()
        for role in ("body", "hei", "kai"):
            path = getattr(fonts, role)
            if path:
                self.set_font(role, path)
        self._refresh_recommendation()

    def _path_row(self, form, label, value, is_file):
        edit = QLineEdit(str(value) if value else "")
        button = QPushButton("浏览…")
        button.clicked.connect(lambda: self._browse_path(edit, is_file))
        row = QHBoxLayout()
        row.addWidget(edit, 1)
        row.addWidget(button)
        holder = QWidget()
        holder.setLayout(row)
        caption = QLabel(label)
        caption.setWordWrap(True)
        caption.setMinimumWidth(160)
        form.addRow(caption, holder)
        return edit

    def _spin(self, form, label, value, low, high):
        spin = QSpinBox()
        spin.setRange(low, high)
        spin.setValue(value)
        form.addRow(label, spin)
        return spin

    def _browse_path(self, edit, is_file):
        chosen = QFileDialog.getOpenFileName(self, "选择文件")[0] if is_file else QFileDialog.getExistingDirectory(self, "选择目录")
        if chosen:
            edit.setText(chosen)

    def _browse_files(self):
        selected, _ = QFileDialog.getOpenFileNames(self, "选择 EPUB", "", "EPUB (*.epub)")
        self.add_sources(Path(item) for item in selected)

    def add_sources(self, sources):
        paths, _ = collect_epubs(sources)
        existing = {self.files.item(i).text().lower() for i in range(self.files.count())}
        for path in paths:
            if str(path).lower() not in existing:
                self.files.addItem(str(path))
                existing.add(str(path).lower())

    def dragEnterEvent(self, event):
        if collect_epubs(dropped_paths(event.mimeData()))[0]:
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        self.add_sources(dropped_paths(event.mimeData()))
        event.acceptProposedAction()

    def _detect(self):
        calibre = detect_ebook_convert(Path(self.calibre_edit.text()) if self.calibre_edit.text() else None)
        fonts = detect_fonts(EpubFonts(*(self.font_path(role) for role in ("body", "hei", "kai"))))
        if not self.calibre_edit.text() and calibre:
            self.calibre_edit.setText(str(calibre))
        for role in ("body", "hei", "kai"):
            if not self.font_path(role) and getattr(fonts, role):
                self.set_font(role, getattr(fonts, role))
        self.detect_status.setText(f"Calibre：{'已找到' if calibre else '未找到'}；字体：正文 {fonts.body_match}，黑体 {fonts.hei_match}，楷体 {fonts.kai_match}")
        self._refresh_recommendation()

    def options(self) -> EpubSettings:
        path = lambda edit: Path(edit.text().strip()) if edit.text().strip() else None
        return EpubSettings(
            ebook_convert=path(self.calibre_edit),
            body_font=self.font_path("body"),
            hei_font=self.font_path("hei"),
            kai_font=self.font_path("kai"),
            output_directory=path(self.output_edit),
            normalize_notes=self.normalize_check.isChecked(),
            to_pdf=self.pdf_check.isChecked(),
            add_to_queue=self.queue_check.isChecked(),
            page_numbers=self.page_numbers_check.isChecked(),
            font_size_pt=self.font_size_spin.value(),
            line_height=self.line_height_spin.value(),
            margin_pt=self.margin_spin.value(),
            style_preset=self.style_combo.currentData(),
            indent_em=self.indent_spin.value(),
            justify=self.justify_check.isChecked(),
            split_mode=self.split_mode_combo.currentData(),
            documents_per_volume=self.split_threshold_spin.value(),
        )

    def start(self):
        if self.worker and self.worker.isRunning():
            return
        sources = [Path(self.files.item(i).text()) for i in range(self.files.count())]
        options = self.options()
        if not sources or not (options.normalize_notes or options.to_pdf):
            QMessageBox.warning(self, "无法开始", "请添加 EPUB，并至少选择一项处理。")
            return
        if options.to_pdf and (not options.ebook_convert or not options.ebook_convert.is_file()):
            QMessageBox.warning(self, "找不到 Calibre", "请指定 Calibre 的 ebook-convert。")
            return
        self.results.clear()
        self.finish_button.setEnabled(False)
        self._last_batch = None
        self.start_button.setEnabled(False)
        self._started = monotonic()
        self.progress_bar.setRange(0, 0)
        self.status_label.setText("正在处理…")
        self._timer.start(1000)
        self.worker = WorkflowTask(lambda report: self.workflow.export_epubs(sources, options=options, progress=report, add_to_queue=options.add_to_queue), self, with_progress=True)
        self.worker.progress.connect(self._progress)
        self.worker.completed.connect(self._finished)
        self.worker.failed.connect(self._failed)
        self.worker.start()

    def cancel(self):
        if self.worker and self.worker.isRunning():
            self.workflow.cancel_epubs()
            self.status_label.setText("正在取消…")
        else:
            self.reject()

    def reject(self):
        if self.worker and self.worker.isRunning():
            self.workflow.cancel_epubs()
            self.status_label.setText("正在取消…")
            return
        super().reject()

    def closeEvent(self, event):
        if self.worker and self.worker.isRunning():
            self.workflow.cancel_epubs()
            self.status_label.setText("正在取消…")
            event.ignore()
            return
        super().closeEvent(event)

    def _update_elapsed(self):
        self.status_label.setText(f"正在处理… 已用 {int(monotonic() - self._started)} 秒")

    def _progress(self, update):
        self.status_label.setText(f"{update.message} · 已用 {int(monotonic() - self._started)} 秒")

    def _finished(self, batch):
        self._timer.stop()
        self.start_button.setEnabled(True)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.progress_bar.setFormat("%p%")
        for result in batch.results:
            facts = result.pdf_facts
            description = f"{result.source.name}：成功"
            if result.pdf:
                description += f" → {result.pdf.name}；{facts.page_count if facts else '?'} 页；目录 {facts.toc_count if facts else '?'} 条；尺寸 {facts.dimensions_pt[:1] if facts else ()} pt；加密：{facts.encrypted if facts else '?'}"
                if result.pdf_result:
                    description += f"；{'分卷 ' + str(result.pdf_result.volume_count) + ' 卷' if result.pdf_result.used_split else '单次转换'}"
                    if result.pdf_result.font_roles:
                        description += "；缺失字体角色：" + "、".join(result.pdf_result.font_roles)
            self.results.addItem(description)
        if batch.results:
            self._last_batch = batch
            self.finish_button.setEnabled(True)
            if self.settings_store is not None:
                try:
                    self.settings_store.save(replace(self.settings_store.load(), epub=self.options()))
                except Exception as exc:
                    QMessageBox.warning(self, "设置未能保存", f"本次处理已完成，但 EPUB 设置未能保存：{exc}")
        else:
            self.finish_button.setEnabled(False)
            self._last_batch = None
        for filename, reason in batch.failures:
            self.results.addItem(f"{filename}：失败 · {reason}")
        suffix = "；点击『完成处理…』可以删除原 EPUB 与中间文件" if batch.results else ""
        self.status_label.setText(f"完成：{len(batch.results)} 本成功，{len(batch.failures)} 本失败{suffix}")

    def _finish_epubs(self):
        if not self._last_batch or not self._last_batch.results:
            return
        dialog = EpubFinishDialog(self._last_batch.results, parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            outcome = self.workflow.finish_epubs(self._last_batch.results, delete_original=dialog.delete_original, keep_backup=dialog.keep_backup, cleanup=dialog.cleanup)
        except Exception as exc:
            QMessageBox.warning(self, "完成处理失败", str(exc))
            return
        backups = []
        for result in outcome.results:
            if result.removed_original and result.backup:
                state = f"已删除原文件（备份：{result.backup}）"
            elif result.removed_original:
                state = "已删除原文件（未保留备份）"
            else:
                state = "原文件保留"
            self.results.addItem(f"{result.source.name}：{state}；已删除中间文件 {len(result.cleaned)} 个")
            if result.backup:
                backups.append(str(result.backup.parent))
        for filename, reason in outcome.failures:
            self.results.addItem(f"{filename}：完成处理失败 · {reason}")
        self.status_label.setText(f"完成处理：删除原文件 {outcome.removed_count} 本；备份位置：{'、'.join(dict.fromkeys(backups)) or '无'}；删除中间文件 {len(outcome.cleaned)} 个")
        self.finish_button.setEnabled(False)
        self._last_batch = None

    def _failed(self, message):
        self._timer.stop()
        self.start_button.setEnabled(True)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setFormat("%p%")
        QMessageBox.critical(self, "EPUB 处理失败", message)

    def open_output_directory(self):
        directory = self.options().output_directory
        if directory is None and self.files.count():
            directory = Path(self.files.item(0).text()).parent
        if directory:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))
