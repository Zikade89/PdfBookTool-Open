"""Black-and-white optimisation entirely inside the application."""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import fitz

from pdf_book_tool.services import bundled
from pdf_book_tool.services.bw_export import DEFAULT_DPI, export_monochrome_tiffs
from pdf_book_tool.services.bw_pdf import assemble_pdf, ensure_unique_page_contents
from pdf_book_tool.services.color_slim import (
    DEFAULT_FLATE_RGB_MIN_BYTES, DEFAULT_JPEG_QUALITY,
    DEFAULT_OVERSIZE_PT, DEFAULT_TARGET_SHORT_PT,
    rescale_oversized_pages, slim_flate_rgb_images,
)
from pdf_book_tool.services.progress import StageProgress
from pdf_book_tool.services.toc_restore import restore_toc_and_metadata
from pdf_book_tool.services.watermark import diagnose_watermarks, remove_marked_watermarks

ProgressCallback = Callable[[StageProgress], None]


@dataclass(frozen=True)
class MonochromeResult:
    """What one in-house optimisation produced."""

    output: Path
    work_directory: Path
    images: tuple[Path, ...]
    rebuilt: Path
    report: Path
    page_count: int
    toc_count: int


def _hidden_process_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _run_script(script: Path, arguments: Sequence[str]) -> str:
    """Run a vendored helper script and return its log tail."""
    log_path = Path(script).with_suffix(".run.log")
    command = bundled.interpreter_arguments(script, *arguments)
    completed = subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        creationflags=_hidden_process_flags(),
        env=bundled.child_environment(log_path),
    )
    detail = "\n".join(
        value for value in (completed.stdout.strip(), completed.stderr.strip()) if value
    ) or bundled.read_log_tail(log_path)
    if completed.returncode != 0:
        raise RuntimeError(detail or f"{Path(script).name} exited with code {completed.returncode}")
    return detail


def optimize_monochrome(
    source: Path,
    destination: Path,
    *,
    work_directory: Path | None = None,
    dpi: int = DEFAULT_DPI,
    pages: Sequence[int] | None = None,
    remove_watermarks: bool = True,
    toolchain: Path | None = None,
    progress: ProgressCallback | None = None,
    slim_color_pages: bool = True,
    flate_rgb_min_bytes: int = DEFAULT_FLATE_RGB_MIN_BYTES,
    color_jpeg_quality: int = DEFAULT_JPEG_QUALITY,
    oversize_pt: float = DEFAULT_OVERSIZE_PT,
    target_short_pt: float = DEFAULT_TARGET_SHORT_PT,
) -> MonochromeResult:
    """Render, binarise, assemble and colour-protect *source* into *destination*."""
    source = Path(source)
    destination = Path(destination)
    if source.resolve() == destination.resolve():
        raise ValueError("黑白优化输出不能覆盖源文件")
    if not source.is_file():
        raise FileNotFoundError(f"源文件不存在：{source}")

    work = Path(work_directory) if work_directory is not None else source.parent / f"{destination.stem}.bw-work"
    work.mkdir(parents=True, exist_ok=True)
    images_dir = work / "monochrome_images"
    rebuilt = work / f"{source.stem}.monochrome.pdf"
    report = work / "replace-report.json"
    watermark_report = work / "watermark-report.json"
    render_source = source

    with fitz.open(source) as document:
        expected_pages = document.page_count

    def note(message: str, done: int = 0, total: int = 0) -> None:
        if progress is not None:
            progress(StageProgress(message=message, done=done, total=total))

    if remove_watermarks:
        # Structural scan of *this* file, every run: 0 hits means unknown and is
        # skipped rather than guessed.  The imported PDF is never written to.
        scan = diagnose_watermarks(source)
        if scan.block_count:
            note(f"正在移除标记水印块（{scan.block_count} 处，源文件不改动）…")
            cleaned = work / f"{source.stem}.dewatermarked.pdf"
            removal = remove_marked_watermarks(
                source,
                cleaned,
                report_path=watermark_report,
                progress=lambda message, done, total: note(message, done, total),
            )
            render_source = cleaned
            note(
                f"已移除标记水印块 {removal.marked_blocks_before} → "
                f"{removal.marked_blocks_after}（报告 watermark-report.json）"
            )
        else:
            hint = scan.clue_summary()
            note("未检测到标记水印，跳过去水印" + (f"；发现疑似结构：{hint}" if hint else ""))

    note("正在渲染黑白页图像…")
    rendered = export_monochrome_tiffs(
        render_source,
        images_dir,
        dpi=dpi,
        pages=pages,
        oversize_pt=oversize_pt,
        target_short_pt=target_short_pt,
        progress=lambda done, total, number, level: note(f"渲染黑白页（第 {number} 页）", done, total),
    )

    note("正在组装黑白 PDF…")
    assemble_pdf([item.path for item in rendered], rebuilt)

    script = bundled.bundled_script("replace_bw_pages.py")
    if script is None:
        raise RuntimeError("缺少彩色页保护脚本 replace_bw_pages.py")
    note("正在按色度判定保留彩色页并生成核对报告…")
    _run_script(
        script,
        [
            "--original", str(render_source),
            "--replacement", str(rebuilt),
            "--output", str(destination),
            "--report", str(report),
        ],
    )

    with fitz.open(destination) as document:
        produced_pages = document.page_count
    if produced_pages != expected_pages:
        raise RuntimeError(f"页数不一致：输出 {produced_pages} 页，源 {expected_pages} 页")

    temporary = destination.with_name(f"{destination.name}.slim.tmp")
    try:
        with fitz.open(destination) as document:
            slimmed = slim_flate_rgb_images(
                document, min_bytes=flate_rgb_min_bytes, jpeg_quality=color_jpeg_quality,
            ) if slim_color_pages else None
            resized = rescale_oversized_pages(
                document, oversize_pt=oversize_pt, target_short_pt=target_short_pt,
            )
            if (slimmed is not None and slimmed.compressed_images) or resized:
                document.save(temporary, garbage=3, deflate=True)
        if temporary.is_file():
            temporary.replace(destination)
        if slimmed is not None and slimmed.compressed_images:
            note(f"已压缩 {slimmed.compressed_images} 张超大彩页图像，节省 {slimmed.saved_bytes / 1048576:.1f} MB")
        if resized:
            note(f"已归一化 {resized} 页超大页面尺寸")
    finally:
        temporary.unlink(missing_ok=True)

    toc_count = 0
    note("正在恢复书签与文档属性并核验跳转…")
    produced_pages, toc_count = restore_toc_and_metadata(source, destination)

    # Acrobat's OCR (识别文本 / Paper Capture) rewrites each page's content stream and
    # keeps only the first page that used a shared object, turning the others blank.
    # Our assembler numbers every page, so this is normally a no-op; it repairs files
    # whose colour pages came from a source that already shared one stream.
    note("正在检查各页内容流是否独立（Acrobat OCR 安全）…")
    repaired = ensure_unique_page_contents(destination)
    if repaired:
        note(f"已为 {repaired} 页拆分共用的内容流（否则 Acrobat OCR 后会整页空白）")

    return MonochromeResult(
        output=destination,
        work_directory=work,
        images=tuple(item.path for item in rendered),
        rebuilt=rebuilt,
        report=report,
        page_count=produced_pages,
        toc_count=toc_count,
    )
