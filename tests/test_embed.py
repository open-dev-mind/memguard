"""Embedding seam: provider resolution and NIM request shape (no network)."""

from __future__ import annotations

import pytest

from memguard import embed


def _cfg(provider="auto"):
    return {"embedding": {"provider": provider, "model": "nvidia/nv-embedqa-e5-v5",
                          "dim": 4, "local_model": "x"}}


def test_resolve_auto_without_key(monkeypatch):
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    assert embed.resolve_provider(_cfg()) == "none"


def test_resolve_auto_with_key(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-x")
    assert embed.resolve_provider(_cfg()) == "nvidia"


def test_none_provider_returns_none(monkeypatch):
    assert embed.embed_texts(["hi"], cfg=_cfg("none")) is None


def test_empty_input_short_circuits():
    assert embed.embed_texts([], cfg=_cfg("nvidia")) == []


def test_nvidia_missing_key_raises(monkeypatch):
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    with pytest.raises(embed.EmbedError):
        embed.embed_texts(["hi"], cfg=_cfg("nvidia"))


def test_nvidia_request_shape(monkeypatch):
    """The NIM 400 lesson: input_type + encoding_format must always be sent."""
    seen = {}

    def fake_post(url, payload, headers, timeout=30):
        seen["url"] = url
        seen["payload"] = payload
        seen["headers"] = headers
        seen["timeout"] = timeout
        return {"data": [{"embedding": [0.1, 0.2]}, {"embedding": [0.3, 0.4]}]}

    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-x")
    monkeypatch.setattr(embed, "_http_post_json", fake_post)
    vecs = embed.embed_texts(["a", "b"], input_type="passage", cfg=_cfg("nvidia"))
    assert vecs == [[0.1, 0.2], [0.3, 0.4]]
    assert seen["payload"]["input_type"] == "passage"
    assert seen["payload"]["encoding_format"] == "float"
    assert seen["headers"]["Authorization"] == "Bearer nvapi-x"
    assert seen["timeout"] == 30  # default stays long outside the recall path


def test_bad_response_raises(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-x")
    monkeypatch.setattr(embed, "_http_post_json", lambda *a, **k: {"weird": True})
    with pytest.raises(embed.EmbedError):
        embed.embed_texts(["a"], cfg=_cfg("nvidia"))
