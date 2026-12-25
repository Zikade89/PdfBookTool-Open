#!/usr/bin/env python
"""Render a PDF to page images, run local NDLOCR backends, and merge text."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pypdfium2 as pdfium


OCR_ROOT = Path(
    os.environ.get(
        "NDLOCR_ROOT",
        os.environ.get(
            "OCR_HOME",
            str(Path.home() / "OCR") if sys.platform == "win32" else str(Path.home() / ".local/share/ocr"),
        ),
    )
).expanduser()


def venv_python(environment: Path, name: str = ".venv") -> Path:
    folder = environment / name
    return folder / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")


NDLOCR_ENV = Path(os.environ.get("NDLOCR_LITE_HOME", OCR_ROOT / "ndlocr-lite")).expanduser()
NDLOCR_PYTHON = venv_python(NDLOCR_ENV)
NDLOCR_SRC = Path(
    os.environ.get("NDLOCR_LITE_SOURCE", NDLOCR_ENV / "ndlkotenocr-lite-src")
).expanduser()
NDLOCR_RUNTIME = NDLOCR_SRC / "src"
NDLOCR_OCR = NDLOCR_SRC / "src" / "ocr.py"
DET_WEIGHTS = NDLOCR_RUNTIME / "model" / "rtmdet-s-1280x1280.onnx"
DET_CLASSES = NDLOCR_RUNTIME / "config" / "ndl.yaml"
REC_WEIGHTS = NDLOCR_RUNTIME / "model" / "parseq-ndl-32x384-tiny-10.onnx"
REC_CLASSES = NDLOCR_RUNTIME / "config" / "NDLmoji.yaml"

FULL_ENV = Path(os.environ.get("NDLOCR_FULL_HOME", OCR_ROOT / "ndlocr-full")).expanduser()
FULL_PYTHON = venv_python(FULL_ENV, ".venv310")
FULL_CLI = Path(os.environ.get("NDLOCR_FULL_SOURCE", FULL_ENV / "ndlkotenocr_cli")).expanduser()
FULL_MAIN = FULL_CLI / "main.py"


def safe_ascii_stem(value: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", value)
    stem = stem.strip("._-")
    return stem or "ndlocr_pdf"


def mkdir_with_access_hint(path: Path, role: str, add_dir_hint: Path | None = None) -> None:
    try:
        path.mkdir(parents=True, exist_ok=True)
    except PermissionError as exc:
        hint = add_dir_hint or path
        raise PermissionError(
            f"Cannot create {role} directory: {path}. "
            "If this is running under Codex workspace-write, relaunch with "
            f"--add-dir {hint}"
        ) from exc


def normalize_path(value: str) -> Path:
    """Accept Windows, slashy Windows, and Git Bash /d/path style paths."""
    raw = value.strip().strip('"')
    if len(raw) >= 3 and raw[0] == "/" and raw[2] == "/" and raw[1].isalpha():
        raw = f"{raw[1].upper()}:{raw[2:]}"
    return Path(raw).expanduser().resolve()


def parse_pages(spec: str | None, page_count: int) -> list[int]:
    if spec is None or spec.strip().lower() in {"", "all"}:
        return list(range(1, page_count + 1))

    selected: set[int] = set()
    for part in spec.split(","):
        item = part.strip()
        if not item:
            continue
        if "-" in item:
            start_s, end_s = item.split("-", 1)
            start, end = int(start_s), int(end_s)
            if start > end:
                raise ValueError(f"Invalid descending page range: {item}")
            selected.update(range(start, end + 1))
        else:
            selected.add(int(item))

    invalid = [page for page in selected if page < 1 or page > page_count]
    if invalid:
        raise ValueError(
            f"Page selection includes out-of-range pages {invalid}; PDF has {page_count} pages"
        )
    return sorted(selected)


def require_lite_install() -> None:
    missing = [
        str(path)
        for path in (
            NDLOCR_PYTHON,
            NDLOCR_SRC,
            NDLOCR_RUNTIME,
            NDLOCR_OCR,
            DET_WEIGHTS,
            DET_CLASSES,
            REC_WEIGHTS,
            REC_CLASSES,
        )
        if not path.exists()
    ]
    if missing:
        raise FileNotFoundError(
            "The verified NDLOCR install is incomplete. Missing: " + ", ".join(missing)
        )


def require_full_install() -> None:
    missing = [
        str(path)
        for path in (
            FULL_ENV,
            FULL_PYTHON,
            FULL_CLI,
            FULL_MAIN,
        )
        if not path.exists()
    ]
    if missing:
        raise FileNotFoundError(
            "The verified full NDLOCR install is incomplete. Missing: " + ", ".join(missing)
        )


def render_pdf(pdf_path: Path, images_dir: Path, pages: list[int], scale: float) -> list[Path]:
    images_dir.mkdir(parents=True, exist_ok=True)
    doc = pdfium.PdfDocument(str(pdf_path))
    rendered: list[Path] = []
    try:
        for page_no in pages:
            page = doc[page_no - 1]
            bitmap = page.render(scale=scale)
            image = bitmap.to_pil()
            out_path = images_dir / f"page_{page_no:04d}.png"
            image.save(out_path)
            rendered.append(out_path)
            page.close()
    finally:
        doc.close()
    return rendered


def ndlocr_command(images_dir: Path, page_text_dir: Path, device: str) -> list[str]:
    return [
        str(NDLOCR_PYTHON),
        str(NDLOCR_OCR),
        "--sourcedir",
        str(images_dir),
        "--output",
        str(page_text_dir),
        "--device",
        device,
        "--det-weights",
        str(DET_WEIGHTS),
        "--det-classes",
        str(DET_CLASSES),
        "--rec-weights",
        str(REC_WEIGHTS),
        "--rec-classes",
        str(REC_CLASSES),
    ]


def run_ndlocr(images_dir: Path, page_text_dir: Path, device: str) -> None:
    page_text_dir.mkdir(parents=True, exist_ok=True)
    cmd = ndlocr_command(images_dir, page_text_dir, device)
    result = subprocess.run(
        cmd,
        cwd=str(NDLOCR_RUNTIME),
        text=True,
        capture_output=True,
    )
    if result.stdout:
        print(result.stdout, end="")
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr)
    if result.returncode != 0:
        raise subprocess.CalledProcessError(
            result.returncode,
            cmd,
            output=result.stdout,
            stderr=result.stderr,
        )


def is_blank_page_failure(exc: subprocess.CalledProcessError) -> bool:
    detail = f"{exc.output or ''}\n{exc.stderr or ''}"
    return "ZeroDivisionError" in detail or "division by zero" in detail


def run_ndlocr_with_page_fallback(rendered: list[Path], page_text_dir: Path, device: str) -> None:
    images_dir = rendered[0].parent
    try:
        run_ndlocr(images_dir, page_text_dir, device)
        return
    except subprocess.CalledProcessError as exc:
        if not is_blank_page_failure(exc):
            raise
        print(
            "[WARN] Batch NDLOCR failed; retrying page-by-page so blank/undetected pages do not stop the merge.",
            file=sys.stderr,
        )
        batch_error = exc

    single_dir = images_dir.parent / "_single_page_input"
    single_dir.mkdir(parents=True, exist_ok=True)
    for image_path in rendered:
        single_image = single_dir / image_path.name
        for stale in single_dir.glob("*"):
            if stale.is_file():
                stale.unlink()
        shutil.copy2(image_path, single_image)
        try:
            run_ndlocr(single_dir, page_text_dir, device)
        except subprocess.CalledProcessError as exc:
            if not is_blank_page_failure(exc):
                raise
            (page_text_dir / f"{image_path.stem}.txt").write_text("", encoding="utf-8")
            print(f"[WARN] No OCR text produced for {image_path.name}; using blank page text.", file=sys.stderr)

    shutil.rmtree(single_dir, ignore_errors=True)
    if not any(page_text_dir.glob("*.txt")):
        raise batch_error


def merge_texts(pdf_stem: str, pages: list[int], page_text_dir: Path, merged_path: Path) -> None:
    merged_path.parent.mkdir(parents=True, exist_ok=True)
    chunks: list[str] = []
    for page_no in pages:
        page_txt = page_text_dir / f"page_{page_no:04d}.txt"
        text = page_txt.read_text(encoding="utf-8") if page_txt.exists() else ""
        chunks.append(f"===== Page {page_no} =====\n{text.rstrip()}\n")
    merged_path.write_text("\n".join(chunks).rstrip() + "\n", encoding="utf-8")


def full_command(input_root: Path, output_root: Path) -> list[str]:
    return [
        str(FULL_PYTHON),
        "main.py",
        "infer",
        str(input_root),
        str(output_root),
    ]


def prepare_full_staging(
    pdf_path: Path, pages: list[int], scale: float, safe_stem: str
) -> tuple[Path, Path, list[Path]]:
    input_root = FULL_ENV / f"{safe_stem}_full_input"
    images_dir = input_root / "img"
    if images_dir.exists():
        shutil.rmtree(images_dir)
    mkdir_with_access_hint(images_dir, "full staging image", FULL_ENV)
    rendered = render_pdf(pdf_path, images_dir, pages, scale)
    return input_root, images_dir, rendered


def run_full_ndlocr(input_root: Path, output_root: Path) -> None:
    cmd = full_command(input_root, output_root)
    result = subprocess.run(
        cmd,
        cwd=str(FULL_CLI),
        text=True,
        capture_output=True,
    )
    if result.stdout:
        print(result.stdout, end="")
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr)
    if result.returncode != 0:
        raise subprocess.CalledProcessError(
            result.returncode,
            cmd,
            output=result.stdout,
            stderr=result.stderr,
        )


def discover_full_output_root(output_root: Path, input_name: str, started_at: float) -> Path:
    candidates = [path for path in output_root.parent.glob(f"{output_root.name}*") if path.is_dir()]
    viable: list[Path] = []
    for candidate in candidates:
        opt_json = candidate / "opt.json"
        txt_dir = candidate / input_name / "txt"
        if txt_dir.is_dir():
            viable.append(candidate)
            continue
        if not opt_json.exists():
            continue
        try:
            data = json.loads(opt_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        recorded_input = Path(str(data.get("input_root", ""))).name
        if recorded_input == input_name:
            viable.append(candidate)

    if not viable:
        raise FileNotFoundError(
            f"Could not locate full NDLOCR output for input {input_name!r} under {output_root.parent}"
        )

    def sort_key(path: Path) -> tuple[int, float]:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        return (1 if mtime >= started_at - 1 else 0, mtime)

    return max(viable, key=sort_key)


def merge_full_texts(input_name: str, pages: list[int], actual_output_root: Path, merged_path: Path) -> None:
    txt_dir = actual_output_root / input_name / "txt"
    merged_path.parent.mkdir(parents=True, exist_ok=True)
    chunks: list[str] = []
    for page_no in pages:
        page_txt = txt_dir / f"page_{page_no:04d}_main.txt"
        text = page_txt.read_text(encoding="utf-8") if page_txt.exists() else ""
        chunks.append(f"===== Page {page_no} =====\n{text.rstrip()}\n")
    merged_path.write_text("\n".join(chunks).rstrip() + "\n", encoding="utf-8")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="OCR a PDF with local NDLOCR Lite or full backends."
    )
    parser.add_argument("pdf", help="PDF path. Windows and Git Bash /d/... paths are accepted.")
    parser.add_argument(
        "--backend",
        choices=["lite", "full"],
        default="lite",
        help="OCR backend. Default: lite.",
    )
    parser.add_argument(
        "--output-dir",
        help="Output directory. Defaults to <pdf_dir>/<pdf_stem>_ndlocr.",
    )
    parser.add_argument(
        "--dpi",
        type=float,
        default=300.0,
        help="Render DPI. Default: 300. Ignored when --scale is provided.",
    )
    parser.add_argument(
        "--scale",
        type=float,
        help="pypdfium2 render scale. Overrides --dpi. Example: 4.1667 for 300 DPI.",
    )
    parser.add_argument(
        "--pages",
        help="1-based page selection, e.g. 1, 1-3, 1-3,8, or all. Default: all.",
    )
    parser.add_argument(
        "--keep-images",
        action="store_true",
        help="Keep rendered page images after OCR.",
    )
    parser.add_argument(
        "--device",
        choices=["cpu", "cuda"],
        default="cpu",
        help="NDLOCR inference device. Default: cpu.",
    )
    parser.add_argument(
        "--merged-output",
        help=(
            "Optional explicit merged text path. Default: "
            "<output-dir>/<pdf_stem>_ndlocr.txt for lite, "
            "<output-dir>/<pdf_stem>_full_ndlocr.txt for full."
        ),
    )
    parser.add_argument(
        "--dry-run-full",
        action="store_true",
        help="For --backend full, render/stage pages and print the full CLI command without running OCR.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    require_lite_install()
    if args.backend == "full":
        require_full_install()

    pdf_path = normalize_path(args.pdf)
    if not pdf_path.exists():
        raise FileNotFoundError(f"PDF not found: {pdf_path}")
    if pdf_path.suffix.lower() != ".pdf":
        raise ValueError(f"Input must be a PDF: {pdf_path}")

    output_dir = (
        normalize_path(args.output_dir)
        if args.output_dir
        else pdf_path.parent / f"{pdf_path.stem}_ndlocr"
    )
    merged_path = (
        normalize_path(args.merged_output)
        if args.merged_output
        else output_dir
        / (
            f"{pdf_path.stem}_full_ndlocr.txt"
            if args.backend == "full"
            else f"{pdf_path.stem}_ndlocr.txt"
        )
    )
    scale = args.scale if args.scale is not None else args.dpi / 72.0
    if scale <= 0:
        raise ValueError("--scale/--dpi must produce a positive render scale")
    if args.backend != "full" and args.dry_run_full:
        raise ValueError("--dry-run-full can only be used with --backend full")

    doc = pdfium.PdfDocument(str(pdf_path))
    try:
        page_count = len(doc)
    finally:
        doc.close()
    pages = parse_pages(args.pages, page_count)

    print(f"[INFO] PDF: {pdf_path}")
    print(f"[INFO] Backend: {args.backend}")
    print(f"[INFO] Pages: {','.join(str(page) for page in pages)}")
    print(f"[INFO] Output: {output_dir}")
    print(f"[INFO] Render scale: {scale:.4f}")

    if args.backend == "full":
        mkdir_with_access_hint(output_dir, "user output", output_dir)
        safe_stem = safe_ascii_stem(pdf_path.stem)
        full_input_root, full_images_dir, rendered = prepare_full_staging(
            pdf_path, pages, scale, safe_stem
        )
        full_output_root = FULL_ENV / f"{safe_stem}_full_output"
        cmd = full_command(full_input_root, full_output_root)
        print(f"[INFO] Rendered {len(rendered)} page image(s) to {full_images_dir}")
        print("[INFO] Full command: " + " ".join(f'"{part}"' if " " in part else part for part in cmd))
        if args.dry_run_full:
            print("[INFO] Dry run requested; full OCR was not started.")
            return 0

        started_at = time.time()
        run_full_ndlocr(full_input_root, full_output_root)
        actual_output_root = discover_full_output_root(
            full_output_root, full_input_root.name, started_at
        )
        merge_full_texts(full_input_root.name, pages, actual_output_root, merged_path)
        produced = list((actual_output_root / full_input_root.name / "txt").glob("*_main.txt"))
        print(f"[INFO] Full output root: {actual_output_root}")
        print(f"[INFO] Full text page file(s): {len(produced)}")
        print(f"[INFO] Merged text written to {merged_path}")
        return 0

    images_dir = output_dir / "images"
    page_text_dir = output_dir / "page_text"
    rendered = render_pdf(pdf_path, images_dir, pages, scale)
    print(f"[INFO] Rendered {len(rendered)} page image(s) to {images_dir}")

    run_ndlocr_with_page_fallback(rendered, page_text_dir, args.device)
    merge_texts(pdf_path.stem, pages, page_text_dir, merged_path)
    print(f"[INFO] Merged text written to {merged_path}")

    if not args.keep_images:
        shutil.rmtree(images_dir, ignore_errors=True)
        print(f"[INFO] Removed rendered images directory. Use --keep-images to retain it.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
