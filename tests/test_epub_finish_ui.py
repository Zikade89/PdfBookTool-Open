import pytest
from PySide6.QtWidgets import QApplication, QMessageBox, QDialog

from pdf_book_tool.services.workflow import EpubBatchResult, EpubBookResult
from pdf_book_tool.services.app_settings import AppSettingsStore
from pdf_book_tool.ui.epub_dialog import EpubDialog
from pdf_book_tool.ui.epub_finish_dialog import EpubFinishDialog


@pytest.fixture(autouse=True)
def no_modal_messages(monkeypatch):
    for method in ("information", "warning", "critical", "question"):
        monkeypatch.setattr(QMessageBox, method, lambda *args, **kwargs: QMessageBox.StandardButton.Ok)


class FakeWorkflow:
    def __init__(self): self.calls = []
    def finish_epubs(self, books, **kwargs):
        self.calls.append(kwargs)
        return type("Outcome", (), {"results": (), "failures": (), "removed_count": 1, "cleaned": ()})()


def sample(tmp_path):
    source = tmp_path / "a.epub"
    return EpubBookResult(source, tmp_path / "a.normalized.epub", tmp_path / "a.pdf", None, None, None, None)


def test_finish_dialog_checkboxes_and_hint(tmp_path):
    QApplication.instance() or QApplication([])
    dialog = EpubFinishDialog([sample(tmp_path)])
    assert dialog.delete_original and dialog.keep_backup and dialog.cleanup
    assert "backup" in dialog.hint_label.text() and "PDF 不会被删除" in dialog.hint_label.text()
    dialog.delete_original_check.setChecked(False)
    assert not dialog.keep_backup_check.isEnabled() and "保留不动" in dialog.hint_label.text()
    dialog.delete_original_check.setChecked(True)
    dialog.keep_backup_check.setChecked(False)
    assert "无法恢复" in dialog.hint_label.text()
    dialog.cleanup_check.setChecked(False)
    assert "中间文件会保留" in dialog.hint_label.text()
    dialog.close()


def test_finish_button_and_workflow_call(tmp_path, monkeypatch):
    QApplication.instance() or QApplication([])
    workflow = FakeWorkflow()
    dialog = EpubDialog(workflow, settings_store=AppSettingsStore(tmp_path / "settings.json"))
    result = sample(tmp_path)
    dialog._finished(EpubBatchResult((result,), ()))
    assert dialog.finish_button.isEnabled()
    class Accepted:
        delete_original = False
        keep_backup = False
        cleanup = True
        def __init__(self, *args, **kwargs): pass
        def exec(self): return QDialog.DialogCode.Accepted
    monkeypatch.setattr("pdf_book_tool.ui.epub_dialog.EpubFinishDialog", Accepted)
    dialog._finish_epubs()
    assert workflow.calls == [{"delete_original": False, "keep_backup": False, "cleanup": True}]
    assert not dialog.finish_button.isEnabled() and dialog._last_batch is None
    assert any("a.epub" in dialog.results.item(i).text() for i in range(dialog.results.count()))
    dialog._finished(EpubBatchResult((), (("bad.epub", "损坏"),)))
    assert not dialog.finish_button.isEnabled()
    dialog.close()
