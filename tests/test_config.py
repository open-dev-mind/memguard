"""Config + .env loader: quoting, comments, YAML fallback with a warning."""

from __future__ import annotations

import os

from memguard import config
from memguard.config import DEFAULTS


def _load_env(tmp_path, monkeypatch, text, preset=None):
    monkeypatch.setattr(os, "environ", dict(preset or {}))
    (tmp_path / ".env").write_text(text, encoding="utf-8")
    assert config.load_dotenv(tmp_path) == tmp_path / ".env"
    return os.environ


def test_dotenv_strips_double_quotes(tmp_path, monkeypatch):
    env = _load_env(tmp_path, monkeypatch, 'NVIDIA_API_KEY="nvapi-abc"\n')
    assert env["NVIDIA_API_KEY"] == "nvapi-abc"


def test_dotenv_strips_single_quotes(tmp_path, monkeypatch):
    env = _load_env(tmp_path, monkeypatch, "TOKEN='s3cret'\n")
    assert env["TOKEN"] == "s3cret"


def test_dotenv_quoted_value_keeps_hash(tmp_path, monkeypatch):
    env = _load_env(tmp_path, monkeypatch, 'TOKEN="ab#cd"\n')
    assert env["TOKEN"] == "ab#cd"


def test_dotenv_unquoted_inline_comment_stripped(tmp_path, monkeypatch):
    env = _load_env(tmp_path, monkeypatch, "TOKEN=abc  # prod key\n")
    assert env["TOKEN"] == "abc"


def test_dotenv_never_overrides_real_env(tmp_path, monkeypatch):
    env = _load_env(tmp_path, monkeypatch, "TOKEN=from-file\n",
                    preset={"TOKEN": "from-env"})
    assert env["TOKEN"] == "from-env"


def test_invalid_yaml_warns_and_falls_back(root, capsys):
    (root / ".memguard" / "config.yaml").write_text(
        "embedding:\n  model:   model: oops\n", encoding="utf-8")
    cfg = config.load_config(root)
    assert cfg["embedding"]["model"] == DEFAULTS["embedding"]["model"]
    err = capsys.readouterr().err
    assert "config.yaml" in err and "defaults" in err


def test_non_mapping_yaml_warns_and_falls_back(root, capsys):
    (root / ".memguard" / "config.yaml").write_text("- just\n- a list\n",
                                                    encoding="utf-8")
    cfg = config.load_config(root)
    assert cfg == config._deep_merge(DEFAULTS, {})
    assert "not a mapping" in capsys.readouterr().err


def test_valid_yaml_stays_silent(root, capsys):
    (root / ".memguard" / "config.yaml").write_text(
        "embedding:\n  model: nvidia/llama-nemotron-embed-1b-v2\n", encoding="utf-8")
    cfg = config.load_config(root)
    assert cfg["embedding"]["model"] == "nvidia/llama-nemotron-embed-1b-v2"
    assert capsys.readouterr().err == ""
