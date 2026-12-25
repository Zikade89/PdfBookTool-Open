"""Watermark removal integrated into the in-house black-and-white pipeline."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pymupdf as fitz
import pytest

from pdf_book_tool.app import optimizer_factory
from pdf_book_tool.services import watermark as wm
from pdf_book_tool.services.app_settings import AppSettings, ToolSettings
from pdf_book_tool.services.bw_pipeline import optimize_monochrome
from pdf_book_tool.services.optimizer.inhouse_adapter import InHouseOptimizerAdapter

BODY = "BODY TEXT 123"


def _watermark_block() -> bytes:
    return (
        b"\nq\n/Artifact <</Subtype/Watermark/Type/Pagination>> BDC\n"
        b"BT /helv 48 Tf 0.85 g 1 0 0 1 72 500 Tm (WATERMARK) Tj ET\n"
        b"EMC\nQ\n"
    )


def _book(path: Path, *, pages: int = 3, watermark: bool = True) -> Path:
    doc = fitz.open()
    try:
        for index in range(pages):
            page = doc.new_page()
            page.insert_font(fontname="helv")
            page.insert_text((72, 100), f"{BODY} page {index + 1}", fontname="helv", fontsize=14)
            if watermark and index == 0:
                xref = page.get_contents()[0]
                doc.update_stream(xref, doc.xref_stream(xref) + _watermark_block())
        doc.save(path)
    finally:
        doc.close()
    return path


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _run(source: Path, tmp_path: Path, **kwargs):
    notes: list[str] = []
    output = tmp_path / f"out-{len(notes)}-{kwargs.get('remove_watermarks', True)}.pdf"
    work = tmp_path / f"work-{output.stem}"
    result = optimize_monochrome(
        source,
        output,
        work_directory=work,
        progress=lambda update: notes.append(update.message),
        **kwargs,
    )
    return result, output, work, notes


def test_pipeline_removes_marked_watermark_before_rendering(tmp_path: Path) -> None:
    source = _book(tmp_path / "marked.pdf")
    source_hash = _hash(source)
    result, output, work, notes = _run(source, tmp_path, remove_watermarks=True)

    assert result.page_count == 3
    assert output.is_file()
    assert wm.scan_marked_watermarks(output) == []  # gone from the finished PDF
    assert _hash(source) == source_hash  # the imported PDF is never touched

    report_path = work / "watermark-report.json"
    assert report_path.is_file()
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["marked_watermark_blocks_before"] == 1
    assert payload["marked_watermark_blocks_after"] == 0
    assert payload["source_sha256_unchanged"] is True
    assert payload["matched_samples"], "the report must record what was matched here"

    assert any("移除标记水印块" in note for note in notes)
    assert any("已移除标记水印块 1 → 0" in note for note in notes)


def test_watermark_actually_disappears_from_the_rendered_result(tmp_path: Path) -> None:
    source = _book(tmp_path / "marked.pdf")
    _removed, removed_output, _work, _notes = _run(source, tmp_path, remove_watermarks=True)
    _kept, kept_output, _work2, _notes2 = _run(source, tmp_path, remove_watermarks=False)
    assert wm.rendered_pixel_difference(kept_output, removed_output, page=1) > 0


def test_disabled_setting_skips_the_scan_entirely(tmp_path: Path) -> None:
    source = _book(tmp_path / "marked.pdf")
    _result, _output, work, notes = _run(source, tmp_path, remove_watermarks=False)
    assert not (work / "watermark-report.json").exists()
    assert not any("水印" in note for note in notes)


def test_clean_source_is_skipped_and_reported_as_such(tmp_path: Path) -> None:
    source = _book(tmp_path / "clean.pdf", watermark=False)
    _result, _output, work, notes = _run(source, tmp_path, remove_watermarks=True)
    assert not (work / "watermark-report.json").exists()
    assert any("未检测到标记水印，跳过去水印" in note for note in notes)


def test_adapter_forwards_the_setting(tmp_path: Path) -> None:
    source = _book(tmp_path / "marked.pdf")

    off = InHouseOptimizerAdapter(remove_watermarks=False)
    off_work = tmp_path / "off-work"
    off.optimize(source, tmp_path / "off.pdf", work_directory=off_work)
    assert not (off_work / "watermark-report.json").exists()

    on = InHouseOptimizerAdapter(remove_watermarks=True)
    on_work = tmp_path / "on-work"
    on.optimize(source, tmp_path / "on.pdf", work_directory=on_work)
    assert (on_work / "watermark-report.json").is_file()


def test_factory_wires_the_setting_into_the_optimizer() -> None:
    builder = optimizer_factory()
    default = builder(AppSettings())
    assert isinstance(default, InHouseOptimizerAdapter)
    assert default._remove_watermarks is True

    disabled = builder(AppSettings(tools=ToolSettings(remove_watermarks=False)))
    assert isinstance(disabled, InHouseOptimizerAdapter)
    assert disabled._remove_watermarks is False


def test_tool_settings_round_trip_and_backwards_compatibility() -> None:
    assert ToolSettings().remove_watermarks is True
    payload = ToolSettings(remove_watermarks=False).to_dict()
    assert payload["remove_watermarks"] is False
    assert ToolSettings.from_dict(payload).remove_watermarks is False
    # Older settings files have no such key: default stays on.
    assert ToolSettings.from_dict({}).remove_watermarks is True
    assert ToolSettings.from_dict(None).remove_watermarks is True
    # A nonsense value must not silently disable removal.
    assert ToolSettings.from_dict({"remove_watermarks": "yes"}).remove_watermarks is True


def test_pipeline_reports_clues_when_structure_is_suspicious(tmp_path: Path) -> None:
    doc = fitz.open()
    try:
        page = doc.new_page()
        page.insert_font(fontname="helv")
        page.insert_text((72, 100), BODY, fontname="helv", fontsize=14)
        xref = page.get_contents()[0]
        doc.update_stream(
            xref,
            doc.xref_stream(xref) + b"\nq\n/Artifact << /Type /Pagination >> BDC\n(X) Tj\nEMC\nQ\n",
        )
        source = tmp_path / "suspect.pdf"
        doc.save(source)
    finally:
        doc.close()

    _result, _output, work, notes = _run(source, tmp_path, remove_watermarks=True)
    assert not (work / "watermark-report.json").exists()
    assert any("疑似结构" in note for note in notes)


def test_settings_dialog_exposes_the_toggle(tmp_path: Path) -> None:
    """The dialog must read and write the watermark toggle."""

    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from pdf_book_tool.ui.settings_dialog import SettingsDialog

    app = QApplication.instance() or QApplication([])
    dialog = SettingsDialog(
        tmp_path,
        default=tmp_path,
        settings=AppSettings(tools=ToolSettings(remove_watermarks=False)),
    )
    assert dialog.remove_watermarks_check.isChecked() is False
    assert dialog.tools_settings().remove_watermarks is False
    dialog.remove_watermarks_check.setChecked(True)
    assert dialog.tools_settings().remove_watermarks is True
    assert dialog.result_settings().tools.remove_watermarks is True
    dialog.close()
    app.processEvents()
