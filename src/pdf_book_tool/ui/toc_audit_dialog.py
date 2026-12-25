"""「AI 校对结果」：让用户逐条决定要不要采纳 AI 的页码/增删建议。

AI 改标题与层级是可直接撤销的，但**书签的跳转目标不能由模型说了算**，所以凡
是"改页码 / 新增条目 / 删除条目"的建议都进这个窗口：

- 已经由本机页眉/页脚核对通过的页码建议**默认勾选**（那是有证据的）；
- 只有 AI 说法的、以及增删条目，**默认不勾选**，要用户自己看了"现在 / 建议 / 依据"再点；
- 窗口只收集选择，不动文件；点「应用勾选的 N 项」才由调用方作用到条目上。
"""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from pdf_book_tool.services.ocr.toc_audit import PendingChange

_COLUMNS = ("采纳", "类型", "位置", "条目", "现在", "AI 建议", "依据 / 理由")


from pdf_book_tool.ui.window_geometry import configure_resizable_window


class TocAuditDialog(QDialog):
    """Review window for the AI audit's pending changes (check → apply)."""

    def __init__(
        self, pending: Sequence[PendingChange], parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self._pending = tuple(pending)
        self.setWindowTitle("AI 校对结果：待确认的修改")
        self.resize(1180, 560)
        self.setSizeGripEnabled(True)
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)

        layout = QVBoxLayout(self)
        verified = sum(1 for item in self._pending if item.verified)
        self.summary_label = QLabel(self)
        self.summary_label.setObjectName("tocAuditSummary")
        self.summary_label.setWordWrap(True)
        self.summary_label.setMinimumWidth(160)  # 中文换行标签别顶宽窗口
        self.summary_label.setText(
            f"AI 提出 {len(self._pending)} 项需要你确认的修改；"
            f"其中 {verified} 项页码已由本机页眉/页脚核对通过，已默认勾选。\n"
            "「本机已核验」= 该页的页眉/页脚真的印着这个页码；「仅 AI 判断」= 没有本机证据，"
            "请自己看「现在 / 建议 / 依据」再决定。勾选后点「应用勾选的修改」。"
        )
        layout.addWidget(self.summary_label)

        self.tree = QTreeWidget(self)
        self.tree.setObjectName("tocAuditTree")
        self.tree.setColumnCount(len(_COLUMNS))
        self.tree.setHeaderLabels(list(_COLUMNS))
        self.tree.setRootIsDecorated(False)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        header = self.tree.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.tree.setColumnWidth(0, 56)
        for column, width in ((1, 70), (2, 80), (3, 260), (4, 200), (5, 240)):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Interactive)
            self.tree.setColumnWidth(column, width)
        header.setSectionResizeMode(6, QHeaderView.ResizeMode.Stretch)
        self.tree.itemChanged.connect(lambda *_: self._update_apply_state())

        for change in self._pending:
            item = QTreeWidgetItem(
                [
                    "",
                    change.kind_label,
                    f"第 {change.index + 1} 行",
                    change.title,
                    change.current,
                    change.suggested,
                    f"{change.evidence_label}：{change.reason}",
                ]
            )
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(
                0, Qt.CheckState.Checked if change.verified else Qt.CheckState.Unchecked
            )
            self.tree.addTopLevelItem(item)
        layout.addWidget(self.tree, 1)

        row = QHBoxLayout()
        self.check_all_button = QPushButton("全部勾选", self)
        self.check_all_button.setObjectName("tocAuditCheckAllButton")
        self.check_all_button.clicked.connect(lambda *_: self._set_all(Qt.CheckState.Checked))
        row.addWidget(self.check_all_button)

        self.uncheck_all_button = QPushButton("全部不选", self)
        self.uncheck_all_button.setObjectName("tocAuditUncheckAllButton")
        self.uncheck_all_button.clicked.connect(
            lambda *_: self._set_all(Qt.CheckState.Unchecked)
        )
        row.addWidget(self.uncheck_all_button)
        row.addStretch()

        self.button_box = QDialogButtonBox(self)
        self.apply_button = self.button_box.addButton(
            "应用勾选的修改", QDialogButtonBox.ButtonRole.AcceptRole
        )
        self.apply_button.setObjectName("tocAuditApplyButton")
        self.skip_button = self.button_box.addButton(
            "都不应用", QDialogButtonBox.ButtonRole.RejectRole
        )
        self.skip_button.setObjectName("tocAuditSkipButton")
        self.button_box.accepted.connect(self.accept)
        self.button_box.rejected.connect(self.reject)
        row.addWidget(self.button_box)
        layout.addLayout(row)
        self._update_apply_state()

    # ------------------------------------------------------------------- 选择

        configure_resizable_window(self, key="toc_audit_dialog")

    def checked_changes(self) -> tuple[PendingChange, ...]:
        """勾选了的建议（顺序与传入一致）。"""

        return tuple(
            change
            for row, change in enumerate(self._pending)
            if self.tree.topLevelItem(row).checkState(0) == Qt.CheckState.Checked
        )

    def accepted(self) -> tuple[PendingChange, ...]:
        """Accept 后应作用到条目上的建议。"""

        return self.checked_changes()

    def _set_all(self, state: Qt.CheckState) -> None:
        for row in range(self.tree.topLevelItemCount()):
            self.tree.topLevelItem(row).setCheckState(0, state)

    def _update_apply_state(self) -> None:
        count = len(self.checked_changes())
        self.apply_button.setText(
            f"应用勾选的修改（{count} 项）" if count else "应用勾选的修改"
        )
        self.apply_button.setEnabled(count > 0)
