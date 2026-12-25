"""可自由缩放、拖动的页面查看器（用于目录工作台的预览）。

目标是"能看见整页、也能放大看细节"：

* 默认**适应窗口**（整页可见），窗口变大变小会自动重新适配；
* 滚轮 / Ctrl+滚轮放大缩小，也可用 缩小 / 放大 / 100% / 适应窗口 按钮；
* 按住拖动平移；
* 放大到一定程度会**按需要的分辨率重新渲染**（缓存住，不会每滚动一格就重渲染）。

场景坐标用 PDF 点（1 pt = 1 场景单位），因此缩放比例就是 `view.transform().m11()`：
100% 即"1 pt ≈ 1 屏幕像素"。
"""

from __future__ import annotations

from pathlib import Path

import fitz
from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import QImage, QPainter, QPixmap, QTransform, QWheelEvent, QResizeEvent
from PySide6.QtWidgets import (
    QGraphicsPixmapItem,
    QGraphicsScene,
    QGraphicsView,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

MINIMUM_SCALE = 0.15
MAXIMUM_SCALE = 6.0
BASE_DPI = 96.0
MAXIMUM_RENDER_DPI = 320.0
WHEEL_STEP = 1.15
FIT_MARGIN = 0.98
#: 缓存的渲染分辨率与需要值相差超过这个比例才重新渲染。
RERENDER_TOLERANCE = 0.35


class _PageView(QGraphicsView):
    """A QGraphicsView that zooms on wheel instead of scrolling."""

    zoom_requested = Signal(float)

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802 - Qt API
        delta = event.angleDelta().y()
        if delta == 0:
            super().wheelEvent(event)
            return
        factor = WHEEL_STEP if delta > 0 else 1.0 / WHEEL_STEP
        self.zoom_requested.emit(factor)
        event.accept()


class PageViewer(QWidget):
    """Show one PDF page with free zoom, panning and fit-to-window."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._pdf: Path | None = None
        self._page_number = 0
        self._page_size = (1.0, 1.0)
        self._rendered_dpi = 0.0
        self._fit_mode = True

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.scene = QGraphicsScene(self)
        self.view = _PageView(self)
        self.view.setScene(self.scene)
        self.view.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        self.view.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.view.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.view.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.view.zoom_requested.connect(self.zoom_by)
        layout.addWidget(self.view, 1)

        self.item: QGraphicsPixmapItem | None = None
        layout.addLayout(self._build_controls())

    # ------------------------------------------------------------------ controls

    def _build_controls(self) -> QHBoxLayout:
        row = QHBoxLayout()
        self.zoom_out_button = QPushButton("缩小", self)
        self.zoom_out_button.setObjectName("viewerZoomOutButton")
        self.zoom_out_button.clicked.connect(lambda *_: self.zoom_by(1.0 / 1.25))
        row.addWidget(self.zoom_out_button)

        self.zoom_in_button = QPushButton("放大", self)
        self.zoom_in_button.setObjectName("viewerZoomInButton")
        self.zoom_in_button.clicked.connect(lambda *_: self.zoom_by(1.25))
        row.addWidget(self.zoom_in_button)

        self.actual_button = QPushButton("100%", self)
        self.actual_button.setObjectName("viewerActualButton")
        self.actual_button.clicked.connect(lambda *_: self.set_scale(1.0))
        row.addWidget(self.actual_button)

        self.fit_button = QPushButton("适应窗口", self)
        self.fit_button.setObjectName("viewerFitButton")
        self.fit_button.clicked.connect(lambda *_: self.fit_to_window())
        row.addWidget(self.fit_button)

        self.zoom_label = QLabel("—", self)
        self.zoom_label.setObjectName("viewerZoomLabel")
        row.addWidget(self.zoom_label)
        row.addStretch()
        self.hint_label = QLabel("滚轮缩放 · 按住拖动平移", self)
        self.hint_label.setObjectName("viewerHintLabel")
        row.addWidget(self.hint_label)
        return row

    # ------------------------------------------------------------------ content

    def set_page(self, pdf: Path, page_number: int) -> bool:
        """Render one page (replacing the previous content). Returns success."""

        try:
            with fitz.open(Path(pdf)) as document:
                if not 1 <= int(page_number) <= document.page_count:
                    return False
                page = document.load_page(int(page_number) - 1)
                rect = page.rect
                self._page_size = (rect.width, rect.height)
        except Exception:  # noqa: BLE001 - a preview must never break the window
            return False

        self._pdf = Path(pdf)
        self._page_number = int(page_number)
        self._rendered_dpi = 0.0
        if self._fit_mode:
            self._render_for_scale(self._fit_scale())
            self.fit_to_window()
        else:
            self._render_for_scale(self.scale())
        return True

    def clear_page(self) -> None:
        self.scene.clear()
        self.item = None
        self._pdf = None
        self._page_number = 0
        self.zoom_label.setText("—")

    @property
    def page_number(self) -> int:
        return self._page_number

    def has_page(self) -> bool:
        return self.item is not None

    def scale(self) -> float:
        """Current zoom (1.0 = one PDF point per screen pixel)."""

        return float(self.view.transform().m11())

    def zoom_by(self, factor: float) -> None:
        self.set_scale(self.scale() * float(factor))

    def set_scale(self, scale: float) -> None:
        scale = max(MINIMUM_SCALE, min(MAXIMUM_SCALE, float(scale)))
        self._fit_mode = False
        self._render_for_scale(scale)
        self.view.setTransform(QTransform.fromScale(scale, scale))
        self.zoom_label.setText(f"{round(scale * 100)}%")

    def fit_to_window(self) -> None:
        self._fit_mode = True
        scale = self._fit_scale()
        self._render_for_scale(scale)
        self.view.setTransform(QTransform.fromScale(scale, scale))
        self.zoom_label.setText(f"适应窗口（{round(scale * 100)}%）")

    def is_fit_mode(self) -> bool:
        return self._fit_mode

    # ------------------------------------------------------------------ internals

    def _fit_scale(self) -> float:
        width, height = self._page_size
        viewport = self.view.viewport().size()
        if width <= 0 or height <= 0 or viewport.width() <= 0 or viewport.height() <= 0:
            return 1.0
        scale = min(viewport.width() / width, viewport.height() / height) * FIT_MARGIN
        return max(MINIMUM_SCALE, min(MAXIMUM_SCALE, scale))

    def _render_for_scale(self, scale: float) -> None:
        """Render at a DPI suited to *scale*, reusing the cache when close enough."""

        if self._pdf is None:
            return
        wanted = max(BASE_DPI, min(MAXIMUM_RENDER_DPI, BASE_DPI * max(1.0, scale)))
        if self.item is not None and self._rendered_dpi > 0:
            drift = abs(wanted - self._rendered_dpi) / self._rendered_dpi
            if drift < RERENDER_TOLERANCE:
                return
        pixmap = self._render_page(wanted)
        if pixmap is None:
            return
        self._rendered_dpi = wanted
        if self.item is None:
            self.item = QGraphicsPixmapItem(pixmap)
            self.scene.addItem(self.item)
        else:
            self.item.setPixmap(pixmap)
        # 让图像占满"页面尺寸"这么多场景单位，于是场景单位 = PDF 点。
        width, height = self._page_size
        if pixmap.width() > 0:
            factor = width / pixmap.width()
            self.item.setScale(factor)
            self.scene.setSceneRect(QRectF(0, 0, width, height))

    def _render_page(self, dpi: float) -> QPixmap | None:
        if self._pdf is None or not self._page_number:
            return None
        try:
            with fitz.open(self._pdf) as document:
                page = document.load_page(self._page_number - 1)
                zoom = dpi / 72.0
                pixmap = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
                image = QImage.fromData(pixmap.tobytes("png"), "PNG")
        except Exception:  # noqa: BLE001 - preview must not break the window
            return None
        if image.isNull():
            return None
        return QPixmap.fromImage(image)

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        if self._fit_mode and self.item is not None:
            scale = self._fit_scale()
            self.view.setTransform(QTransform.fromScale(scale, scale))
            self.zoom_label.setText(f"适应窗口（{round(scale * 100)}%）")
