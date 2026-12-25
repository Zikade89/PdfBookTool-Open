"""文本模式：整份目录当成纯文本编辑（仿 PdgCntEditor 的文本模式）。

每行形如 ``\\t×级数 + 标题 + TAB + PDF 页码``：
- TAB / Shift+TAB 改变当前行的级数；
- Ctrl+↑ / Ctrl+↓ 移动行（级数不变）；
- 「页码 ±」对选定区域（未选中则全部）整体平移；
- 「左移/右移一栏」「选定区域左齐」「删除空行」等批量操作。

适合大批量录入与页码整体校正；表格模式适合逐条核对。两者在「识别并添加目录」
窗口里用标签页切换，内容互相同步。

批量操作一律**就地改行**（只动受影响那几行的字节），绝不整体 ``setPlainText``：
整篇重写会让滚动位置归零、整篇重新折行、撤销栈被清空——用户会看到「刷新一下」，
而且找不到刚改的地方。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QKeyEvent, QTextCursor
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from pdf_book_tool.domain.toc import TocCandidate, split_trailing_page_slash

PAGE_TAIL = re.compile(r"^(?P<title>.*?)[\s.·・…⋯:;→—\-_/／]+(?P<page>\d{1,4})\s*$")
# 行尾的页码数字（行首 TAB 也算分隔符）；只替换这一个数字，标题与引线一字不动。
PAGE_NUMBER_TAIL = re.compile(r"(?:\t|[\s.·・…⋯:;→—\-_/／]+)(?P<page>\d{1,4})\s*$")
MAXIMUM_LEVEL = 6
HIGHLIGHT_MILLISECONDS = 1500


@dataclass(frozen=True)
class TextEntry:
    """One parsed text line."""

    level: int
    title: str
    page: int | None


def format_entries(candidates: Iterable[TocCandidate]) -> str:
    """Render candidates as ``level tabs + title + TAB + PDF page`` lines."""

    lines: list[str] = []
    for candidate in candidates:
        level = max(1, min(int(candidate.level or 1), MAXIMUM_LEVEL))
        title = str(candidate.title or "").strip()
        page = "?" if candidate.page_pending else str(candidate.page)
        lines.append(f"{'\t' * (level - 1)}{title}\t{page}")
    return "\n".join(lines)


def parse_entries(text: str) -> tuple[TextEntry, ...]:
    """Parse the text form, retaining titles whose pages await review."""

    entries: list[TextEntry] = []
    for raw in str(text).splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        level = 1
        body = line
        while body.startswith("\t"):
            level += 1
            body = body[1:]
        body = body.lstrip(" ")
        title, page = body, None
        page_pending = False
        if "\t" in body:
            head, _, tail = body.rpartition("\t")
            if tail.strip().isdigit():
                title, page = head, int(tail.strip())
            elif tail.strip() in ("", "?", "??", "待确认"):
                title = head
                page_pending = True
        if page is None:
            match = PAGE_TAIL.match(body)
            if match is not None:
                title, page = match.group("title"), int(match.group("page"))
        title = title.strip(" \t.·・…⋯")
        if "/" in title or "／" in title:
            title, page = split_trailing_page_slash(title, page if not page_pending else 0)
        if page_pending:
            page = None
        if len(title) < 1:
            continue
        if page is not None and page < 1:
            page = None
        entries.append(TextEntry(level=max(1, min(level, MAXIMUM_LEVEL)), title=title, page=page))
    return tuple(entries)


class _PlainTextEdit(QPlainTextEdit):
    """A text area where TAB indents instead of moving focus."""

    def __init__(self, owner: "TocTextEditor") -> None:
        super().__init__(owner)
        self._owner = owner

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt API
        key = event.key()
        modifiers = event.modifiers()
        control = bool(modifiers & Qt.KeyboardModifier.ControlModifier)
        shift = bool(modifiers & Qt.KeyboardModifier.ShiftModifier)
        if key == Qt.Key.Key_Tab and not control:
            self._owner.indent_selection(-1 if shift else 1)
            return
        if key == Qt.Key.Key_Backtab:
            self._owner.indent_selection(-1)
            return
        if control and key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            self._owner.move_current_line(-1 if key == Qt.Key.Key_Up else 1)
            return
        super().keyPressEvent(event)


class TocTextEditor(QWidget):
    """Whole-TOC text editing with PdgCntEditor-style batch actions."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._last_cursor_line = 1
        self._highlight_timer: QTimer | None = None
        layout = QVBoxLayout(self)
        hint = QLabel(self)
        hint.setWordWrap(True)
        hint.setText(
            "每行 = 若干 TAB（级数）+ 标题 + TAB + PDF 页码。"
            "TAB / Shift+TAB 调整级数，Ctrl+↑ / Ctrl+↓ 移动行；"
            "下面的按钮作用于**选中行**（没选中就是全部）。"
        )
        # 中文自动换行的 QLabel 会把整行当成"最长不可断段"，最小宽度巨大；
        # 给一个可收缩的下限，否则它会顶宽整个窗口（挤掉预览栏）。
        hint.setMinimumWidth(160)
        layout.addWidget(hint)
        self.text = _PlainTextEdit(self)
        self.text.setObjectName("tocTextEdit")
        self.text.setTabChangesFocus(False)
        layout.addWidget(self.text, 1)
        layout.addLayout(self._build_actions())

    def _build_actions(self) -> QVBoxLayout:
        """Two compact rows (a single row forced the whole dialog to ~1900 px wide)."""

        outer = QVBoxLayout()

        first = QHBoxLayout()
        first.addWidget(QLabel("页码 ±", self))
        self.page_spin = QSpinBox(self)
        self.page_spin.setObjectName("textPageSpin")
        self.page_spin.setRange(1, 1000)
        self.page_spin.setValue(1)
        self.page_spin.setMinimumWidth(90)
        first.addWidget(self.page_spin)

        for label, delta, name in (
            ("选中 +", 1, "textPagePlusButton"),
            ("选中 −", -1, "textPageMinusButton"),
        ):
            button = QPushButton(label, self)
            button.setObjectName(name)
            button.clicked.connect(lambda *_a, step=delta: self.shift_pages(step))
            first.addWidget(button)

        for label, delta, name in (
            ("右移一栏", 1, "textIndentButton"),
            ("左移一栏", -1, "textOutdentButton"),
        ):
            button = QPushButton(label, self)
            button.setObjectName(name)
            button.clicked.connect(lambda *_a, step=delta: self.indent_selection(step))
            first.addWidget(button)
        first.addStretch()
        outer.addLayout(first)

        second = QHBoxLayout()
        for label, delta, name in (
            ("上移一行", -1, "textMoveUpButton"),
            ("下移一行", 1, "textMoveDownButton"),
        ):
            button = QPushButton(label, self)
            button.setObjectName(name)
            button.clicked.connect(lambda *_a, step=delta: self.move_current_line(step))
            second.addWidget(button)

        self.flatten_button = QPushButton("选中区域左齐", self)
        self.flatten_button.setObjectName("textFlattenButton")
        self.flatten_button.clicked.connect(self.flatten_selection)
        second.addWidget(self.flatten_button)

        self.clean_button = QPushButton("删除空行", self)
        self.clean_button.setObjectName("textCleanButton")
        self.clean_button.clicked.connect(self.remove_blank_lines)
        second.addWidget(self.clean_button)

        second.addStretch()
        self.status_label = QLabel("", self)
        self.status_label.setObjectName("textEditorStatus")
        self.status_label.setWordWrap(True)
        second.addWidget(self.status_label, 2)
        outer.addLayout(second)
        return outer

    # ------------------------------------------------------------------- content

    def set_entries(self, candidates: Iterable[TocCandidate]) -> None:
        self.clear_change_highlight()
        self.text.setPlainText(format_entries(candidates))
        self.status_label.setText(f"已载入 {len(tuple(candidates))} 行。")

    def entries(self) -> tuple[TocCandidate, ...]:
        """Parse the text back into candidates (skipped lines are reported)."""

        raw_lines = [line for line in self.text.toPlainText().splitlines() if line.strip()]
        parsed = parse_entries(self.text.toPlainText())
        skipped = len(raw_lines) - len(parsed)
        if skipped:
            self.status_label.setText(f"有 {skipped} 行没有标题，已忽略。")
        return tuple(
            TocCandidate(
                title=entry.title,
                level=entry.level,
                page=entry.page,
                confidence=None,
                source="text-mode",
            )
            for entry in parsed
        )

    def line_count(self) -> int:
        return len([line for line in self.text.toPlainText().splitlines() if line.strip()])

    # ------------------------------------------------------------------- actions

    def selected_lines(self) -> tuple[int, int]:
        """First and last line touched by the selection (whole text when empty)."""

        cursor = self.text.textCursor()
        document = self.text.document()
        if not cursor.hasSelection():
            return (0, max(0, document.blockCount() - 1))
        start = document.findBlock(cursor.selectionStart()).blockNumber()
        end = document.findBlock(cursor.selectionEnd()).blockNumber()
        return (min(start, end), max(start, end))

    def shift_pages(self, delta: int) -> None:
        """Add ``delta × page_spin`` to the page of the selected lines."""

        step = int(self.page_spin.value()) * int(delta)
        changed, skipped = self._edit_pages(step)
        if changed:
            message = f"已把 {changed} 行的页码 {step:+d}（停在第 {self._last_cursor_line} 行）"
            if skipped:
                message += f"，另 {skipped} 行没有可改的页码已跳过"
            self.status_label.setText(message + "。")
        else:
            self.status_label.setText(f"没有可调整的行（停在第 {self._last_cursor_line} 行）。")

    def indent_selection(self, delta: int) -> None:
        changed = self._edit_levels(int(delta))
        self.status_label.setText(
            f"已调整 {changed} 行的级数（停在第 {self._last_cursor_line} 行）。"
            if changed
            else f"没有可调整的行（停在第 {self._last_cursor_line} 行）。"
        )

    def flatten_selection(self) -> None:
        changed = self._edit_levels(None)
        self.status_label.setText(
            f"已把 {changed} 行左齐为一级（停在第 {self._last_cursor_line} 行）。"
            if changed
            else f"没有可调整的行（停在第 {self._last_cursor_line} 行）。"
        )

    def remove_blank_lines(self) -> None:
        """Delete the blank lines in the selection (whole text when nothing is selected)."""

        self.clear_change_highlight()
        document = self.text.document()
        blank = [block for block in self._selected_blocks() if not block.text().strip()]
        if not blank:
            self.status_label.setText(f"没有空行（停在第 {self._last_cursor_line} 行）。")
            return
        cursor = self.text.textCursor()
        current_block = cursor.blockNumber()
        column = max(0, cursor.position() - cursor.block().position())
        editor = QTextCursor(document)
        editor.beginEditBlock()
        try:
            for block in reversed(blank):
                editor.setPosition(block.position())
                editor.setPosition(
                    block.position() + block.length(), QTextCursor.MoveMode.KeepAnchor
                )
                editor.removeSelectedText()
        finally:
            editor.endEditBlock()
        removed_before = sum(1 for block in blank if block.blockNumber() < current_block)
        target = document.findBlockByNumber(max(0, current_block - removed_before))
        restored = QTextCursor(target)
        restored.setPosition(target.position() + min(column, len(target.text())))
        self.text.setTextCursor(restored)
        self._last_cursor_line = target.blockNumber() + 1
        self.status_label.setText(f"已删除 {len(blank)} 个空行（停在第 {self._last_cursor_line} 行）。")

    def move_current_line(self, delta: int) -> None:
        """Move the current line (or the selected block) up/down by *delta* lines."""

        self.clear_change_highlight()
        cursor = self.text.textCursor()
        document = self.text.document()
        # QTextCursor 会跟着文本改动漂移，所以先把光标位置拍成整数快照。
        caret_block = cursor.blockNumber()
        column = max(0, cursor.position() - cursor.block().position())
        if cursor.hasSelection():
            start, end = self.selected_lines()
        else:
            start = end = caret_block
        if delta < 0 and start == 0:
            return
        if delta > 0 and end >= document.blockCount() - 1:
            return
        lines = self.text.toPlainText().splitlines()
        span = lines[start : end + 1]
        if delta < 0:
            low, high = start - 1, end
            reordered = [*span, lines[start - 1]]
        else:
            low, high = start, end + 1
            reordered = [lines[end + 1], *span]
        first = document.findBlockByNumber(low)
        last = document.findBlockByNumber(high)
        editor = QTextCursor(document)
        editor.beginEditBlock()
        try:
            # 只替换「被移动的行 + 换过来的那一行」这一小段，其它行一个字节都不动。
            editor.setPosition(first.position())
            editor.setPosition(
                last.position() + last.length() - 1, QTextCursor.MoveMode.KeepAnchor
            )
            editor.insertText("\n".join(reordered))
        finally:
            editor.endEditBlock()
        moved = start + int(delta)
        offset = caret_block - start
        target = document.findBlockByNumber(
            max(0, min(moved + offset, document.blockCount() - 1))
        )
        restored = QTextCursor(target)
        restored.setPosition(target.position() + min(column, len(target.text())))
        self.text.setTextCursor(restored)
        self._last_cursor_line = target.blockNumber() + 1
        self._highlight(range(low, high + 1))
        self.status_label.setText(
            f"已把选中的 {len(span)} 行移动 {delta:+d} 行（停在第 {self._last_cursor_line} 行）。"
        )

    def clear_change_highlight(self) -> None:
        """Drop the 「刚改过这几行」background highlight."""

        if self._highlight_timer is not None:
            self._highlight_timer.stop()
        self.text.setExtraSelections([])

    # ------------------------------------------------------------------ internals

    def _selected_blocks(self) -> list:
        start, end = self.selected_lines()
        document = self.text.document()
        return [
            document.findBlockByNumber(number)
            for number in range(start, min(end + 1, document.blockCount()))
        ]

    def _edit_levels(self, delta: int | None) -> int:
        """Indent/outdent (flatten when *delta* is None) the selected lines in place."""

        self.clear_change_highlight()
        editor = QTextCursor(self.text.document())
        touched: list[int] = []
        editor.beginEditBlock()
        try:
            # 倒序改：前面那些行号的 block.position() 才不会被后面的改动推走。
            for block in reversed(self._selected_blocks()):
                line = block.text()
                if not parse_entries(line):
                    continue
                actual = len(line) - len(line.lstrip("\t"))
                current = max(1, min(actual + 1, MAXIMUM_LEVEL))
                desired_level = 1 if delta is None else current + int(delta)
                desired = max(1, min(desired_level, MAXIMUM_LEVEL)) - 1
                if desired == actual:
                    continue
                editor.setPosition(block.position())
                if actual:
                    editor.setPosition(block.position() + actual, QTextCursor.MoveMode.KeepAnchor)
                    editor.removeSelectedText()
                editor.insertText("\t" * desired)
                touched.append(block.blockNumber())
        finally:
            editor.endEditBlock()
        self._last_cursor_line = self.text.textCursor().blockNumber() + 1
        self._highlight(touched)
        return len(touched)

    def _edit_pages(self, step: int) -> tuple[int, int]:
        """Shift the page numbers of the selected lines in place (titles stay untouched)."""

        self.clear_change_highlight()
        editor = QTextCursor(self.text.document())
        touched: list[int] = []
        changed = skipped = 0
        editor.beginEditBlock()
        try:
            for block in reversed(self._selected_blocks()):
                line = block.text()
                match = PAGE_NUMBER_TAIL.search(line)
                if not parse_entries(line):
                    skipped += 1
                    continue
                if match is None:
                    continue  # 「待确认」（?）或没有页码的行：保持原样
                page = int(match.group("page"))
                if page + step < 1:
                    skipped += 1
                    continue
                start = block.position() + match.start("page")
                editor.setPosition(start)
                editor.setPosition(
                    start + len(match.group("page")), QTextCursor.MoveMode.KeepAnchor
                )
                editor.insertText(str(page + step))
                touched.append(block.blockNumber())
                changed += 1
        finally:
            editor.endEditBlock()
        self._last_cursor_line = self.text.textCursor().blockNumber() + 1
        self._highlight(touched)
        return changed, skipped

    def _highlight(self, block_numbers: Iterable[int]) -> None:
        """Briefly tint the lines that just changed, so the user can see where they are."""

        numbers = sorted({int(number) for number in block_numbers})
        if not numbers:
            return
        colour = self.text.palette().color(self.text.palette().ColorRole.Highlight)
        colour.setAlpha(65)
        selections = []
        for number in numbers:
            block = self.text.document().findBlockByNumber(number)
            if not block.isValid():
                continue
            selection = QTextEdit.ExtraSelection()
            selection.cursor = QTextCursor(block)
            selection.format.setBackground(colour)
            selections.append(selection)
        if not selections:
            return
        self.text.setExtraSelections(selections)
        if self._highlight_timer is None:
            self._highlight_timer = QTimer(self)
            self._highlight_timer.setSingleShot(True)
            self._highlight_timer.timeout.connect(self.clear_change_highlight)
        self._highlight_timer.start(HIGHLIGHT_MILLISECONDS)


def level_of(line: str) -> int:
    """Convenience for tests: the parsed level of one text line."""

    parsed = parse_entries(line)
    return parsed[0].level if parsed else 0


def pages_of(lines: Sequence[str]) -> tuple[int, ...]:
    """Convenience for tests: the parsed pages of several text lines."""

    return tuple(entry.page for entry in parse_entries("\n".join(lines)))
