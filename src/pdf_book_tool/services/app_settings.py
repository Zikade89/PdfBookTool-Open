"""User-visible application settings, stored outside the release folder.

The only setting today is the work folder: where job records and candidate
PDFs live.  It defaults to ``%LOCALAPPDATA%\\PdfBookTool\\jobs`` on Windows and
``~/Library/Application Support/PdfBookTool/jobs`` on macOS, so a fresh install
behaves exactly as before, but the user may move it to any writable folder (for
example a large data drive).

Resolution order, highest first:

1. the ``PDFBOOKTOOL_WORK_DIR`` environment variable (useful for a portable
   launch script and for one-off runs),
2. ``settings.json`` written by the settings dialog,
3. the built-in default under the platform's application data folder.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from pdf_book_tool.domain.provider_settings import is_loopback_url
from pdf_book_tool.services.platform_paths import (
    APPLICATION_DIRECTORY_NAME,
    application_data_directory,
)

ENV_WORK_DIRECTORY = "PDFBOOKTOOL_WORK_DIR"
SETTINGS_FILENAME = "settings.json"


def local_app_data_directory() -> Path:
    """Return ``%LOCALAPPDATA%`` with a home-based fallback (Windows layout)."""

    value = os.environ.get("LOCALAPPDATA", "").strip()
    return Path(value) if value else Path.home() / "AppData" / "Local"


def default_work_directory() -> Path:
    """Return the built-in work folder used when the user configures none."""

    return application_data_directory() / "jobs"


def default_settings_path() -> Path:
    """Return the settings file location used when none is supplied."""

    return application_data_directory() / SETTINGS_FILENAME


@dataclass(frozen=True)
class OcrSettings:
    """How the application should recognise scanned table-of-contents pages.

    ``engine`` selects the route; the paths are optional overrides for a machine
    where the defaults (this host's pinned environments) do not apply.  Secrets
    are never stored here — only DPAPI references.
    """

    engine: str = "auto"
    skill_script: Path | None = None
    skill_python: Path | None = None
    paddle_vl_python: Path | None = None
    paddle_vl_model_dir: Path | None = None
    # "cpu" (default) or "gpu:0"; GPU needs a CUDA build of paddle in that
    # environment, which is exactly why it is a setting and not auto-detected.
    paddle_vl_device: str = "cpu"
    # Optional local inference service (official GPU route): when set, the
    # script talks to it (vl_rec_backend=vllm-server) instead of loading the
    # weights locally. Empty = local weights.
    paddle_vl_server_url: str | None = None
    # Start the local service before recognition and stop it afterwards, so the
    # user never has to keep a console window open (VRAM is only borrowed).
    auto_start_local_service: bool = True
    stop_local_service_after_use: bool = True
    # Optional script that launches a locally configured OCR service.
    local_service_start_script: str | None = None
    cloud_token_reference: str | None = None
    vision_api_base_url: str | None = None
    vision_model: str | None = None
    vision_secret_reference: str | None = None
    # 「竖排/古籍」路线用的多模态模型：实测纯文本模型（qwen-flash）读不了图，
    # 会返回凭空编造的目录；能读图的是 qwen3-vl-plus / qwen-vl-ocr 这一类。
    vertical_model: str = "qwen3-vl-plus"
    # 「竖排/古籍」路线单独的接口地址：留空=沿用上面的视觉 API 地址；本机推理服务
    # （如 WSL 里的 PaddleOCR-VL genai_server，http://127.0.0.1:8118/v1）填在这里。
    vertical_api_base_url: str | None = None
    # 工作台“重新识别”时使用的专用路线；老配置没有此键时沿用最稳妥的看图路线。
    recorrect_engine: str = "vertical-cloud"
    auto_sort_by_page: bool = True

    def to_dict(self) -> dict[str, str]:
        """Return the JSON-safe subset of these settings."""

        payload: dict[str, object] = {
            "engine": self.engine,
            "paddle_vl_device": self.paddle_vl_device or "cpu",
            "vertical_model": self.vertical_model or "qwen3-vl-plus",
            "recorrect_engine": self.recorrect_engine or "vertical-cloud",
            "auto_sort_by_page": bool(self.auto_sort_by_page),
        }
        if self.vertical_api_base_url:
            payload["vertical_api_base_url"] = self.vertical_api_base_url
        for name in (
            "skill_script",
            "skill_python",
            "paddle_vl_python",
            "paddle_vl_model_dir",
            "cloud_token_reference",
            "vision_api_base_url",
            "vision_model",
            "vision_secret_reference",
        ):
            value = getattr(self, name)
            if value:
                payload[name] = str(value)
        if self.paddle_vl_server_url:
            payload["paddle_vl_server_url"] = self.paddle_vl_server_url
        payload["auto_start_local_service"] = bool(self.auto_start_local_service)
        payload["stop_local_service_after_use"] = bool(self.stop_local_service_after_use)
        if self.local_service_start_script:
            payload["local_service_start_script"] = self.local_service_start_script
        return payload

    @classmethod
    def from_dict(cls, payload: object) -> "OcrSettings":
        """Rebuild settings from a settings file, ignoring anything unusable."""

        if not isinstance(payload, dict):
            return cls()
        engine = payload.get("engine")
        values: dict[str, object] = {
            "engine": engine if isinstance(engine, str) and engine else "auto"
        }
        device = payload.get("paddle_vl_device")
        values["paddle_vl_device"] = device if device in ("cpu", "gpu:0") else "cpu"
        server_url = payload.get("paddle_vl_server_url")
        if isinstance(server_url, str) and server_url.strip().lower().startswith(
            ("http://", "https://")
        ):
            values["paddle_vl_server_url"] = server_url.strip()
        else:
            # 坏值不猜：宁可不填（回退成本地模型），也不要让子进程拿一个假地址去连
            values["paddle_vl_server_url"] = None
        for name in ("auto_start_local_service", "stop_local_service_after_use"):
            raw_bool = payload.get(name)
            values[name] = raw_bool if isinstance(raw_bool, bool) else True
        script = payload.get("local_service_start_script")
        values["local_service_start_script"] = (
            script.strip() if isinstance(script, str) and script.strip() else None
        )
        for name in (
            "skill_script",
            "skill_python",
            "paddle_vl_python",
            "paddle_vl_model_dir",
        ):
            raw = payload.get(name)
            values[name] = Path(raw) if isinstance(raw, str) and raw.strip() else None
        for name in (
            "cloud_token_reference",
            "vision_api_base_url",
            "vision_model",
            "vision_secret_reference",
        ):
            raw = payload.get(name)
            values[name] = raw if isinstance(raw, str) and raw.strip() else None
        vertical_model = payload.get("vertical_model")
        values["vertical_model"] = (
            vertical_model.strip()
            if isinstance(vertical_model, str) and vertical_model.strip()
            else "qwen3-vl-plus"
        )
        recorrect_engine = payload.get("recorrect_engine")
        values["recorrect_engine"] = (
            recorrect_engine.strip()
            if isinstance(recorrect_engine, str)
            and recorrect_engine.strip() in {"vertical-cloud", "local-paddleocr-vl", "cloud-api"}
            else "vertical-cloud"
        )
        auto_sort = payload.get("auto_sort_by_page")
        values["auto_sort_by_page"] = auto_sort if isinstance(auto_sort, bool) else True
        # 「竖排/古籍」的地址：本机地址允许 http，远程地址只接受 https，坏值一律丢弃
        vertical_url = payload.get("vertical_api_base_url")
        if isinstance(vertical_url, str) and vertical_url.strip():
            candidate = vertical_url.strip()
            lowered = candidate.lower()
            if lowered.startswith("https://") or (lowered.startswith("http://") and is_loopback_url(candidate)):
                values["vertical_api_base_url"] = candidate
            else:
                values["vertical_api_base_url"] = None
        else:
            values["vertical_api_base_url"] = None
        return cls(**values)  # type: ignore[arg-type]


@dataclass(frozen=True)
class ToolSettings:
    """Options for built-in optimization and archive import."""
    # Remove structurally marked watermarks (/Artifact /Subtype /Watermark)
    # from the content stream before rendering, in-process.  Detection always
    # runs fresh per file; zero hits means "unknown" and is skipped, never
    # guessed, and the imported PDF is never modified.
    remove_watermarks: bool = True
    # One password per line, for password-protected PDG archives.  Empty means
    # "no automatic password list".
    archive_passwords: Path | None = None
    # Number of parallel optimization workers for batch operations: 1 means
    # sequential (safe default), 2-4 means parallel (uses more CPU cores).
    optimization_workers: int = 1

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {}
        for name in ("archive_passwords",):
            value = getattr(self, name)
            if value:
                payload[name] = str(value)
        payload["remove_watermarks"] = self.remove_watermarks
        payload["optimization_workers"] = self.optimization_workers
        return payload

    @classmethod
    def from_dict(cls, payload: object) -> "ToolSettings":
        if not isinstance(payload, dict):
            return cls()
        values: dict[str, object] = {}
        for name in ("archive_passwords",):
            raw = payload.get(name)
            values[name] = Path(raw) if isinstance(raw, str) and raw.strip() else None
        flag = payload.get("remove_watermarks")
        values["remove_watermarks"] = flag if isinstance(flag, bool) else True
        workers = payload.get("optimization_workers")
        values["optimization_workers"] = workers if isinstance(workers, int) and 1 <= workers <= 8 else 1
        return cls(**values)  # type: ignore[arg-type]


@dataclass(frozen=True)
class EpubSettings:
    ebook_convert: Path | None = None
    body_font: Path | None = None
    hei_font: Path | None = None
    kai_font: Path | None = None
    output_directory: Path | None = None
    normalize_notes: bool = True
    to_pdf: bool = True
    add_to_queue: bool = True
    page_numbers: bool = True
    font_size_pt: float = 16.5
    line_height: int = 180
    margin_pt: int = 60
    style_preset: str = "academic-a4"
    indent_em: float = 2.0
    justify: bool = True
    split_mode: str = "auto"
    documents_per_volume: int = 60

    def to_dict(self) -> dict[str, object]:
        result: dict[str, object] = {}
        for name in ("ebook_convert", "body_font", "hei_font", "kai_font", "output_directory"):
            value = getattr(self, name)
            if value is not None:
                result[name] = str(value)
        for name in ("normalize_notes", "to_pdf", "add_to_queue", "page_numbers", "line_height", "margin_pt"):
            result[name] = getattr(self, name)
        result["font_size_pt"] = self.font_size_pt
        result.update(style_preset=self.style_preset, indent_em=self.indent_em, justify=self.justify)
        result.update(split_mode=self.split_mode, documents_per_volume=self.documents_per_volume)
        return result

    @classmethod
    def from_dict(cls, payload: object) -> "EpubSettings":
        if not isinstance(payload, dict):
            return cls()
        defaults = cls()
        values: dict[str, object] = {}
        for name in ("ebook_convert", "body_font", "hei_font", "kai_font", "output_directory"):
            raw = payload.get(name)
            values[name] = Path(raw.strip()) if isinstance(raw, str) and raw.strip() else None
        for name in ("normalize_notes", "to_pdf", "add_to_queue", "page_numbers"):
            raw = payload.get(name)
            values[name] = raw if isinstance(raw, bool) else getattr(defaults, name)
        raw_size = payload.get("font_size_pt")
        if type(raw_size) in (int, float) and 4.5 <= raw_size <= 54:
            values["font_size_pt"] = float(raw_size)
        elif "font_size_pt" not in payload and type(payload.get("font_size")) is int and 6 <= payload["font_size"] <= 72:
            values["font_size_pt"] = payload["font_size"] * 0.75
        else:
            values["font_size_pt"] = defaults.font_size_pt
        for name, low, high in (("line_height", 80, 400), ("margin_pt", 0, 200)):
            raw = payload.get(name)
            values[name] = raw if type(raw) is int and low <= raw <= high else getattr(defaults, name)
        preset = payload.get("style_preset")
        values["style_preset"] = preset if isinstance(preset, str) and preset in {"academic-a4", "compact", "large-print", "flush", "custom"} else defaults.style_preset
        indent = payload.get("indent_em")
        values["indent_em"] = indent if type(indent) in (int, float) and 0 <= indent <= 4 else defaults.indent_em
        justify = payload.get("justify")
        values["justify"] = justify if isinstance(justify, bool) else defaults.justify
        mode = payload.get("split_mode")
        values["split_mode"] = mode if mode in {"auto", "always", "never"} else defaults.split_mode
        threshold = payload.get("documents_per_volume")
        values["documents_per_volume"] = max(10, min(500, threshold)) if type(threshold) is int else defaults.documents_per_volume
        return cls(**values)


@dataclass(frozen=True)
class AppSettings:
    """Persistable application settings; ``None`` means "use the default"."""

    work_directory: Path | None = None
    ocr: OcrSettings = field(default_factory=OcrSettings)
    tools: ToolSettings = field(default_factory=ToolSettings)
    epub: EpubSettings = field(default_factory=EpubSettings)

    def resolved_work_directory(self, environ: Mapping[str, str] | None = None) -> Path:
        """Return the folder to use, applying the documented precedence."""

        environment = os.environ if environ is None else environ
        override = (environment.get(ENV_WORK_DIRECTORY) or "").strip()
        if override:
            return Path(override).expanduser()
        return self.work_directory if self.work_directory is not None else default_work_directory()


def ensure_work_directory(directory: Path) -> Path:
    """Create *directory* if needed and confirm that it accepts writes.

    Raises :class:`ValueError` with a user-facing (Chinese) message so both the
    settings dialog and the start-up path can report the same failure text.
    """

    directory = Path(directory).expanduser()
    if not str(directory).strip() or str(directory) in {".", ".."}:
        raise ValueError("工作目录不能为空")
    probe = directory / ".pdfbooktool-write-probe"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe.write_text("", encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"无法使用该工作目录：{exc}") from exc
    finally:
        try:
            probe.unlink()
        except OSError:
            pass
    return directory


class AppSettingsStore:
    """Reads and writes ``settings.json``, tolerating absent or broken files."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_settings_path()

    def load(self) -> AppSettings:
        """Return the stored settings, or defaults when nothing readable exists."""

        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return AppSettings()
        if not isinstance(payload, dict):
            return AppSettings()
        raw = payload.get("work_directory")
        work_directory = Path(raw) if isinstance(raw, str) and raw.strip() else None
        return AppSettings(
            work_directory=work_directory,
            ocr=OcrSettings.from_dict(payload.get("ocr")),
            tools=ToolSettings.from_dict(payload.get("tools")),
            epub=EpubSettings.from_dict(payload.get("epub")),
        )

    def save(self, settings: AppSettings) -> None:
        """Persist *settings* atomically so a crash cannot truncate the file."""

        isolated_path = (os.environ.get("PDFBOOKTOOL_APP_DIR") or "").strip()
        if (
            self.path == default_settings_path()
            and self.path != (Path(isolated_path) / SETTINGS_FILENAME if isolated_path else None)
            and (os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules)
        ):
            raise RuntimeError(f"测试进程不允许写用户的真实配置文件：{self.path}")

        if self.path.exists():
            timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            backup = self.path.with_name(f"{self.path.name}.bak-{timestamp}")
            shutil.copy2(self.path, backup)
            backups = sorted(
                self.path.parent.glob(f"{self.path.name}.bak-*"), key=lambda path: path.name
            )
            for old_backup in backups[:-5]:
                old_backup.unlink()

        payload: dict[str, object] = {
            "ocr": settings.ocr.to_dict(),
            "tools": settings.tools.to_dict(),
            "epub": settings.epub.to_dict(),
        }
        if settings.work_directory is not None:
            payload["work_directory"] = str(settings.work_directory)
        encoded = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f"{self.path.name}.tmp")
        temporary.write_text(f"{encoded}\n", encoding="utf-8", newline="\n")
        os.replace(temporary, self.path)
