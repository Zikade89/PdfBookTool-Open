"""Embed academic fonts in a temporary EPUB and invoke Calibre for A4 PDF."""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
import os
import re
import shutil
import signal
import subprocess
import xml.etree.ElementTree as ET
import zipfile

import fitz

from .styles import calibre_px


class EpubConversionCancelled(RuntimeError):
    """The user cancelled a running Calibre conversion."""


@dataclass(frozen=True)
class EpubPdfOptions:
    body_font: Path
    hei_font: Path
    kai_font: Path
    ebook_convert: Path
    page_numbers: bool = True
    font_size_pt: float = 16.5
    line_height: int = 180
    margin_pt: int = 60
    indent_em: float = 2.0
    justify: bool = True
    split_mode: str = "auto"
    documents_per_volume: int = 60


@dataclass(frozen=True)
class EpubPdfResult:
    output: Path
    elapsed_seconds: float
    command: tuple[str, ...]
    fonts_stats: dict[str, object]
    used_isolated_config: bool = False
    volume_count: int = 1
    used_split: bool = False
    font_roles: tuple[str, ...] = ()


@dataclass(frozen=True)
class PdfFacts:
    page_count: int
    dimensions_pt: tuple[tuple[float, float], ...]
    toc_count: int
    encrypted: bool
    fonts_used: tuple[str, ...] = ()


PRESET_FONT_ROLES = {"body": "NotoSerifCJK", "hei": "NotoSansCJK", "kai": "LXGWWenKai"}


def font_role_report(fonts_used):
    names = tuple(name for value in fonts_used if (name := str(value).strip()))
    return {role: any(expected.lower() in name.lower() for name in names) for role, expected in PRESET_FONT_ROLES.items()}


def verify_pdf(path: Path) -> PdfFacts:
    with fitz.open(path) as doc:
        encrypted = bool(doc.is_encrypted)
        return PdfFacts(
            page_count=doc.page_count,
            dimensions_pt=() if encrypted else tuple((p.rect.width, p.rect.height) for p in doc),
            toc_count=0 if encrypted else len(doc.get_toc()),
            encrypted=encrypted,
            fonts_used=tuple(sorted({name for page in doc for item in doc.get_page_fonts(page.number, full=True) if (name := re.sub(r"^[A-Z]{6}\+", "", item[3]).strip())})) if not encrypted else (),
        )


def build_embedded_css(tokens: set[str], options: EpubPdfOptions) -> str:
    selectors = ",\n".join(f'[class~="{token}"]' for token in sorted(tokens))
    override = f'\n{selectors} {{ font-family: "LXGW WenKai", serif !important; }}' if selectors else ""
    alignment = "justify" if options.justify else "left"
    indent = f"{options.indent_em:g}em" if options.indent_em > 0 else "0"
    return f'''@font-face {{ font-family: "Noto Serif CJK SC"; src: url("../Fonts/NotoSerifCJKSC.ttf") format("truetype"); }}
@font-face {{ font-family: "Noto Sans CJK SC"; src: url("../Fonts/NotoSansCJKSC.ttf") format("truetype"); }}
@font-face {{ font-family: "LXGW WenKai"; src: url("../Fonts/LXGWWenKai.ttf") format("truetype"); }}
html, body {{ font-family: "Noto Serif CJK SC", serif !important; font-size: {calibre_px(options.font_size_pt)}px !important; line-height: {options.line_height / 100:g} !important; text-align: {alignment} !important; margin: 0 !important; padding: 0 !important; }}
/* Keep font-family off p so class-level Kai/FangSong mappings can take effect. */
p {{ font-size: {calibre_px(options.font_size_pt)}px !important; line-height: {options.line_height / 100:g} !important; text-align: {alignment} !important; text-indent: {indent} !important; margin-top: 0 !important; margin-bottom: 1em !important; }}
h1, h2, h3, h4, h5, h6, strong, b, [style*="黑体"], [style*="黑體"], [style*="Hei"], [style*="hei"], [style*="Heiti"], [style*="heiti"], [style*="Microsoft YaHei"], .hei, .heiti, .black, .bold {{ font-family: "Noto Sans CJK SC", sans-serif !important; }}
[style*="仿宋"], [style*="楷"], [style*="FangSong"], [style*="fangsong"], [style*="Kai"], [style*="kai"], [style*="Kaiti"], [style*="kaiti"], [style*="STKaiti"], .fangsong, .fs, .kai, .kaiti, .kt {{ font-family: "LXGW WenKai", serif !important; }}{override}'''


