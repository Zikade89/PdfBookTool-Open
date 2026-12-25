"""统一配色主题系统，提供现代化的配色方案。"""

from __future__ import annotations

from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication


class Theme:
    """现代配色主题：参考 Tailwind 和主流设计系统。"""

    # 主色系（蓝色系 - 操作按钮、高亮）
    PRIMARY = "#2563eb"  # blue-600
    PRIMARY_HOVER = "#1d4ed8"  # blue-700
    PRIMARY_LIGHT = "#dbeafe"  # blue-50

    # 成功/确认色
    SUCCESS = "#10b981"  # emerald-500
    SUCCESS_LIGHT = "#d1fae5"  # emerald-100

    # 警告色
    WARNING = "#f59e0b"  # amber-500
    WARNING_LIGHT = "#fef3c7"  # amber-100

    # 错误/危险色
    DANGER = "#ef4444"  # red-500
    DANGER_LIGHT = "#fee2e2"  # red-100

    # 中性色系（灰阶）
    BACKGROUND = "#f6f8fa"  # 主背景
    BACKGROUND_SECONDARY = "#f8fafc"  # slate-50 次级背景
    BACKGROUND_TERTIARY = "#f1f5f9"  # slate-100 三级背景

    BORDER = "#e2e8f0"  # slate-200 边框
    BORDER_HOVER = "#cbd5e1"  # slate-300 悬停边框

    TEXT = "#0f172a"  # slate-900 主文本
    TEXT_SECONDARY = "#475569"  # slate-600 次级文本
    TEXT_MUTED = "#94a3b8"  # slate-400 禁用文本

    # 进度条配色
    PROGRESS_BACKGROUND = "#e2e8f0"  # slate-200
    PROGRESS_CHUNK = "#2563eb"  # 与主色一致

    @classmethod
    def progress_bar_style(cls) -> str:
        """返回统一的进度条样式表。"""
        return f"""
            QProgressBar {{
                border: 1px solid {cls.BORDER};
                border-radius: 6px;
                background-color: {cls.PROGRESS_BACKGROUND};
                text-align: center;
                height: 20px;
                font-size: 12px;
                color: {cls.TEXT};
            }}
            QProgressBar::chunk {{
                background-color: {cls.PROGRESS_CHUNK};
                border-radius: 5px;
            }}
        """

    @classmethod
    def button_style(cls, variant: str = "primary") -> str:
        """返回统一的按钮样式。

        Args:
            variant: "primary" | "secondary" | "success" | "danger"
        """
        if variant == "primary":
            bg, hover, text = cls.PRIMARY, cls.PRIMARY_HOVER, "#ffffff"
        elif variant == "success":
            bg, hover, text = cls.SUCCESS, "#059669", "#ffffff"
        elif variant == "danger":
            bg, hover, text = cls.DANGER, "#dc2626", "#ffffff"
        else:  # secondary
            bg, hover, text = cls.BACKGROUND_TERTIARY, cls.BORDER_HOVER, cls.TEXT

        return f"""
            QPushButton {{
                background-color: {bg};
                color: {text};
                border: 1px solid {cls.BORDER if variant == 'secondary' else bg};
                border-radius: 6px;
                padding: 6px 16px;
                font-size: 14px;
            }}
            QPushButton:hover {{
                background-color: {hover};
            }}
            QPushButton:pressed {{
                background-color: {hover};
                border-color: {hover};
            }}
            QPushButton:disabled {{
                background-color: {cls.BACKGROUND_TERTIARY};
                color: {cls.TEXT_MUTED};
                border-color: {cls.BORDER};
            }}
        """

    @classmethod
    def app_stylesheet(cls) -> str:
        """Return the shared light theme for the application's Qt widgets."""

        return f"""
            QMainWindow, QDialog, QWidget {{ background-color: {cls.BACKGROUND}; color: {cls.TEXT};
                font-family: 'Microsoft YaHei UI', 'PingFang SC', 'Segoe UI', sans-serif; font-size: 12px; }}
            QToolBar {{ background: #ffffff; border: 0; border-bottom: 1px solid {cls.BORDER};
                spacing: 5px; padding: 7px 10px; }}
            QToolBar::separator {{ background: {cls.BORDER}; width: 1px; margin: 5px 8px; }}
            QToolButton {{ border: 0; border-radius: 6px; padding: 7px 10px; background: transparent; }}
            QToolButton:hover {{ background: #eff6ff; color: {cls.PRIMARY_HOVER}; }}
            QToolButton:pressed {{ background: #dbeafe; }}
            QToolButton:disabled {{ color: {cls.TEXT_MUTED}; }}
            QPushButton {{ background: #ffffff; color: {cls.TEXT}; border: 1px solid {cls.BORDER};
                border-radius: 6px; padding: 4px 12px; min-height: 18px; }}
            QPushButton:hover {{ background: #f8fafc; border-color: {cls.BORDER_HOVER}; }}
            QPushButton:pressed {{ background: #eff6ff; }}
            QPushButton[primary="true"] {{ background: {cls.PRIMARY}; color: #ffffff;
                border-color: {cls.PRIMARY}; }}
            QPushButton[primary="true"]:hover {{ background: {cls.PRIMARY_HOVER}; border-color: {cls.PRIMARY_HOVER}; }}
            QPushButton:disabled, QPushButton[primary="true"]:disabled {{ background: #f1f5f9;
                color: {cls.TEXT_MUTED}; border-color: {cls.BORDER}; }}
            QTableWidget, QTreeWidget, QListWidget {{ background: #ffffff; alternate-background-color: #f8fafc;
                border: 1px solid {cls.BORDER}; border-radius: 8px; selection-background-color: #eff6ff;
                selection-color: {cls.PRIMARY_HOVER}; }}
            QTableWidget::item, QTreeWidget::item, QListWidget::item {{ padding: 4px 8px;
                border-bottom: 1px solid #f1f5f9; }}
            QTableWidget::item:hover, QTreeWidget::item:hover, QListWidget::item:hover {{ background: #f8fafc; }}
            QHeaderView::section {{ background: #f8fafc; color: {cls.TEXT_SECONDARY};
                border: 0; border-bottom: 1px solid {cls.BORDER}; padding: 8px 10px; font-weight: 600; }}
            QGroupBox {{ background: #ffffff; border: 1px solid {cls.BORDER}; border-radius: 8px;
                margin-top: 8px; padding: 8px 8px 6px; }}
            QGroupBox::title {{ subcontrol-origin: margin; left: 12px; padding: 0 5px;
                color: {cls.TEXT_SECONDARY}; background: #ffffff; }}
            QTabWidget::pane {{ background: #ffffff; border: 1px solid {cls.BORDER}; border-radius: 6px; }}
            QTabBar::tab {{ background: #f8fafc; color: {cls.TEXT_SECONDARY}; border: 0;
                border-bottom: 2px solid transparent; padding: 8px 14px; }}
            QTabBar::tab:selected {{ background: #ffffff; color: {cls.PRIMARY_HOVER};
                border-bottom: 2px solid {cls.PRIMARY}; }}
            QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox, QTextEdit, QPlainTextEdit {{
                background: #ffffff; color: {cls.TEXT}; border: 1px solid {cls.BORDER};
                border-radius: 6px; padding: 3px 7px; selection-background-color: #dbeafe;
                selection-color: {cls.TEXT}; }}
            QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus,
            QTextEdit:focus, QPlainTextEdit:focus {{ border: 1px solid {cls.PRIMARY}; }}
            QComboBox::drop-down {{ border: 0; width: 20px; }}
            QSplitter::handle {{ background: {cls.BORDER}; }}
            QSplitter::handle:hover {{ background: #93c5fd; }}
            QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
            QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px; }}
            QScrollBar::handle {{ background: #cbd5e1; border-radius: 4px; min-height: 24px; min-width: 24px; }}
            QScrollBar::handle:hover {{ background: #94a3b8; }}
            QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
            QStatusBar {{ background: #ffffff; color: {cls.TEXT_SECONDARY}; border-top: 1px solid {cls.BORDER}; }}
            QLabel#versionLabel {{ color: {cls.TEXT_MUTED}; background: transparent; }}
        """


def apply_theme(app: QApplication) -> None:
    """Install Fusion and the common light theme on an application."""

    # Startup unit tests replace QApplication with a minimal fake.
    if not all(hasattr(app, name) for name in ("setStyle", "setFont", "setStyleSheet")):
        return
    app.setStyle("Fusion")
    font = QFont("Microsoft YaHei UI", 10)
    font.setFamilies(["Microsoft YaHei UI", "PingFang SC", "Segoe UI", "sans-serif"])
    app.setFont(font)
    app.setStyleSheet(Theme.app_stylesheet())
