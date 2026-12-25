"""Settings dialog: work folder, and which OCR route recognises TOC pages."""

from __future__ import annotations

from pathlib import Path
from dataclasses import replace

from PySide6.QtCore import Qt

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from pdf_book_tool.services.app_settings import (
    ENV_WORK_DIRECTORY,
    AppSettings,
    EpubSettings,
    OcrSettings,
    ToolSettings,
    ensure_work_directory,
)
from pdf_book_tool.domain.provider_settings import ProviderSettings
from pdf_book_tool.services import bundled
from pdf_book_tool.services.ocr.local_engines import check_local_ocr
from pdf_book_tool.services.ocr.local_service import (
    CANDIDATE_SERVICE_URLS,
    DEFAULT_START_SCRIPT,
    ServiceOutcome,
    ensure_local_service_running,
    find_running_local_service,
    is_ready,
)
from pdf_book_tool.services.ocr.title_repair import ping_endpoint
from pdf_book_tool.services.epub.detection import EpubFonts, detect_ebook_convert, detect_fonts
from pdf_book_tool.services.epub.styles import real_pt
from pdf_book_tool.services.ocr.skill_toc import (
    DEFAULT_PADDLE_VL_MODEL,
    DEFAULT_PADDLE_VL_PYTHON,
    DEFAULT_PYTHON,
    DEFAULT_SCRIPT,
    default_script,
    ROUTE_AUTO,
    ROUTE_CLOUD,
    ROUTE_JAPANESE,
    ROUTE_LABEL,
    ROUTE_LOCAL_VL,
    ROUTE_VERTICAL,
)

ENGINE_ORDER = (ROUTE_AUTO, ROUTE_LOCAL_VL, ROUTE_JAPANESE, ROUTE_VERTICAL, ROUTE_CLOUD, "local-text", "vision-api")
ENGINE_LABEL = {**ROUTE_LABEL, ROUTE_AUTO: "自动：本机 PaddleOCR-VL，失败再用云端 API"}
ENGINE_LABEL[ROUTE_LOCAL_VL] = "本机 PaddleOCR-VL（只用本机模型，不回落到云端）"
ENGINE_LABEL[ROUTE_JAPANESE] = "日文/竖排/多栏：优先本机 NDLOCR"
ENGINE_LABEL[ROUTE_VERTICAL] = "竖排/古籍：云端视觉 OCR + 专用提示词"
ENGINE_LABEL[ROUTE_CLOUD] = "云端 PaddleOCR API（需要 Token）"
ENGINE_LABEL["local-text"] = "只用本地文本层（最快，扫描件无效）"
ENGINE_LABEL["vision-api"] = "视觉大模型 API（OpenAI 兼容）"


from pdf_book_tool.ui.window_geometry import configure_resizable_window


