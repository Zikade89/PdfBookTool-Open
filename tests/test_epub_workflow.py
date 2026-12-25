from pathlib import Path
import shutil

import fitz

from pdf_book_tool.services.app_settings import EpubSettings
from pdf_book_tool.services.epub.detection import EpubFonts
from pdf_book_tool.services.epub.normalize import EpubNormalizeStats, detect_xhtml_files, normalize_file
from pdf_book_tool.services.epub.pdf_export import EpubPdfResult, PdfFacts
from pdf_book_tool.services.job_manager import JobManager
from pdf_book_tool.services.job_store import JobStore
from pdf_book_tool.services.workflow import PdfWorkflow


def test_batch_failure_collision_queue_and_progress(tmp_path, monkeypatch):
    import pdf_book_tool.services.workflow as module
    verified_fonts = ("NotoSerifCJKsc-Regular",)
    monkeypatch.setattr(module, "verify_pdf", lambda _path: PdfFacts(1, (), 0, False, verified_fonts))
    sources = [tmp_path / "good.epub", tmp_path / "bad.epub"]
    for source in sources:
        source.write_bytes(b"epub")
    (tmp_path / "good.normalized.epub").write_bytes(b"prior")
    (tmp_path / "good.pdf").write_bytes(b"prior")
    tools = [tmp_path / f"{part}.bin" for part in ("body", "hei", "kai", "convert")]
    for tool in tools:
        tool.write_bytes(b"x")
    monkeypatch.setattr(module, "detect_ebook_convert", lambda *_: tools[3])
    monkeypatch.setattr(module, "detect_fonts", lambda *_: EpubFonts(*tools[:3]))
    def normalize(source, output):
        if source.name == "bad.epub":
            raise ValueError("损坏 EPUB")
        shutil.copyfile(source, output)
        return EpubNormalizeStats(xhtml_files_detected=1)
    monkeypatch.setattr(module, "normalize_epub", normalize)
    forwarded = []
    missing_roles = ()
    def export(source, output, options, **kwargs):
        forwarded.append(options)
        with fitz.open() as pdf:
            pdf.new_page(width=595, height=842)
            pdf.save(output)
        return EpubPdfResult(output, 0.1, ("fake",), {"source_roles": ["body"]}, font_roles=missing_roles)
    monkeypatch.setattr(module, "export_pdf", export)
    manager = JobManager(JobStore(tmp_path / "jobs"))
    workflow = PdfWorkflow(manager)
    progress = []
    result = workflow.export_epubs(sources, options=EpubSettings(), progress=progress.append)
    assert len(result.results) == 1
    assert result.failures == (("bad.epub", "损坏 EPUB"),)
    good = result.results[0]
    assert good.normalized_epub != tmp_path / "good.normalized.epub"
    assert good.pdf != tmp_path / "good.pdf"
    assert good.job_id == manager.list()[0].id
    assert good.pdf_facts == PdfFacts(1, (), 0, False, ("NotoSerifCJKsc-Regular",))
    assert any("第 1/2 本 ·" in item.message for item in progress)
    assert any("单次转换" in item.message for item in progress)
    assert any("成品字体：正文 ✓ 黑体 — 楷体 —" in item.message for item in progress)
    assert forwarded[0].split_mode == "auto" and forwarded[0].documents_per_volume == 60
    verified_fonts = ()
    missing_progress = []
    workflow.export_epubs([sources[0]], options=EpubSettings(), progress=missing_progress.append)
    assert any("成品字体：正文 ✗ 黑体 — 楷体 —" in item.message for item in missing_progress)


def test_normalize_only_does_not_queue(tmp_path, monkeypatch):
    import pdf_book_tool.services.workflow as module
    source = tmp_path / "one.epub"
    source.write_bytes(b"epub")
    chapter = tmp_path / "chapter.xhtml"
    chapter.write_text("<html><body><p>正文</p></body></html>", encoding="utf-8")
    assert detect_xhtml_files(tmp_path) == [chapter.resolve()]
    assert normalize_file(chapter)[0] == 1
    monkeypatch.setattr(module, "normalize_epub", lambda source, output: (shutil.copyfile(source, output), EpubNormalizeStats())[1])
    manager = JobManager(JobStore(tmp_path / "jobs"))
    result = PdfWorkflow(manager).export_epubs([source], options=EpubSettings(to_pdf=False))
    assert result.results[0].normalized_epub.is_file()
    assert result.results[0].pdf is None
    assert manager.list() == []
