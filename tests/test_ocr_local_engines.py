"""Tests for OCR local engine path detection."""

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from pdf_book_tool.services.ocr.local_engines import (
    default_environment_roots,
    default_model_roots,
)


def test_default_model_roots_returns_paths():
    """default_model_roots should return a tuple of Path objects."""
    roots = default_model_roots()
    assert isinstance(roots, tuple)
    assert all(isinstance(p, Path) for p in roots)


def test_default_model_roots_includes_home():
    """Model roots should include user home directory paths."""
    roots = default_model_roots()
    has_home_path = any(Path.home() in p.parents or p == Path.home() / ".cache" / "modelscope" / "hub" / "models" for p in roots)
    assert has_home_path, "Should include Path.home() based paths"


def test_default_model_roots_respects_env_variable():
    """Should respect PDFBOOKTOOL_MODEL_HOME environment variable."""
    test_path = "/custom/model/path"
    with patch.dict(os.environ, {"PDFBOOKTOOL_MODEL_HOME": test_path}):
        roots = default_model_roots()
        assert Path(test_path) in roots


def test_default_model_roots_no_hardcoded_d_drive_only():
    """Should not hardcode only D: drive paths."""
    roots = default_model_roots()
    # Should include home or cache directories
    has_portable_path = any(
        Path.home() in p.parents or ".cache" in str(p)
        for p in roots
    )
    assert has_portable_path, "Should include portable paths beyond D: drive"


def test_default_environment_roots_returns_paths():
    """default_environment_roots should return a tuple of Path objects."""
    roots = default_environment_roots()
    assert isinstance(roots, tuple)
    assert all(isinstance(p, Path) for p in roots)


def test_default_environment_roots_includes_home():
    """Environment roots should include user home directory paths."""
    roots = default_environment_roots()
    has_home_path = any(Path.home() in p.parents for p in roots)
    assert has_home_path, "Should include Path.home() based paths"


def test_default_environment_roots_respects_env_variables():
    """Should respect PDFBOOKTOOL_OCR_HOME, OCR_HOME, and NDLOCR_ROOT."""
    test_path = "/custom/ocr/path"

    for env_var in ("PDFBOOKTOOL_OCR_HOME", "OCR_HOME", "NDLOCR_ROOT"):
        with patch.dict(os.environ, {env_var: test_path}):
            roots = default_environment_roots()
            assert Path(test_path) in roots, f"{env_var} should be included"


def test_default_environment_roots_no_duplicates():
    """Should not contain duplicate paths."""
    roots = default_environment_roots()
    assert len(roots) == len(set(roots)), "Should not contain duplicates"


def test_default_environment_roots_platform_specific():
    """Should return platform-appropriate paths."""
    import sys
    roots = default_environment_roots()

    if sys.platform == "darwin":
        # macOS should include Library/Application Support
        has_macos_path = any("Library/Application Support" in str(p) for p in roots)
        assert has_macos_path, "macOS should include Library paths"
    elif sys.platform.startswith("win"):
        # Windows should check multiple drives or user Documents
        has_windows_path = any(
            "Documents" in str(p) or "OCR" in str(p)
            for p in roots
        )
        assert has_windows_path, "Windows should include Documents or OCR paths"
