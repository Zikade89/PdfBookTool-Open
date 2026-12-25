"""Explicit, one-request consent for remote OCR transmissions."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, TypeVar

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QFormLayout, QLabel, QVBoxLayout

from pdf_book_tool.services.ocr.openai_compatible import RequestManifest


OcrResult = TypeVar("OcrResult")


class ConsentedOcrProvider(Protocol[OcrResult]):
    """The provider interface used only after a dialog grant."""

    def extract(
        self, images: Sequence[bytes], *, approved_manifest: RequestManifest
    ) -> OcrResult: ...


from pdf_book_tool.ui.window_geometry import configure_resizable_window


class OcrConsentDialog(QDialog):
    """Show the exact remote OCR scope before a caller invokes ``extract``.

    This dialog deliberately accepts only a request manifest.  API keys are
    credentials, not request metadata, and never form part of its widgets.
    """

    def __init__(
        self,
        manifest: RequestManifest,
        *,
        api_key: str | None = None,
        note: str = "",
        parent: object | None = None,
    ) -> None:
        super().__init__(parent)
        # Kept only for compatibility with callers that have loaded a secret;
        # it must never be rendered, retained as a widget property, or logged.
        del api_key
        self._manifest = manifest
        self._approved = False

        self.setWindowTitle("确认发送目录页")
        self.setSizeGripEnabled(True)
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("将把所选目录页的渲染图片发送到以下服务：", self))

        details = QFormLayout()
        details.addRow("目标服务：", QLabel(manifest.destination_origin, self))
        details.addRow("识别模型：", QLabel(manifest.model, self))
        details.addRow(
            "发送页码：",
            QLabel(", ".join(str(page) for page in manifest.selected_page_numbers), self),
        )
        layout.addLayout(details)

        if note:
            note_label = QLabel(note, self)
            note_label.setWordWrap(True)
            note_label.setMinimumWidth(160)  # 中文换行标签的最小宽度会顶宽窗口
            layout.addWidget(note_label)

        self.button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Cancel | QDialogButtonBox.StandardButton.Ok,
            parent=self,
        )
        self.button_box.button(QDialogButtonBox.StandardButton.Ok).setText("同意并继续")
        self.button_box.accepted.connect(self.accept)
        self.button_box.rejected.connect(self.reject)
        layout.addWidget(self.button_box)

        configure_resizable_window(self, key="ocr_consent_dialog")

    @property
    def is_approved(self) -> bool:
        """Whether this dialog instance received an explicit approval action."""

        return self._approved

    def accept(self) -> None:
        """Record this specific user approval before closing the dialog."""

        self._approved = True
        super().accept()

    def approved_manifest(self) -> RequestManifest:
        """Return the manifest only after the user explicitly approved it."""

        if not self._approved:
            raise RuntimeError("remote OCR requires explicit user consent")
        return self._manifest


def extract_after_consent(
    dialog: OcrConsentDialog,
    provider: ConsentedOcrProvider[OcrResult],
    images: Sequence[bytes],
) -> OcrResult:
    """Invoke OCR only after this dialog instance records explicit consent."""

    return provider.extract(images, approved_manifest=dialog.approved_manifest())
