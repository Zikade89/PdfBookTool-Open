#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path

import fitz


def parse_page_ranges(value: str | None, page_count: int) -> set[int]:
    if not value:
        return set()
    pages: set[int] = set()
    for part in value.split(','):
        token = part.strip()
        if not token:
            continue
        if '-' in token:
            start_s, end_s = token.split('-', 1)
            start, end = int(start_s), int(end_s)
            if start > end:
                raise ValueError(f"Invalid page range: {token}")
            pages.update(range(start - 1, end))
        else:
            pages.add(int(token) - 1)
    invalid = [p + 1 for p in pages if p < 0 or p >= page_count]
    if invalid:
        raise ValueError(f"Page numbers out of range: {invalid}")
    return pages


def is_color_page(page: 'fitz.Page', render_dpi: int, color_threshold: int, color_ratio: float, ignore_dark: int, ignore_light: int) -> tuple[bool, float]:
    scale = render_dpi / 72.0
    max_edge_px = 1000
    scale = min(scale, max_edge_px / max(page.rect.width, page.rect.height))
    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
    data = pix.samples
    n = pix.n
    if n < 3:
        return False, 0.0
    colored = 0
    considered = 0
    for i in range(0, len(data), n):
        r, g, b = data[i], data[i + 1], data[i + 2]
        if r <= ignore_dark and g <= ignore_dark and b <= ignore_dark:
            continue
        if r >= ignore_light and g >= ignore_light and b >= ignore_light:
            continue
        considered += 1
        if max(r, g, b) - min(r, g, b) >= color_threshold:
            colored += 1
    ratio = colored / considered if considered else 0.0
    return ratio >= color_ratio, ratio


def main() -> int:
    parser = argparse.ArgumentParser(description='Replace monochrome pages in one PDF with corresponding pages from another PDF.')
    parser.add_argument('--original', required=True, type=Path)
    parser.add_argument('--replacement', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--report', type=Path)
    parser.add_argument('--render-dpi', type=int, default=72)
    parser.add_argument('--color-threshold', type=int, default=18)
    parser.add_argument('--color-ratio', type=float, default=0.001)
    parser.add_argument('--ignore-dark', type=int, default=30)
    parser.add_argument('--ignore-light', type=int, default=245)
    parser.add_argument('--force-pages')
    parser.add_argument('--preserve-pages')
    args = parser.parse_args()

    original = fitz.open(args.original)
    replacement = fitz.open(args.replacement)
    if original.page_count != replacement.page_count:
        raise SystemExit(f"Page count mismatch: original has {original.page_count}, replacement has {replacement.page_count}.")

    force_pages = parse_page_ranges(args.force_pages, original.page_count)
    preserve_pages = parse_page_ranges(args.preserve_pages, original.page_count)
    out = fitz.open()
    report = []

    for index in range(original.page_count):
        page_no = index + 1
        if index in preserve_pages:
            keep_original = True
            reason = 'preserved-by-override'
            color_ratio = None
        elif force_pages:
            keep_original = index not in force_pages
            reason = 'forced-replace' if not keep_original else 'not-in-force-pages'
            color_ratio = None
        else:
            is_color, color_ratio = is_color_page(original[index], args.render_dpi, args.color_threshold, args.color_ratio, args.ignore_dark, args.ignore_light)
            keep_original = is_color
            reason = 'color-detected' if is_color else 'monochrome-detected'
        source = original if keep_original else replacement
        out.insert_pdf(source, from_page=index, to_page=index)
        report.append({'page': page_no, 'source': 'original' if keep_original else 'replacement', 'reason': reason, 'color_ratio': color_ratio})

    args.output.parent.mkdir(parents=True, exist_ok=True)
    out.save(args.output, garbage=4, deflate=True)
    out.close()
    original.close()
    replacement.close()

    replaced = sum(1 for item in report if item['source'] == 'replacement')
    preserved = len(report) - replaced
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f"Saved {args.output}", flush=True)
    print(f"Replaced {replaced} page(s); preserved {preserved} original page(s).", flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
