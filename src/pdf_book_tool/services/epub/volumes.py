"""Split EPUB spine documents at top-level table-of-contents boundaries."""
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit
import math
import xml.etree.ElementTree as ET
import zipfile
import fitz


@dataclass(frozen=True)
class Volume:
    index: int
    title: str
    documents: tuple[str, ...]
    includes_cover: bool


@dataclass(frozen=True)
class VolumePlan:
    volumes: tuple[Volume, ...]
    total_documents: int
    reason: str


def _tag(node, name):
    return next((x for x in node.iter() if x.tag.rsplit('}', 1)[-1] == name), None)


def _package(root):
    container = ET.parse(root / 'META-INF/container.xml').getroot()
    full = next((n.get('full-path') for n in container.iter() if n.tag.rsplit('}',1)[-1]=='rootfile'), None)
    opf = (root / unquote(full)).resolve()
    base = opf.parent
    tree = ET.parse(opf); package = tree.getroot()
    manifest = _tag(package,'manifest'); spine = _tag(package,'spine')
    items = {x.get('id'): x for x in manifest if x.tag.rsplit('}',1)[-1]=='item'}
    docs=[]
    for ref in spine:
        if ref.tag.rsplit('}',1)[-1] != 'itemref': continue
        item=items.get(ref.get('idref'))
        if item is None: continue
        path=(base / unquote(urlsplit(item.get('href','')).path)).resolve()
        if path.suffix.lower() in {'.xhtml','.html','.htm'} and path.is_file(): docs.append(path.relative_to(root.resolve()).as_posix())
    toc = next((base / unquote(urlsplit(i.get('href','')).path) for i in items.values() if i.get('media-type')=='application/x-dtbncx+xml'), None)
    entries=[]; toc_base=base
    if toc and toc.is_file():
        toc_base=toc.parent
        nav=_tag(ET.parse(toc).getroot(),'navMap')
        if nav is not None:
            for point in nav:
                if point.tag.rsplit('}',1)[-1]=='navPoint':
                    content=next((x for x in point.iter() if x.tag.rsplit('}',1)[-1]=='content'),None)
                    label=next((x for x in point.iter() if x.tag.rsplit('}',1)[-1]=='text'),None)
                    if content is not None: entries.append((unquote(urlsplit(content.get('src','')).path), ''.join(label.itertext()).strip() if label is not None else '正文'))
    if not entries:
        navitem=next((i for i in items.values() if i.get('properties') and 'nav' in i.get('properties').split()),None)
        if navitem:
            navfile=base / unquote(urlsplit(navitem.get('href','')).path)
            toc_base=navfile.parent
            navroot=ET.parse(navfile).getroot()
            nav=next((x for x in navroot.iter() if x.tag.rsplit('}',1)[-1]=='nav' and 'toc' in x.get('{http://www.idpf.org/2007/ops}type','').split()),None)
            if nav is not None:
                ol=next((x for x in nav if x.tag.rsplit('}',1)[-1]=='ol'),None)
                if ol is not None:
                    for li in ol:
                        if li.tag.rsplit('}',1)[-1]!='li': continue
                        a=next((x for x in li if x.tag.rsplit('}',1)[-1]=='a' and x.get('href')),None)
                        if a is not None: entries.append((unquote(urlsplit(a.get('href')).path), ''.join(a.itertext()).strip()))
    # Normalize href paths relative to OPF directory into EPUB root coordinates.
    normalized=[]
    for href,title in entries:
        p=(toc_base / href).resolve()
        if p.is_relative_to(root.resolve()): normalized.append((p.relative_to(root.resolve()).as_posix(),title))
    return opf,tree,package,items,spine,docs,normalized


