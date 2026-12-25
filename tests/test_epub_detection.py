from pathlib import Path

from pdf_book_tool.services.epub.detection import EpubFonts, detect_ebook_convert, detect_fonts


def test_calibre_precedence(tmp_path):
    configured = tmp_path / "configured.exe"
    found = tmp_path / "path.exe"
    searched = tmp_path / "searched.exe"
    for path in (configured, found, searched):
        path.write_bytes(b"x")
    assert detect_ebook_convert(configured, search=[searched], which=lambda _: str(found)) == configured
    assert detect_ebook_convert(tmp_path / "missing", search=[searched], which=lambda _: str(found)) == found
    assert detect_ebook_convert(search=[searched], which=lambda _: None) == searched


def test_font_roles_and_manual_override(tmp_path):
    for name in ("Noto Serif CJK SC.ttf", "宋体.ttf", "黑体.ttf", "楷体.ttf", "楷体.ttf"):
        (tmp_path / name).write_bytes(b"x")
    fonts = detect_fonts(search_directories=[tmp_path])
    assert fonts.body.name == "Noto Serif CJK SC.ttf"
    assert fonts.hei.name == "黑体.ttf"
    assert fonts.kai.name == "楷体.ttf"
    manual = detect_fonts(EpubFonts(body=tmp_path / "宋体.ttf"), search_directories=[tmp_path])
    assert manual.body.name == "宋体.ttf"
    assert manual.body_match == "手动设置"


def test_heiti_takes_priority_over_weibei_for_hei_role(tmp_path, monkeypatch):
    for name in ("楷体.ttf", "黑体.ttf"):
        (tmp_path / name).write_bytes(b"x")
    original_iterdir = Path.iterdir
    monkeypatch.setattr(Path, "iterdir", lambda path: original_iterdir(path) if path == tmp_path else iter(()))
    fonts = detect_fonts(search_directories=[tmp_path])
    assert fonts.hei.name == "黑体.ttf"
    assert fonts.kai.name == "楷体.ttf"


def test_preset_font_files_win_over_generic_token_matches(tmp_path):
    for name in ("Generic Sans.ttf", "Noto Sans CJK SC.ttf", "LXGW WenKai.ttf", "楷体.ttf"):
        (tmp_path / name).write_bytes(b"x")
    fonts = detect_fonts(search_directories=[tmp_path])
    assert fonts.hei.name == "Noto Sans CJK SC.ttf"
    assert fonts.kai.name == "LXGW WenKai.ttf"
