"""本机 OCR 环境体检（PaddleOCR-VL 模型/解释器、NDLOCR）与模型目录回退。"""

from __future__ import annotations

import sys
from pathlib import Path

from pdf_book_tool.services.ocr import local_engines, skill_toc


def _environment(root: Path, *, python: bool, model: bool) -> tuple[Path, Path]:
    """Build a fake ``OCR`` tree: envs/…/python.exe and models/…/PaddleOCR-VL-1.6."""

    env_root = root / "envs"
    model_root = root / "models"
    interpreter = env_root / "paddleocr-vl" / "Scripts" / "python.exe"
    if python:
        interpreter.parent.mkdir(parents=True, exist_ok=True)
        interpreter.write_bytes(b"stub")
    model_dir = model_root / "PaddleOCR-VL-1.6"
    model_dir.mkdir(parents=True, exist_ok=True)
    if model:
        (model_dir / "inference.json").write_text("{}", encoding="utf-8")
    return env_root, model_root


def test_empty_model_directory_is_reported_as_unusable(tmp_path: Path) -> None:
    env_root, model_root = _environment(tmp_path, python=True, model=False)

    check = local_engines.check_local_ocr(
        environment_roots=(env_root,), model_roots=(model_root,)
    )

    assert check.paddle_vl_python is not None
    assert check.paddle_vl_model_dir is None, "空目录不能算模型"
    assert check.paddle_vl_ready is False
    assert any("没有模型文件" in issue for issue in check.issues)
    assert "不可用" in check.summary()


def test_a_real_model_directory_is_accepted(tmp_path: Path) -> None:
    env_root, model_root = _environment(tmp_path, python=True, model=True)

    check = local_engines.check_local_ocr(
        environment_roots=(env_root,), model_roots=(model_root,)
    )

    assert check.paddle_vl_model_dir == model_root / "PaddleOCR-VL-1.6"
    assert check.paddle_vl_ready is True
    assert not any("PaddleOCR-VL 模型" in issue for issue in check.issues)


def test_a_missing_interpreter_is_reported(tmp_path: Path) -> None:
    env_root, model_root = _environment(tmp_path, python=False, model=True)

    check = local_engines.check_local_ocr(
        environment_roots=(env_root,), model_roots=(model_root,)
    )

    assert check.paddle_vl_python is None
    assert check.paddle_vl_ready is False
    assert any("解释器" in issue for issue in check.issues)


