import subprocess
import threading
import zipfile
from dataclasses import replace
from pathlib import Path

import fitz
import pytest
import xml.etree.ElementTree as ET

from pdf_book_tool.services.epub.pdf_export import EpubConversionCancelled, EpubPdfOptions, PdfFacts, build_conversion_epub, build_embedded_css, build_volume_epub, export_pdf, verify_pdf, font_role_report
from pdf_book_tool.services.epub.volumes import Volume


def _input(tmp_path):
    source = tmp_path / "book.epub"
    with zipfile.ZipFile(source, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", '<container><rootfile full-path="OEBPS/book.opf"/></container>')
        z.writestr("OEBPS/book.opf", '<package xmlns="http://www.idpf.org/2007/opf"><manifest><item id="one" href="chapter.xhtml" media-type="application/xhtml+xml"/></manifest></package>')
        z.writestr("OEBPS/chapter.xhtml", '<html><head></head><body><p class="kindle-kai">正文</p><span style="font-size:16px;font-family:\'PingFang SC\';color:red">A</span><i style=\'font-family:楷体\'>B</i><b style="font-family:黑体">C</b><em style="font-family:PingFang SC">D</em></body></html>')
        z.writestr("OEBPS/Styles/original.css", 'p.notecontent { font-family: "楷体"; } p.hei-title { font-family: "黑体"; } .ordinary { font-family: "Some Serif"; }')
    fonts = [tmp_path / f"{name}.ttf" for name in ("body", "hei", "kai")]
    for font in fonts:
        font.write_bytes(b"fake-font")
    calibre = tmp_path / "ebook-convert.exe"
    calibre.write_bytes(b"fake")
    return source, EpubPdfOptions(*fonts, calibre)


def test_css_custom_indent_and_alignment(tmp_path):
    source, options = _input(tmp_path)
    css_zero = build_embedded_css(set(), replace(options, indent_em=0, justify=False))
    assert "text-indent: 0 !important" in css_zero
    assert "text-align: left !important" in css_zero
    css_two = build_embedded_css(set(), replace(options, indent_em=2))
    assert "text-indent: 2em !important" in css_two
    paragraph = css_two.split("p {", 1)[1].split("}", 1)[0]
    assert "font-family" not in paragraph


def test_inline_font_rewrite_keeps_outer_quotes_valid(tmp_path):
    source, options = _input(tmp_path)
    target=tmp_path/'inline.epub'; build_conversion_epub(source,target,options)
    with zipfile.ZipFile(target) as z:
        html=z.read('OEBPS/chapter.xhtml').decode()
    assert 'font-family: \'Noto Serif CJK SC\' !important;' in html and 'style="' in html
    assert 'style=\'font-family: "LXGW WenKai" !important;\'' in html
    assert 'style="font-family: \'Noto Sans CJK SC\' !important;"' in html
    assert 'html_files_with_inline_fonts_rewritten' in build_conversion_epub(source,target,options)


def test_build_conversion_epub_is_idempotent_for_preset_families(tmp_path):
    source, options = _input(tmp_path)
    first, second = tmp_path/'first.epub', tmp_path/'second.epub'
    first_stats = build_conversion_epub(source, first, options)
    second_stats = build_conversion_epub(first, second, options)
    with zipfile.ZipFile(first) as archive:
        first_html = archive.read('OEBPS/chapter.xhtml').decode()
        first_css = archive.read('OEBPS/Styles/original.css').decode()
    with zipfile.ZipFile(second) as archive:
        html = archive.read('OEBPS/chapter.xhtml').decode()
        css = archive.read('OEBPS/Styles/original.css').decode()
    for font in ('Noto Serif CJK SC', 'Noto Sans CJK SC', 'LXGW WenKai'):
        assert first_css.count(font) == css.count(font)
        assert first_html.count(font) == html.count(font)
    assert 'PingFang SC' not in html
    assert html.count('LXGW WenKai') == 1
    assert css.count('font-family: "Noto Serif CJK SC";') == 1
    assert css.count('font-family: "LXGW WenKai" !important;') == 1
    assert css.count('font-family: "Noto Sans CJK SC" !important;') == 1


def test_fake_runner_sees_embedded_epub_and_exact_preset(tmp_path):
    source, options = _input(tmp_path)
    output = tmp_path / "out" / "book.pdf"
    assert 'kindle-kai' in build_embedded_css({"kindle-kai"}, options)
    css = build_embedded_css(set(), options)
    assert 'html, body { font-family: "Noto Serif CJK SC"' in css
    assert 'margin: 0 !important' in css and 'padding: 0 !important' in css
    import re
    paragraph = re.search(r"(?m)^p \{([^}]*)\}", css)
    assert paragraph and "font-family" not in paragraph.group(1)
    embedded = tmp_path / "direct.epub"
    assert build_conversion_epub(source, embedded, options)["html_files_linked"] == 1
    with zipfile.ZipFile(embedded) as z:
        rewritten = z.read("OEBPS/Styles/original.css").decode()
        assert 'font-family: "LXGW WenKai" !important;' in rewritten
        assert 'font-family: "Noto Sans CJK SC" !important;' in rewritten
        assert 'font-family: "Noto Serif CJK SC";' in rewritten
        assert 'font-family: "Noto Serif CJK SC" !important;' not in rewritten
    assert embedded.is_file()
    def runner(command, **kwargs):
        assert command[3:] == ["--paper-size", "a4", "--pdf-page-numbers", "--pdf-default-font-size", "22", "--minimum-line-height", "180", "--change-justification", "justify", "--pdf-page-margin-left", "60", "--pdf-page-margin-right", "60", "--pdf-page-margin-top", "60", "--pdf-page-margin-bottom", "60", "--embed-all-fonts", "--subset-embedded-fonts"]
        with zipfile.ZipFile(command[1]) as z:
            names = z.namelist()
            assert names[0] == "mimetype"
            assert len([n for n in names if n.startswith("OEBPS/Fonts/")]) == 3
            assert b'kindle-kai' in z.read("OEBPS/Styles/academic_pdf_preset.css")
            assert b'academic_pdf_preset.css' in z.read("OEBPS/chapter.xhtml")
            assert "Noto Sans CJK SC" in z.read("OEBPS/Styles/original.css").decode()
        with fitz.open() as pdf:
            pdf.new_page(width=595, height=842)
            pdf.save(output)
        return subprocess.CompletedProcess(command, 0)
    result = export_pdf(source, output, options, runner=runner)
    assert result.output == output
    assert result.used_isolated_config is False
    assert result.fonts_stats["html_files_linked"] == 1
    assert verify_pdf(output) == PdfFacts(1, ((595.0, 842.0),), 0, False)


def test_always_split_merges_and_offsets_toc(tmp_path):
    source, base = _input(tmp_path)
    # A high threshold still forces two balanced volumes in always mode.
    with zipfile.ZipFile(source, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", '<container><rootfile full-path="OEBPS/book.opf"/></container>')
        entries=''.join(f'<item id="c{i}" href="c{i}.xhtml" media-type="application/xhtml+xml"/>' for i in range(6))
        refs=''.join(f'<itemref idref="c{i}"/>' for i in range(6))
        z.writestr("OEBPS/book.opf", f'<package xmlns="http://www.idpf.org/2007/opf"><manifest>{entries}<item id="toc" href="toc.ncx" media-type="application/x-dtbncx+xml"/></manifest><spine toc="toc">{refs}</spine></package>')
        z.writestr("OEBPS/toc.ncx", '<ncx><navMap>'+''.join(f'<navPoint><navLabel><text>Part {i}</text></navLabel><content src="c{i}.xhtml"/></navPoint>' for i in range(6))+'</navMap></ncx>')
        for i in range(6): z.writestr(f'OEBPS/c{i}.xhtml', '<html><head></head><body style="font-family: LXGW WenKai">chapter</body></html>')
    output=tmp_path/'split.pdf'; calls=[]
    def runner(command, **kwargs):
        calls.append(command)
        with zipfile.ZipFile(command[1]) as archive:
            chapters=sorted(n for n in archive.namelist() if n.startswith('OEBPS/c') and n.endswith('.xhtml'))
            assert len([n for n in archive.namelist() if n.startswith('OEBPS/Fonts/')]) == 3
            for chapter in chapters:
                text = archive.read(chapter).decode()
                assert text.count('academic_pdf_preset.css') == 1
                assert 'font-family: LXGW WenKai' in text
        with fitz.open() as doc:
            doc.new_page(); doc.new_page()
            doc.set_toc([[1, Path(chapters[0]).stem, 1]])
            doc.save(command[2])
        return subprocess.CompletedProcess(command,0)
    result=export_pdf(source,output,replace(base,split_mode="always",documents_per_volume=60),runner=runner)
    assert result.used_split and result.volume_count==2
    assert sum("--pdf-no-cover" in command for command in calls)==1
    with fitz.open(output) as doc:
        assert doc.page_count==4
        assert [entry[2] for entry in doc.get_toc()]==[1,3]


def test_auto_under_threshold_converts_once(tmp_path):
    source, options = _input(tmp_path); output=tmp_path/'auto.pdf'; calls=[]
    def runner(command, **kwargs):
        calls.append(command)
        with fitz.open() as doc: doc.new_page(); doc.save(output)
        return subprocess.CompletedProcess(command,0)
    result=export_pdf(source,output,options,runner=runner)
    assert len(calls)==1 and result.used_split is False and result.volume_count==1


def test_second_volume_failure_removes_output(tmp_path):
    source, base = _input(tmp_path)
    with zipfile.ZipFile(source,'w') as z:
        z.writestr('META-INF/container.xml','<container><rootfile full-path="O/book.opf"/></container>')
        entries=''.join(f'<item id="c{i}" href="c{i}.xhtml" media-type="application/xhtml+xml"/>' for i in range(6))
        refs=''.join(f'<itemref idref="c{i}"/>' for i in range(6))
        points=''.join(f'<navPoint><navLabel><text>Part {i}</text></navLabel><content src="c{i}.xhtml"/></navPoint>' for i in range(6))
        z.writestr('O/book.opf',f'<package xmlns="http://www.idpf.org/2007/opf"><manifest>{entries}<item id="toc" href="toc.ncx" media-type="application/x-dtbncx+xml"/></manifest><spine toc="toc">{refs}</spine></package>')
        z.writestr('O/toc.ncx',f'<ncx><navMap>{points}</navMap></ncx>')
        for i in range(6): z.writestr(f'O/c{i}.xhtml','<html><head></head><body>chapter</body></html>')
    output=tmp_path/'failed.pdf'; calls=[]
    def runner(command, **kwargs):
        calls.append(command)
        if len(calls)==2:
            kwargs['stdout'].write(b'ordinary conversion failure')
            return subprocess.CompletedProcess(command,1)
        with fitz.open() as doc: doc.new_page(); doc.save(command[2])
        return subprocess.CompletedProcess(command,0)
    with pytest.raises(RuntimeError,match='第 2 卷'):
        export_pdf(source,output,replace(base,split_mode='always'),runner=runner)
    assert not output.exists()


def test_source_font_roles_avoid_unrequested_missing_role(tmp_path, monkeypatch):
    source, options = _input(tmp_path)
    with zipfile.ZipFile(source,'w') as z:
        z.writestr('META-INF/container.xml','<container><rootfile full-path="O/book.opf"/></container>')
        z.writestr('O/book.opf','<package xmlns="http://www.idpf.org/2007/opf"><manifest><item id="c" href="c.xhtml" media-type="application/xhtml+xml"/></manifest></package>')
        z.writestr('O/c.xhtml','<html><head></head><body style="font-family: \'PingFang SC\'"></body></html>')
    output=tmp_path/'roles.pdf'
    def runner(command, **kwargs):
        with fitz.open() as doc:
            page=doc.new_page(); page.insert_text((30,30),'x',fontname='helv'); doc.save(output)
        return subprocess.CompletedProcess(command,0)
    monkeypatch.setattr('pdf_book_tool.services.epub.pdf_export.verify_pdf',lambda _p: PdfFacts(1,(),0,False,('NotoSerifCJKsc-Regular',)))
    result=export_pdf(source,output,options,runner=runner)
    assert set(result.fonts_stats['source_roles'])=={'body'}
    assert result.font_roles==()
    assert font_role_report(('NotoSerifCJKsc-Regular','LXGWWenKai-Regular'))['kai']
    with zipfile.ZipFile(source,'w') as z:
        z.writestr('META-INF/container.xml','<container><rootfile full-path="O/book.opf"/></container>')
        z.writestr('O/book.opf','<package xmlns="http://www.idpf.org/2007/opf"><manifest><item id="c" href="c.xhtml" media-type="application/xhtml+xml"/></manifest></package>')
        z.writestr('O/c.xhtml','<html><head></head><body style="font-family: 楷体"></body></html>')
    monkeypatch.setattr('pdf_book_tool.services.epub.pdf_export.verify_pdf',lambda _p: PdfFacts(1,(),0,False,('NotoSerifCJKsc-Regular',)))
    result=export_pdf(source,output,options,runner=runner)
    assert 'kai' in set(result.fonts_stats['source_roles']) and result.font_roles==('kai',)


def test_verify_pdf_discards_blank_font_names(tmp_path, monkeypatch):
    class Page:
        number = 0
        rect = type('Rect', (), {'width': 595, 'height': 842})()
        def get_fonts(self, full=True):
            return [(1, 0, 0, '   '), (2, 0, 0, ''), (3, 0, 0, ' LXGWWenKai ')]
    class Document:
        is_encrypted = False
        page_count = 1
        def __iter__(self): return iter([Page()])
        def get_page_fonts(self, page_number, full=True): return Page().get_fonts(full)
        def get_toc(self): return []
        def __enter__(self): return self
        def __exit__(self, *_): pass
    monkeypatch.setattr('pdf_book_tool.services.epub.pdf_export.fitz.open', lambda _path: Document())
    assert verify_pdf(tmp_path/'fake.pdf').fonts_used == ('LXGWWenKai',)
    assert font_role_report((' ', '', ' LXGWWenKai '))['kai']


def test_css_without_trailing_semicolon_is_rewritten(tmp_path):
    source, options = _input(tmp_path)
    with zipfile.ZipFile(source,'a') as z: z.writestr('OEBPS/Styles/no-semi.css','p { font-family: "楷体" }')
    target=tmp_path/'rewritten.epub'; build_conversion_epub(source,target,options)
    with zipfile.ZipFile(target) as z:
        assert 'font-family: "LXGW WenKai" !important;' in z.read('OEBPS/Styles/no-semi.css').decode()


def test_volume_epub_contains_only_its_documents_and_toc(tmp_path):
    source, options = _input(tmp_path)
    with zipfile.ZipFile(source,'w') as z:
        z.writestr('META-INF/container.xml','<container><rootfile full-path="O/book.opf"/></container>')
        z.writestr('O/book.opf','''<package xmlns="http://www.idpf.org/2007/opf"><manifest><item id="a" href="a.xhtml" media-type="application/xhtml+xml"/><item id="b" href="b.xhtml" media-type="application/xhtml+xml"/><item id="toc" href="toc.ncx" media-type="application/x-dtbncx+xml"/></manifest><spine toc="toc"><itemref idref="a"/><itemref idref="b"/></spine><guide><reference type="cover" href="a.xhtml"/></guide></package>''')
        z.writestr('O/a.xhtml','<html><head></head><body>A</body></html>'); z.writestr('O/b.xhtml','<html><head></head><body>B</body></html>')
        z.writestr('O/toc.ncx','<ncx><navMap><navPoint><navLabel><text>A</text></navLabel><content src="a.xhtml"/></navPoint><navPoint><navLabel><text>B</text></navLabel><content src="b.xhtml"/></navPoint></navMap></ncx>')
    target=tmp_path/'volume.epub'
    build_volume_epub(source,Volume(2,'B',('O/b.xhtml',),False),target,options)
    with zipfile.ZipFile(target) as z:
        names=z.namelist(); assert 'O/a.xhtml' not in names and 'O/b.xhtml' in names
        opf=ET.fromstring(z.read('O/book.opf'))
        hrefs=[x.get('href') for x in opf.iter() if x.tag.endswith('item')]
        assert 'a.xhtml' not in hrefs and 'b.xhtml' in hrefs
        assert not any(x.get('type')=='cover' for x in opf.iter() if x.tag.endswith('reference'))
        ncx=ET.fromstring(z.read('O/toc.ncx'))
        assert [x.text for x in ncx.iter() if x.tag.endswith('text')]==['B']
        assert 'academic_pdf_preset.css' in z.read('O/b.xhtml').decode()


def test_cancel_before_launch(tmp_path):
    source, options = _input(tmp_path)
    stopped = threading.Event()
    stopped.set()
    with pytest.raises(EpubConversionCancelled):
        export_pdf(source, tmp_path / "out.pdf", options, runner=lambda *_a, **_k: None, cancel=stopped)


def test_left_alignment_preserves_original_justification_option(tmp_path):
    source, options = _input(tmp_path)
    output = tmp_path / "left.pdf"

    def runner(command, **kwargs):
        assert command[command.index("--change-justification") + 1] == "original"
        with fitz.open() as pdf:
            pdf.new_page()
            pdf.save(output)
        return subprocess.CompletedProcess(command, 0)

    export_pdf(source, output, replace(options, justify=False), runner=runner)


def test_font_failure_retries_with_temporary_calibre_config(tmp_path):
    source, options = _input(tmp_path)
    output = tmp_path / "out.pdf"
    calls = []
    logs = []
    config_path = None

    def runner(command, **kwargs):
        nonlocal config_path
        calls.append(kwargs)
        if len(calls) == 1:
            assert "env" not in kwargs
            kwargs["stdout"].write(b"FontScanner: WinError 5")
            output.write_bytes(b"partial")
            return subprocess.CompletedProcess(command, 1)
        config_path = Path(kwargs["env"]["CALIBRE_CONFIG_DIRECTORY"])
        assert config_path.is_dir()
        assert not output.exists()
        with fitz.open() as pdf:
            pdf.new_page()
            pdf.save(output)
        return subprocess.CompletedProcess(command, 0)

    result = export_pdf(source, output, options, runner=runner, on_log=logs.append)
    assert len(calls) == 2
    assert config_path is not None and not config_path.exists()
    assert result.used_isolated_config is True
    assert any("已改用隔离的 Calibre 配置目录重试" in line for line in logs)


def test_ordinary_failure_does_not_retry(tmp_path):
    source, options = _input(tmp_path)
    calls = []

    def runner(command, **kwargs):
        calls.append(kwargs)
        kwargs["stdout"].write(b"invalid input")
        return subprocess.CompletedProcess(command, 1)

    with pytest.raises(RuntimeError, match="invalid input"):
        export_pdf(source, tmp_path / "out.pdf", options, runner=runner)
    assert len(calls) == 1


def test_second_failure_uses_only_second_log_and_gives_repair_hint(tmp_path):
    source, options = _input(tmp_path)
    calls = 0

    def runner(command, **kwargs):
        nonlocal calls
        calls += 1
        kwargs["stdout"].write(b"font_family_map" if calls == 1 else b"second failure")
        return subprocess.CompletedProcess(command, 1)

    with pytest.raises(RuntimeError) as error:
        export_pdf(source, tmp_path / "out.pdf", options, runner=runner)
    assert calls == 2
    assert "second failure" in str(error.value)
    assert "font_family_map" not in str(error.value)
    assert "%APPDATA%\\calibre\\fonts" in str(error.value)
    assert "程序已尝试隔离配置" in str(error.value)


@pytest.mark.parametrize("use_popen", [False, True])
def test_subprocess_retry_receives_isolated_environment(tmp_path, monkeypatch, use_popen):
    source, options = _input(tmp_path)
    output = tmp_path / "out.pdf"
    calls = []

    def convert(command, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            assert "env" not in kwargs
            kwargs["stdout"].write(b"embed_fonts: Permission denied")
            return 1
        assert Path(kwargs["env"]["CALIBRE_CONFIG_DIRECTORY"]).is_dir()
        with fitz.open() as pdf:
            pdf.new_page()
            pdf.save(output)
        return 0

    if use_popen:
        class FakeProcess:
            def __init__(self, command, **kwargs):
                self.returncode = convert(command, **kwargs)

            def poll(self):
                return self.returncode

        monkeypatch.setattr(subprocess, "Popen", FakeProcess)
    else:
        monkeypatch.setattr(subprocess, "run", lambda command, **kwargs: subprocess.CompletedProcess(command, convert(command, **kwargs)))

    result = export_pdf(source, output, options, cancel=threading.Event() if use_popen else None)
    assert len(calls) == 2
    assert result.used_isolated_config is True
    assert not Path(calls[1]["env"]["CALIBRE_CONFIG_DIRECTORY"]).exists()


def test_font_size_pt_maps_to_integer_calibre_px_and_css(tmp_path):
    source, options = _input(tmp_path)
    assert "font-size: 22px !important" in build_embedded_css(set(), replace(options, font_size_pt=16.5))
    assert "font-size: 24px !important" in build_embedded_css(set(), replace(options, font_size_pt=18.0))
    for point_size, expected in ((16.5, "22"), (18.0, "24")):
        output = tmp_path / f"{expected}.pdf"
        def runner(command, **kwargs):
            value = command[command.index("--pdf-default-font-size") + 1]
            assert value == expected and str(int(value)) == value
            with zipfile.ZipFile(command[1]) as archive:
                css = archive.read("OEBPS/Styles/academic_pdf_preset.css").decode()
                assert "html, body" in css and "p {" in css
                assert f"font-size: {expected}px" in css
            with fitz.open() as pdf:
                pdf.new_page(); pdf.save(output)
            return subprocess.CompletedProcess(command, 0)
        export_pdf(source, output, replace(options, font_size_pt=point_size), runner=runner)