def _rewrite_fonts(path: Path) -> bool:
    original = path.read_text(encoding="utf-8", errors="ignore")
    faces: list[str] = []
    def save_face(match):
        faces.append(match.group())
        return f"__ACADEMIC_FACE_{len(faces)-1}__"
    content = re.sub(r"@font-face\s*\{[^{}]*\}", save_face, original, flags=re.I | re.S)
    def replace_family(match):
        name = match.group(1)
        if any(preset.casefold() in name.strip().strip("\"'").casefold() for preset in ("Noto Serif CJK SC", "Noto Sans CJK SC", "LXGW WenKai")):
            return match.group()
        family = "Noto Sans CJK SC" if re.search(r"黑体|黑體|Hei|Heiti|Microsoft\s+YaHei", name, re.I) else "LXGW WenKai" if re.search(r"仿宋|楷|FangSong|Kai|Kaiti|STKaiti", name, re.I) else "Noto Serif CJK SC"
        important = " !important" if family in {"Noto Sans CJK SC", "LXGW WenKai"} else ""
        return f'font-family: "{family}"{important};'
    content = re.sub(r"font-family\s*:\s*([^;}{]+)(?:;|(?=\}))", replace_family, content, flags=re.I)
    for index, face in enumerate(faces):
        content = content.replace(f"__ACADEMIC_FACE_{index}__", face)
    if content != original:
        path.write_text(content, encoding="utf-8")
    return content != original


def _rewrite_inline_fonts(path: Path) -> bool:
    original = path.read_text(encoding="utf-8", errors="ignore")
    def replace(match):
        outer, value = match.group("quote"), match.group("value")
        inner = "'" if outer == '"' else '"'
        def family(declaration):
            name = declaration.group(1)
            if any(preset.casefold() in name.strip().strip("\"'").casefold() for preset in ("Noto Serif CJK SC", "Noto Sans CJK SC", "LXGW WenKai")):
                return declaration.group()
            mapped = "Noto Sans CJK SC" if re.search(r"黑体|黑體|Hei|Heiti|Microsoft\s+YaHei", name, re.I) else "LXGW WenKai" if re.search(r"仿宋|楷|FangSong|Kai|Kaiti|STKaiti", name, re.I) else "Noto Serif CJK SC"
            return f"font-family: {inner}{mapped}{inner} !important;"
        updated = re.sub(r"font-family\s*:\s*([^;}{]+)(;|$)", lambda m: family(m), value, flags=re.I)
        return match.group("prefix") + outer + updated + outer
    updated = re.sub(r"(?P<prefix>\bstyle\s*=\s*)(?P<quote>[\"'])(?P<value>.*?)(?P=quote)", replace, original, flags=re.I|re.S)
    if updated != original: path.write_text(updated, encoding="utf-8")
    return updated != original