def test_model_detection_ignores_leftover_folders(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    real = tmp_path / "real"
    real.mkdir()
    (real / "model.safetensors").write_bytes(b"0")

    assert local_engines._has_model_files(empty) is False
    assert local_engines._has_model_files(real) is True
    assert local_engines._has_model_files(tmp_path / "missing") is False


def test_skill_paths_use_a_configured_model_dir_only_when_it_has_a_model(
    tmp_path: Path, monkeypatch
) -> None:
    good = tmp_path / "good"
    good.mkdir()
    (good / "config.json").write_text("{}", encoding="utf-8")

    assert skill_toc.SkillPaths(paddle_vl_model_dir=good).resolved_model_dir() == good

    empty = tmp_path / "empty"
    empty.mkdir()
    detected = tmp_path / "detected"
    monkeypatch.setattr(
        local_engines,
        "check_local_ocr",
        lambda **_kwargs: local_engines.LocalOcrCheck(paddle_vl_model_dir=detected),
    )

    assert skill_toc.SkillPaths(paddle_vl_model_dir=empty).resolved_model_dir() == detected


def test_deep_check_reports_missing_packages(tmp_path: Path) -> None:
    """解释器存在但导不进 paddleocr / ndlocr_lite → 必须报出来（只看文件是看不出的）。"""

    deep = local_engines.check_local_ocr(
        configured_python=Path(sys.executable),
        configured_ndlocr_python=Path(sys.executable),
        environment_roots=(tmp_path,),
        model_roots=(tmp_path,),
        deep=True,
    )

    assert deep.paddle_vl_python == Path(sys.executable)
    assert any("缺少模块" in issue for issue in deep.issues), deep.issues
    assert deep.ndlocr_ready is False

    shallow = local_engines.check_local_ocr(
        configured_python=Path(sys.executable),
        environment_roots=(tmp_path,),
        model_roots=(tmp_path,),
    )
    assert not any("缺少模块" in issue for issue in shallow.issues), "浅检查不该跑子进程"


def test_probe_import_reports_everything_for_a_broken_interpreter(tmp_path: Path) -> None:
    missing = local_engines._probe_import(tmp_path / "nope.exe", ("a", "b"))

    assert missing == ("a", "b")


def test_the_command_line_omits_a_broken_model_dir(tmp_path: Path, monkeypatch) -> None:
    """配置指向空目录、体检也找不到时，不要把坏路径传给脚本。"""

    monkeypatch.setattr(
        local_engines,
        "check_local_ocr",
        lambda **_kwargs: local_engines.LocalOcrCheck(paddle_vl_model_dir=None),
    )
    empty = tmp_path / "empty"
    empty.mkdir()
    command = skill_toc.build_command(
        pdf=tmp_path / "book.pdf",
        toc_pages=(2,),
        first_page=3,
        dry_run_json=tmp_path / "out.json",
        paths=skill_toc.SkillPaths(paddle_vl_model_dir=empty),
    )

    assert "--paddle-vl-model-dir" not in command


def test_a_japanese_route_failure_points_at_the_ndlocr_text(monkeypatch) -> None:
    """回归：环境是好的、NDLOCR 也跑通了，就别再叠一句"本机环境检查"误导用户。"""

    monkeypatch.setattr(
        local_engines,
        "check_local_ocr",
        lambda **_kwargs: pytest.fail("这条路线不该再去检查本机环境"),
    )

    message = skill_toc._failure_message(
        2,
        "No reliable Japanese TOC entries were recognized. "
        "NDLOCR 已经识别出文本，保存在：C:\\ExampleBooks\\toc_ndlocr\\result.txt",
    )

    assert "result.txt" in message
    assert "文本模式" in message
    assert "本机 OCR 环境检查" not in message


def test_the_failure_message_explains_a_broken_local_environment(monkeypatch) -> None:
    monkeypatch.setattr(
        local_engines,
        "check_local_ocr",
        lambda **_kwargs: local_engines.LocalOcrCheck(
            issues=("PaddleOCR-VL 模型目录里没有模型文件",)
        ),
    )

    message = skill_toc._failure_message(
        1, "RuntimeError: No reliable TOC entries were recognized."
    )

    assert "本机 OCR 环境检查" in message
    assert "云端 API" in message


def _fake_ndlocr_env(tmp_path: Path) -> tuple[Path, Path]:
    """A directory layout shaped like the real Lite install."""

    env = tmp_path / "ndlocr-lite"
    script = env / "ndlkotenocr-lite-src" / "src" / "ocr.py"
    script.parent.mkdir(parents=True)
    script.write_text("# ocr", encoding="utf-8")
    python = env / ".venv" / "Scripts" / "python.exe"
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_bytes(b"MZ")
    return python, script


def test_the_lite_runtime_modules_are_the_ones_it_really_needs() -> None:
    """Regression: probing ndlocr_lite/cv2 reported a HEALTHY Lite install as broken."""

    assert local_engines.NDLOCR_LITE_MODULES == (
        "numpy",
        "onnxruntime",
        "PIL",
        "pypdfium2",
        "yaml",
    )
    assert "cv2" not in local_engines.NDLOCR_LITE_MODULES
    assert "ndlocr_lite" not in local_engines.NDLOCR_LITE_MODULES


def test_find_ndlocr_ocr_script_walks_up_from_the_interpreter(tmp_path: Path) -> None:
    python, script = _fake_ndlocr_env(tmp_path)

    assert local_engines.find_ndlocr_ocr_script(python) == script
    assert local_engines.find_ndlocr_ocr_script(tmp_path / "elsewhere" / "python.exe") is None


def test_a_healthy_lite_install_is_reported_ready(tmp_path: Path, monkeypatch) -> None:
    python, script = _fake_ndlocr_env(tmp_path)

    def probe(_python, modules, **_kwargs):
        # 真实的 Lite 环境：Lite 依赖齐全，但没有 ndlocr_lite 那套打包
        return ("ndlocr_lite",) if "ndlocr_lite" in modules else ()

    monkeypatch.setattr(local_engines, "_probe_import", probe)

    check = local_engines.check_local_ocr(
        configured_ndlocr_python=python,
        environment_roots=(tmp_path,),
        model_roots=(tmp_path,),
        deep=True,
    )

    assert check.ndlocr_ready is True
    assert check.ndlocr_script == script
    assert not any("NDLOCR" in issue for issue in check.issues), check.issues


def test_missing_lite_runtime_is_reported(tmp_path: Path, monkeypatch) -> None:
    python, _script = _fake_ndlocr_env(tmp_path)

    def probe(_python, modules, **_kwargs):
        return ("ndlocr_lite",) if "ndlocr_lite" in modules else ("onnxruntime",)

    monkeypatch.setattr(local_engines, "_probe_import", probe)

    check = local_engines.check_local_ocr(
        configured_ndlocr_python=python,
        environment_roots=(tmp_path,),
        model_roots=(tmp_path,),
        deep=True,
    )

    assert check.ndlocr_ready is False
    assert any("onnxruntime" in issue for issue in check.issues), check.issues


def test_a_packaged_install_does_not_need_the_source_tree(tmp_path: Path, monkeypatch) -> None:
    """ndlocr_lite 那套自带的安装没有 repo 源码目录，不能因此判它坏。"""

    python = tmp_path / "ndlocr-full" / "Scripts" / "python.exe"
    python.parent.mkdir(parents=True)
    python.write_bytes(b"MZ")

    def probe(_python, modules, **_kwargs):
        if "ndlocr_lite" in modules:
            return ()
        return ("numpy", "onnxruntime", "PIL", "pypdfium2", "yaml")

    monkeypatch.setattr(local_engines, "_probe_import", probe)

    check = local_engines.check_local_ocr(
        configured_ndlocr_python=python,
        environment_roots=(tmp_path,),
        model_roots=(tmp_path,),
        deep=True,
    )

    assert check.ndlocr_ready is True
    assert check.ndlocr_script is None


def test_an_interpreter_without_its_source_tree_is_reported(tmp_path: Path, monkeypatch) -> None:
    python = tmp_path / "ndlocr-lite" / ".venv" / "Scripts" / "python.exe"
    python.parent.mkdir(parents=True)
    python.write_bytes(b"MZ")

    def probe(_python, modules, **_kwargs):
        return ("ndlocr_lite",) if "ndlocr_lite" in modules else ()

    monkeypatch.setattr(local_engines, "_probe_import", probe)

    check = local_engines.check_local_ocr(
        configured_ndlocr_python=python,
        environment_roots=(tmp_path,),
        model_roots=(tmp_path,),
        deep=True,
    )

    assert check.ndlocr_ready is False
    assert any("没找到配套源码" in issue for issue in check.issues), check.issues


def test_a_broken_environment_does_not_shadow_a_working_one(
    tmp_path: Path, monkeypatch
) -> None:
    """Real bug: ndlocr-full's incomplete venv sorts before ndlocr-lite and hid it."""

    def make(name: str, *, with_source: bool) -> Path:
        env = tmp_path / name
        python = env / ".venv" / "Scripts" / "python.exe"
        python.parent.mkdir(parents=True)
        python.write_bytes(b"MZ")
        if with_source:
            script = env / "ndlkotenocr-lite-src" / "src" / "ocr.py"
            script.parent.mkdir(parents=True)
            script.write_text("# ocr", encoding="utf-8")
        return python

    broken = make("ndlocr-full", with_source=False)
    working = make("ndlocr-lite", with_source=True)

    def probe(python, modules, **_kwargs):
        if "ndlocr_lite" in modules:
            return ("ndlocr_lite",)
        if python == broken:
            return ("numpy", "onnxruntime", "PIL", "pypdfium2", "yaml")
        return ()

    monkeypatch.setattr(local_engines, "_probe_import", probe)

    check = local_engines.check_local_ocr(
        environment_roots=(tmp_path,), model_roots=(tmp_path,), deep=True
    )

    assert check.ndlocr_python == working
    assert check.ndlocr_script == tmp_path / "ndlocr-lite" / "ndlkotenocr-lite-src" / "src" / "ocr.py"
    assert check.ndlocr_ready is True
    assert not any("NDLOCR" in issue for issue in check.issues), check.issues


def test_ndlocr_discovery_accepts_macos_virtualenv_layout(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "ocr"
    python = root / "ndlocr-lite" / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("python", encoding="utf-8")
    script = root / "ndlocr-lite" / "ndlkotenocr-lite-src" / "src" / "ocr.py"
    script.parent.mkdir(parents=True)
    script.write_text("# ocr", encoding="utf-8")
    monkeypatch.setattr(local_engines, "_probe_import", lambda *_args, **_kwargs: ())

    check = local_engines.check_local_ocr(
        environment_roots=(root,), model_roots=(tmp_path,), deep=True
    )

    assert check.ndlocr_python == python
    assert check.ndlocr_script == script
    assert check.ndlocr_ready


def test_default_ndlocr_root_matches_the_host() -> None:
    roots = local_engines.default_environment_roots()
    if sys.platform == "darwin":
        assert Path.home() / ".local" / "share" / "ocr" in roots
    elif sys.platform == "win32":
        assert Path.home() / "OCR" in roots


def test_ndlocr_can_be_discovered_from_an_override_root(tmp_path: Path, monkeypatch) -> None:
    moved = tmp_path / "custom" / "ndlocr-lite"
    python = moved / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("python", encoding="utf-8")
    script = moved / "ndlkotenocr-lite-src" / "src" / "ocr.py"
    script.parent.mkdir(parents=True)
    script.write_text("# ocr", encoding="utf-8")
    monkeypatch.setenv("NDLOCR_LITE_HOME", str(moved))
    monkeypatch.setattr(local_engines, "_probe_import", lambda *_args, **_kwargs: ())

    check = local_engines.check_local_ocr(model_roots=(tmp_path,), deep=True)

    assert check.ndlocr_python == python
    assert check.ndlocr_script == script


def test_windows_ndlocr_search_has_more_than_one_common_root(monkeypatch) -> None:
    monkeypatch.setattr(local_engines.sys, "platform", "win32")

    roots = local_engines.default_environment_roots()

    assert Path.home() / "OCR" in roots
    assert Path.home() / "Documents" / "OCR" in roots
