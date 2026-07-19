"""Shared fixtures: isolated project root + connection, no network anywhere."""

from __future__ import annotations

from pathlib import Path

import pytest

from memguard import db
from memguard.config import DEFAULTS


@pytest.fixture(autouse=True)
def fake_home(tmp_path, monkeypatch):
    """No test may touch the real user home (the Cline merge is global).
    MEMGUARD_HOME is cleared too — it beats Path.home() in db.user_root().
    KIMI_CODE_HOME as well: the Kimi hook merge honors it, and a real value
    would point the tests at the actual Kimi config."""
    home = tmp_path / "fake-home"
    monkeypatch.setattr(Path, "home", lambda *_: home)
    monkeypatch.delenv("MEMGUARD_HOME", raising=False)
    monkeypatch.delenv("KIMI_CODE_HOME", raising=False)
    return home


@pytest.fixture()
def root(tmp_path, monkeypatch):
    """A project root with .memguard/, cwd-independent via MEMGUARD_ROOT."""
    (tmp_path / db.DIR_NAME).mkdir()
    monkeypatch.setenv("MEMGUARD_ROOT", str(tmp_path))
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    return tmp_path


@pytest.fixture()
def conn(root):
    c = db.connect(root / db.DIR_NAME / db.DB_NAME)
    yield c
    c.close()


@pytest.fixture()
def cfg():
    """Config with embeddings hard-off (tests never touch the network)."""
    c = {k: dict(v) for k, v in DEFAULTS.items()}
    c["embedding"]["provider"] = "none"
    return c
