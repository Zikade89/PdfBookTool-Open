import json

from pdf_book_tool.services.app_settings import AppSettings, AppSettingsStore, EpubSettings
from dataclasses import replace


def test_roundtrip_and_legacy(tmp_path):
    store = AppSettingsStore(tmp_path / "settings.json")
    assert store.load().epub == EpubSettings()
    wanted = EpubSettings(output_directory=tmp_path / "out", page_numbers=False, font_size_pt=18.0)
    store.save(AppSettings(epub=wanted))
    assert store.load().epub == wanted
    assert json.loads(store.path.read_text(encoding="utf-8"))["epub"]["font_size_pt"] == 18.0


def test_bad_values_use_defaults(tmp_path):
    store = AppSettingsStore(tmp_path / "settings.json")
    store.path.write_text(json.dumps({"epub": {"font_size_pt": True, "line_height": -1, "margin_pt": "huge", "to_pdf": "no", "body_font": 5}}), encoding="utf-8")
    assert store.load().epub == EpubSettings()


def test_settings_replace_preserves_new_style_fields():
    current = EpubSettings(style_preset="compact", indent_em=1.5, justify=False)
    updated = replace(current, font_size_pt=17.25)
    assert (updated.style_preset, updated.indent_em, updated.justify) == ("compact", 1.5, False)


def test_split_settings_legacy_and_clamp():
    assert EpubSettings.from_dict({}).split_mode == "auto"
    value=EpubSettings.from_dict({"split_mode":"bogus","documents_per_volume":9999})
    assert value.split_mode=="auto" and value.documents_per_volume==500
    saved=EpubSettings(split_mode="never",documents_per_volume=120)
    assert EpubSettings.from_dict(saved.to_dict())==saved


def test_legacy_font_size_migrates_and_invalid_sizes_fall_back():
    assert EpubSettings.from_dict({"font_size": 16}).font_size_pt == 12.0
    for value in (True, "16", 3, 73):
        assert EpubSettings.from_dict({"font_size": value}).font_size_pt == 16.5
    for value in (True, "16", 4, 55):
        assert EpubSettings.from_dict({"font_size_pt": value}).font_size_pt == 16.5
    payload = EpubSettings(font_size_pt=18.0).to_dict()
    assert "font_size_pt" in payload and "font_size" not in payload
