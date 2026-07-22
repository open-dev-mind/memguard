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


# --- WP7/D1: content-hash embedding cache ------------------------------------ #

def _counting_embed(calls):
    def fn(texts, **kw):
        calls.append(list(texts))
        return [[float(len(t)), 0.0] for t in texts]
    return fn


def test_embed_passages_cached_hits_cache_on_repeat(conn):
    calls = []
    fn = _counting_embed(calls)
    first = embed.embed_passages_cached(conn, ["hello world"], cfg=_cfg("nvidia"), embed_fn=fn)
    second = embed.embed_passages_cached(conn, ["hello world"], cfg=_cfg("nvidia"), embed_fn=fn)
    assert first == second == [[11.0, 0.0]]
    assert len(calls) == 1  # second call served entirely from cache


def test_embed_passages_cached_misses_on_different_model(conn):
    calls = []
    fn = _counting_embed(calls)
    cfg_a = _cfg("nvidia")
    cfg_a["embedding"]["model"] = "model-a"
    cfg_b = _cfg("nvidia")
    cfg_b["embedding"]["model"] = "model-b"
    embed.embed_passages_cached(conn, ["hello"], cfg=cfg_a, embed_fn=fn)
    embed.embed_passages_cached(conn, ["hello"], cfg=cfg_b, embed_fn=fn)
    assert len(calls) == 2  # different model -> different cache key -> real call


def test_embed_passages_cached_only_fetches_missing_in_a_batch(conn):
    calls = []
    fn = _counting_embed(calls)
    cfg = _cfg("nvidia")
    embed.embed_passages_cached(conn, ["aaa"], cfg=cfg, embed_fn=fn)
    calls.clear()
    result = embed.embed_passages_cached(conn, ["aaa", "bbbb"], cfg=cfg, embed_fn=fn)
    assert calls == [["bbbb"]]  # "aaa" served from cache, only "bbbb" is a real call
    assert result == [[3.0, 0.0], [4.0, 0.0]]


def test_embed_passages_cached_none_conn_skips_caching(monkeypatch):
    calls = []
    fn = _counting_embed(calls)
    embed.embed_passages_cached(None, ["x"], cfg=_cfg("nvidia"), embed_fn=fn)
    embed.embed_passages_cached(None, ["x"], cfg=_cfg("nvidia"), embed_fn=fn)
    assert len(calls) == 2  # no store to cache against -> every call is real


def test_embed_passages_cached_provider_unavailable_returns_none(conn):
    result = embed.embed_passages_cached(conn, ["x"], cfg=_cfg("nvidia"),
                                         embed_fn=lambda *a, **k: None)
    assert result is None


# --- WP7/K5: reranking -------------------------------------------------------- #

def _rerank_cfg(provider="nvidia", **rerank_overrides):
    cfg = _cfg(provider)
    cfg["recall"] = {"rerank": rerank_overrides}
    return cfg


def test_rerank_request_shape_and_restores_input_order(monkeypatch):
    seen = {}

    def fake_post(url, payload, headers, timeout=30):
        seen["url"] = url
        seen["payload"] = payload
        seen["timeout"] = timeout
        # server returns pre-sorted by relevance, referencing input index
        return {"rankings": [{"index": 2, "logit": 5.0}, {"index": 0, "logit": -1.0},
                             {"index": 1, "logit": -9.0}]}

    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-x")
    monkeypatch.setattr(embed, "_http_post_json", fake_post)
    scores = embed.rerank("q", ["a", "b", "c"], cfg=_rerank_cfg(), timeout=7)
    assert scores == [-1.0, -9.0, 5.0]  # restored to REQUEST order via index
    assert seen["payload"]["query"] == {"text": "q"}
    assert seen["payload"]["passages"] == [{"text": "a"}, {"text": "b"}, {"text": "c"}]
    assert seen["payload"]["model"] == "nvidia/llama-nemotron-rerank-1b-v2"
    assert seen["url"] == ("https://ai.api.nvidia.com/v1/retrieval/"
                           "nvidia/llama-nemotron-rerank-1b-v2/reranking")
    assert seen["timeout"] == 7


def test_rerank_no_nvidia_provider_returns_none():
    assert embed.rerank("q", ["a"], cfg=_rerank_cfg("none")) is None
    assert embed.rerank("q", ["a"], cfg=_rerank_cfg("local")) is None


def test_rerank_missing_key_raises(monkeypatch):
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    with pytest.raises(embed.EmbedError):
        embed.rerank("q", ["a"], cfg=_rerank_cfg())


def test_rerank_empty_passages_short_circuits():
    assert embed.rerank("q", [], cfg=_rerank_cfg()) == []


def test_rerank_bad_response_raises(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-x")
    monkeypatch.setattr(embed, "_http_post_json", lambda *a, **k: {"weird": True})
    with pytest.raises(embed.EmbedError):
        embed.rerank("q", ["a"], cfg=_rerank_cfg())


def test_rerank_custom_model_used_in_url_and_payload(monkeypatch):
    seen = {}

    def fake_post(url, payload, headers, timeout=30):
        seen["url"] = url
        seen["payload"] = payload
        return {"rankings": [{"index": 0, "logit": 1.0}]}

    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-x")
    monkeypatch.setattr(embed, "_http_post_json", fake_post)
    embed.rerank("q", ["a"], cfg=_rerank_cfg(model="nvidia/custom-rerank-v9"))
    assert seen["payload"]["model"] == "nvidia/custom-rerank-v9"
    assert "nvidia/custom-rerank-v9" in seen["url"]
