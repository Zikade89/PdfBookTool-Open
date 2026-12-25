"""The desktop shell for importing and resuming PDF jobs."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable
from dataclasses import replace
from pathlib import Path
from typing import Protocol

from PySide6.QtCore import QEvent, Qt, QUrl
from PySide6.QtGui import QAction, QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from pdf_book_tool import __version__
from pdf_book_tool.services.app_settings import (
    ENV_WORK_DIRECTORY,
    AppSettings,
    AppSettingsStore,
    default_work_directory,
)
from pdf_book_tool.services.job_manager import JobManager
from pdf_book_tool.services.secrets import default_secret_store
from pdf_book_tool.services.work_directory import MoveReport
from pdf_book_tool.services.workflow import (
    ArchiveImportBatchResult,
    ColorPageReview,
    FinishBatchResult,
    OptimizationBatchResult,
)
from pdf_book_tool.ui.color_page_review_dialog import ColorPageReviewDialog
from pdf_book_tool.ui.drop_import import (
    DROP_HINT,
    MAX_DROPPED_FILES,
    accepts_drop,
    collect_archives,
    collect_epubs,
    collect_pdg_folders,
    collect_pdfs,
    dropped_paths,
)
from pdf_book_tool.ui.finish_dialog import FinishDialog
from pdf_book_tool.ui.epub_dialog import EpubDialog
from pdf_book_tool.ui.job_table import JobTable
from pdf_book_tool.ui.pdg_import_dialog import PdgImportDialog
from pdf_book_tool.ui.settings_dialog import SettingsDialog
from pdf_book_tool.ui.task_worker import WorkflowTask
from pdf_book_tool.ui.theme import Theme
from pdf_book_tool.ui.toc_workbench_dialog import TocWorkbenchDialog


class OptimizationWorkflow(Protocol):
    """The UI boundary for the actual non-destructive optimization workflow."""

    def run_optimization(self, job_id: str, *, progress: object | None = None) -> object: ...

    def prepare_toc_review(self, job_id: str) -> object: ...

    def write_reviewed_toc(self, job_id: str, candidates: object) -> object: ...


from pdf_book_tool.ui.window_geometry import configure_resizable_window


class MainWindow(QMainWindow):
    """Top-level queue window backed exclusively by a :class:`JobManager`."""

    def __init__(
        self,
        job_manager: JobManager,
        *,
        workflow: OptimizationWorkflow | None = None,
        settings_store: AppSettingsStore | None = None,
        secret_store: object | None = None,
        optimizer_factory: Callable[[AppSettings], object] | None = None,
    ) -> None:
        super().__init__()
        self._job_manager = job_manager
        self._workflow = workflow
        self._settings_store = settings_store or AppSettingsStore()
        self._secret_store = secret_store if secret_store is not None else default_secret_store()
        self._optimizer_factory = optimizer_factory
        self.setWindowTitle("PDF 扫描书整理器")
        self.resize(1024, 768)
        # 允许用户自由拉伸主窗口
        self.statusBar().setSizeGripEnabled(True)

        self.job_table = JobTable()
        self.central_stack = QStackedWidget(self)
        self.central_stack.setObjectName("centralStack")
        self.empty_state = self._create_empty_state()
        self.central_stack.addWidget(self.empty_state)
        self.central_stack.addWidget(self.job_table)
        self.setCentralWidget(self.central_stack)
        # Long steps report here: the window stays responsive (they run in a
        # WorkflowTask), so the bar is the only sign of progress.
        self.progress_bar = QProgressBar(self)
        self.progress_bar.setObjectName("workProgressBar")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(True)
        self.progress_bar.setFixedWidth(300)
        self.progress_bar.setVisible(False)
        # 应用统一的进度条样式
        self.progress_bar.setStyleSheet(Theme.progress_bar_style())
        self.statusBar().addPermanentWidget(self.progress_bar)
        # 状态栏右侧显示版本号
        self.version_label = QLabel(f"v{__version__}", self)
        self.version_label.setObjectName("versionLabel")
        self.statusBar().addPermanentWidget(self.version_label)
        self._create_actions()
        self.job_table.itemSelectionChanged.connect(self._update_action_state)
        self.job_table.cellDoubleClicked.connect(self._open_toc_from_row)
        self.job_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.job_table.customContextMenuRequested.connect(self._show_job_menu)
        self.job_table.pathsDropped.connect(self._import_dropped_paths)
        # Dropping onto the table is forwarded by JobTable; this covers the rest
        # of the window (toolbar, status bar, empty area below the list).
        self.setAcceptDrops(True)
        self._review_worker: WorkflowTask | None = None
        self._refresh_queue()
        if not self.job_table.rowCount():
            self.statusBar().showMessage(f"可以直接把 PDF 拖进窗口导入（{DROP_HINT}）", 10000)
        self._note_skipped_records()

        configure_resizable_window(self, key="main_window", default_size=(1024, 768))

    def import_paths(self, paths: Iterable[Path]) -> int:
        """Persist PDF selections, then render the queue from persisted jobs.

        Returns how many PDFs were actually imported (non-PDF entries and
        missing files are skipped).
        """

        imported = 0
        for path in paths:
            source = Path(path)
            if not source.is_file() or source.suffix.lower() != ".pdf":
                continue
            self._job_manager.create(source)
            imported += 1
        self._refresh_queue()
        if imported:
            self.statusBar().showMessage(f"已导入 {imported} 个 PDF", 4000)
        return imported

    def _import_dropped_paths(self, paths: Iterable[Path]) -> int:
        """Import what was dropped: PDFs, PDG archives and PDG folders."""

        payload = list(paths)
        files, pdf_overflow = collect_pdfs(payload)
        archives, archive_overflow = collect_archives(payload)
        epubs, epub_overflow = collect_epubs(payload)
        folders, folder_overflow = collect_pdg_folders(payload)
        sources = archives + folders
        imported = self.import_paths(files) if files else 0
        if sources:
            self._convert_archives(sources)
        if epubs:
            self._open_epub_dialog(epubs)
        if not files and not sources and not epubs:
            self.statusBar().showMessage(
                f"拖入的内容里没有找到 PDF 或 PDG 压缩包（{DROP_HINT}）", 8000
            )
            return 0
        overflow = pdf_overflow + archive_overflow + folder_overflow + epub_overflow
        if overflow:
            self.statusBar().showMessage(
                f"已导入 {imported} 个 PDF；另有 {overflow} 个超出单次上限"
                f"（{MAX_DROPPED_FILES} 个）未处理",
                10000,
            )
        return imported

    def dragEnterEvent(self, event: object) -> None:  # noqa: N802 (Qt naming)
        """Accept a drag that carries PDFs or folders, reject anything else."""

        if accepts_drop(dropped_paths(_mime_data(event))):
            self._highlight_empty_card(True)
            self.statusBar().showMessage(f"松开鼠标即可导入 PDF（{DROP_HINT}）", 6000)
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event: object) -> None:  # noqa: N802 (Qt naming)
        if accepts_drop(dropped_paths(_mime_data(event))):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event: object) -> None:  # noqa: N802 (Qt naming)
        self._highlight_empty_card(False)
        self.statusBar().clearMessage()
        event.accept()

    def dropEvent(self, event: object) -> None:  # noqa: N802 (Qt naming)
        """Import the dropped files, exactly like the “导入 PDF” button."""

        self._highlight_empty_card(False)
        paths = dropped_paths(_mime_data(event))
        if not accepts_drop(paths):
            event.ignore()
            return
        event.acceptProposedAction()
        self._import_dropped_paths(paths)

    def eventFilter(self, watched: object, event: object) -> bool:  # noqa: N802
        if watched in (getattr(self, "empty_state", None), getattr(self, "empty_card", None)):
            event_type = event.type()
            if event_type == QEvent.Type.DragEnter:
                self.dragEnterEvent(event)
                return True
            if event_type == QEvent.Type.DragMove:
                self.dragMoveEvent(event)
                return True
            if event_type == QEvent.Type.DragLeave:
                self.dragLeaveEvent(event)
                return True
            if event_type == QEvent.Type.Drop:
                self.dropEvent(event)
                return True
        return super().eventFilter(watched, event)

    def _create_empty_state(self) -> QWidget:
        page = QWidget(self)
        page.setObjectName("emptyImportState")
        page.setAcceptDrops(True)
        outer = QVBoxLayout(page)
        outer.setContentsMargins(32, 32, 32, 32)
        outer.addStretch(1)
        self.empty_card = QFrame(page)
        self.empty_card.setObjectName("emptyImportCard")
        self.empty_card.setAcceptDrops(True)
        self._highlight_empty_card(False)
        card_layout = QVBoxLayout(self.empty_card)
        card_layout.setContentsMargins(36, 42, 36, 42)
        card_layout.setSpacing(16)
        title = QLabel("拖入文件开始整理", self.empty_card)
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setStyleSheet("background: transparent; color: #0f172a; font-size: 23px; font-weight: 700;")
        card_layout.addWidget(title)
        detail = QLabel("支持 PDF 扫描书、超星 PDG 压缩包/文件夹、EPUB 电子书，可直接拖入整个文件夹", self.empty_card)
        detail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        detail.setWordWrap(True)
        detail.setStyleSheet("background: transparent; color: #475569; font-size: 14px;")
        card_layout.addWidget(detail)
        buttons = QHBoxLayout()
        buttons.setSpacing(10)
        for caption, name, handler, primary in (
            ("导入 PDF", "emptyImportPdfButton", self._choose_files, True),
            ("压缩包/PDG → PDF…", "emptyConvertArchiveButton", self._choose_archives, False),
            ("EPUB → 学术 PDF…", "emptyConvertEpubButton", self._choose_epubs, False),
        ):
            button = QPushButton(caption, self.empty_card)
            button.setObjectName(name)
            if primary:
                button.setProperty("primary", True)
            button.clicked.connect(handler)
            buttons.addWidget(button)
        card_layout.addLayout(buttons)
        outer.addWidget(self.empty_card)
        outer.addStretch(1)
        page.installEventFilter(self)
        self.empty_card.installEventFilter(self)
        return page

    def _highlight_empty_card(self, active: bool) -> None:
        self.empty_card.setStyleSheet(
            "QFrame#emptyImportCard { background: " + ("#eff6ff" if active else "#ffffff")
            + "; border: 2px dashed " + ("#2563eb" if active else "#cbd5e1")
            + "; border-radius: 14px; }"
        )

    def _create_actions(self) -> None:
        toolbar = QToolBar("Main actions", self)
        toolbar.setMovable(False)
        self.addToolBar(toolbar)

        self.import_action = QAction("导入 PDF", self)
        self.import_action.setObjectName("importAction")
        self.import_action.setToolTip(f"导入 PDF；也可以直接把文件或文件夹拖进窗口（{DROP_HINT}）")
        self.import_action.triggered.connect(self._choose_files)
        toolbar.addAction(self.import_action)

        self.convert_archive_action = QAction("压缩包/PDG → PDF…", self)
        self.convert_archive_action.setObjectName("convertArchiveAction")
        self.convert_archive_action.setToolTip(
            "把 ZIP/CBZ 压缩包或 PDG 文件夹转成 PDF：明文页面在程序内直接转换，"
            "加密页面会逐页列出来"
        )
        self.convert_archive_action.triggered.connect(self._choose_archives)
        toolbar.addAction(self.convert_archive_action)

        self.convert_epub_action = QAction("EPUB → 学术 PDF…", self)
        self.convert_epub_action.setObjectName("convertEpubAction")
        self.convert_epub_action.triggered.connect(self._choose_epubs)
        toolbar.addAction(self.convert_epub_action)
        toolbar.addSeparator()

        self.settings_action = QAction("设置", self)
        self.settings_action.setObjectName("settingsAction")
        self.settings_action.setToolTip("设置工作目录（任务记录与候选 PDF 的保存位置）")
        self.settings_action.triggered.connect(self._open_settings)

        self.optimize_action = QAction("黑白优化", self)
        self.optimize_action.setObjectName("optimizeSelectedAction")
        self.optimize_action.setToolTip(
            "生成独立的黑白优化候选 PDF；在列表里多选（Ctrl/Shift）可一次批量优化多本"
        )
        self.optimize_action.setEnabled(False)
        self.optimize_action.triggered.connect(self._run_selected_optimization)
        toolbar.addAction(self.optimize_action)

        self.toc_action = QAction("识别并添加目录", self)
        self.toc_action.setObjectName("reviewTocAction")
        self.toc_action.setToolTip("提取目录候选项；必须人工校对后才会写入书签")
        self.toc_action.setEnabled(False)
        self.toc_action.triggered.connect(self._review_selected_toc)
        toolbar.addAction(self.toc_action)

        self.color_page_action = QAction("彩色页核对", self)
        self.color_page_action.setObjectName("reviewColorPagesAction")
        self.color_page_action.setToolTip("查看黑白优化保留了哪些彩色页，并可直接修正后重新生成候选")
        self.color_page_action.setEnabled(False)
        self.color_page_action.triggered.connect(self._review_selected_colors)
        toolbar.addAction(self.color_page_action)
        toolbar.addSeparator()

        self.finish_action = QAction("完成处理", self)
        self.finish_action.setObjectName("finishJobAction")
        self.finish_action.setToolTip(
            "把候选 PDF 作为成品：可替换原文件（保留备份）、清理中间文件并结束任务；"
            "在列表里多选（Ctrl/Shift）可一次批量完成"
        )
        self.finish_action.setEnabled(False)
        self.finish_action.triggered.connect(self._finish_selected_jobs)
        toolbar.addAction(self.finish_action)

        self.remove_action = QAction("移除任务", self)
        self.remove_action.setObjectName("removeJobAction")
        self.remove_action.setToolTip("把选中的任务从列表中移除，可选择是否删除候选文件")
        self.remove_action.setEnabled(False)
        self.remove_action.triggered.connect(self._remove_selected_job)
        toolbar.addAction(self.remove_action)
        toolbar.addAction(self.settings_action)

        self.open_work_folder_action = QAction("打开工作目录", self)
        self.open_work_folder_action.setObjectName("openWorkFolderAction")
        self.open_work_folder_action.triggered.connect(self._open_work_folder)
        toolbar.addAction(self.open_work_folder_action)

        self.about_action = QAction("关于", self)
        self.about_action.setObjectName("aboutAction")
        self.about_action.setToolTip("查看软件版本信息")
        self.about_action.triggered.connect(self._show_about)
        toolbar.addAction(self.about_action)

    def _choose_files(self) -> None:
        names, _ = QFileDialog.getOpenFileNames(self, "导入 PDF", filter="PDF 文件 (*.pdf)")
        self.import_paths(Path(name) for name in names)

    def _open_work_folder(self) -> None:
        directory = self._job_manager.work_directory
        directory.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))

    def _show_about(self) -> None:
        """显示关于对话框，包含软件名称、版本号和简介。"""
        QMessageBox.about(
            self,
            "关于",
            f"<h3>PDF 扫描书整理器</h3>"
            f"<p>版本：{__version__}</p>"
            f"<p>扫描版 PDF 黑白优化与目录书签整理器</p>"
        )

    def _open_settings(self) -> None:
        """Edit the work folder and the OCR binding, then persist everything."""

        current = self._job_manager.work_directory
        dialog = SettingsDialog(
            current,
            default=default_work_directory(),
            env_override=os.environ.get(ENV_WORK_DIRECTORY),
            settings=self._settings_store.load(),
            secret_store=self._secret_store,
            parent=self,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        saved = dialog.result_settings()
        self.apply_work_directory(dialog.chosen_directory())
        # Persist the whole object (tools and OCR included); apply_work_directory
        # only rewrites the work folder on top of what is already stored.
        self._settings_store.save(replace(saved, work_directory=self._job_manager.work_directory))
        self._rebuild_optimizer(saved)
        self.statusBar().showMessage("设置已保存（工作目录、外部工具与目录识别）", 8000)

    def _rebuild_optimizer(self, settings: AppSettings) -> None:
        """Rebuild the optimizer so newly entered tool paths take effect."""

        if self._optimizer_factory is None or self._workflow is None:
            return
        setter = getattr(self._workflow, "set_optimizer", None)
        if not callable(setter):
            return
        try:
            setter(self._optimizer_factory(settings))
        except Exception as exc:  # noqa: BLE001 - report instead of crashing the window
            QMessageBox.warning(self, "外部工具不可用", str(exc))
        
        # Also update the parallel workers setting
        workers_setter = getattr(self._workflow, "set_workers", None)
        if callable(workers_setter):
            workers_setter(getattr(settings.tools, "optimization_workers", 1))

    def apply_work_directory(self, directory: Path) -> MoveReport | None:
        """Move jobs into *directory*, persist the choice, refresh the queue.

        Returns the move report, or ``None`` when the directory was unchanged
        or could not be switched to.
        """

        chosen = Path(directory)
        current = self._job_manager.work_directory
        if chosen == current:
            return None
        try:
            report = self._job_manager.set_work_directory(chosen)
            stored = self._settings_store.load()
            self._settings_store.save(replace(stored, work_directory=chosen))
        except (OSError, ValueError) as exc:
            self._refresh_queue()
            QMessageBox.warning(self, "设置未保存", f"工作目录未更改：{exc}")
            return None
        self._refresh_queue()
        moved = len(report.moved_entries)
        detail = f"，已迁移 {moved} 项旧数据" if moved else ""
        self.statusBar().showMessage(f"工作目录已更改为 {chosen}{detail}", 12000)
        return report

    def _selected_job_id(self) -> str | None:
        """Return the id of the current queue row, when there is one."""

        row = self.job_table.currentRow()
        jobs = self._job_manager.list()
        return jobs[row].id if 0 <= row < len(jobs) else None

    def _selected_job_ids(self) -> list[str]:
        """Return the ids of every selected row, in row order."""

        jobs = self._job_manager.list()
        rows = sorted({index.row() for index in self.job_table.selectedIndexes()})
        if not rows:
            row = self.job_table.currentRow()
            rows = [row] if row >= 0 else []
        return [jobs[row].id for row in rows if 0 <= row < len(jobs)]

    def _show_job_menu(self, position: object) -> None:
        """Offer the row actions from a right-click on the queue."""

        item = self.job_table.itemAt(position)
        if item is None:
            return
        self.job_table.setCurrentCell(item.row(), item.column())
        menu = QMenu(self)
        menu.addAction(self.optimize_action)
        menu.addAction(self.color_page_action)
        menu.addAction(self.toc_action)
        menu.addSeparator()
        menu.addAction(self.finish_action)
        menu.addAction(self.remove_action)
        menu.exec(self.job_table.viewport().mapToGlobal(position))

    def _review_selected_colors(self) -> None:
        """Load the colour-page decisions (measuring legacy jobs) and show them."""

        job_id = self._selected_job_id()
        if job_id is None or self._workflow is None:
            return
        self.statusBar().showMessage("正在读取彩色页判定…")
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        self._review_worker = WorkflowTask(
            lambda: self._workflow.load_color_page_review(job_id), parent=self
        )
        self._review_worker.completed.connect(self._show_color_review)
        self._review_worker.failed.connect(self._color_review_failed)
        self._review_worker.start()

    def _show_color_review(self, review: object) -> None:
        QApplication.restoreOverrideCursor()
        self.statusBar().clearMessage()
        if not isinstance(review, ColorPageReview) or self._workflow is None:
            return
        ColorPageReviewDialog(review, self._workflow, parent=self).exec()
        self._refresh_queue()

    def _color_review_failed(self, message: str) -> None:
        QApplication.restoreOverrideCursor()
        self.statusBar().clearMessage()
        QMessageBox.warning(self, "彩色页核对失败", message)

    def _finish_selected_jobs(self) -> None:
        """Publish the candidates of every selected job, then clean up."""

        if self._workflow is None:
            return
        job_ids = self._selected_job_ids()
        if not job_ids:
            return
        previews = self._workflow.preview_finish_many(job_ids)
        skipped = len(job_ids) - len(previews)
        if not previews:
            QMessageBox.information(
                self,
                "无法完成",
                "选中的任务还没有可用的候选 PDF，请先对它们执行“黑白优化”。",
            )
            return
        if skipped:
            QMessageBox.information(
                self,
                "部分任务已跳过",
                f"选中的 {len(job_ids)} 个任务里有 {skipped} 个还没有候选 PDF，已跳过；"
                f"本次完成其余 {len(previews)} 个。",
            )

        dialog = FinishDialog(previews, parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            if dialog.replace_source or len(previews) > 1:
                outcome = self._workflow.finish_jobs(
                    [preview.job_id for preview in previews],
                    replace_source=dialog.replace_source,
                    save_to_directory=dialog.save_folder,
                    cleanup=dialog.cleanup,
                    remove_from_queue=dialog.remove_from_queue,
                    keep_backup=dialog.keep_backup,
                )
            else:
                outcome = FinishBatchResult(
                    results=(
                        self._workflow.finish_job(
                            previews[0].job_id,
                            replace_source=False,
                            save_as=dialog.save_as,
                            cleanup=dialog.cleanup,
                            remove_from_queue=dialog.remove_from_queue,
                            keep_backup=dialog.keep_backup,
                        ),
                    ),
                    failures=(),
                )
        except Exception as exc:  # noqa: BLE001 - shown to the user verbatim
            QApplication.restoreOverrideCursor()
            self._refresh_queue()
            QMessageBox.warning(self, "完成失败", str(exc))
            return
        QApplication.restoreOverrideCursor()
        self._refresh_queue()
        self._report_finish(outcome, replacing=dialog.replace_source, keep_backup=dialog.keep_backup)

    def _report_finish(
        self,
        outcome: FinishBatchResult,
        *,
        replacing: bool = True,
        keep_backup: bool = True,
    ) -> None:
        """Tell the user what happened, including any per-document failure."""

        lines: list[str] = []
        for result in outcome.results[:6]:
            lines.append(f"✔ {result.destination}")
        if outcome.finished_count > 6:
            lines.append(f"… 以及另外 {outcome.finished_count - 6} 个成品")
        backups = [result.backup for result in outcome.results if result.backup is not None]
        if backups:
            shown = backups[0] if len(backups) == 1 else f"{backups[0].parent}\\*.backup.pdf"
            lines.append(f"已保留上一版备份：{shown}")
        elif replacing and not keep_backup:
            lines.append("未保留原文件备份（按你的选择）")
        if outcome.cleaned:
            lines.append(f"已清理 {len(outcome.cleaned)} 个任务的中间文件")
        if not outcome.failures:
            QMessageBox.information(self, "已完成", "\n".join(lines))
            return
        lines.append("")
        lines.append(f"有 {outcome.failed_count} 个任务未完成：")
        lines.extend(f"✘ {label}：{message}" for label, message in outcome.failures[:5])
        QMessageBox.warning(self, "部分完成", "\n".join(lines))

    def _remove_selected_job(self) -> None:
        """Remove the selected job, asking first what to do with its files."""

        row = self.job_table.currentRow()
        jobs = self._job_manager.list()
        if not 0 <= row < len(jobs):
            return
        job = jobs[row]

        box = QMessageBox(self)
        box.setWindowTitle("移除任务")
        box.setIcon(QMessageBox.Icon.Question)
        box.setText(f"从任务列表移除“{job.source.name}”？")
        box.setInformativeText("导入的原 PDF 不会被删除或修改。")
        record_only = box.addButton("仅移除记录", QMessageBox.ButtonRole.AcceptRole)
        with_files = box.addButton(
            "连同候选文件一起删除", QMessageBox.ButtonRole.DestructiveRole
        )
        box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        clicked = box.clickedButton()
        if clicked is not record_only and clicked is not with_files:
            return

        try:
            removed = self._job_manager.remove(job.id, delete_files=clicked is with_files)
        except Exception as exc:  # noqa: BLE001 - reported to the user verbatim
            QMessageBox.warning(self, "移除失败", str(exc))
            return
        self._refresh_queue()
        detail = f"，并删除了 {len(removed)} 个候选目录" if removed else ""
        self.statusBar().showMessage(f"已移除任务{detail}", 8000)

    def _update_action_state(self) -> None:
        selected = self.job_table.currentRow() >= 0
        workflow_ready = self._workflow is not None
        self.remove_action.setEnabled(selected)
        self.optimize_action.setEnabled(workflow_ready and selected)
        self.color_page_action.setEnabled(workflow_ready and selected)
        self.toc_action.setEnabled(workflow_ready and selected)
        self.finish_action.setEnabled(
            workflow_ready and any(self._finishable(job_id) for job_id in self._selected_job_ids())
        )

    def _finishable(self, job_id: str) -> bool:
        """True when the job already produced something finishable."""

        if self._workflow is None:
            return False
        try:
            return self._workflow.final_candidate(job_id) is not None
        except Exception:  # noqa: BLE001 - a broken record must not break the toolbar
            return False

    def _begin_progress(self, message: str) -> None:
        """Show the status-bar indicator; busy until a countable step reports."""

        self.progress_bar.setRange(0, 0)
        self.progress_bar.setFormat(message)
        self.progress_bar.setVisible(True)

    def _update_progress(self, update: object) -> None:
        """Apply one progress update (StageProgress-like: message/done/total)."""

        message = str(getattr(update, "message", update))
        total = int(getattr(update, "total", 0) or 0)
        done = int(getattr(update, "done", 0) or 0)
        if total > 0:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(max(0, min(100, round(done / total * 100))))
            self.progress_bar.setFormat(f"{message} %p%")
        else:
            self.progress_bar.setRange(0, 0)
            self.progress_bar.setFormat(message)

    def _end_progress(self) -> None:
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(False)

    def _run_selected_optimization(self) -> None:
        """Optimize the selected rows — one book, or the whole selection in turn."""

        job_ids = self._selected_job_ids()
        if self._workflow is None or not job_ids:
            return
        if self._review_worker is not None and self._review_worker.isRunning():
            self.statusBar().showMessage("已有任务在运行，请等它结束后再试", 6000)
            return
        jobs = {job.id: job for job in self._job_manager.list()}
        names = [
            Path(jobs[job_id].source).name if job_id in jobs else job_id for job_id in job_ids
        ]
        if len(job_ids) == 1:
            name = names[0]
            self._begin_progress(f"正在优化：{name}")
            self.statusBar().showMessage(f"正在黑白优化 {name}…")
            task = lambda report: self._workflow.run_optimization(job_ids[0], progress=report)
        else:
            self._begin_progress(f"正在批量优化 {len(job_ids)} 个 PDF：{names[0]}")
            self.statusBar().showMessage(
                f"正在批量黑白优化 {len(job_ids)} 个 PDF（第 1 个：{names[0]}）…"
            )
            task = lambda report: self._workflow.run_optimizations(job_ids, progress=report)
        worker = WorkflowTask(task, self, with_progress=True)
        worker.progress.connect(self._update_progress)
        worker.completed.connect(self._optimization_finished)
        worker.failed.connect(self._optimization_failed)
        self._review_worker = worker
        worker.start()

    def _optimization_finished(self, result: object) -> None:
        self._end_progress()
        self._refresh_queue()
        if isinstance(result, OptimizationBatchResult):
            self._report_optimization_batch(result)
            return
        detail = getattr(getattr(result, "report", None), "detail", None) or getattr(result, "detail", "")
        message = "黑白优化已完成：请用“彩色页核对”复核，再“完成处理”"
        self.statusBar().showMessage(f"{message}（{detail}）" if detail else message, 12000)

    def _report_optimization_batch(self, outcome: OptimizationBatchResult) -> None:
        """Summarise a batch run, listing every book that failed."""

        lines = [f"已完成 {outcome.optimized_count} 个任务的批量黑白优化。"]
        lines.append("接下来可以逐个「彩色页核对」，或选中它们直接「完成处理」。")
        if not outcome.failures:
            self.statusBar().showMessage(
                f"批量黑白优化完成：{outcome.optimized_count} 个任务", 12000
            )
            QMessageBox.information(self, "批量黑白优化完成", "\n".join(lines))
            return
        lines.append("")
        lines.append(f"有 {outcome.failed_count} 个任务未完成（其余任务不受影响）：")
        lines.extend(f"✘ {label}：{message}" for label, message in outcome.failures[:5])
        if outcome.failed_count > 5:
            lines.append(f"… 以及另外 {outcome.failed_count - 5} 个；详情见状态栏")
        self.statusBar().showMessage(
            f"批量黑白优化结束：成功 {outcome.optimized_count} 个，失败 {outcome.failed_count} 个",
            15000,
        )
        QMessageBox.warning(self, "批量黑白优化部分完成", "\n".join(lines))

    def _optimization_failed(self, message: str) -> None:
        self._end_progress()
        self._refresh_queue()
        self.statusBar().showMessage(f"黑白优化失败：{message}", 12000)
        QMessageBox.warning(self, "黑白优化未完成", message)

    # ------------------------------------------------------- PDG 压缩包 → PDF

    def _choose_epubs(self) -> None:
        selected, _ = QFileDialog.getOpenFileNames(self, "选择 EPUB", "", "EPUB (*.epub)")
        if selected:
            self._open_epub_dialog([Path(item) for item in selected])

    def _open_epub_dialog(self, sources: Iterable[Path]) -> None:
        if self._workflow is None:
            QMessageBox.warning(self, "EPUB 转换不可用", "当前没有可用的处理流程。")
            return
        dialog = EpubDialog(self._workflow, sources, settings=self._settings_store.load().epub, settings_store=self._settings_store, parent=self)
        dialog.exec()
        self._refresh_queue()


    def _choose_archives(self) -> None:
        """Pick PDG archives to convert into PDFs."""

        selected, _ = QFileDialog.getOpenFileNames(
            self,
            "选择 PDG 压缩包（.zip / .cbz）",
            "",
            "PDG 压缩包 (*.zip *.cbz);;所有文件 (*)",
        )
        if selected:
            self._convert_archives([Path(item) for item in selected])
        else:
            self.statusBar().showMessage(
                "也可以把压缩包或 PDG 文件夹直接拖进窗口", 8000
            )

    def _convert_archives(self, sources: Iterable[Path]) -> None:
        """Convert archives/folders on a worker thread, then queue the PDFs."""

        pending = [Path(item) for item in sources]
        if self._workflow is None or not pending:
            return
        if self._review_worker is not None and self._review_worker.isRunning():
            self.statusBar().showMessage("已有任务在运行，请等它结束后再试", 6000)
            return
        self._begin_progress(f"正在转换：{pending[0].name}")
        self.statusBar().showMessage(f"正在把 {len(pending)} 个压缩包转成 PDF…")
        password_file = self._password_file()
        task = lambda report: self._workflow.import_archives(  # noqa: E731 - one call
            pending, password_file=password_file, progress=report,
        )
        worker = WorkflowTask(task, self, with_progress=True)
        worker.progress.connect(self._update_progress)
        worker.completed.connect(self._archives_finished)
        worker.failed.connect(self._archives_failed)
        self._review_worker = worker
        worker.start()

    def _password_file(self) -> Path | None:
        """The configured password list for encrypted archives (None = detect)."""

        try:
            return self._settings_store.load().tools.archive_passwords
        except Exception:  # noqa: BLE001 - a broken settings file must not block this
            return None

    def _archives_finished(self, result: object) -> None:
        """Report the batch and queue is already refreshed by the workflow."""

        self._end_progress()
        self._refresh_queue()
        if not isinstance(result, ArchiveImportBatchResult):
            return
        message = f"已转换 {result.imported_count} 本，解出现成 PDF {result.embedded_pdf_count} 份，失败 {result.failed_count} 本"
        if result.skipped_pages:
            message += f"，跳过 {result.skipped_pages} 页"
        if result.needs_decoder:
            message += f"，含 {result.needs_decoder} 页受加密保护的页面已跳过"
        self.statusBar().showMessage(message, 12000)
        dialog = PdgImportDialog(
            result,
            decoder_hint=(f"含 {result.needs_decoder} 页受加密保护的页面已跳过。" if result.needs_decoder else ""),
            parent=self,
        )
        dialog.exec()

    def _archives_failed(self, message: str) -> None:
        self._end_progress()
        self._refresh_queue()
        self.statusBar().showMessage(f"压缩包转换失败：{message}", 12000)
        QMessageBox.warning(self, "压缩包转换未完成", message)

    def _review_selected_toc(self) -> None:
        """Open the TOC workbench: detect pages, recognise, review, write."""

        job_id = self._selected_job_id()
        if job_id is None or self._workflow is None:
            return
        try:
            pdf = self._workflow.begin_toc_review(job_id)
        except Exception as exc:  # noqa: BLE001 - shown to the user verbatim
            self._refresh_queue()
            QMessageBox.warning(self, "无法开始目录识别", str(exc))
            return
        dialog = TocWorkbenchDialog(
            job_id,
            pdf,
            self._workflow,
            settings=self._settings_store.load(),
            secret_store=self._secret_store,
            parent=self,
        )
        dialog.exec()
        self._refresh_queue()

    def _open_toc_from_row(self, row: int, column: int) -> None:
        if ((self._review_worker is not None and self._review_worker.isRunning())
                or not self.progress_bar.isHidden()):
            return
        self.job_table.setCurrentCell(row, column)
        self._review_selected_toc()

    def _refresh_queue(self) -> None:
        self.job_table.display_jobs(self._job_manager.list())
        self.central_stack.setCurrentWidget(self.job_table if self.job_table.rowCount() else self.empty_state)
        self._update_action_state()
        self._note_skipped_records()

    def _note_skipped_records(self) -> None:
        skipped = self._job_manager.skipped_records
        if not skipped:
            return
        names = [path.name for path, _reason in skipped]
        shown = "、".join(names[:3])
        if len(names) > 3:
            shown += f"等 {len(names) - 3} 个"
        self.statusBar().showMessage(
            f"已跳过 {len(names)} 个不是任务记录的 JSON 文件：{shown}（它们仍留在工作目录里，未改动）",
            15000,
        )


def _mime_data(event: object) -> object:
    """The MIME payload of a drag/drop event (``None`` when there is none)."""

    getter = getattr(event, "mimeData", None)
    return getter() if callable(getter) else None

