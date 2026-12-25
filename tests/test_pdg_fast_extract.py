import subprocess

from pdf_book_tool.services.pdg import archive
from tests.pdg_fixtures import zipcrypto_zip


def test_python_fallback(monkeypatch, tmp_path):
    source = zipcrypto_zip(tmp_path / "a.zip", {"a.pdg": b"payload"}, b"pw")
    passwords = tmp_path / "passwords"
    passwords.write_text("pw\n", encoding="utf-8")
    monkeypatch.setattr(archive, "external_unzipper", lambda: None)
    result = archive.read_entries(source, password_file=passwords)
    assert result.files["a.pdg"] == b"payload"


def test_external_fast_extract_and_cleanup(monkeypatch, tmp_path):
    source = zipcrypto_zip(tmp_path / "a.zip", {"a.pdg": b"payload"}, b"pw")
    passwords = tmp_path / "passwords"
    passwords.write_text("pw\n", encoding="utf-8")
    monkeypatch.setattr(archive, "external_unzipper", lambda: "bsdtar")
    monkeypatch.setattr(archive, "_pdf_extractor_path", lambda _name: "tar.exe")
    seen = []
    def runner(command, **kwargs):
        root = command[command.index("-C") + 1]
        from pathlib import Path
        Path(root, "a.pdg").write_bytes(b"payload")
        seen.append(Path(root))
        return subprocess.CompletedProcess(command, 0)
    monkeypatch.setattr(archive.subprocess, "run", runner)
    result = archive.read_entries(source, password_file=passwords, temp_directory=tmp_path)
    assert result.files["a.pdg"] == b"payload"
    assert seen and not seen[0].exists()


def test_external_bad_size_falls_back(monkeypatch, tmp_path):
    source = zipcrypto_zip(tmp_path / "a.zip", {"a.pdg": b"payload"}, b"pw")
    passwords = tmp_path / "passwords"
    passwords.write_text("pw\n", encoding="utf-8")
    monkeypatch.setattr(archive, "external_unzipper", lambda: "bsdtar")
    monkeypatch.setattr(archive, "_pdf_extractor_path", lambda _name: "tar.exe")
    def runner(command, **kwargs):
        from pathlib import Path
        Path(command[command.index("-C") + 1], "a.pdg").write_bytes(b"bad")
        return subprocess.CompletedProcess(command, 0)
    monkeypatch.setattr(archive.subprocess, "run", runner)
    assert archive.read_entries(source, password_file=passwords).files["a.pdg"] == b"payload"


def test_no_implicit_password_files():
    assert archive.default_password_files() == ()
