r"""测试隔离：任何测试都不许写用户的真实 %LOCALAPPDATA%\PdfBookTool。"""

from __future__ import annotations

import os

import pytest

from pdf_book_tool.services import app_settings, platform_paths, secrets


@pytest.fixture(autouse=True)
def _isolated_app_data(tmp_path, monkeypatch):
    target = tmp_path / "PdfBookTool"
    target.mkdir(parents=True, exist_ok=True)
    # 名字绑定：app_settings / secrets 都是 from … import application_data_directory，
    # 所以必须逐个模块打补丁，只打 platform_paths 不生效。
    original_platform_directory = platform_paths.application_data_directory

    def isolated_platform_directory():
        # 平台路径单测会临时替换 is_windows / is_macos；让它继续验证平台默认分支。
        if (
            platform_paths.is_windows.__name__ == "<lambda>"
            or platform_paths.is_macos.__name__ == "<lambda>"
        ):
            override = os.environ.pop("PDFBOOKTOOL_APP_DIR", None)
            try:
                return original_platform_directory()
            finally:
                if override is not None:
                    os.environ["PDFBOOKTOOL_APP_DIR"] = override
        return target

    monkeypatch.setattr(platform_paths, "application_data_directory", isolated_platform_directory)
    for module in (app_settings, secrets):
        monkeypatch.setattr(module, "application_data_directory", lambda: target)
    monkeypatch.setenv("PDFBOOKTOOL_APP_DIR", str(target))
    return target