class SettingsDialog(QDialog):
    """Edit every application setting in one place, validating before closing."""

    def __init__(
        self,
        current: Path,
        *,
        default: Path,
        env_override: str | None = None,
        settings: AppSettings | None = None,
        secret_store: object | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._default = Path(default)
        self._settings = settings or AppSettings()
        self._secret_store = secret_store
        self._chosen: Path | None = None
        self._saved_references: dict[str, str] = {}
        self._test_worker: object | None = None
        self._local_service_worker: object | None = None

        self.setWindowTitle("设置")
        self.setMinimumWidth(700)
        self.setSizeGripEnabled(True)
        outer = QVBoxLayout(self)

        # The form is taller than a small or scaled screen, so the groups live
        # in a scroll area; the button row stays outside it and never scrolls
        # out of reach.
        content = QWidget(self)
        layout = QVBoxLayout(content)

        layout.addWidget(self._build_work_directory_group(current, env_override))
        layout.addWidget(self._build_tools_group())
        layout.addWidget(self._build_epub_group())
        layout.addWidget(self._build_ocr_group())
        layout.addWidget(self._build_remote_group())

        hint = QLabel(
            "识别方式与路径保存在 settings.json；Token/API 密钥只以 DPAPI 加密形式保存在本机，"
            "不会写入配置文件。"
        )
        hint.setWordWrap(True)
        hint.setObjectName("settingsSecretHint")
        layout.addWidget(hint)

        layout.addStretch(1)
        scroll = QScrollArea(self)
        scroll.setObjectName("settingsScrollArea")
        scroll.setWidget(content)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        outer.addWidget(scroll, 1)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        self.buttons.accepted.connect(self._accept_if_usable)
        self.buttons.rejected.connect(self.reject)
        outer.addWidget(self.buttons)
        self._fit_to_screen()

        configure_resizable_window(self, key="settings_dialog",
                                   default_size=(self.width(), self.height()), min_size=(700, 420))

    def _fit_to_screen(self) -> None:
        """Open no larger than the screen, but keep the window freely resizable.

        The form is tall, so it opens within the screen (otherwise the button
        row lands behind the taskbar where it cannot be clicked). The user can
        drag it bigger or use the maximise button, and the groups sit in a scroll
        area so nothing is unreachable in a small window either.
        """

        screen = self.screen()
        if screen is None:
            return
        available = screen.availableGeometry()
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        self.setSizeGripEnabled(True)
        self.setMaximumSize(available.width(), available.height())
        self.setMinimumSize(min(700, available.width()), min(420, available.height()))
        # A QScrollArea reports a small size hint, so ask the form itself how
        # tall it wants to be: the whole form is shown when the screen allows.
        scroll = self.findChild(QScrollArea, "settingsScrollArea")
        widget = scroll.widget() if scroll is not None else None
        form_height = widget.sizeHint().height() if widget is not None else 0
        wanted = form_height + self.buttons.sizeHint().height() + 48
        hint = self.sizeHint()
        self.resize(
            min(max(hint.width(), 700), available.width()),
            min(max(wanted, 520), available.height()),
        )

    # ------------------------------------------------------------------ groups

    def _build_epub_group(self) -> QGroupBox:
        group = QGroupBox("EPUB 脚注整理 / A4 学术 PDF", self)
        group.setCheckable(True)
        group.setChecked(False)
        group_layout = QVBoxLayout(group)
        content = QWidget(group)
        form = QFormLayout(content)
        group_layout.addWidget(content)
        content.hide()
        group.toggled.connect(content.setVisible)
        current = self._settings.epub
        self.epub_calibre_edit = self._path_row(form, "Calibre ebook-convert", current.ebook_convert, Path("ebook-convert"), is_file=True)
        self.epub_body_edit = self._path_row(form, "正文字体", current.body_font, Path("宋体.ttf"), is_file=True)
        self.epub_hei_edit = self._path_row(form, "黑体替换字体", current.hei_font, Path("隶书.ttf"), is_file=True)
        self.epub_kai_edit = self._path_row(form, "楷体替换字体", current.kai_font, Path("魏碑.ttf"), is_file=True)
        self.epub_output_edit = self._path_row(form, "输出目录", current.output_directory, Path.home(), is_file=False)
        self.epub_detect_button = QPushButton("自动检测 Calibre 和字体")
        self.epub_detect_button.clicked.connect(self._detect_epub)
        form.addRow(self.epub_detect_button)
        self.epub_status = QLabel("")
        self.epub_status.setWordWrap(True)
        form.addRow(self.epub_status)
        self.epub_page_numbers_check = QCheckBox("添加 PDF 页码")
        self.epub_page_numbers_check.setChecked(current.page_numbers)
        form.addRow(self.epub_page_numbers_check)
        self.epub_font_size_spin = QDoubleSpinBox()
        self.epub_font_size_spin.setRange(4.5, 54.0); self.epub_font_size_spin.setSingleStep(0.75)
        self.epub_font_size_spin.setDecimals(2); self.epub_font_size_spin.setSuffix(" pt")
        self.epub_font_size_spin.setValue(current.font_size_pt)
        form.addRow("字号（pt）", self.epub_font_size_spin)
        self.epub_line_height_spin = QSpinBox()
        self.epub_line_height_spin.setRange(80, 400)
        self.epub_line_height_spin.setValue(current.line_height)
        form.addRow("行高（%）", self.epub_line_height_spin)
        self.epub_margin_spin = QSpinBox()
        self.epub_margin_spin.setRange(0, 200)
        self.epub_margin_spin.setValue(current.margin_pt)
        form.addRow("页边距（pt）", self.epub_margin_spin)
        self.epub_indent_spin = QDoubleSpinBox()
        self.epub_indent_spin.setRange(0, 4)
        self.epub_indent_spin.setSingleStep(.5)
        self.epub_indent_spin.setSuffix(" em")
        self.epub_indent_spin.setValue(current.indent_em)
        form.addRow("首行缩进", self.epub_indent_spin)
        self.epub_justify_check = QCheckBox("两端对齐")
        self.epub_justify_check.setChecked(current.justify)
        form.addRow(self.epub_justify_check)
        from pdf_book_tool.services.epub.styles import STYLE_PRESETS
        self.epub_preset_combo = QComboBox()
        for preset in STYLE_PRESETS:
            self.epub_preset_combo.addItem(preset.label, preset.key)
        self.epub_preset_combo.setCurrentIndex(max(0, self.epub_preset_combo.findData(current.style_preset)))
        form.addRow("样式预设", self.epub_preset_combo)
        return group

    def _detect_epub(self) -> None:
        calibre = detect_ebook_convert(_path_or_none(self.epub_calibre_edit))
        fonts = detect_fonts(EpubFonts(_path_or_none(self.epub_body_edit), _path_or_none(self.epub_hei_edit), _path_or_none(self.epub_kai_edit)))
        for edit, path in ((self.epub_calibre_edit, calibre), (self.epub_body_edit, fonts.body), (self.epub_hei_edit, fonts.hei), (self.epub_kai_edit, fonts.kai)):
            if not edit.text().strip() and path:
                edit.setText(str(path))
        self.epub_status.setText(f"Calibre：{'已找到' if calibre else '未找到'}；正文 {fonts.body_match}；黑体 {fonts.hei_match}；楷体 {fonts.kai_match}")


    def _build_work_directory_group(self, current: Path, env_override: str | None) -> QGroupBox:
        group = QGroupBox("工作目录（任务记录与候选 PDF 的保存位置）", self)
        layout = QVBoxLayout(group)
        row = QHBoxLayout()
        self.directory_edit = QLineEdit(str(current))
        self.directory_edit.setObjectName("workDirectoryEdit")
        self.directory_edit.setPlaceholderText(str(self._default))
        row.addWidget(self.directory_edit, 1)

        self.browse_button = QPushButton("浏览…")
        self.browse_button.setObjectName("browseWorkDirectoryButton")
        self.browse_button.clicked.connect(self._choose_directory)
        row.addWidget(self.browse_button)

        self.reset_button = QPushButton("恢复默认")
        self.reset_button.setObjectName("resetWorkDirectoryButton")
        self.reset_button.clicked.connect(lambda: self.directory_edit.setText(str(self._default)))
        row.addWidget(self.reset_button)
        layout.addLayout(row)

        hint = QLabel(
            f"默认位置：{self._default}\n"
            "更改后，已有的任务记录和候选文件会一起迁移到新目录；原 PDF 不受影响。"
        )
        hint.setWordWrap(True)
        hint.setObjectName("workDirectoryHint")
        layout.addWidget(hint)

        if env_override:
            warning = QLabel(
                f"当前由环境变量 {ENV_WORK_DIRECTORY}={env_override} 指定，"
                "保存的设置在此次启动中不会生效。"
            )
            warning.setWordWrap(True)
            warning.setObjectName("workDirectoryEnvWarning")
            layout.addWidget(warning)
        return group

    def _build_tools_group(self) -> QGroupBox:
        """Configure the built-in optimizer and archive passwords."""
        group = QGroupBox("黑白优化与压缩包", self)
        form = QFormLayout(group)
        tools = self._settings.tools
        self.remove_watermarks_check = QCheckBox(
            "优化前去除标记水印（按 /Artifact /Watermark 结构扫描）", group
        )
        self.remove_watermarks_check.setObjectName("removeWatermarksCheck")
        self.remove_watermarks_check.setChecked(tools.remove_watermarks)
        form.addRow("标记水印：", self.remove_watermarks_check)
        self.optimization_workers_spin = QSpinBox(group)
        self.optimization_workers_spin.setObjectName("optimizationWorkersSpin")
        self.optimization_workers_spin.setRange(1, 8)
        self.optimization_workers_spin.setValue(tools.optimization_workers)
        form.addRow("批量优化并行数：", self.optimization_workers_spin)
        self.archive_passwords_edit = self._path_row(
            form, "压缩包密码本：", tools.archive_passwords,
            Path("（每行一个密码；留空则不尝试密码本）"), is_file=True
        )
        return group

    def _build_ocr_group(self) -> QGroupBox:
        group = QGroupBox("目录识别（扫描件 OCR）", self)
        form = QFormLayout(group)
        ocr = self._settings.ocr

        self.engine_combo = QComboBox(group)
        self.engine_combo.setObjectName("ocrEngineCombo")
        for engine in ENGINE_ORDER:
            self.engine_combo.addItem(ENGINE_LABEL[engine], engine)
        index = self.engine_combo.findData(ocr.engine or ROUTE_AUTO)
        self.engine_combo.setCurrentIndex(index if index >= 0 else 0)
        form.addRow("默认识别方式：", self.engine_combo)

        # Empty means "use what ships with the application", so a migrated copy
        # needs no machine-specific paths in settings.json.
        self.script_edit = self._path_row(
            form, "识别脚本：", ocr.skill_script, default_script(), is_file=True
        )
        self.python_edit = self._path_row(
            form, "脚本解释器：", ocr.skill_python, bundled.interpreter(), is_file=True
        )
        self.paddle_edit = self._path_row(
            form, "PaddleOCR-VL Python：", ocr.paddle_vl_python, DEFAULT_PADDLE_VL_PYTHON, is_file=True
        )
        self.paddle_model_edit = self._path_row(
            form, "PaddleOCR-VL 模型目录：", ocr.paddle_vl_model_dir, DEFAULT_PADDLE_VL_MODEL, is_file=False
        )

        local_hint = QLabel(
            "识别脚本与解释器已经内置在本软件文件夹里（灰色提示即内置位置），"
            "留空就使用内置的，只在你想改用别处的脚本/解释器时才填。"
            "上面两个 PaddleOCR-VL 路径只在用本机 PaddleOCR-VL 时才会被调用。"
        )
        local_hint.setWordWrap(True)
        form.addRow("", local_hint)

        self.paddle_device_combo = QComboBox(group)
        self.paddle_device_combo.setObjectName("paddleDeviceCombo")
        self.paddle_device_combo.addItem("用 CPU（默认，任何环境都能用）", "cpu")
        self.paddle_device_combo.addItem("用 GPU（需要装 GPU 版 paddle 的环境）", "gpu:0")
        device_index = self.paddle_device_combo.findData(ocr.paddle_vl_device or "cpu")
        if device_index >= 0:
            self.paddle_device_combo.setCurrentIndex(device_index)
        form.addRow("本机识别用：", self.paddle_device_combo)
        self.paddle_device_hint = QLabel(group)
        self.paddle_device_hint.setObjectName("paddleDeviceHintLabel")
        self.paddle_device_hint.setWordWrap(True)
        self._last_local_ocr_check = None
        self._last_local_ocr_device = None
        self.paddle_device_combo.currentIndexChanged.connect(self._refresh_device_hint)
        form.addRow("", self.paddle_device_hint)
        self._refresh_device_hint()

        self.paddle_server_edit = QLineEdit(ocr.paddle_vl_server_url or "", group)
        self.paddle_server_edit.setObjectName("paddleServerUrlEdit")
        self.paddle_server_edit.setPlaceholderText("留空 = 用本地模型；例如 http://127.0.0.1:8118/v1")
        form.addRow("本机 vLLM 服务地址：", self.paddle_server_edit)

        service_buttons = QHBoxLayout()
        self.detect_local_service_button = QPushButton("检测本机识别服务", group)
        self.detect_local_service_button.setObjectName("detectLocalServiceButton")
        self.detect_local_service_button.clicked.connect(self._detect_local_service)
        service_buttons.addWidget(self.detect_local_service_button)
        self.start_local_service_button = QPushButton("启动服务", group)
        self.start_local_service_button.setObjectName("startLocalServiceButton")
        self.start_local_service_button.clicked.connect(self._start_local_service)
        service_buttons.addWidget(self.start_local_service_button)
        service_buttons.addStretch(1)
        service_button_container = QWidget(group)
        service_button_container.setLayout(service_buttons)
        form.addRow("", service_button_container)
        self.local_service_status = QLabel("", group)
        self.local_service_status.setObjectName("localServiceStatusLabel")
        self.local_service_status.setWordWrap(True)
        form.addRow("", self.local_service_status)

        self.auto_start_service_check = QCheckBox("识别前自动启动该服务（没运行就悄悄拉起来）", group)
        self.auto_start_service_check.setObjectName("autoStartLocalServiceCheck")
        self.auto_start_service_check.setChecked(bool(ocr.auto_start_local_service))
        form.addRow("", self.auto_start_service_check)

        self.stop_service_check = QCheckBox("识别结束后自动关闭（释放显存）", group)
        self.stop_service_check.setObjectName("stopLocalServiceCheck")
        self.stop_service_check.setChecked(bool(ocr.stop_local_service_after_use))
        form.addRow("", self.stop_service_check)

        self.service_script_edit = QLineEdit(ocr.local_service_start_script or "", group)
        self.service_script_edit.setObjectName("localServiceScriptEdit")
        self.service_script_edit.setPlaceholderText("可选：填写本机 OCR 服务的启动脚本路径")
        form.addRow("服务启动脚本（WSL 路径）：", self.service_script_edit)

        detect_row = QHBoxLayout()
        self.detect_local_button = QPushButton("检测本机 OCR 环境", group)
        self.detect_local_button.setObjectName("detectLocalOcrButton")
        self.detect_local_button.clicked.connect(self._detect_local_ocr)
        detect_row.addWidget(self.detect_local_button)
        self.local_ocr_status = QLabel("", group)
        self.local_ocr_status.setObjectName("localOcrStatusLabel")
        self.local_ocr_status.setWordWrap(True)
        detect_row.addWidget(self.local_ocr_status, 1)
        container = QWidget(group)
        container.setLayout(detect_row)
        form.addRow("", container)
        return group

    def _detect_local_service(self) -> None:
        url = self.paddle_server_edit.text().strip()
        if url and is_ready(url):
            self.local_service_status.setText(f"服务已就绪：{url}（约 3–8 秒/页）")
            return
        found = find_running_local_service()
        if found:
            self.paddle_server_edit.setText(found)
            self.local_service_status.setText(f"检测到本机识别服务，已填入：{found}（约 3–8 秒/页）")
        else:
            self.local_service_status.setText(
                "没检测到本机识别服务。留空就用本地权重（慢：GPU 约 45 秒/页，CPU 1–4 分钟/页）。"
                f"本机 vLLM 服务默认地址是 {CANDIDATE_SERVICE_URLS[0]} —— 点「启动服务」会用它拉起来。"
            )

    def _start_local_service(self) -> None:
        url = self.paddle_server_edit.text().strip()
        self._local_service_default_notice = ""
        if not url:
            url = find_running_local_service()
            if url:
                self.paddle_server_edit.setText(url)
            else:
                url = CANDIDATE_SERVICE_URLS[0]
                self.paddle_server_edit.setText(url)
                self._local_service_default_notice = f"地址栏是空的，已按默认地址启动：{url}（首次加载模型约 30–60 秒）…"
        start_script = self.service_script_edit.text().strip() or DEFAULT_START_SCRIPT
        from pdf_book_tool.ui.task_worker import WorkflowTask

        self.start_local_service_button.setEnabled(False)
        self.local_service_status.setText(
            self._local_service_default_notice or "正在启动本机识别服务（首次加载模型约 30–60 秒）…"
        )
        self._local_service_worker = WorkflowTask(
            lambda: ensure_local_service_running(url, start_script=start_script), parent=self
        )
        self._local_service_worker.completed.connect(self._local_service_started)
        self._local_service_worker.failed.connect(self._local_service_failed)
        self._local_service_worker.start()

    def _local_service_started(self, outcome: ServiceOutcome) -> None:
        self.start_local_service_button.setEnabled(True)
        if not outcome.ready:
            self.local_service_status.setText(outcome.message)
            return
        self._detect_local_service()
        self.local_service_status.setText(
            "\n".join(part for part in (
                self._local_service_default_notice, outcome.message, self.local_service_status.text()
            ) if part)
        )

    def _local_service_failed(self, message: str) -> None:
        self.start_local_service_button.setEnabled(True)
        self._detect_local_service()
        self.local_service_status.setText(message + "\n" + self.local_service_status.text())

    def _detect_local_ocr(self) -> None:
        """Check the local OCR interpreter + model weights, and fill in what works."""

        check = check_local_ocr(
            configured_python=_path_or_none(self.paddle_edit),
            configured_model_dir=_path_or_none(self.paddle_model_edit),
            configured_device=self.paddle_device_combo.currentData(),
            deep=True,
        )
        filled: list[str] = []
        selected_python = _path_or_none(self.paddle_edit)
        gpu_python = check.paddle_vl_python_in_use
        if (self.paddle_device_combo.currentData() == "gpu:0"
                and gpu_python is not None and gpu_python != check.paddle_vl_python
                and (selected_python is None or check.paddle_vl_cuda is False)):
            self.paddle_edit.setText(str(gpu_python))
            filled.append(f"已把 PaddleOCR-VL Python 换成 GPU 环境：{gpu_python}（原来那个是 CPU 版 paddle）")
        elif check.paddle_vl_python is not None and not self.paddle_edit.text().strip():
            self.paddle_edit.setText(str(check.paddle_vl_python))
            filled.append("解释器")
        if check.paddle_vl_model_dir is not None and not self.paddle_model_edit.text().strip():
            self.paddle_model_edit.setText(str(check.paddle_vl_model_dir))
            filled.append("模型目录")
        prefix = "\n".join(filled) + "\n" if filled else ""
        self.local_ocr_status.setText(prefix + check.summary())
        self._last_local_ocr_check = check
        self._last_local_ocr_device = self.paddle_device_combo.currentData()
        self._refresh_device_hint()

    def _refresh_device_hint(self) -> None:
        if self.paddle_device_combo.currentData() == "cpu":
            hint = "将用 CPU 识别（最稳，约 1–3 分钟/页）"
        else:
            check = self._last_local_ocr_check if self._last_local_ocr_device == "gpu:0" else None
            if check is None:
                hint = "选 GPU 时点「检测本机 OCR 环境」可确认能不能用"
            elif check.paddle_vl_device_in_use.lower().startswith("gpu"):
                python = check.paddle_vl_python_in_use
                hint = f"将用 GPU 识别：{python.parent.parent.name if python else '当前环境'}（速度快；显存被其它程序占满时会很慢）"
            else:
                hint = "当前选的解释器是 CPU 版 paddle，GPU 用不了——识别时会自动改用下面那个 CUDA 环境/CPU"
        self.paddle_device_hint.setText(hint)

    def _build_remote_group(self) -> QGroupBox:
        group = QGroupBox("远程识别（可选）", self)
        form = QFormLayout(group)
        ocr = self._settings.ocr

        self.cloud_token_edit = QLineEdit(group)
        self.cloud_token_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.cloud_token_edit.setObjectName("cloudTokenEdit")
        self.cloud_token_edit.setPlaceholderText(
            "已保存（留空保留）" if ocr.cloud_token_reference else "粘贴 PaddleOCR 云端 Token"
        )
        form.addRow("云端 PaddleOCR Token：", self.cloud_token_edit)

        self.vision_url_edit = QLineEdit(ocr.vision_api_base_url or "", group)
        self.vision_url_edit.setObjectName("visionUrlEdit")
        self.vision_url_edit.setPlaceholderText("https://api.example.com/v1")
        form.addRow("视觉 API 地址：", self.vision_url_edit)

        self.vision_model_edit = QLineEdit(ocr.vision_model or "", group)
        self.vision_model_edit.setObjectName("visionModelEdit")
        self.vision_model_edit.setPlaceholderText("例如 qwen-vl-max")
        form.addRow("视觉模型：", self.vision_model_edit)

        self.vision_key_edit = QLineEdit(group)
        self.vision_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.vision_key_edit.setObjectName("visionKeyEdit")
        self.vision_key_edit.setPlaceholderText(
            "已保存（留空保留）" if ocr.vision_secret_reference else "粘贴 API 密钥"
        )
        form.addRow("视觉 API 密钥：", self.vision_key_edit)

        self.vertical_model_edit = QLineEdit(ocr.vertical_model or "qwen3-vl-plus", group)
        self.vertical_model_edit.setObjectName("verticalModelEdit")
        self.vertical_model_edit.setPlaceholderText("例如 qwen3-vl-plus")
        form.addRow("竖排/古籍识别用模型：", self.vertical_model_edit)

        self.vertical_url_edit = QLineEdit(ocr.vertical_api_base_url or "", group)
        self.vertical_url_edit.setObjectName("verticalUrlEdit")
        self.vertical_url_edit.setPlaceholderText(
            "留空=沿用上面的视觉 API 地址；本机服务填 http://127.0.0.1:8118/v1"
        )
        form.addRow("竖排/古籍识别用地址：", self.vertical_url_edit)
        vertical_hint = QLabel(
            "「竖排/古籍」这条路要把目录页图像发给**能看图的多模态模型**："
            "实测 qwen3-vl-plus 可用，而纯文本模型（如 qwen-flash）读不了图，"
            "会返回凭空编造的目录。想用本机的 PaddleOCR-VL 服务（WSL 里的官方 "
            "genai_server），就在地址栏填 http://127.0.0.1:8118/v1、模型填 "
            "PaddleOCR-VL-1.6-0.9B —— 本机地址不需要密钥，图像也不出这台电脑。"
        )
        vertical_hint.setWordWrap(True)
        vertical_hint.setMinimumWidth(160)  # 中文换行标签会顶宽窗口
        form.addRow("", vertical_hint)

        self.secret_status = QLabel(group)
        self.secret_status.setObjectName("secretStatusLabel")
        self.secret_status.setWordWrap(True)
        if ocr.cloud_token_reference or ocr.vision_secret_reference:
            self.secret_status.setText("本机密钥库中已保存凭据；留空即可继续沿用。")
        form.addRow("", self.secret_status)

        test_row = QHBoxLayout()
        self.test_connection_button = QPushButton("测试连接", group)
        self.test_connection_button.setObjectName("testVisionConnectionButton")
        self.test_connection_button.clicked.connect(self._test_connection)
        test_row.addWidget(self.test_connection_button)
        self.test_connection_status = QLabel("", group)
        self.test_connection_status.setObjectName("testConnectionStatus")
        self.test_connection_status.setWordWrap(True)
        test_row.addWidget(self.test_connection_status, 1)
        container = QWidget(group)
        container.setLayout(test_row)
        form.addRow("", container)
        return group

    def _test_connection(self) -> None:
        """Ping the configured endpoint, so a failure shows up before a big run."""

        url = self.vision_url_edit.text().strip()
        model = self.vision_model_edit.text().strip()
        if not (url and model):
            self.test_connection_status.setText("请先填写视觉 API 地址与模型名。")
            return
        api_key = self.vision_key_edit.text().strip()
        if not api_key:
            reference = self._saved_references.get(
                "vision", self._settings.ocr.vision_secret_reference
            )
            if not reference or self._secret_store is None:
                self.test_connection_status.setText(
                    "还没有可用的密钥：请在「视觉 API 密钥」里粘贴一次，或先点「确定」保存后再测。"
                )
                return
            try:
                api_key = self._secret_store.load(reference)  # type: ignore[attr-defined]
            except Exception as exc:  # noqa: BLE001 - shown inline
                self.test_connection_status.setText(f"读取已保存的密钥失败：{exc}")
                return
        try:
            provider = ProviderSettings(api_base_url=url, model=model, secret_reference="probe")
        except ValueError as exc:  # e.g. a plain-http endpoint
            self.test_connection_status.setText(str(exc))
            return

        self.test_connection_button.setEnabled(False)
        self.test_connection_status.setText("正在测试…（最长约 30 秒）")
        from pdf_book_tool.ui.task_worker import WorkflowTask

        self._test_worker = WorkflowTask(
            lambda: ping_endpoint(settings=provider, api_key=api_key), parent=self
        )
        self._test_worker.completed.connect(self._connection_tested)
        self._test_worker.failed.connect(self._connection_failed)
        self._test_worker.start()

    def _connection_tested(self, message: object) -> None:
        self.test_connection_button.setEnabled(True)
        self.test_connection_status.setText(str(message))

    def _connection_failed(self, message: str) -> None:
        self.test_connection_button.setEnabled(True)
        self.test_connection_status.setText(str(message))

    def _path_row(
        self, form: QFormLayout, label: str, value: Path | None, default: Path, *, is_file: bool
    ) -> QLineEdit:
        row = QHBoxLayout()
        edit = QLineEdit(str(value) if value else "", self)
        edit.setPlaceholderText(str(default))
        row.addWidget(edit, 1)
        button = QPushButton("浏览…")
        button.clicked.connect(lambda: self._choose_path(edit, is_file=is_file))
        row.addWidget(button)
        container = QWidget(self)
        container.setLayout(row)
        form.addRow(label, container)
        return edit

    # ------------------------------------------------------------------ values

    def chosen_directory(self) -> Path:
        """Return the accepted work directory."""

        if self._chosen is None:
            raise RuntimeError("no directory was accepted")
        return self._chosen

    def ocr_settings(self) -> OcrSettings:
        """Return the OCR settings as edited, including any newly saved secrets."""

        current = self._settings.ocr
        engine = self.engine_combo.currentData() or ROUTE_AUTO
        return OcrSettings(
            engine=str(engine),
            skill_script=_path_or_none(self.script_edit),
            skill_python=_path_or_none(self.python_edit),
            paddle_vl_python=_path_or_none(self.paddle_edit),
            paddle_vl_model_dir=_path_or_none(self.paddle_model_edit),
            paddle_vl_device=str(self.paddle_device_combo.currentData() or "cpu"),
            paddle_vl_server_url=self.paddle_server_edit.text().strip() or None,
            auto_start_local_service=self.auto_start_service_check.isChecked(),
            stop_local_service_after_use=self.stop_service_check.isChecked(),
            local_service_start_script=self.service_script_edit.text().strip() or None,
            cloud_token_reference=self._saved_references.get("cloud", current.cloud_token_reference),
            vision_api_base_url=self.vision_url_edit.text().strip() or None,
            vision_model=self.vision_model_edit.text().strip() or None,
            vision_secret_reference=self._saved_references.get("vision", current.vision_secret_reference),
            vertical_model=self.vertical_model_edit.text().strip() or "qwen3-vl-plus",
            vertical_api_base_url=self.vertical_url_edit.text().strip() or None,
        )

    def tools_settings(self) -> ToolSettings:
        """Return built-in optimizer and archive options."""
        return ToolSettings(
            remove_watermarks=self.remove_watermarks_check.isChecked(),
            optimization_workers=self.optimization_workers_spin.value(),
            archive_passwords=_path_or_none(self.archive_passwords_edit),
        )

    def result_settings(self) -> AppSettings:
        """Return the whole settings object to persist."""

        return AppSettings(
            work_directory=self._chosen, ocr=self.ocr_settings(), tools=self.tools_settings(), epub=self.epub_settings()
        )

    def epub_settings(self) -> EpubSettings:
        current = self._settings.epub
        font_size = self.epub_font_size_spin.value()
        actual_font_size = real_pt(font_size)
        if abs(font_size - actual_font_size) > 1e-9:
            self.epub_font_size_spin.blockSignals(True)
            self.epub_font_size_spin.setValue(actual_font_size)
            self.epub_font_size_spin.blockSignals(False)
            font_size = actual_font_size
        return replace(current,
            ebook_convert=_path_or_none(self.epub_calibre_edit),
            body_font=_path_or_none(self.epub_body_edit),
            hei_font=_path_or_none(self.epub_hei_edit),
            kai_font=_path_or_none(self.epub_kai_edit),
            output_directory=_path_or_none(self.epub_output_edit),
            normalize_notes=current.normalize_notes,
            to_pdf=current.to_pdf,
            add_to_queue=current.add_to_queue,
            page_numbers=self.epub_page_numbers_check.isChecked(),
            font_size_pt=font_size,
            line_height=self.epub_line_height_spin.value(),
            margin_pt=self.epub_margin_spin.value(),
            indent_em=self.epub_indent_spin.value(),
            justify=self.epub_justify_check.isChecked(),
            style_preset=self.epub_preset_combo.currentData(),
        )

    # ----------------------------------------------------------------- actions

    def _choose_directory(self) -> None:
        selected = QFileDialog.getExistingDirectory(
            self, "选择工作目录", self.directory_edit.text() or str(self._default)
        )
        if selected:
            self.directory_edit.setText(selected)

    def _choose_path(self, edit: QLineEdit, *, is_file: bool) -> None:
        if is_file:
            selected, _ = QFileDialog.getOpenFileName(self, "选择文件", edit.text() or edit.placeholderText())
        else:
            selected = QFileDialog.getExistingDirectory(self, "选择目录", edit.text() or edit.placeholderText())
        if selected:
            edit.setText(selected)

    def _store_secret(self, kind: str, value: str) -> str | None:
        """Save one secret through the vault, returning its reference."""

        if not value:
            return None
        if self._secret_store is None:
            raise ValueError("此环境没有可用的密钥库，无法保存密钥")
        reference = self._secret_store.save(value)  # type: ignore[attr-defined]
        self._saved_references[kind] = reference
        return reference

    def _accept_if_usable(self) -> None:
        # Validate everything before committing anything, so a rejected dialog
        # leaves ``_chosen`` unset and stays open for correction.
        text = self.directory_edit.text().strip()
        if not text:
            self.directory_edit.setText(str(self._default))
            text = str(self._default)
        chosen: Path
        try:
            chosen = ensure_work_directory(Path(text))
        except ValueError as exc:
            QMessageBox.warning(self, "工作目录不可用", str(exc))
            return
        self._chosen = chosen

        ocr = self.ocr_settings()
        if ocr.engine == "vision-api" and not ocr.vision_api_base_url:
            QMessageBox.warning(self, "视觉 API 未配置", "请填写视觉 API 地址与模型，或改用其他识别方式。")
            return
        try:
            self._store_secret("cloud", self.cloud_token_edit.text().strip())
            self._store_secret("vision", self.vision_key_edit.text().strip())
        except Exception as exc:  # noqa: BLE001 - a vault failure must never be silent
            # Closing here would discard the key the user just typed and leave
            # them believing it had been stored, so the dialog stays open.
            QMessageBox.warning(
                self,
                "密钥未保存",
                f"密钥库写入失败，设置没有保存，窗口保持打开以便重试：\n\n{type(exc).__name__}: {exc}",
            )
            return
        self.cloud_token_edit.clear()
        self.vision_key_edit.clear()
        self.accept()


def _path_or_none(edit: QLineEdit) -> Path | None:
    text = edit.text().strip()
    return Path(text) if text else None
