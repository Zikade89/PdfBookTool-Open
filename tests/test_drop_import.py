"""Drag-and-drop import: dragging PDFs (or a folder of them) into the window."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDragLeaveEvent, QDropEvent
from PySide6.QtWidgets import QApplication

from pdf_book_tool.services.job_manager import JobManager
from pdf_book_tool.services.job_store import JobStore
from pdf_book_tool.ui import drop_import
from pdf_book_tool.ui import main_window as window_module
from pdf_book_tool.ui.drop_import import collect_pdfs, dropped_paths
from pdf_book_tool.ui.main_window import MainWindow


@pytest.fixture(scope="module")
def application() -> QApplication:
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def no_modal_dialogs(monkeypatch) -> None:
    """A real modal dialog would block an offscreen test forever."""

    for name in ("information", "warning", "critical"):
        monkeypatch.setattr(window_module.QMessageBox, name, staticmethod(lambda *a, **k: None))


def _pdf(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"%PDF-1.4\n")
    return path


def _mime(paths: list[Path], *, extra: list[QUrl] | None = None) -> QMimeData:
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(path)) for path in paths] + list(extra or []))
    return mime


def _drop_event(mime: QMimeData) -> QDropEvent:
    event = QDropEvent(
        QPointF(10, 10),
        Qt.DropAction.CopyAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    # QDropEvent does not take ownership of the payload; dropping the Python
    # reference would leave the event pointing at freed memory.
    event._mime_reference = mime  # type: ignore[attr-defined]
    return event


def _enter_event(mime: QMimeData) -> QDragEnterEvent:
    event = QDragEnterEvent(
        QPoint(10, 10),
        Qt.DropAction.CopyAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    event._mime_reference = mime  # type: ignore[attr-defined]
    return event


def _window(tmp_path: Path) -> MainWindow:
    return MainWindow(JobManager(JobStore(tmp_path / "jobs")), workflow=None)


def test_dropped_paths_skips_non_local_urls(tmp_path: Path) -> None:
    local_pdf = tmp_path / "a.pdf"
    mime = _mime([local_pdf], extra=[QUrl("https://example.com/b.pdf")])

    assert dropped_paths(mime) == [local_pdf]
    assert dropped_paths(QMimeData()) == []


def test_collect_pdfs_expands_folders_dedupes_and_reports_overflow(tmp_path: Path) -> None:
    first = _pdf(tmp_path / "books" / "a.pdf")
    nested = _pdf(tmp_path / "books" / "sub" / "b.pdf")
    _pdf(tmp_path / "books" / "notes.txt")
    _pdf(tmp_path / "other" / "c.pdf")

    files, overflow = collect_pdfs(
        [tmp_path / "books", first, tmp_path / "other" / "c.pdf", tmp_path / "missing.pdf"]
    )

    assert [path.name for path in files] == ["a.pdf", "b.pdf", "c.pdf"]
    assert nested in files and overflow == 0


def test_collect_pdfs_stops_at_the_cap(tmp_path: Path) -> None:
    for index in range(4):
        _pdf(tmp_path / "many" / f"{index}.pdf")

    files, overflow = collect_pdfs([tmp_path / "many"], limit=2)

    assert len(files) == 2 and overflow == 2


def test_accepts_drop_only_for_pdfs_and_folders(tmp_path: Path) -> None:
    text = tmp_path / "readme.txt"
    text.write_text("no", encoding="utf-8")
    folder = tmp_path / "empty"
    folder.mkdir()
    archive = tmp_path / "book.zip"
    archive.write_bytes(b"PK\x05\x06" + b"\x00" * 18)

    assert drop_import.accepts_drop([_pdf(tmp_path / "a.pdf")]) is True
    assert drop_import.accepts_drop([folder]) is True
    assert drop_import.accepts_drop([archive]) is True
    assert drop_import.accepts_drop([text]) is False
    assert drop_import.accepts_drop([tmp_path / "missing.pdf"]) is False


def test_collect_archives_finds_zips_in_files_and_folders(tmp_path: Path) -> None:
    direct = tmp_path / "direct.zip"
    direct.write_bytes(b"PK")
    nested = tmp_path / "lot" / "nested.zip"
    nested.parent.mkdir()
    nested.write_bytes(b"PK")
    (tmp_path / "lot" / "readme.txt").write_text("x", encoding="utf-8")

    archives, overflow = drop_import.collect_archives([direct, tmp_path / "lot"])

    assert archives == [direct, nested]
    assert overflow == 0


def test_collect_pdg_folders_only_takes_folders_with_pages(tmp_path: Path) -> None:
    book = tmp_path / "14673739"
    book.mkdir()
    (book / "000001.pdg").write_bytes(b"x")
    empty = tmp_path / "empty"
    empty.mkdir()

    folders, overflow = drop_import.collect_pdg_folders([book, empty, tmp_path / "nope"])

    assert folders == [book]
    assert overflow == 0


def test_window_imports_a_dropped_pdf_and_a_dropped_folder(
    application: QApplication, tmp_path: Path
) -> None:
    window = _window(tmp_path)
    single = _pdf(tmp_path / "single.pdf")
    _pdf(tmp_path / "folder" / "inside.pdf")
    _pdf(tmp_path / "folder" / "nested" / "deep.pdf")

    window.dropEvent(_drop_event(_mime([single])))
    window.dropEvent(_drop_event(_mime([tmp_path / "folder"])))

    names = [window.job_table.item(row, 0).text() for row in range(window.job_table.rowCount())]
    # The queue is rendered in job-id order, not import order.
    assert sorted(names) == ["deep.pdf", "inside.pdf", "single.pdf"]
    assert "已导入" in window.statusBar().currentMessage()


def test_window_rejects_a_drop_without_pdfs(application: QApplication, tmp_path: Path) -> None:
    window = _window(tmp_path)
    text = tmp_path / "notes.txt"
    text.write_text("no", encoding="utf-8")
    event = _drop_event(_mime([text]))

    window.dropEvent(event)

    assert event.isAccepted() is False
    assert window.job_table.rowCount() == 0

    # An empty folder is accepted as a drag but has nothing to import.
    empty = tmp_path / "empty"
    empty.mkdir()
    window.dropEvent(_drop_event(_mime([empty])))

    assert window.job_table.rowCount() == 0
    assert "没有找到 PDF" in window.statusBar().currentMessage()


def test_window_accepts_only_valid_drags(application: QApplication, tmp_path: Path) -> None:
    window = _window(tmp_path)
    assert window.acceptDrops() is True

    good = _enter_event(_mime([_pdf(tmp_path / "a.pdf")]))
    window.dragEnterEvent(good)
    assert good.isAccepted() is True
    assert "松开鼠标" in window.statusBar().currentMessage()

    bad = _enter_event(_mime([tmp_path / "a.pdf.tmp"]))
    window.dragEnterEvent(bad)
    assert bad.isAccepted() is False

    window.dragLeaveEvent(QDragLeaveEvent())
    assert window.statusBar().currentMessage() == ""


def test_job_table_forwards_dropped_paths_to_the_window(
    application: QApplication, tmp_path: Path
) -> None:
    """Dropping on the list itself must work: the viewport is what the cursor hits."""

    window = _window(tmp_path)
    table = window.job_table
    assert table.acceptDrops() is True and table.viewport().acceptDrops() is True
    dropped = _pdf(tmp_path / "dropped.pdf")

    event = _enter_event(_mime([dropped]))
    table.dragEnterEvent(event)
    assert event.isAccepted() is True
    assert "border" in table.styleSheet()

    table.dropEvent(_drop_event(_mime([dropped])))

    assert table.styleSheet() == ""
    assert window.job_table.rowCount() == 1
    assert window.job_table.item(0, 0).text() == "dropped.pdf"


def test_import_reports_the_cap_when_a_folder_is_too_big(
    application: QApplication, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(drop_import, "MAX_DROPPED_FILES", 2)
    monkeypatch.setattr(window_module, "MAX_DROPPED_FILES", 2)
    window = _window(tmp_path)
    for index in range(4):
        _pdf(tmp_path / "many" / f"{index}.pdf")

    window.dropEvent(_drop_event(_mime([tmp_path / "many"])))

    assert window.job_table.rowCount() == 2
    message = window.statusBar().currentMessage()
    assert "超出单次上限" in message and "2" in message
