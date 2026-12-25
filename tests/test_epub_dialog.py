from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox, QSpinBox, QDoubleSpinBox

from pdf_book_tool.services.app_settings import EpubSettings
from pdf_book_tool.services.app_settings import AppSettingsStore
from pdf_book_tool.services.workflow import EpubBatchResult, EpubBookResult
from pdf_book_tool.ui.epub_dialog import EpubDialog


@pytest.fixture(autouse=True)
def ensure_qapplication():
    QApplication.instance() or QApplication([])


class FakeWorkflow:
    def __init__(self):
        self.calls = []

    def export_epubs(self, sources, *, options, progress, add_to_queue):
        self.calls.append((sources, options, add_to_queue))
        return EpubBatchResult((EpubBookResult(sources[0], None, None, None, None, None, None),), ())

    def cancel_epubs(self):
        pass


def test_options_detection_missing_calibre_and_results(tmp_path, monkeypatch):
    for method in ("information", "warning", "critical", "question"):
        monkeypatch.setattr(QMessageBox, method, lambda *args, **kwargs: QMessageBox.StandardButton.Ok)
    source = tmp_path / "one.epub"
    source.write_bytes(b"x")
    workflow = FakeWorkflow()
    dialog = EpubDialog(workflow, [source], settings=EpubSettings(to_pdf=False, font_size_pt=26), settings_store=AppSettingsStore(tmp_path / "settings.json"))
    try:
        assert dialog.files.count() == 1
        assert dialog.font_size_spin.value() == 26.25
        assert dialog.sizeHint().width() > 0
        assert dialog.options().to_pdf is False
        assert dialog.findChild(type(dialog.style_combo), "epubSplitModeCombo") is not None
        assert dialog.findChild(QSpinBox, "epubSplitThresholdSpin") is not None
        dialog.split_mode_combo.setCurrentIndex(dialog.split_mode_combo.findData("never"))
        assert not dialog.split_threshold_spin.isEnabled()
        assert dialog.style_combo.currentData() == "academic-a4"
        assert dialog.options().split_mode == "never"
        dialog.split_mode_combo.setCurrentIndex(dialog.split_mode_combo.findData("auto"))
        assert dialog.split_threshold_spin.isEnabled()
        assert dialog.style_combo.currentData() == "academic-a4"
        dialog.use_recommended_button.click()
        assert dialog.font_size_spin.value() == 16.5
        assert dialog.font_size_spin.suffix() == " pt"
        assert dialog.font_size_spin.singleStep() == 0.75
        dialog.font_size_spin.setValue(22.0)
        assert dialog.font_size_spin.value() == 21.75
        assert "21.75pt" in dialog.font_size_hint_label.text() and "29px" in dialog.font_size_hint_label.text()
        assert dialog.options().font_size_pt == dialog.font_size_spin.value()
        dialog.font_size_spin.setValue(16.6)
        assert dialog.font_size_spin.value() == 16.5
        assert "16.5pt" in dialog.font_size_hint_label.text() and "22px" in dialog.font_size_hint_label.text()
        assert dialog.options().font_size_pt == dialog.font_size_spin.value()
        assert "16.5pt" in dialog.font_size_hint_label.text() and "22px" in dialog.font_size_hint_label.text()
        assert dialog.indent_spin.value() == 2.0
        assert dialog.justify_check.isChecked()
        assert "推荐" in dialog.recommendation_label.text()
        dialog.font_size_spin.setValue(17.25)
        assert "23px" in dialog.font_size_hint_label.text()
        assert dialog.style_combo.currentData() == "custom"
        assert dialog.options().style_preset == "custom"
        assert dialog.options().indent_em == 2.0 and dialog.options().justify
        dialog.pdf_check.setChecked(True)
        dialog.calibre_edit.clear()
        dialog.start()
        assert workflow.calls == []
        dialog.pdf_check.setChecked(False)
        dialog._finished(EpubBatchResult((EpubBookResult(source, source, None, None, None, None, None),), (("bad.epub", "损坏"),)))
        assert dialog.progress_bar.format() == "%p%"
        assert dialog.results.count() == 2
    finally:
        dialog.close()
