"""Delegation seam: provider resolution and chat-completions shape (no network)."""

from __future__ import annotations

import json

import pytest

from memguard import llm


def _cfg(provider="auto", model="nvidia/nemotron-3-ultra-550b-a55b:free", enabled=True):
    return {"delegate": {"enabled": enabled, "provider": provider, "model": model,
                         "temperature": 0.2, "max_tokens": 8192, "timeout_s": 180}}


def _no_keys(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)


def test_resolve_auto_without_keys(monkeypatch):
    _no_keys(monkeypatch)
    assert llm.resolve_provider(_cfg()) == "none"


def test_resolve_auto_prefers_openrouter(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-x")
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-x")
    assert llm.resolve_provider(_cfg()) == "openrouter"


def test_resolve_auto_falls_back_to_nvidia(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-x")
    assert llm.resolve_provider(_cfg()) == "nvidia"


def test_disabled_wins_over_keys(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-x")
    assert llm.resolve_provider(_cfg(enabled=False)) == "none"


def test_unconfigured_raises(monkeypatch):
    _no_keys(monkeypatch)
    with pytest.raises(llm.LLMError, match="not configured"):
        llm.generate_code("write foo()", cfg=_cfg())


def test_explicit_provider_missing_key_raises(monkeypatch):
    _no_keys(monkeypatch)
    with pytest.raises(llm.LLMError, match="OPENROUTER_API_KEY"):
        llm.generate_code("write foo()", cfg=_cfg("openrouter"))


def test_unknown_provider_raises(monkeypatch):
    with pytest.raises(llm.LLMError, match="unknown"):
        llm.generate_code("write foo()", cfg=_cfg("banana"))


def test_openrouter_request_shape(monkeypatch):
    seen = {}

    def fake_post(url, payload, headers, timeout_s):
        seen.update(url=url, payload=payload, headers=headers, timeout_s=timeout_s)
        return {"choices": [{"message": {"content": "def foo(): ..."}}]}

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-x")
    monkeypatch.setattr(llm, "_http_post_json", fake_post)
    model, text = llm.generate_code("write foo()", context="existing code",
                                    cfg=_cfg("openrouter"))
    assert model == "nvidia/nemotron-3-ultra-550b-a55b:free"
    assert text == "def foo(): ..."
    assert seen["url"].startswith("https://openrouter.ai/")
    assert seen["headers"]["Authorization"] == "Bearer sk-or-x"
    assert seen["payload"]["model"] == "nvidia/nemotron-3-ultra-550b-a55b:free"
    assert seen["payload"]["messages"][0]["role"] == "system"
    assert "existing code" in seen["payload"]["messages"][1]["content"]


def test_nvidia_strips_free_suffix(monkeypatch):
    """':free' is OpenRouter routing syntax — NIM gets the bare model id."""
    seen = {}

    def fake_post(url, payload, headers, timeout_s):
        seen.update(url=url, payload=payload)
        return {"choices": [{"message": {"content": "ok"}}]}

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-x")
    monkeypatch.setattr(llm, "_http_post_json", fake_post)
    model, _ = llm.generate_code("write foo()", cfg=_cfg("nvidia"))
    assert model == "nvidia/nemotron-3-ultra-550b-a55b"
    assert seen["payload"]["model"] == "nvidia/nemotron-3-ultra-550b-a55b"
    assert seen["url"].startswith("https://integrate.api.nvidia.com/")


def test_free_model_routes_to_openrouter_despite_nvidia_provider(monkeypatch):
    """A catalog (':free') model goes to OpenRouter even when the configured
    provider is nvidia — the catalog is OpenRouter-only."""
    seen = {}

    def fake_post(url, payload, headers, timeout_s):
        seen.update(url=url, payload=payload)
        return {"choices": [{"message": {"content": "ok"}}]}

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-x")
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-x")
    monkeypatch.setattr(llm, "_http_post_json", fake_post)
    model, _ = llm.generate_code("write foo()", cfg=_cfg("nvidia"))
    assert seen["url"].startswith("https://openrouter.ai/")
    assert model == "nvidia/nemotron-3-ultra-550b-a55b:free"


def test_free_model_falls_back_to_nim(monkeypatch):
    """OpenRouter failure (e.g. free-tier 429) falls back to NIM for nvidia/*."""
    calls = []

    def fake_post(url, payload, headers, timeout_s):
        calls.append((url, payload["model"]))
        if url.startswith("https://openrouter.ai/"):
            raise llm.LLMError("HTTP 429: rate-limited")
        return {"choices": [{"message": {"content": "ok"}}]}

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-x")
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-x")
    monkeypatch.setattr(llm, "_http_post_json", fake_post)
    model, text = llm.generate_code("write foo()", cfg=_cfg())
    assert text == "ok"
    assert model == "nvidia/nemotron-3-ultra-550b-a55b"
    assert calls == [
        ("https://openrouter.ai/api/v1/chat/completions",
         "nvidia/nemotron-3-ultra-550b-a55b:free"),
        ("https://integrate.api.nvidia.com/v1/chat/completions",
         "nvidia/nemotron-3-ultra-550b-a55b"),
    ]


def test_free_model_without_openrouter_key_is_a_clear_error(monkeypatch):
    """No NIM fallback for models NIM does not host — clear error instead of 404."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-x")
    with pytest.raises(llm.LLMError, match="OpenRouter-only"):
        llm.generate_code("write foo()", model="qwen/qwen3-coder:free", cfg=_cfg())


def test_all_attempts_fail_lists_every_error(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-x")
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-x")
    monkeypatch.setattr(llm, "_http_post_json",
                        lambda *a, **k: (_ for _ in ()).throw(llm.LLMError("HTTP 500")))
    with pytest.raises(llm.LLMError,
                       match=r"openrouter / .*HTTP 500; nvidia / .*HTTP 500"):
        llm.generate_code("write foo()", cfg=_cfg())


def test_model_override_beats_config(monkeypatch):
    seen = {}

    def fake_post(url, payload, headers, timeout_s):
        seen["payload"] = payload
        return {"choices": [{"message": {"content": "ok"}}]}

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-x")
    monkeypatch.setattr(llm, "_http_post_json", fake_post)
    model, _ = llm.generate_code("write foo()", model="poolside/laguna-m.1:free",
                                 cfg=_cfg("openrouter"))
    assert model == "poolside/laguna-m.1:free"
    assert seen["payload"]["model"] == "poolside/laguna-m.1:free"


_CATALOG = {"data": [
    {"id": "poolside/laguna-m.1:free", "context_length": 262144,
     "description": ("Laguna M.1 is the flagship coding agent model from "
                     "[Poolside](https://poolside.ai/). Second sentence here.")},
    {"id": "openai/gpt-4o", "context_length": 128000, "description": "Paid model."},
    {"id": "tencent/hy3:free", "context_length": 262144, "description": None},
]}


def test_compact_free_filters_and_trims():
    models = llm._compact_free(_CATALOG)
    assert [m["id"] for m in models] == ["poolside/laguna-m.1:free", "tencent/hy3:free"]
    note = models[0]["note"]
    assert "Poolside" in note and "](" not in note      # md link stripped
    assert "Second sentence" not in note                # first sentence only
    assert models[1]["note"] == ""


def test_list_free_models_fetches_then_caches(tmp_path, monkeypatch):
    calls = []

    def fake_get(url, timeout_s):
        calls.append(url)
        return _CATALOG

    monkeypatch.setattr(llm, "_http_get_json", fake_get)
    cache = tmp_path / "models_cache.json"
    first = llm.list_free_models(_cfg(), cache_path=cache)
    second = llm.list_free_models(_cfg(), cache_path=cache)
    assert len(calls) == 1                              # second call served from cache
    assert first == second
    assert len(first) == 2


def test_list_free_models_refresh_bypasses_cache(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(llm, "_http_get_json",
                        lambda url, t: calls.append(url) or _CATALOG)
    cache = tmp_path / "models_cache.json"
    llm.list_free_models(_cfg(), cache_path=cache)
    llm.list_free_models(_cfg(), cache_path=cache, refresh=True)
    assert len(calls) == 2


def test_list_free_models_stale_cache_on_network_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "_http_get_json",
                        lambda url, t: (_ for _ in ()).throw(llm.LLMError("down")))
    cache = tmp_path / "models_cache.json"
    cache.write_text(json.dumps({"fetched_at": 0, "models": [{"id": "x:free"}]}),
                     encoding="utf-8")
    # fetched_at 0 = expired -> fetch fails -> stale cache is served (fail-open)
    assert llm.list_free_models(_cfg(), cache_path=cache) == [{"id": "x:free"}]


def test_list_free_models_no_cache_no_network_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "_http_get_json",
                        lambda url, t: (_ for _ in ()).throw(llm.LLMError("down")))
    with pytest.raises(llm.LLMError):
        llm.list_free_models(_cfg(), cache_path=tmp_path / "none.json")


def test_http_error_names_provider_and_model(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-x")
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    monkeypatch.setattr(llm, "_http_post_json",
                        lambda *a, **k: (_ for _ in ()).throw(llm.LLMError("HTTP 429")))
    with pytest.raises(llm.LLMError,
                       match=r"openrouter / qwen/qwen3-coder:free: HTTP 429"):
        llm.generate_code("write foo()", model="qwen/qwen3-coder:free", cfg=_cfg())


def test_bad_response_raises(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-x")
    monkeypatch.setattr(llm, "_http_post_json", lambda *a, **k: {"weird": True})
    with pytest.raises(llm.LLMError, match="unexpected"):
        llm.generate_code("write foo()", cfg=_cfg("openrouter"))


def test_empty_completion_raises(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-x")
    monkeypatch.setattr(
        llm, "_http_post_json",
        lambda *a, **k: {"choices": [{"message": {"content": "  "}}]})
    with pytest.raises(llm.LLMError, match="empty"):
        llm.generate_code("write foo()", cfg=_cfg("openrouter"))
