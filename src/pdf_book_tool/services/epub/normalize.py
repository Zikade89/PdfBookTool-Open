"""Move chapter footnotes to numbered endnotes, preserving the EPUB package."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import unquote
import xml.etree.ElementTree as ET
import zipfile

from bs4 import BeautifulSoup


@dataclass(frozen=True)
class EpubNormalizeStats:
    xhtml_files_detected: int = 0
    files_changed: int = 0
    noteref_before: int = 0
    footnote_asides_before: int = 0
    noteref_after: int = 0
    aside_after: int = 0
    notes_created: int = 0


def detect_xhtml_files(root: Path) -> list[Path]:
    found: set[Path] = set()
    container = root / "META-INF" / "container.xml"
    opfs: list[Path] = []
    if container.is_file():
        for item in ET.parse(container).iter():
            if item.tag.rsplit("}", 1)[-1] == "rootfile" and item.get("full-path"):
                opfs.append(root / unquote(item.get("full-path", "")))
    if not opfs:
        opfs = sorted(root.rglob("*.opf"))
    for opf in opfs:
        if not opf.is_file():
            continue
        for item in ET.parse(opf).iter():
            if item.tag.rsplit("}", 1)[-1] == "item" and item.get("media-type") == "application/xhtml+xml":
                href = item.get("href")
                if href:
                    candidate = (opf.parent / unquote(href.split("#", 1)[0])).resolve()
                    if candidate.is_file() and candidate.is_relative_to(root.resolve()):
                        found.add(candidate)
    found.update(path.resolve() for path in root.rglob("*") if path.suffix.lower() in {".html", ".htm", ".xhtml"})
    return sorted(found)


def _note_text(ref, asides: dict[str, str]) -> str:
    img = ref.find("img")
    if img:
        for attr in ("zy-footnote", "alt", "title"):
            value = img.get(attr)
            if value:
                return str(value).strip()
    value = ref.get_text(" ", strip=True)
    return value or asides.get(ref.get("href", "").split("#")[-1], "")


def normalize_file(path: Path) -> tuple[int, int, int, int, int, int]:
    soup = BeautifulSoup(path.read_text(encoding="utf-8", errors="ignore"), "html.parser")
    body = soup.find("body")
    if body is None:
        return (0, 0, 0, 0, 0, 0)
    refs = [a for a in soup.find_all("a") if a.get("epub:type") == "noteref" or "#footnote" in a.get("href", "")]
    asides = [a for a in soup.find_all("aside") if a.get("epub:type") == "footnote" or "footnote" in a.get("id", "")]
    aside_text = {a.get("id"): (a.find("li") or a).get_text(" ", strip=True) for a in asides if a.get("id")}
    notes = [_note_text(ref, aside_text) for ref in refs]
    changed = False
    for number, ref in enumerate(refs, 1):
        sup = soup.new_tag("sup")
        link = soup.new_tag("a", href=f"#note-{number}", id=f"ref-{number}")
        link.string = f"[{number}]"
        sup.append(link)
        parent = ref.find_parent("sup")
        (parent or ref).replace_with(sup)
        changed = True
    for aside in asides:
        if aside.parent:
            aside.decompose()
            changed = True
    for paragraph in soup.find_all("p"):
        style = paragraph.get("style", "")
        if "text-indent" not in style.replace(" ", "").lower():
            paragraph["style"] = (style + "; text-indent: 2em;").strip("; ")
            changed = True
    if notes:
        title = soup.new_tag("h3")
        title.string = "注释"
        body.append(title)
        for number, note in enumerate(notes, 1):
            paragraph = soup.new_tag("p", id=f"note-{number}")
            paragraph["class"] = "endnote"
            paragraph["style"] = "text-indent: 2em;"
            paragraph.append(f"[{number}] {note} ")
            back = soup.new_tag("a", href=f"#ref-{number}")
            back.string = "↩"
            paragraph.append(back)
            body.append(paragraph)
    if changed:
        path.write_text(str(soup), encoding="utf-8")
    return (int(changed), len(refs), len(asides), len(soup.find_all("a", attrs={"epub:type": "noteref"})), len(soup.find_all("aside")), len(notes))


def normalize_epub(source: Path, output: Path) -> EpubNormalizeStats:
    source, output = Path(source), Path(output)
    if not source.is_file():
        raise FileNotFoundError(f"找不到输入文件：{source}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        with zipfile.ZipFile(source) as archive:
            archive.extractall(root)
        chapters = detect_xhtml_files(root)
        counts = [0] * 6
        for chapter in chapters:
            for index, value in enumerate(normalize_file(chapter)):
                counts[index] += value
        with zipfile.ZipFile(output, "w") as archive:
            mimetype = root / "mimetype"
            if mimetype.is_file():
                archive.write(mimetype, "mimetype", compress_type=zipfile.ZIP_STORED)
            for path in sorted(root.rglob("*")):
                if path.is_file() and path != mimetype:
                    archive.write(path, path.relative_to(root).as_posix(), compress_type=zipfile.ZIP_DEFLATED)
    return EpubNormalizeStats(len(chapters), *counts)
