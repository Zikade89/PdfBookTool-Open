from pathlib import Path

from pdf_book_tool.services.workflow import EpubBookResult, PdfWorkflow


def book(source, normalized=None, pdf=None):
    return EpubBookResult(Path(source), Path(normalized) if normalized else None, Path(pdf) if pdf else None, None, None, None, None)


def workflow(tmp_path):
    return PdfWorkflow(object())


def test_backup_name_sequence_and_cleanup(tmp_path):
    source = tmp_path / "书名.epub"
    normalized = tmp_path / "书名.normalized.epub"
    pdf = tmp_path / "书名.pdf"
    source.write_bytes(b"original")
    normalized.write_bytes(b"normalized")
    pdf.write_bytes(b"pdf")
    result = workflow(tmp_path).finish_epubs([book(source, normalized, pdf)])
    assert not source.exists()
    assert (tmp_path / "backup" / "书名.backup.epub").read_bytes() == b"original"
    assert not normalized.exists() and pdf.read_bytes() == b"pdf"
    source.write_bytes(b"again")
    workflow(tmp_path).finish_epubs([book(source)])
    assert (tmp_path / "backup" / "书名.backup-2.epub").read_bytes() == b"again"


def test_no_backup_and_cleanup_options(tmp_path):
    source = tmp_path / "x.epub"; normalized = tmp_path / "x.normalized.epub"
    source.write_bytes(b"x"); normalized.write_bytes(b"n")
    outcome = workflow(tmp_path).finish_epubs([book(source, normalized)], keep_backup=False)
    assert not source.exists() and not list((tmp_path / "backup").glob("*"))
    assert not normalized.exists() and outcome.cleaned == (normalized,)
    source.write_bytes(b"x"); normalized.write_bytes(b"n")
    workflow(tmp_path).finish_epubs([book(source, normalized)], cleanup=False, delete_original=False)
    assert source.exists() and normalized.exists()


def test_delete_original_false_and_pdf_protection(tmp_path):
    source = tmp_path / "x.epub"; normalized = tmp_path / "x.normalized.epub"; pdf = tmp_path / "x.pdf"
    source.write_bytes(b"x"); normalized.write_bytes(b"n"); pdf.write_bytes(b"pdf")
    result = workflow(tmp_path).finish_epubs([book(source, normalized, pdf)], delete_original=False)
    assert source.exists() and not normalized.exists() and pdf.exists() and result.removed_count == 0
    same = workflow(tmp_path).finish_epubs([book(pdf, None, pdf)])
    assert pdf.exists() and any("成品与原件" in reason for _, reason in same.failures)


def test_missing_source_failure_is_per_book_and_e2e(tmp_path):
    missing = tmp_path / "missing.epub"
    valid = tmp_path / "a.epub"; normalized = tmp_path / "a.normalized.epub"; pdf = tmp_path / "a.pdf"
    valid.write_bytes(b"epub"); normalized.write_bytes(b"normalized"); pdf.write_bytes(b"pdf")
    outcome = workflow(tmp_path).finish_epubs([book(missing), book(valid, normalized, pdf)])
    assert any(name == "missing.epub" and "原文件已不存在" in reason for name, reason in outcome.failures)
    assert (tmp_path / "backup" / "a.backup.epub").read_bytes() == b"epub"
    assert not normalized.exists() and pdf.exists()
