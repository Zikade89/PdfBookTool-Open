import zipfile
from pathlib import Path
import fitz

from pdf_book_tool.services.epub.volumes import plan_volumes, merge_pdfs


def _book(path, count=10, toc=True):
    manifest=[]; spine=[]; points=[]
    for i in range(count):
        manifest.append(f'<item id="c{i}" href="c{i}.xhtml" media-type="application/xhtml+xml"/>')
        spine.append(f'<itemref idref="c{i}"/>')
        points.append(f'<navPoint id="n{i}" playOrder="{i+1}"><navLabel><text>章节{i}</text></navLabel><content src="c{i}.xhtml"/></navPoint>')
    ncx='<item id="toc" href="toc.ncx" media-type="application/x-dtbncx+xml"/>' if toc else ''
    with zipfile.ZipFile(path,'w') as z:
        z.writestr('mimetype','application/epub+zip')
        z.writestr('META-INF/container.xml','<container><rootfile full-path="OEBPS/book.opf"/></container>')
        z.writestr('OEBPS/book.opf',f'<package xmlns="http://www.idpf.org/2007/opf"><manifest>{"".join(manifest)}{ncx}</manifest><spine toc="toc">{"".join(spine)}</spine></package>')
        for i in range(count): z.writestr(f'OEBPS/c{i}.xhtml',f'<html><head></head><body>{i}</body></html>')
        if toc:z.writestr('OEBPS/toc.ncx',f'<ncx><navMap>{"".join(points)}</navMap></ncx>')


def test_plan_uses_toc_boundaries_and_single_reason(tmp_path):
    p=tmp_path/'book.epub'; _book(p)
    plan=plan_volumes(p,documents_per_volume=4)
    assert len(plan.volumes)==3
    assert [len(v.documents) for v in plan.volumes]==[4,3,3]
    assert plan.volumes[1].documents[0]=='OEBPS/c4.xhtml'
    single=plan_volumes(p,documents_per_volume=60)
    assert len(single.volumes)==1 and '正文文件' in single.reason
    no_toc=tmp_path/'no.epub'; _book(no_toc,toc=False)
    assert len(plan_volumes(no_toc,documents_per_volume=4).volumes)==1


def test_merge_offsets_bookmarks(tmp_path):
    inputs=[]
    for i in range(2):
        path=tmp_path/f'{i}.pdf'; doc=fitz.open()
        for _ in range(3): doc.new_page()
        doc.set_toc([[1,f'卷{i+1}',1]])
        doc.save(path); doc.close(); inputs.append(path)
    out=tmp_path/'merged.pdf'
    assert merge_pdfs(inputs,out)==6
    with fitz.open(out) as doc: assert [x[2] for x in doc.get_toc()]==[1,4]


def test_threshold_two_keeps_volume_sizes_within_threshold(tmp_path):
    p=tmp_path/'six.epub'; _book(p,count=6)
    plan=plan_volumes(p,documents_per_volume=2)
    assert len(plan.volumes)==3
    assert all(len(volume.documents)<=2 for volume in plan.volumes)