def _prepare_epub(source: Path, target: Path, options: EpubPdfOptions, volume=None) -> dict[str, object]:
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        with zipfile.ZipFile(source) as archive:
            archive.extractall(root)
        container = root / "META-INF/container.xml"
        opf = None
        if container.is_file():
            for node in ET.parse(container).iter():
                if node.tag.rsplit("}", 1)[-1] == "rootfile" and node.get("full-path"):
                    opf = root / node.get("full-path")
                    break
        if opf is None:
            opf = next(root.rglob("*.opf"), None)
        if opf is None or not opf.is_file():
            raise RuntimeError("找不到 OPF 文件。")
        base = opf.parent
        if volume is not None:
            from .volumes import _filter_volume_package
            _filter_volume_package(opf, root, volume)
        fonts, styles = base / "Fonts", base / "Styles"
        fonts.mkdir(exist_ok=True)
        styles.mkdir(exist_ok=True)
        mapping = ((options.body_font, "NotoSerifCJKSC.ttf"), (options.hei_font, "NotoSansCJKSC.ttf"), (options.kai_font, "LXGWWenKai.ttf"))
        for original, name in mapping:
            shutil.copyfile(original, fonts / name)
        tokens: set[str] = set()
        source_roles = {"body"}
        marker = re.compile(r"kai|kaiti|fangsong|仿宋|楷|italic", re.I)
        html_files = [*base.rglob("*.html"), *base.rglob("*.xhtml")]
        for path in [*html_files, *base.rglob("*.css")]:
            content = path.read_text(encoding="utf-8", errors="ignore")
            declarations = " ".join(re.findall(r"font-family\s*:\s*([^;}{]+)", content, re.I))
            class_names = " ".join(re.findall(r"class\s*=\s*['\"]([^'\"]+)['\"]", content, re.I)) + " " + " ".join(re.findall(r"\.([\w-]+)", content))
            if re.search(r"黑体|黑體|Hei|Heiti|Microsoft\s+YaHei", declarations, re.I) or re.search(r"(?:^|\s)[\w-]*(?:hei|heiti|black)[\w-]*(?:$|\s)", class_names, re.I):
                source_roles.add("hei")
            if re.search(r"仿宋|楷|FangSong|Kai|Kaiti|STKaiti", declarations, re.I) or re.search(r"(?:^|\s)[\w-]*(?:kai|kaiti|fangsong|italic)[\w-]*(?:$|\s)", class_names, re.I):
                source_roles.add("kai")
            for classes in re.findall(r"class\s*=\s*['\"]([^'\"]+)['\"]", content, re.I):
                tokens.update(part for part in classes.split() if marker.search(part))
            tokens.update(re.findall(r"\.([\w-]*?(?:kai|kaiti|fangsong|italic)[\w-]*)", content, re.I))
        css_path = styles / "academic_pdf_preset.css"
        css_path.write_text(build_embedded_css(tokens, options), encoding="utf-8")
        tree = ET.parse(opf)
        manifest = next((node for node in tree.iter() if node.tag.rsplit("}", 1)[-1] == "manifest"), None)
        if manifest is None:
            raise RuntimeError("OPF 中找不到 manifest。")
        namespace = manifest.tag.split("}")[0] + "}" if "}" in manifest.tag else ""
        for item_id, href, media in (("academic-pdf-css", "Styles/academic_pdf_preset.css", "text/css"), ("noto-serif-font", "Fonts/NotoSerifCJKSC.ttf", "font/ttf"), ("noto-sans-font", "Fonts/NotoSansCJKSC.ttf", "font/ttf"), ("lxgw-wenkai-font", "Fonts/LXGWWenKai.ttf", "font/ttf")):
            if not any(item.get("href") == href for item in manifest):
                ET.SubElement(manifest, namespace + "item", {"id": item_id, "href": href, "media-type": media})
        tree.write(opf, encoding="utf-8", xml_declaration=True)
        linked = 0
        for html in html_files:
            href = os.path.relpath(css_path, html.parent).replace("\\", "/")
            content = html.read_text(encoding="utf-8", errors="ignore")
            if href in content:
                continue
            link = f'<link href="{href}" rel="stylesheet" type="text/css"/>\n'
            if re.search(r"</head\s*>", content, re.I):
                content = re.sub(r"</head\s*>", lambda match: link + match.group(), content, count=1, flags=re.I)
            elif re.search(r"<body\b", content, re.I):
                content = re.sub(r"<body\b", lambda match: "<head>" + link + "</head>\n" + match.group(), content, count=1, flags=re.I)
            else:
                continue
            html.write_text(content, encoding="utf-8")
            linked += 1
        rewritten = sum(_rewrite_fonts(css) for css in base.rglob("*.css") if css != css_path)
        inline = sum(_rewrite_inline_fonts(html) for html in html_files)
        with zipfile.ZipFile(target, "w") as archive:
            mime = root / "mimetype"
            if mime.is_file():
                archive.write(mime, "mimetype", compress_type=zipfile.ZIP_STORED)
            for path in sorted(root.rglob("*")):
                if path.is_file() and path != mime:
                    archive.write(path, path.relative_to(root).as_posix(), compress_type=zipfile.ZIP_DEFLATED)
        return {"html_files_linked": linked, "css_files_rewritten": rewritten, "html_files_with_inline_fonts_rewritten": inline, "kai_class_overrides": sorted(tokens), "source_roles": sorted(source_roles)}


