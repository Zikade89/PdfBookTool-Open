"""目录识别进度解析：引擎识别与百分比（纯逻辑，无 Qt）。"""

from __future__ import annotations

from pdf_book_tool.services.toc_status import (
    BOOKMARKS,
    DONE,
    MODEL_BAND,
    StatusTracker,
    describe_engine,
)


def test_the_tracker_names_the_engine_the_script_is_using() -> None:
    tracker = StatusTracker(4)
    cases = {
        "Trying local PaddleOCR-VL-1.6 (scanned PDF)...": "PaddleOCR-VL",
        "Calling PaddleOCR API (PaddleOCR-VL)...": "云端 PaddleOCR API",
        "Trying NDLOCR first for Japanese scanned/vertical TOC pages...": "NDLOCR",
        "Trying local PyMuPDF TOC extraction...": "本地文本层",
    }
    for line, expected in cases.items():
        update = tracker.feed(line)
        assert update is not None and update.engine is not None
        assert expected in update.engine, f"{line!r} → {update.engine!r}"


def test_page_counters_move_the_bar_inside_the_model_band() -> None:
    tracker = StatusTracker(6)
    tracker.feed("Trying local PaddleOCR-VL-1.6 (scanned PDF)...")

    first = tracker.feed("   Recognizing PDF page 5 (1/6)...")
    middle = tracker.feed("   Recognizing PDF page 6 (3/6)...")
    last = tracker.feed("   Recognizing PDF page 7 (6/6)...")

    assert first is not None and middle is not None and last is not None
    assert (first.done, first.total) == (1, 6)
    assert (last.done, last.total) == (6, 6)
    assert MODEL_BAND[0] <= first.percent < middle.percent < last.percent <= MODEL_BAND[1]


def test_phase_markers_set_known_percentages() -> None:
    tracker = StatusTracker(2)

    assert tracker.feed("Building bookmarks from book.pdf...").percent == BOOKMARKS
    assert tracker.feed("Dry run saved to: entries.json").percent == DONE


def test_progress_never_goes_backwards() -> None:
    tracker = StatusTracker(2)
    tracker.feed("Dry run saved to: entries.json")

    update = tracker.feed("Trying NDLOCR first for Japanese scanned/vertical TOC pages...")

    assert update is not None and update.percent == DONE


def test_blank_lines_and_unknown_lines_are_ignored() -> None:
    tracker = StatusTracker(2)

    assert tracker.feed("") is None
    assert tracker.feed("   ") is None
    unknown = tracker.feed("some unrelated chatter")
    assert unknown is not None and unknown.percent == 0


def test_describe_engine_labels_the_local_and_remote_routes() -> None:
    assert "文本层" in describe_engine("local-text")
    assert "3 页" in describe_engine("vision-api", total_pages=3)
    assert "云端" in describe_engine("cloud-api")
    assert "NDLOCR" in describe_engine("japanese-ndlocr")
    assert "PaddleOCR-VL" in describe_engine("auto")
