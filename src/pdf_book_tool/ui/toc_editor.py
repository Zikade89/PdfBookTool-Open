"""Editable review surface for OCR-derived PDF bookmark candidates."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QCheckBox,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QPushButton,
    QSpinBox,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from pdf_book_tool.domain.toc import TocCandidate
from pdf_book_tool.services.ocr.skill_toc import ROUTE_CLOUD, ROUTE_LOCAL_VL, ROUTE_VERTICAL
from pdf_book_tool.services.bookmarks import BookmarkWriteResult, write_bookmarks

#: Deepest nesting the editor offers (matches the AI repair limit).
MAXIMUM_LEVEL = 6


class _ReorderTree(QTreeWidget):
    def __init__(self, owner: "TocEditor") -> None:
        super().__init__(owner)
        self._owner = owner

    def dragEnterEvent(self, event):  # noqa: N802, ANN001
        if event.source() is self:
            event.acceptProposedAction()

    def dragMoveEvent(self, event):  # noqa: N802, ANN001
        if event.source() is self:
            event.acceptProposedAction()

    def dropEvent(self, event):  # noqa: N802, ANN001
        if event.source() is not self:
            event.ignore()
            return
        index = self.indexAt(event.position().toPoint())
        if index.isValid():
            target = index.row()
            indicator = self.dropIndicatorPosition()
            position = "after" if indicator == QAbstractItemView.DropIndicatorPosition.BelowItem else "before"
        else:
            target = self.topLevelItemCount()
            position = "after"
        self._owner.reorder_block(target=target, position=position)
        event.acceptProposedAction()


class TocEditor(QWidget):
    """Let users correct and explicitly review every proposed bookmark.

    The editor owns an in-memory copy of the candidates.  OCR candidates are
    never mutated in place and a bookmark file cannot be written until each
    row has been explicitly marked reviewed.
    """

    _columns = ("标题", "层级", "PDF 页", "印刷页", "置信度", "来源", "已校对")
    reRecogniseRequested = Signal()

    def __init__(self, candidates: Iterable[TocCandidate], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._candidates = list(candidates)
        self._updating = False
        self._maximum_page = 0
        self._first_page = 1
        self._undo_stack: list[list[TocCandidate]] = []

        layout = QVBoxLayout(self)
        layout.addWidget(
            QLabel(
                "印刷页 = PDF 页 −（正文首页 − 1）；"
                "请校正标题、层级和页码，全部确认后再写入书签。",
                self,
            )
        )
        for wrapped in layout.findChildren(QLabel):
            wrapped.setMinimumWidth(160)  # 中文换行标签别顶宽窗口

        self.tree = _ReorderTree(self)
        self.tree.setObjectName("tocCandidateTree")
        self.tree.setColumnCount(len(self._columns))
        self.tree.setHeaderLabels(self._columns)
        self.tree.setRootIsDecorated(False)
        self.tree.setDragEnabled(True)
        self.tree.setAcceptDrops(True)
        self.tree.setDropIndicatorShown(True)
        self.tree.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.tree.setDefaultDropAction(Qt.DropAction.MoveAction)
        # 批量调整要求能多选行（Ctrl/Shift）。
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        header = self.tree.header()
        header.setSectionsClickable(True)
        header.sectionClicked.connect(lambda column: self.sort_by_page() if column in (2, 3) else None)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        self.tree.setColumnWidth(0, 360)
        for column, width in ((1, 70), (2, 130), (3, 100), (4, 80), (5, 130)):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Interactive)
            self.tree.setColumnWidth(column, width)
        # 标题列可以自由拖动；最后一列吸收最大化后的剩余宽度。
        header.setSectionResizeMode(6, QHeaderView.ResizeMode.Stretch)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._show_context_menu)
        self.tree.installEventFilter(self)
        self.tree.viewport().installEventFilter(self)
        self.tree.itemChanged.connect(self._update_from_item)
        layout.addWidget(self.tree)

        controls = QHBoxLayout()
        self.mark_all_reviewed_button = QPushButton("全部标记为已校对", self)
        self.mark_all_reviewed_button.clicked.connect(self.mark_all_reviewed)
        controls.addWidget(self.mark_all_reviewed_button)
        # 写入按钮被禁用时必须说清楚「卡在哪一条」，否则用户只能对着表格猜。
        self.write_hint_label = QLabel("", self)
        self.write_hint_label.setObjectName("writeHintLabel")
        self.write_hint_label.setWordWrap(True)
        self.write_hint_label.setMinimumWidth(160)
        controls.addWidget(self.write_hint_label, 1)
        self.write_bookmarks_button = QPushButton("写入书签…", self)
        self.write_bookmarks_button.setObjectName("writeBookmarksButton")
        self.write_bookmarks_button.setEnabled(False)
        controls.addWidget(self.write_bookmarks_button)
        layout.addLayout(controls)
        layout.addWidget(self._build_bulk_row())

        self._render()

    @property
    def can_write_bookmarks(self) -> bool:
        """Whether every candidate was explicitly reviewed by the user."""

        return not self.blocking_reasons

    def _page_problem(self, candidate: TocCandidate) -> str:
        """这一条的页码有什么问题（没有就返回空串）。"""

        if candidate.page_pending:
            return "页码没读出来（待确认）"
        if candidate.page is None:
            return "还没有页码"
        if candidate.page < 1:
            return f"页码 {candidate.page} 小于 1"
        if self._maximum_page and candidate.page > self._maximum_page:
            return f"页码 {candidate.page} 超出全书 {self._maximum_page} 页"
        return ""

    @property
    def blocking_reasons(self) -> list[str]:
        """为什么还不能写入书签——逐条点名，别让用户自己在表格里找。

        0.1.43 修：写入按钮被禁用时以前只有一句泛泛的提示，用户拿着几十条
        目录根本不知道卡在哪一条（实测就是这么卡住的）。
        """

        if not self._candidates:
            return ["表格里还没有条目（先点「开始识别」，或手工添加一行）"]
        reasons: list[str] = []
        for index, candidate in enumerate(self._candidates, 1):
            problem = self._page_problem(candidate)
            if problem:
                reasons.append(f"第 {index} 条「{candidate.title}」{problem}")
        unreviewed = [index for index, item in enumerate(self._candidates, 1) if not item.reviewed]
        if unreviewed:
            shown = "、".join(f"第 {index} 条" for index in unreviewed[:5])
            more = f" 等 {len(unreviewed)} 条" if len(unreviewed) > 5 else ""
            reasons.append(f"{shown}{more}还没勾「已校对」（可点「全部标记为已校对」）")
        return reasons

    def set_first_page(self, first_page: int) -> None:
        self._first_page = max(1, int(first_page))
        self._render()
        self._repaint_page_problems()

    def _printed(self, candidate: TocCandidate) -> str:
        if candidate.page_pending:
            return "待确认"
        printed = candidate.page - self._first_page + 1
        return str(printed) if printed >= 1 else "—"

    def _update_write_state(self) -> None:
        blocked = self.blocking_reasons
        self.write_bookmarks_button.setEnabled(not blocked)
        if blocked:
            text = "还不能写入书签：" + "；".join(blocked)
            self.write_hint_label.setText(text)
            self.write_hint_label.setToolTip(text)
            self.write_bookmarks_button.setToolTip(text)
        else:
            self.write_hint_label.setText("全部条目已校对、页码有效，可以写入书签。")
            self.write_hint_label.setToolTip("")
            self.write_bookmarks_button.setToolTip("")

    def candidates(self) -> tuple[TocCandidate, ...]:
        """Return the corrected candidates in their current order."""

        return tuple(self._candidates)

    def set_candidates(self, candidates: Iterable[TocCandidate]) -> None:
        """Replace every row, e.g. after a new recognition run."""

        self._candidates = list(candidates)
        self._undo_stack.clear()
        self._render()

    def _push_undo(self) -> None:
        self._undo_stack.append(list(self._candidates))
        if len(self._undo_stack) > 50:
            del self._undo_stack[0]

    def undo(self) -> bool:
        if not self._undo_stack:
            return False
        self._candidates = self._undo_stack.pop()
        self._render()
        self.bulk_status_label.setText("已撤销上一步操作")
        return True

    def set_auto_sort_by_page(self, enabled: bool) -> None:
        self.auto_sort_check.setChecked(enabled)

    def _apply_problem_filter(self) -> None:
        if not hasattr(self, "problems_only_check"):
            return
        only = self.problems_only_check.isChecked()
        for row, candidate in enumerate(self._candidates):
            item = self.tree.topLevelItem(row)
            if item is not None:
                item.setHidden(only and not (self._page_problem(candidate) or not candidate.reviewed))

    def add_entry(
        self,
        *,
        title: str = "新条目",
        level: int = 1,
        page: int = 1,
        reviewed: bool = False,
    ) -> None:
        """Append a manually authored row the user can then edit."""

        self._push_undo()
        self._candidates.append(
            TocCandidate(
                title=title,
                level=level,
                page=page,
                confidence=None,
                source="manual",
                reviewed=reviewed,
            )
        )
        self._render()
        self.select_row(len(self._candidates) - 1)

    def select_row(self, index: int) -> None:
        """Select one row so the caller can act on it immediately."""

        item = self.tree.topLevelItem(index)
        if item is not None:
            self.tree.setCurrentItem(item)
            item.setSelected(True)

    def remove_selected(self) -> int:
        """Delete the selected rows and return how many were removed."""

        rows = sorted(
            {
                self.tree.indexOfTopLevelItem(item)
                for item in self.tree.selectedItems()
                if self.tree.indexOfTopLevelItem(item) >= 0
            },
            reverse=True,
        )
        for row in rows:
            if row == rows[0]:
                self._push_undo()
            del self._candidates[row]
        if rows:
            self._render()
        return len(rows)

    @property
    def selected_rows(self) -> list[int]:
        """Tree rows currently selected, lowest first."""

        return sorted(
            row
            for row in (
                self.tree.indexOfTopLevelItem(item) for item in self.tree.selectedItems()
            )
            if row >= 0
        )

    def set_entry(
        self,
        index: int,
        *,
        title: str | None = None,
        level: int | None = None,
        page: int | None = None,
        reviewed: bool | None = None,
    ) -> None:
        """Apply a user edit and invalidate prior review when content changes."""

        self._apply(index, title=title, level=level, page=page, reviewed=reviewed)
        self._render()

    def _apply(
        self,
        index: int,
        *,
        title: str | None = None,
        level: int | None = None,
        page: int | None = None,
        reviewed: bool | None = None,
    ) -> None:
        """Change one candidate in memory (no rebuild, no scroll jump)."""

        current = self._candidates[index]
        changed_content = any(
            value is not None and value != getattr(current, name)
            for name, value in (("title", title), ("level", level), ("page", page))
        )
        if page is None and current.page is not None and title is None and level is None and reviewed is None:
            changed_content = True
        updated = replace(
            current,
            title=current.title if title is None else title,
            level=current.level if level is None else level,
            page=page if (page is not None or (title is None and level is None and reviewed is None)) else current.page,
            reviewed=(False if changed_content and reviewed is None else current.reviewed if reviewed is None else reviewed),
        )
        if updated != current:
            self._push_undo()
            self._candidates[index] = updated

    def _paint_page_problem(self, item: QTreeWidgetItem, candidate: TocCandidate) -> None:
        """页码有问题的那一格标红，用户一眼就能找到卡住写入的那几条。"""

        problem = self._page_problem(candidate)
        brush = QBrush(QColor("#c0392b")) if problem else QBrush()
        item.setForeground(2, brush)
        item.setForeground(3, brush)
        if problem:
            existing = item.toolTip(3)
            item.setToolTip(2, problem)
            item.setToolTip(3, f"{problem}（{existing}）" if existing else problem)

    def _refresh_item(self, index: int) -> None:
        """Rewrite one row's cells in place, keeping scroll position and selection."""

        item = self.tree.topLevelItem(index)
        if item is None:
            return
        candidate = self._candidates[index]
        self._updating = True
        try:
            item.setText(0, candidate.title)
            item.setText(1, str(candidate.level))
            item.setText(2, "待确认" if candidate.page_pending else str(candidate.page))
            item.setText(3, self._printed(candidate))
            item.setToolTip(3, "落在正文首页之前" if self._printed(candidate) == "—" else "")
            item.setText(
                4, "—" if candidate.confidence is None else f"{candidate.confidence:.0%}"
            )
            item.setText(5, candidate.source)
            item.setCheckState(
                6, Qt.CheckState.Checked if candidate.reviewed else Qt.CheckState.Unchecked
            )
            # 标红必须也在保护里：QTreeWidgetItem.setForeground 会发 itemChanged 信号，
            # 放在外面会变成 _refresh_item → itemChanged → _apply → _refresh_item 无限递归。
            self._paint_page_problem(item, candidate)
        finally:
            self._updating = False
        self._apply_problem_filter()
        self._update_write_state()

    def mark_all_reviewed(self) -> None:
        """Record an explicit review acknowledgement for all visible rows."""

        if any(not candidate.reviewed for candidate in self._candidates):
            self._push_undo()
        self._candidates = [replace(candidate, reviewed=True) for candidate in self._candidates]
        self._render()

    def write_reviewed_bookmarks(self, source: Path, output: Path) -> BookmarkWriteResult:
        """Create a separate bookmarked candidate using the reviewed entries."""

        if not self.can_write_bookmarks:
            raise ValueError("请先校对所有目录条目")
        return write_bookmarks(source, output, self.candidates())

    def _build_bulk_row(self) -> QGroupBox:
        """Controls for changing many rows at once (level, page offset, order)."""

        group = QGroupBox("批量调整", self)
        grid = QGridLayout(group)
        hint = QLabel("先用 Ctrl/Shift 在表格里多选行；也可拖动行调整顺序。", group)
        hint.setWordWrap(True)
        hint.setMinimumWidth(160)  # 中文换行标签的最小宽度会顶宽窗口
        grid.addWidget(hint, 0, 0, 1, 4)

        grid.addWidget(QLabel("层级", group), 1, 0)
        self.bulk_level_spin = QSpinBox(group)
        self.bulk_level_spin.setObjectName("bulkLevelSpin")
        self.bulk_level_spin.setRange(1, MAXIMUM_LEVEL)
        self.bulk_level_spin.setMinimumWidth(80)
        grid.addWidget(self.bulk_level_spin, 1, 1)

        self.bulk_level_selected_button = QPushButton("设选中层级", group)
        self.bulk_level_selected_button.setObjectName("bulkLevelSelectedButton")
        self.bulk_level_selected_button.clicked.connect(
            lambda *_: self._bulk_level(selected=True)
        )
        grid.addWidget(self.bulk_level_selected_button, 1, 2)

        self.bulk_level_all_button = QPushButton("设全部层级", group)
        self.bulk_level_all_button.setObjectName("bulkLevelAllButton")
        self.bulk_level_all_button.clicked.connect(lambda *_: self._bulk_level(selected=False))
        grid.addWidget(self.bulk_level_all_button, 1, 3)

        self.bulk_move_up_button = QPushButton("上移", group)
        self.bulk_move_up_button.setObjectName("bulkMoveUpButton")
        self.bulk_move_up_button.clicked.connect(lambda *_: self.move_rows(-1))
        grid.addWidget(self.bulk_move_up_button, 2, 0)

        self.bulk_move_down_button = QPushButton("下移", group)
        self.bulk_move_down_button.setObjectName("bulkMoveDownButton")
        self.bulk_move_down_button.clicked.connect(lambda *_: self.move_rows(1))
        grid.addWidget(self.bulk_move_down_button, 2, 1)

        self.sort_by_page_button = QPushButton("按页排序", group)
        self.sort_by_page_button.setObjectName("sortByPageButton")
        self.sort_by_page_button.clicked.connect(self.sort_by_page)
        grid.addWidget(self.sort_by_page_button, 2, 2)

        self.undo_button = QPushButton("撤销", group)
        self.undo_button.setObjectName("tocUndoButton")
        self.undo_button.clicked.connect(self.undo)
        grid.addWidget(self.undo_button, 2, 3)

        self.re_recognise_selected_button = QPushButton(
            "重新识别选中条目所在页（AI 校正）", group
        )
        self.re_recognise_selected_button.setObjectName("reRecogniseSelectedButton")
        self.re_recognise_selected_button.clicked.connect(self.reRecogniseRequested)
        self.re_recognise_engine_combo = QComboBox(self)
        self.re_recognise_engine_combo.setObjectName("reRecogniseEngineCombo")
        self.re_recognise_engine_combo.addItem("竖排/古籍视觉大模型（带图，最准）", ROUTE_VERTICAL)
        self.re_recognise_engine_combo.addItem("本机 PaddleOCR-VL（离线，图像不出本机）", ROUTE_LOCAL_VL)
        self.re_recognise_engine_combo.addItem("云端 PaddleOCR API", ROUTE_CLOUD)
        grid.addWidget(self.re_recognise_selected_button, 5, 0, 1, 2)
        grid.addWidget(self.re_recognise_engine_combo, 5, 2, 1, 2)

        grid.addWidget(QLabel("页码 ±", group), 3, 0)
        self.bulk_page_spin = QSpinBox(group)
        self.bulk_page_spin.setObjectName("bulkPageSpin")
        self.bulk_page_spin.setRange(1, 1000)
        self.bulk_page_spin.setValue(1)
        self.bulk_page_spin.setMinimumWidth(90)
        grid.addWidget(self.bulk_page_spin, 3, 1)

        for column, (label, delta, selected, suffix) in enumerate(
            (
                ("选中 +", 1, True, "SelectedPlus"),
                ("选中 −", -1, True, "SelectedMinus"),
                ("全部 +", 1, False, "AllPlus"),
                ("全部 −", -1, False, "AllMinus"),
            ),
            start=0,
        ):
            button = QPushButton(label, group)
            button.setObjectName(f"bulkPage{suffix}Button")
            button.clicked.connect(
                lambda *_args, step=delta, only_selected=selected: self._bulk_pages(
                    step, selected=only_selected
                )
            )
            grid.addWidget(button, 4, column)

        self.shift_from_current_minus_button = QPushButton("从当前行起 −", group)
        self.shift_from_current_minus_button.setObjectName("shiftFromCurrentMinusButton")
        self.shift_from_current_minus_button.clicked.connect(
            lambda: self._shift_from_current(-self.bulk_page_spin.value())
        )
        grid.addWidget(self.shift_from_current_minus_button, 3, 2)
        self.shift_from_current_plus_button = QPushButton("从当前行起 +", group)
        self.shift_from_current_plus_button.setObjectName("shiftFromCurrentPlusButton")
        self.shift_from_current_plus_button.clicked.connect(
            lambda: self._shift_from_current(self.bulk_page_spin.value())
        )
        grid.addWidget(self.shift_from_current_plus_button, 3, 3)

        self.auto_sort_check = QCheckBox("改页码后自动按顺序归位", group)
        self.auto_sort_check.setObjectName("autoSortByPageCheck")
        self.auto_sort_check.setChecked(True)
        grid.addWidget(self.auto_sort_check, 6, 0, 1, 2)
        self.problems_only_check = QCheckBox("只看问题行", group)
        self.problems_only_check.setObjectName("tocProblemsOnlyCheck")
        self.problems_only_check.toggled.connect(self._apply_problem_filter)
        grid.addWidget(self.problems_only_check, 6, 2, 1, 2)

        self.bulk_status_label = QLabel("", group)
        self.bulk_status_label.setObjectName("bulkStatusLabel")
        self.bulk_status_label.setWordWrap(True)
        self.bulk_status_label.setMinimumWidth(160)
        grid.addWidget(self.bulk_status_label, 7, 0, 1, 4)
        return group

    def sort_by_page(self) -> bool:
        """Sort rows by PDF page, keeping same-page and unknown-page order stable."""

        ordered = sorted(
            self._candidates,
            key=lambda candidate: (
                candidate.page is None,
                candidate.page if candidate.page is not None else 0,
            ),
        )
        if ordered == self._candidates:
            self.bulk_status_label.setText("当前条目已经按 PDF 页升序排列。")
            return False
        self._push_undo()
        self._candidates = ordered
        self._render()
        self.bulk_status_label.setText("已按 PDF 页升序排序（同页保持原顺序）。")
        return True

    # ------------------------------------------------------------ bulk editing

    def set_page_ceiling(self, page_count: int) -> None:
        """Remember the book's page count so bulk shifts cannot leave the file."""

        self._maximum_page = max(0, int(page_count or 0))
        self._repaint_page_problems()

    def _repaint_page_problems(self) -> None:
        """全书页数/首页变了以后重新标一遍红：越界与否取决于这两个数字。"""

        self._updating = True
        try:
            for row, candidate in enumerate(self._candidates):
                item = self.tree.topLevelItem(row)
                if item is not None:
                    self._paint_page_problem(item, candidate)
        finally:
            self._updating = False
        self._apply_problem_filter()
        self._update_write_state()

    def apply_level(self, level: int, *, rows: Sequence[int] | None = None) -> int:
        """Set the level of *rows* (``None`` = every row); return how many changed."""

        level = max(1, min(int(level), MAXIMUM_LEVEL))
        changed = 0
        for index in self._targets(rows):
            current = self._candidates[index]
            if current.level != level:
                if not changed:
                    self._push_undo()
                self._candidates[index] = replace(current, level=level, reviewed=False)
                changed += 1
        if changed:
            self._render()
        return changed

    def shift_pages(self, delta: int, *, rows: Sequence[int] | None = None) -> int:
        """Move *rows* by *delta* PDF pages (``None`` = every row)."""

        delta = int(delta)
        if delta == 0:
            return 0
        ceiling = self._maximum_page or 10**6
        changed = 0
        for index in self._targets(rows):
            current = self._candidates[index]
            if current.page_pending:
                continue
            page = current.page + delta
            if page < 1 or page > ceiling:
                continue
            if not changed:
                self._push_undo()
            self._candidates[index] = replace(current, page=page, reviewed=False)
            changed += 1
        if changed:
            self._render()
        return changed

    def shift_pages_from_current(self, delta: int, *, start_row: int | None = None) -> int:
        """Shift the chosen row and every following row, retaining normal undo rules."""

        if start_row is None:
            selected = self.selected_rows
            start_row = min(selected) if selected else self._current_row()
        if start_row < 0:
            return 0
        return self.shift_pages(delta, rows=range(start_row, len(self._candidates)))

    def _shift_from_current(self, delta: int) -> None:
        selected = self.selected_rows
        start = min(selected) if selected else self._current_row()
        if start < 0:
            self.bulk_status_label.setText("请先在表格里选中起始行。")
            return
        changed = self.shift_pages_from_current(delta, start_row=start)
        if changed:
            self.bulk_status_label.setText(
                f"已从第 {start + 1} 行起把 {changed} 条目录的 PDF 页码 {delta:+d}；"
                "改动过的行需重新勾选“已校对”。"
            )
        else:
            self.bulk_status_label.setText("从当前行起没有可调整的条目（可能已到页码边界）。")

    def _bulk_level(self, *, selected: bool) -> None:
        rows = self.selected_rows if selected else None
        if selected and not rows:
            self.bulk_status_label.setText("请先在表格里选中要调整的行（可 Ctrl/Shift 多选）。")
            return
        level = int(self.bulk_level_spin.value())
        changed = self.apply_level(level, rows=rows)
        scope = "选中行" if selected else "全部条目"
        if changed:
            self.bulk_status_label.setText(
                f"已把 {changed} 条{scope}的层级设为 {level}；改动过的行需重新勾选“已校对”。"
            )
        else:
            self.bulk_status_label.setText(f"{scope}的层级已经是 {level}，没有改动。")

    def _bulk_pages(self, delta: int, *, selected: bool) -> None:
        rows = self.selected_rows if selected else None
        if selected and not rows:
            self.bulk_status_label.setText("请先在表格里选中要调整的行（可 Ctrl/Shift 多选）。")
            return
        step = int(self.bulk_page_spin.value()) * int(delta)
        changed = self.shift_pages(step, rows=rows)
        scope = "选中行" if selected else "全部条目"
        if changed:
            self.bulk_status_label.setText(
                f"已把 {changed} 条{scope}的 PDF 页码 {step:+d}；改动过的行需重新勾选“已校对”。"
            )
        else:
            self.bulk_status_label.setText(f"{scope}没有可调整的行（可能已到页码边界）。")

    def _targets(self, rows: Sequence[int] | None) -> list[int]:
        if rows is None:
            return list(range(len(self._candidates)))
        return [int(row) for row in rows if 0 <= int(row) < len(self._candidates)]

    # ------------------------------------------- 逐行快捷操作（PdgCntEditor 风格）

    def _current_row(self) -> int:
        item = self.tree.currentItem()
        if item is None:
            return -1
        return self.tree.indexOfTopLevelItem(item)

    def _action_rows(self, rows: Sequence[int] | None) -> list[int]:
        """Rows to act on: explicit rows → selection → the current row."""

        if rows is not None:
            return self._targets(rows)
        selected = self.selected_rows
        if selected:
            return selected
        current = self._current_row()
        return [current] if current >= 0 else []

    def nudge_level(self, delta: int, *, rows: Sequence[int] | None = None) -> int:
        """Change the level of the selection (or current row) by *delta*, in place."""

        changed = 0
        for index in self._action_rows(rows):
            current = self._candidates[index]
            level = max(1, min(current.level + int(delta), MAXIMUM_LEVEL))
            if level != current.level:
                if not changed:
                    self._push_undo()
                self._candidates[index] = replace(current, level=level, reviewed=False)
                self._refresh_item(index)
                changed += 1
        return changed

    def nudge_pages(self, delta: int, *, rows: Sequence[int] | None = None) -> int:
        """Change the PDF page of the selection (or current row) by *delta*, in place."""

        ceiling = self._maximum_page or 10**6
        changed = 0
        for index in self._action_rows(rows):
            current = self._candidates[index]
            if current.page_pending:
                continue
            page = current.page + int(delta)
            if 1 <= page <= ceiling and page != current.page:
                if not changed:
                    self._push_undo()
                self._candidates[index] = replace(current, page=page, reviewed=False)
                self._refresh_item(index)
                changed += 1
        return changed

    def move_rows(self, delta: int, *, rows: Sequence[int] | None = None) -> bool:
        """Move the selected block up/down by *delta* lines, keeping the selection."""

        targets = self._action_rows(rows)
        if not targets:
            self.bulk_status_label.setText("请先选中或点中要移动的行。")
            return False
        start, end = min(targets), max(targets)
        delta = int(delta)
        if start + delta < 0 or end + delta >= len(self._candidates):
            self.bulk_status_label.setText("已经到列表边界，无法继续移动。")
            return False
        target = start - 1 if delta < 0 else end + 1
        return self.reorder_block(list(range(start, end + 1)), target,
                                  position="before" if delta < 0 else "after")

    def reorder_block(self, rows: Sequence[int] | None = None, target: int = 0,
                      *, position: str = "before") -> bool:
        if position not in ("before", "after"):
            raise ValueError("position must be before or after")
        selected = sorted(set(self._action_rows(rows)))
        count = len(self._candidates)
        if not selected or target in selected or not 0 <= target <= count:
            return False
        destination = min(count, target + (position == "after"))
        block = [self._candidates[row] for row in selected]
        rest = [item for row, item in enumerate(self._candidates) if row not in selected]
        destination -= sum(row < destination for row in selected)
        if selected == list(range(destination, destination + len(block))):
            return False
        current = self._current_row()
        self._push_undo()
        self._candidates = rest[:destination] + block + rest[destination:]
        self._render()
        for row in range(destination, destination + len(block)):
            self.tree.topLevelItem(row).setSelected(True)
        current_offset = selected.index(current) if current in selected else 0
        self.tree.setCurrentItem(self.tree.topLevelItem(destination + current_offset))
        self.bulk_status_label.setText(f"已移动 {len(block)} 行。")
        return True

    def _show_context_menu(self, position) -> None:  # noqa: ANN001 - Qt signal payload
        menu = QMenu(self)
        menu.addAction("层级 +1（TAB）", lambda: self._menu_nudge_level(1))
        menu.addAction("层级 −1（Shift+TAB）", lambda: self._menu_nudge_level(-1))
        menu.addSeparator()
        menu.addAction("页码 +1", lambda: self._menu_nudge_pages(1))
        menu.addAction("页码 −1", lambda: self._menu_nudge_pages(-1))
        step = self.bulk_page_spin.value()
        menu.addAction(f"从当前行起页码 −{step}", lambda: self._shift_from_current(-step))
        menu.addAction(f"从当前行起页码 +{step}", lambda: self._shift_from_current(step))
        menu.addSeparator()
        menu.addAction("上移一行（Ctrl+↑）", lambda: self.move_rows(-1))
        menu.addAction("下移一行（Ctrl+↓）", lambda: self.move_rows(1))
        menu.addAction("拖动行也可调整顺序")
        menu.addSeparator()
        menu.addAction("删除选中行（Del）", self._context_delete)
        menu.exec(self.tree.viewport().mapToGlobal(position))

    def _menu_nudge_level(self, delta: int) -> None:
        self._report_nudge(self.nudge_level(delta), f"层级 {delta:+d}")

    def _menu_nudge_pages(self, delta: int) -> None:
        self._report_nudge(self.nudge_pages(delta), f"页码 {delta:+d}")

    def _report_nudge(self, changed: int, what: str) -> None:
        self.bulk_status_label.setText(
            f"已把 {changed} 行{what}；改动过的行需重新勾选“已校对”。"
            if changed
            else f"没有可调整的行（{what}）。"
        )

    def _context_delete(self) -> None:
        if not self.remove_selected():
            self.bulk_status_label.setText("请先选中要删除的行。")

    def eventFilter(self, obj, event) -> bool:  # noqa: ANN001, N802 - Qt API
        if event.type() == QEvent.Type.KeyPress and obj in (self.tree, self.tree.viewport()):
            key = event.key()
            modifiers = event.modifiers()
            control = bool(modifiers & Qt.KeyboardModifier.ControlModifier)
            shift = bool(modifiers & Qt.KeyboardModifier.ShiftModifier)
            if control and key == Qt.Key.Key_Z:
                self.undo()
                return True
            if key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab) and not control:
                self._menu_nudge_level(-1 if (shift or key == Qt.Key.Key_Backtab) else 1)
                return True
            if control and key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
                self.move_rows(-1 if key == Qt.Key.Key_Up else 1)
                return True
            if key == Qt.Key.Key_Delete:
                self._context_delete()
                return True
        return super().eventFilter(obj, event)

    def _render(self) -> None:
        # 重建时保留滚动位置、选中行与当前行——否则改完一行就被弹回列表顶部。
        scroll = self.tree.verticalScrollBar().value()
        selected = set(self.selected_rows)
        current_row = self._current_row()

        self._updating = True
        self.tree.clear()
        for row, candidate in enumerate(self._candidates):
            item = QTreeWidgetItem(
                [
                    candidate.title,
                    str(candidate.level),
                    "待确认" if candidate.page_pending else str(candidate.page),
                    self._printed(candidate),
                    "—" if candidate.confidence is None else f"{candidate.confidence:.0%}",
                    candidate.source,
                    "",
                ]
            )
            item.setData(0, Qt.ItemDataRole.UserRole, row)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsEditable | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(6, Qt.CheckState.Checked if candidate.reviewed else Qt.CheckState.Unchecked)
            item.setToolTip(3, "落在正文首页之前" if self._printed(candidate) == "—" else "")
            self._paint_page_problem(item, candidate)
            self.tree.addTopLevelItem(item)
        self._updating = False
        self._apply_problem_filter()
        self._update_write_state()

        for row in sorted(selected):
            item = self.tree.topLevelItem(row)
            if item is not None:
                item.setSelected(True)
        if 0 <= current_row < self.tree.topLevelItemCount():
            self.tree.setCurrentItem(self.tree.topLevelItem(current_row))
        self.tree.verticalScrollBar().setValue(scroll)

    def _update_from_item(self, item: QTreeWidgetItem, column: int) -> None:
        if self._updating:
            return
        index = item.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(index, int):
            return
        try:
            if column == 0:
                self._apply(index, title=item.text(0))
            elif column == 1:
                level = int(item.text(1))
                if level < 1:
                    self._render()
                    return
                self._apply(index, level=level)
            elif column == 2:
                value = item.text(2).strip()
                page = None if value in ("", "?", "待确认") else int(value)
                if page is not None and page < 1:
                    self._render()
                    return
                self._apply(index, page=page)
            elif column == 3:
                value = item.text(3).strip()
                if value not in ("", "?", "待确认") and int(value) < 1:
                    self._render()
                    return
                self._apply(index, page=None if value in ("", "?", "待确认") else int(value) + self._first_page - 1)
            elif column == 6:
                self._apply(index, reviewed=item.checkState(6) == Qt.CheckState.Checked)
        except ValueError:
            self._render()
        else:
            current = self._candidates[index]
            if column in (1, 2, 3) and (current.level < 1 or (current.page is not None and current.page < 1)):
                self._render()
            else:
                if (column in (2, 3) and current.page is not None
                        and self.auto_sort_check.isChecked()):
                    ordered = sorted(
                        self._candidates,
                        key=lambda candidate: (candidate.page is None,
                                               candidate.page if candidate.page is not None else 0),
                    )
                    if any(left is not right for left, right in zip(ordered, self._candidates)):
                        new_index = next(row for row, candidate in enumerate(ordered) if candidate is current)
                        self._candidates = ordered
                        self._render()
                        self.tree.clearSelection()
                        self.select_row(new_index)
                        self.tree.scrollToItem(self.tree.topLevelItem(new_index))
                        self.bulk_status_label.setText(
                            f"已将「{current.title}」自动归位到第 {new_index + 1} 行。"
                        )
                        return
                # 就地刷新这一行：不重建表格，光标与滚动位置都留在原处。
                self._refresh_item(index)
