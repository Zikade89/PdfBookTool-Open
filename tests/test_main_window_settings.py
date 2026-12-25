"""Regression checks for the main-window settings action."""

from __future__ import annotations

import ast
import inspect
import os
import textwrap
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QDialog  # noqa: E402

from pdf_book_tool.services.app_settings import AppSettingsStore  # noqa: E402
from pdf_book_tool.services.job_manager import JobManager  # noqa: E402
from pdf_book_tool.services.job_store import JobStore  # noqa: E402
from pdf_book_tool.ui.main_window import MainWindow  # noqa: E402
from pdf_book_tool.ui.settings_dialog import SettingsDialog  # noqa: E402
from pdf_book_tool.ui.toc_workbench_dialog import TocWorkbenchDialog  # noqa: E402


@pytest.fixture(scope="module")
def application() -> QApplication:
    return QApplication.instance() or QApplication([])


def test_open_settings_constructs_dialog_and_persists_result(
    application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 回归：用户点“设置”时抛 TypeError: unexpected keyword argument 'settings_store'。
    settings_path = tmp_path / "settings.json"
    chosen = tmp_path / "chosen"
    window = MainWindow(
        JobManager(JobStore(tmp_path / "old")),
        settings_store=AppSettingsStore(settings_path),
    )

    def accept_with_real_dialog_values(dialog: SettingsDialog) -> int:
        dialog.directory_edit.setText(str(chosen))
        dialog._accept_if_usable()
        return dialog.result()

    monkeypatch.setattr(SettingsDialog, "exec", accept_with_real_dialog_values)

    window._open_settings()

    stored = AppSettingsStore(settings_path).load()
    assert stored.work_directory == chosen
    assert chosen.is_dir()
    window.close()


def test_main_window_dialog_call_keywords_match_signatures() -> None:
    """Keep main-window dialog calls aligned with their constructor APIs."""

    source = textwrap.dedent(inspect.getsource(MainWindow))
    tree = ast.parse(source)
    dialog_types = {
        "SettingsDialog": SettingsDialog,
        "TocWorkbenchDialog": TocWorkbenchDialog,
    }
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in dialog_types
    ]

    assert {node.func.id for node in calls} == set(dialog_types)
    for call in calls:
        signature = inspect.signature(dialog_types[call.func.id])
        accepted_keywords = {
            parameter.name
            for parameter in signature.parameters.values()
            if parameter.kind
            in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        }
        accepts_arbitrary_keywords = any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in signature.parameters.values()
        )
        if not accepts_arbitrary_keywords:
            unexpected = {
                keyword.arg for keyword in call.keywords if keyword.arg is not None
            } - accepted_keywords
            assert not unexpected, (
                f"{call.func.id} call at line {call.lineno} has unsupported keywords: "
                f"{sorted(unexpected)}"
            )
