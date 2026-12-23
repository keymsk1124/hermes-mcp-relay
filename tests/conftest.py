"""No command lookup or profile access until the isolated home is installed."""

import sys
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".hermes").mkdir()
    fake = tmp_path / "hermes"
    fake.write_text(
        f"#!{sys.executable}\n" + Path(__file__).with_name("fake_cli.py").read_text()
    )
    fake.chmod(0o700)
    return tmp_path
