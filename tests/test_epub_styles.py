from pdf_book_tool.services.app_settings import EpubSettings
from pdf_book_tool.services.epub.styles import STYLE_PRESETS, RECOMMENDED_PRESET, describe_recommendation, preset_by_key, recommended_preset, calibre_px, real_pt


def test_presets_and_recommendation():
    assert len(STYLE_PRESETS) >= 5
    assert preset_by_key(RECOMMENDED_PRESET) == recommended_preset()
    assert preset_by_key("nope") is None
    text = describe_recommendation()
    assert "推荐" in text and "16.5pt" in text and "22px" in text
    assert all((p.font_size_pt / 0.75).is_integer() for p in STYLE_PRESETS)


def test_calibre_size_conversions():
    assert calibre_px(16.5) == 22 and real_pt(16.5) == 16.5
    assert calibre_px(18.0) == 24 and real_pt(18.0) == 18.0
    assert real_pt(16.6) % 0.75 == 0


def test_new_settings_roundtrip_and_bad_values():
    wanted = EpubSettings(style_preset="compact", indent_em=1.5, justify=False)
    assert EpubSettings.from_dict(wanted.to_dict()) == wanted
    bad = EpubSettings.from_dict({"style_preset": "nope", "indent_em": -1, "justify": "yes"})
    assert bad.style_preset == "academic-a4" and bad.indent_em == 2 and bad.justify is True
    assert EpubSettings.from_dict({"indent_em": True}).indent_em == 2