def build_conversion_epub(source: Path, target: Path, options: EpubPdfOptions) -> dict[str, object]:
    return _prepare_epub(source, target, options)


def build_volume_epub(source: Path, volume, target: Path, options: EpubPdfOptions) -> dict[str, object]:
    stats = _prepare_epub(source, target, options, volume)
    return {**stats, "documents": len(volume.documents), "title": volume.title}


def _kill_tree(process: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        os.killpg(process.pid, signal.SIGKILL)


def _export_single(source_epub: Path, output_pdf: Path, options: EpubPdfOptions, *, runner=None, cancel=None, on_log=None, no_cover=False, prepared=False, stats=None) -> EpubPdfResult:
    source_epub, output_pdf = Path(source_epub), Path(output_pdf)
    for label, path in (("输入 EPUB", source_epub), ("正文字体", options.body_font), ("黑体替换字体", options.hei_font), ("仿宋/楷体替换字体", options.kai_font), ("Calibre ebook-convert", options.ebook_convert)):
        if not Path(path).is_file():
            raise FileNotFoundError(f"找不到{label}文件：{path}")
    if cancel is not None and cancel.is_set():
        raise EpubConversionCancelled("EPUB 转换已取消")
    output_pdf.parent.mkdir(parents=True, exist_ok=True)
    started = monotonic()
    with TemporaryDirectory() as temporary:
        embedded = source_epub
        if not prepared:
            embedded = Path(temporary) / "academic_fonts_embedded.epub"
            stats = build_conversion_epub(source_epub, embedded, options)
        stats = stats or {}
        command = [str(options.ebook_convert), str(embedded), str(output_pdf), "--paper-size", "a4"]
        if no_cover: command.append("--pdf-no-cover")
        if options.page_numbers:
            command.append("--pdf-page-numbers")
        command += ["--pdf-default-font-size", str(calibre_px(options.font_size_pt)), "--minimum-line-height", str(options.line_height), "--change-justification", "justify" if options.justify else "original"]
        for edge in ("left", "right", "top", "bottom"):
            command += [f"--pdf-page-margin-{edge}", str(options.margin_pt)]
        command += ["--embed-all-fonts", "--subset-embedded-fonts"]
        if on_log:
            on_log("运行 Calibre：" + " ".join(command))
        def convert(log_path: Path, env: dict[str, str] | None = None) -> tuple[int, str]:
            with log_path.open("wb") as log:
                if runner is None and cancel is None:
                    kwargs = {"stdout": log, "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL, "check": False}
                    if os.name == "nt":
                        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    if env is not None:
                        kwargs["env"] = env
                    code = subprocess.run(command, **kwargs).returncode
                elif runner is None:
                    kwargs = {"stdout": log, "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL}
                    if os.name == "nt":
                        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    else:
                        kwargs["start_new_session"] = True
                    if env is not None:
                        kwargs["env"] = env
                    process = subprocess.Popen(command, **kwargs)
                    while process.poll() is None:
                        if cancel is not None and cancel.wait(0.1):
                            _kill_tree(process)
                            process.wait()
                            raise EpubConversionCancelled("EPUB 转换已取消")
                    code = process.returncode
                else:
                    kwargs = {"stdout": log, "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL, "check": False}
                    if env is not None:
                        kwargs["env"] = env
                    code = runner(command, **kwargs).returncode
            if cancel is not None and cancel.is_set():
                raise EpubConversionCancelled("EPUB 转换已取消")
            return code, log_path.read_text(encoding="utf-8", errors="replace")[-4000:]

        code, tail = convert(Path(temporary) / "calibre.log")
        used_isolated_config = False
        if code != 0 or not output_pdf.is_file():
            font_error = re.search(
                r"FontScanner|font_family_map|fonts_for_family|embed_fonts|WinError\s*5|Permission denied|拒绝访问",
                tail,
                re.I,
            )
            if not font_error:
                raise RuntimeError(f"Calibre 转换失败（退出码 {code}）：\n{tail}")
            output_pdf.unlink(missing_ok=True)
            isolated_config = Path(temporary) / "calibre_config"
            isolated_config.mkdir()
            env = os.environ.copy()
            env["CALIBRE_CONFIG_DIRECTORY"] = str(isolated_config)
            if on_log:
                on_log("已改用隔离的 Calibre 配置目录重试")
            code, tail = convert(Path(temporary) / "calibre-isolated.log", env)
            if code != 0 or not output_pdf.is_file():
                raise RuntimeError(
                    f"Calibre 转换失败（退出码 {code}）：\n{tail}\n"
                    "Calibre 配置目录可能损坏，典型情况是 %APPDATA%\\calibre\\fonts 无法访问；"
                    "可以用管理员权限修复或删除后重试，程序已尝试隔离配置。"
                )
            used_isolated_config = True
        facts=verify_pdf(output_pdf)
        requested=set(stats.get("source_roles", ()))
        missing=tuple(role for role,present in font_role_report(facts.fonts_used).items() if role in requested and not present)
        stats = {**stats, "split": {"volumes": 1, "titles": []}}
        return EpubPdfResult(output_pdf, monotonic() - started, tuple(command), stats, used_isolated_config, 1, False, missing)


def export_pdf(source_epub: Path, output_pdf: Path, options: EpubPdfOptions, *, runner=None, cancel=None, on_log=None) -> EpubPdfResult:
    if options.split_mode == "never":
        return _export_single(source_epub, output_pdf, options, runner=runner, cancel=cancel, on_log=on_log)
    from .volumes import plan_volumes, merge_pdfs
    started=monotonic()
    try:
        threshold=options.documents_per_volume
        plan=plan_volumes(Path(source_epub),documents_per_volume=threshold)
        if options.split_mode == "always" and len(plan.volumes) <= 1:
            plan=plan_volumes(Path(source_epub),documents_per_volume=max(2,plan.total_documents//2))
    except Exception as exc:
        if on_log: on_log(f"分卷规划失败，回落单次转换：{exc}")
        return _export_single(source_epub,output_pdf,options,runner=runner,cancel=cancel,on_log=on_log)
    if len(plan.volumes)<=1:
        if on_log: on_log(f"{plan.reason}；使用单次转换")
        return _export_single(source_epub,output_pdf,options,runner=runner,cancel=cancel,on_log=on_log)
    with TemporaryDirectory() as tmp:
        temp=Path(tmp); pdfs=[]; titles=[]; all_stats=[]; isolated=False; command=()
        cursor=0
        # Document ranges are based on original spine order.
        for vol in plan.volumes:
            a=cursor+1; b=cursor+len(vol.documents); cursor=b
            if on_log: on_log(f"第 {vol.index}/{len(plan.volumes)} 卷：{vol.title}（第 {a}–{b} 个正文文件）")
            epub=temp/f"volume-{vol.index}.epub"; pdf=temp/f"volume-{vol.index}.pdf"
            try:
                volume_stats=build_volume_epub(Path(source_epub),vol,epub,options)
                result=_export_single(epub,pdf,replace(options,split_mode="never"),runner=runner,cancel=cancel,on_log=on_log,no_cover=not vol.includes_cover,prepared=True,stats=volume_stats)
            except Exception as exc:
                pdf.unlink(missing_ok=True)
                output_pdf.unlink(missing_ok=True)
                raise RuntimeError(f"第 {vol.index} 卷（第 {a}–{b} 个正文文件）转换失败：{exc}") from exc
            pdfs.append(pdf); titles.append(vol.title); all_stats.append(result.fonts_stats); isolated |= result.used_isolated_config; command=result.command
        merge_pdfs(pdfs,output_pdf)
        source_roles=set().union(*(set(s.get("source_roles", ())) for s in all_stats))
        stats={**all_stats[0],"source_roles":sorted(source_roles),"split":{"volumes":len(pdfs),"titles":titles}}
        with fitz.open(output_pdf) as doc: used=tuple(sorted({name for page in doc for item in doc.get_page_fonts(page.number,full=True) if (name := re.sub(r"^[A-Z]{6}\+", "", item[3]).strip())}))
        missing=tuple(role for role,present in font_role_report(used).items() if role in source_roles and not present)
        return EpubPdfResult(output_pdf,monotonic()-started,command,stats,isolated,len(pdfs),True,missing)
