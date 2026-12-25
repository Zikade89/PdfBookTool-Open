"""子脚本失败时软件该"报错"，不是弹"未处理异常"崩溃框（0.1.26）。

冻结的窗口版程序在 run-script 模式下跑内置脚本；脚本抛异常如果没人接住，
PyInstaller 会弹 "Failed to execute script 'app' due to unhandled exception"，
用户看到的是"程序坏了"。现在统一接住：打印原因（进日志）+ 返回 2，
由父进程用自己的对话框把日志尾部读出来给用户看。
"""

from __future__ import annotations

from pathlib import Path

from pdf_book_tool import app as app_module


def test_a_failing_helper_script_reports_instead_of_crashing(
    tmp_path: Path, capsys
) -> None:
    script = tmp_path / "boom.py"
    script.write_text("raise RuntimeError('切不出条目')\n", encoding="utf-8")

    code = app_module._run_helper_script(script, [])

    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert code == 2, "必须是普通失败退出码，不是未处理异常"
    assert "切不出条目" in output
    assert "Traceback" in output, "细节留在日志里，弹窗由父进程负责"


def test_a_clean_helper_script_still_returns_zero(tmp_path: Path) -> None:
    script = tmp_path / "ok.py"
    script.write_text("print('done')\n", encoding="utf-8")

    assert app_module._run_helper_script(script, []) == 0


def test_a_helper_script_that_exits_with_a_code_keeps_it(tmp_path: Path) -> None:
    script = tmp_path / "code.py"
    script.write_text("import sys\nsys.exit(3)\n", encoding="utf-8")

    assert app_module._run_helper_script(script, []) == 3


def test_a_helper_script_survives_a_console_that_cannot_encode_the_text(
    tmp_path: Path,
) -> None:
    """回归：控制台是 GBK 时，脚本 print 中文/替换字符不能再崩。"""

    import io

    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding="gbk", errors="strict")
    app_module._harden_streams((stream,))

    stream.write("正常中文\ufffd\n")  # 这个字符在 GBK 里编不出来
    stream.flush()
    assert b"?" in buffer.getvalue(), "编不出的字符该降级成 ?，而不是抛 UnicodeEncodeError"


def test_hardening_ignores_streams_without_reconfigure() -> None:
    class Plain:
        pass

    app_module._harden_streams((Plain(), None))  # 不该抛异常


def test_a_missing_helper_script_is_reported(tmp_path: Path) -> None:
    assert app_module._run_helper_script(tmp_path / "nope.py", []) == 2
