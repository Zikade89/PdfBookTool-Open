"""User selectable EPUB typography presets."""

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class EpubStylePreset:
    key: str
    label: str
    font_size_pt: float
    line_height: int
    margin_pt: int
    indent_em: float
    justify: bool
    page_numbers: bool
    note: str


STYLE_PRESETS = (
    EpubStylePreset("academic-a4", "学术 A4（推荐）", 16.5, 180, 60, 2, True, True, "适合学术阅读与打印。"),
    EpubStylePreset("compact", "紧凑省纸", 14.25, 165, 45, 2, True, True, "字号与页边距较小，节省纸张。"),
    EpubStylePreset("large-print", "大字易读", 18.0, 200, 65, 2, True, True, "字号较大，阅读更轻松。"),
    EpubStylePreset("flush", "无缩进（段间空行）", 16.5, 180, 60, 0, True, True, "段落不缩进。"),
    EpubStylePreset("custom", "自定义", 16.5, 180, 60, 2, True, True, "使用你手动调整的样式。"),
)
RECOMMENDED_PRESET = "academic-a4"


def calibre_px(font_size_pt: float) -> int:
    return max(1, round(font_size_pt / 0.75))


def real_pt(font_size_pt: float) -> float:
    return calibre_px(font_size_pt) * 0.75


def preset_by_key(key: str | None) -> EpubStylePreset | None:
    return next((preset for preset in STYLE_PRESETS if preset.key == key), None)


def recommended_preset() -> EpubStylePreset:
    return preset_by_key(RECOMMENDED_PRESET)  # type: ignore[return-value]


def describe_recommendation(fonts=None, preset=None) -> str:
    selected = preset or recommended_preset()
    if fonts is None:
        font_text = "（未检测到字体，可点『自动检测』）"
    else:
        names = [Path(value).name if value else "未找到" for value in (fonts.body, fonts.hei, fonts.kai)]
        font_text = f"正文 {names[0]}；标题/黑体角色 {names[1]}；楷体/引文角色 {names[2]}；"
    return (f"推荐配置（本机检测）：{font_text}字号 {selected.font_size_pt:g}pt（成品实际大小；等于旧版的 {calibre_px(selected.font_size_pt)}px）；"
            f"行高 {selected.line_height}%；页边距 {selected.margin_pt}pt；首行缩进 {selected.indent_em:g}em；"
            f"{'两端对齐' if selected.justify else '左对齐'}。这是本程序当前推荐的默认配置；点『用推荐配置』可以一键套用，任何一项都可以自己改。")
