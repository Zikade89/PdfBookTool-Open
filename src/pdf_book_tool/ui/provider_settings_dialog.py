"""Configuration dialog for optional OpenAI-compatible OCR providers."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QVBoxLayout,
)

from pdf_book_tool.domain.provider_settings import ProviderSettings


class SecretSaver(Protocol):
    """The small secret-store surface required by this dialog."""

    def save(self, secret: str) -> str: ...


from pdf_book_tool.ui.window_geometry import configure_resizable_window


class ProviderSettingsDialog(QDialog):
    """Edit provider metadata while routing any API key only to DPAPI storage."""

    def __init__(
        self,
        secret_store: SecretSaver,
        *,
        settings: ProviderSettings | None = None,
        on_saved: Callable[[ProviderSettings], None] | None = None,
        parent: QDialog | None = None,
    ) -> None:
        super().__init__(parent)
        self._secret_store = secret_store
        self._existing_settings = settings
        self._on_saved = on_saved
        self.saved_settings: ProviderSettings | None = None

        self.setWindowTitle("OCR 服务设置")
        self.setSizeGripEnabled(True)
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.api_base_url_edit = QLineEdit(settings.api_base_url if settings else "", self)
        self.api_base_url_edit.setPlaceholderText("https://api.example.com/v1")
        form.addRow("API 地址：", self.api_base_url_edit)
        self.model_edit = QLineEdit(settings.model if settings else "", self)
        form.addRow("视觉模型：", self.model_edit)
        self.api_key_edit = QLineEdit(self)
        self.api_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_key_edit.setPlaceholderText("留空以保留已保存的密钥")
        form.addRow("API 密钥：", self.api_key_edit)
        layout.addLayout(form)

        self.error_label = QLabel(self)
        self.error_label.setStyleSheet("color: #a00")
        self.error_label.hide()
        layout.addWidget(self.error_label)

        self.button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Cancel | QDialogButtonBox.StandardButton.Save,
            parent=self,
        )
        self.button_box.accepted.connect(self._save_and_accept)
        self.button_box.rejected.connect(self.reject)
        layout.addWidget(self.button_box)

        configure_resizable_window(self, key="provider_settings_dialog")

    def save_settings(self) -> ProviderSettings:
        """Validate metadata and save a new API key only through ``secret_store``."""

        raw_key = self.api_key_edit.text()
        if raw_key:
            reference = self._secret_store.save(raw_key)
        elif self._existing_settings is not None:
            reference = self._existing_settings.secret_reference
        else:
            raise ValueError("请输入 API 密钥")

        settings = ProviderSettings(
            api_base_url=self.api_base_url_edit.text().strip(),
            model=self.model_edit.text().strip(),
            secret_reference=reference,
        )
        self.saved_settings = settings
        self._existing_settings = settings
        self.api_key_edit.clear()
        if self._on_saved is not None:
            self._on_saved(settings)
        return settings

    def _save_and_accept(self) -> None:
        try:
            self.save_settings()
        except ValueError as error:
            self.error_label.setText(str(error))
            self.error_label.show()
            return
        self.accept()
