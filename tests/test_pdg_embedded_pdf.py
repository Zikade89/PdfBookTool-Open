"""现成 PDF 成员的 TDD 覆盖。"""

from __future__ import annotations

import zipfile
from pathlib import Path
from types import SimpleNamespace

import fitz
import pytest
from PySide6.QtWidgets import QApplication

from pdg_fixtures import jpeg_bytes, sample_book, zipcrypto_zip
from pdf_book_tool.services.pdg.archive import (
    ArchiveError,
    extract_members,
    is_pdf_member,
    list_members,
)
from pdf_book_tool.services.pdg.converter import ConversionError, convert
from pdf_book_tool.services.pdg.pdf_members import (
    embedded_pdf_members,
    extract_embedded_pdfs,
)
from pdf_book_tool.services.workflow import ArchiveImportResult, PdfWorkflow
from pdf_book_tool.services.job_manager import JobManager
from pdf_book_tool.services.job_store import JobStore
from pdf_book_tool.ui.pdg_import_dialog import PdgImportDialog, describe_outcome


def _pdf_bytes(pages: int = 2, *, toc: bool = False) -> bytes:
    document = fitz.open()
    for _ in range(pages):
        document.new_page()
    if toc:
        document.set_toc([[1, "第一条", 1], [1, "第二条", min(2, pages)]])
    data = document.tobytes()
    document.close()
    return data


def test_zipcrypto_fixture_is_readable_by_stdlib(tmp_path: Path) -> None:
    archive = zipcrypto_zip(tmp_path / "book.zip", {"book.pdf": _pdf_bytes()}, b"pw")
    with zipfile.ZipFile(archive) as opened:
        with opened.open("book.pdf", pwd=b"pw") as stream:
            assert stream.read().startswith(b"%PDF")


def test_list_members_is_central_directory_only_and_filters_directories(tmp_path: Path) -> None:
    archive = tmp_path / "members.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as opened:
        opened.writestr("folder/", b"")
        opened.writestr("folder/second.pdf", b"pdf")
        opened.writestr("first.pdg", b"pdg")
    assert list_members(archive) == ("folder/second.pdf", "first.pdg")


def test_pdf_classification_works_for_archives_and_folders(tmp_path: Path) -> None:
    pdf_archive = tmp_path / "pdf.zip"
    with zipfile.ZipFile(pdf_archive, "w") as opened:
        opened.writestr("book.PDF", b"pdf")
    assert is_pdf_member("nested/book.PDF")
    assert embedded_pdf_members(pdf_archive) == ("book.PDF",)

    pdg_archive = sample_book(tmp_path / "pdg.zip")
    assert embedded_pdf_members(pdg_archive) == ()

    folder = tmp_path / "folder"
    (folder / "nested").mkdir(parents=True)
    (folder / "nested" / "book.pdf").write_bytes(b"pdf")
    assert embedded_pdf_members(folder) == ("nested/book.pdf",)


def test_encrypted_pdf_is_extracted_streamingly_with_size_validation(tmp_path: Path) -> None:
    data = _pdf_bytes()
    archive = zipcrypto_zip(tmp_path / "locked.zip", {"nested/book.pdf": data}, b"pw")
    extracted = extract_members(archive, ["nested/book.pdf"], tmp_path / "out", extra_passwords=(b"pw",))
    assert extracted == (tmp_path / "out" / "book.pdf",)
    assert extracted[0].read_bytes() == data


