from pathlib import Path
import zipfile

from bs4 import BeautifulSoup
from pdf_book_tool.services.epub.normalize import normalize_epub


def make_epub(path: Path) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        archive.writestr("META-INF/container.xml", '<container><rootfiles><rootfile full-path="OEBPS/book.opf"/></rootfiles></container>')
        archive.writestr("OEBPS/book.opf", '<package xmlns="http://www.idpf.org/2007/opf"><manifest><item id="a" href="one.xhtml" media-type="application/xhtml+xml"/><item id="b" href="two.xhtml" media-type="application/xhtml+xml"/></manifest></package>')
        for name, note in (("one", "甲注"), ("two", "乙注")):
            archive.writestr(f"OEBPS/{name}.xhtml", f'<html><body><p>正文<a epub:type="noteref" href="#footnote1"><img alt="{note}"/></a></p><aside epub:type="footnote" id="footnote1"><li>备用注</li></aside></body></html>')
    return path


def test_two_chapters_number_independently_and_repackage(tmp_path):
    source = make_epub(tmp_path / "book.epub")
    output = tmp_path / "nested" / "result.epub"
    stats = normalize_epub(source, output)
    assert (stats.xhtml_files_detected, stats.files_changed, stats.noteref_before, stats.footnote_asides_before, stats.notes_created, stats.noteref_after, stats.aside_after) == (2, 2, 2, 2, 2, 0, 0)
    with zipfile.ZipFile(output) as archive:
        assert archive.namelist()[0] == "mimetype"
        assert archive.getinfo("mimetype").compress_type == zipfile.ZIP_STORED
        for name, note in (("one", "甲注"), ("two", "乙注")):
            soup = BeautifulSoup(archive.read(f"OEBPS/{name}.xhtml"), "html.parser")
            assert soup.select_one('sup a[href="#note-1"][id="ref-1"]').text == "[1]"
            assert soup.select_one("h3").text == "注释"
            assert note in soup.select_one("p.endnote").text
            assert soup.select_one('p.endnote a[href="#ref-1"]').text == "↩"
            assert "text-indent: 2em" in soup.select_one("p")["style"]


def test_missing_source_is_chinese(tmp_path):
    try:
        normalize_epub(tmp_path / "missing.epub", tmp_path / "out.epub")
    except FileNotFoundError as exc:
        assert "找不到输入文件" in str(exc)
    else:
        assert False