def plan_volumes(source: Path, *, documents_per_volume: int = 60, max_volumes: int = 12) -> VolumePlan:
    with zipfile.ZipFile(source) as z:
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as d:
            z.extractall(d); root=Path(d)
            opf,tree,pkg,items,spine,docs,toc=_package(root)
    n=len(docs)
    def single(reason): return VolumePlan((Volume(1,'正文',tuple(docs),True),),n,reason)
    if n <= documents_per_volume: return single(f'正文文件 {n} 个，未超过每卷 {documents_per_volume} 个')
    target=min(max_volumes,max(2,math.ceil(n/documents_per_volume)))
    positions={d:i for i,d in enumerate(docs)}
    starts=[]
    for href,title in toc:
        if href in positions and positions[href] not in [x[0] for x in starts]: starts.append((positions[href],title))
    starts.sort()
    if len(starts)<2: return single('未找到足够的顶级目录切点，保持单卷转换')
    cuts=[]
    for k in range(1,target):
        threshold=math.ceil(n*k/target)
        cut=next((pos for pos,_ in starts if pos>=threshold and pos>0 and pos not in cuts),None)
        if cut is not None: cuts.append(cut)
    cuts=sorted(set(cuts))
    if not cuts: return single('未找到可用的顶级目录切点，保持单卷转换')
    bounds=[0,*cuts,n]; volumes=[]
    for i,(a,b) in enumerate(zip(bounds,bounds[1:]),1):
        title='正文' if a==0 else next((t for p,t in starts if p==a),'正文')
        volumes.append(Volume(i,title,tuple(docs[a:b]),i==1))
    return VolumePlan(tuple(volumes),n,f'按顶级目录分为 {len(volumes)} 卷')


def _filter_volume_package(opf: Path, root: Path, volume: Volume):
    tree=ET.parse(opf); pkg=tree.getroot(); manifest=_tag(pkg,'manifest'); spine=_tag(pkg,'spine')
    base=opf.parent; allowed=set(volume.documents); items={i.get('id'):i for i in manifest}
    selected_ids=set()
    for ref in list(spine):
        item=items.get(ref.get('idref'))
        if item is None: continue
        path=(base / unquote(urlsplit(item.get('href','')).path)).resolve()
        rel=path.relative_to(root.resolve()).as_posix() if path.is_relative_to(root.resolve()) else ''
        if rel in allowed: selected_ids.add(item.get('id'))
        else: spine.remove(ref)
    for item in list(manifest):
        path=(base / unquote(urlsplit(item.get('href','')).path)).resolve()
        rel=path.relative_to(root.resolve()).as_posix() if path.is_relative_to(root.resolve()) else ''
        if item.get('media-type')=='application/xhtml+xml' and rel and rel not in allowed:
            manifest.remove(item); path.unlink(missing_ok=True)
    guide=_tag(pkg,'guide')
    if guide is not None and not volume.includes_cover:
        for ref in list(guide):
            if ref.get('type','').lower()=='cover': guide.remove(ref)
    tree.write(opf,encoding='utf-8',xml_declaration=True)
    for item in list(items.values()):
        media=item.get('media-type','')
        if media=='application/x-dtbncx+xml' or item.get('properties','') and 'nav' in item.get('properties','').split():
            toc=(base / unquote(urlsplit(item.get('href','')).path))
            if toc.is_file():
                try:
                    t=ET.parse(toc); rootnode=t.getroot()
                    navmap=_tag(rootnode,'navMap')
                    if navmap is not None:
                        def filt(parent):
                            for node in list(parent):
                                if node.tag.rsplit('}',1)[-1]!='navPoint': continue
                                content=next((x for x in node.iter() if x.tag.rsplit('}',1)[-1] in {'content','a'}),None)
                                src=content.get('src') if content is not None else content.get('href') if content is not None else None
                                child_ok=filt(node)
                                if src:
                                    path=(toc.parent / unquote(urlsplit(src).path)).resolve()
                                    rel=path.relative_to(root.resolve()).as_posix() if path.is_relative_to(root.resolve()) else ''
                                else: rel=''
                                if rel not in allowed and not child_ok: parent.remove(node)
                            return any(x.tag.rsplit('}',1)[-1]=='navPoint' for x in parent)
                        filt(navmap)
                    t.write(toc,encoding='utf-8',xml_declaration=True)
                except ET.ParseError: pass


def merge_pdfs(pdfs, output: Path) -> int:
    merged=fitz.open(); toc=[]; offset=0
    for index,path in enumerate(pdfs,1):
        if not Path(path).is_file(): raise RuntimeError(f'第 {index} 卷 PDF 不存在：{path}')
        with fitz.open(path) as doc:
            if doc.page_count==0: raise RuntimeError(f'第 {index} 卷 PDF 没有页面：{path}')
            local=doc.get_toc()
            merged.insert_pdf(doc)
            toc.extend([[level,title,page+offset] for level,title,page in local])
            offset+=doc.page_count
    if toc: merged.set_toc(toc)
    merged.save(output,garbage=3,deflate=True); count=merged.page_count; merged.close(); return count