def test_failed_external_extractor_silently_falls_back_to_builtin_zipcrypto(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pdf_book_tool.services.pdg.archive as archive_module

    data = _pdf_bytes()
    archive = zipcrypto_zip(tmp_path / "locked.zip", {"book.pdf": data}, b"pw")
    monkeypatch.setattr(archive_module, "pdf_extractor_name", lambda: "bsdtar")
    monkeypatch.setattr(archive_module, "_pdf_extractor_path", lambda _name: "tar.exe")
    calls = []

    def fail_external(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(archive_module.subprocess, "run", fail_external)
    extracted = extract_members(archive, ["book.pdf"], tmp_path / "out", extra_passwords=(b"pw",))
    assert extracted[0].read_bytes() == data
    assert calls and calls[0][1]["stdout"] is archive_module.subprocess.DEVNULL


def test_embedded_pdf_metadata_and_bounded_byte_progress(tmp_path: Path) -> None:
    archive = tmp_path / "book.zip"
    data = _pdf_bytes(3, toc=True)
    with zipfile.ZipFile(archive, "w") as opened:
        opened.writestr("book.pdf", data)
    updates = []
    pdfs = extract_embedded_pdfs(archive, tmp_path / "pdfs", progress=updates.append)
    assert embedded_pdf_members(archive) == ("book.pdf",)
    assert [(item.pages, item.bookmarks, item.size_bytes) for item in pdfs] == [(3, 2, len(data))]
    assert updates and len(updates) <= 100
    assert all(0 <= update.done <= update.total for update in updates)


def test_converter_explains_that_existing_pdf_is_queued_directly(tmp_path: Path) -> None:
    archive = tmp_path / "pdf-only.zip"
    with zipfile.ZipFile(archive, "w") as opened:
        opened.writestr("book.pdf", _pdf_bytes())
    with pytest.raises(ConversionError, match="现成 PDF.*直接加入任务列表"):
        convert(archive, tmp_path / "out")


def test_extract_does_not_call_read_entries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive = tmp_path / "pdf-only.zip"
    data = _pdf_bytes()
    with zipfile.ZipFile(archive, "w") as opened:
        opened.writestr("book.pdf", data)
    import pdf_book_tool.services.pdg.archive as archive_module

    monkeypatch.setattr(archive_module, "read_entries", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError()))
    assert extract_embedded_pdfs(archive, tmp_path / "out")[0].size_bytes == len(data)


def test_workflow_imports_each_embedded_pdf_as_a_job(tmp_path: Path) -> None:
    archive = tmp_path / "pdfs.zip"
    with zipfile.ZipFile(archive, "w") as opened:
        opened.writestr("one.pdf", _pdf_bytes(1))
        opened.writestr("two.pdf", _pdf_bytes(2))
    manager = JobManager(JobStore(tmp_path / "jobs"))
    outcome = PdfWorkflow(manager, optimizer=None).import_archives([archive])
    assert outcome.imported_count == 0
    assert outcome.embedded_pdf_count == 2
    assert len(outcome.pdf_results) == 1
    assert len(manager.list()) == 2
    assert all(pdf.path.is_file() for item in outcome.pdf_results for pdf in item.pdfs)
    for job in manager.list():
        assert job.source.parent.name in {job.id}
        assert job.artifacts["archive"] == archive


def test_workflow_keeps_the_existing_pdg_path(tmp_path: Path) -> None:
    archive = sample_book(tmp_path / "pdg.zip")
    result = PdfWorkflow(JobManager(JobStore(tmp_path / "jobs")), optimizer=None).import_archive(archive)
    assert isinstance(result, ArchiveImportResult)


def test_pdf_only_dialog_reports_existing_pdf_and_collects_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    application = QApplication.instance() or QApplication([])
    archive = tmp_path / "pdfs.zip"
    with zipfile.ZipFile(archive, "w") as opened:
        opened.writestr("one.pdf", _pdf_bytes(2))
    outcome = PdfWorkflow(JobManager(JobStore(tmp_path / "jobs")), optimizer=None).import_archives([archive])
    text = describe_outcome(outcome)
    dialog = PdgImportDialog(outcome)
    assert "现成 PDF" in text
    assert "已加入任务列表" in text
    assert "没有需要转换" not in text
    assert dialog.outputs == (outcome.pdf_results[0].pdfs[0].path,)
    dialog.close()
    application.processEvents()


def test_oversized_member_is_rejected_before_writing(tmp_path: Path) -> None:
    archive = tmp_path / "large.zip"
    with zipfile.ZipFile(archive, "w") as opened:
        opened.writestr("large.pdf", b"x")
    with pytest.raises(ArchiveError, match="过大"):
        import pdf_book_tool.services.pdg.archive as archive_module
        old = archive_module.MAX_ENTRY_BYTES
        archive_module.MAX_ENTRY_BYTES = 0
        try:
            extract_members(archive, ["large.pdf"], tmp_path / "out")
        finally:
            archive_module.MAX_ENTRY_BYTES = old
