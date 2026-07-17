"""Delegation seam: provider resolution and chat-completions shape (no network)."""

from __future__ import annotations

import json
import urllib.parse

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


_NIM = {"data": [{"id": "nvidia/big-chat"}, {"id": "meta/small-chat"},
                 {"id": "baai/embedder"}]}

_NGC_PAGE = {"resultPageTotal": 1, "results": [{"resources": [
    {"resourceId": "org/big-chat", "name": "big-chat",
     "description": "Frontier reasoning model. Second sentence.",
     "weightPopular": 100.0,
     "labels": [{"key": "general", "values": ["Reasoning", "Long Context", "MoE"],
                 "unresolvedValues": ["playgroundtype_chat", "Reasoning"]},
                {"key": "publisher", "values": ["nvidia"]}]},
    {"resourceId": "org/small-chat", "name": "small-chat",
     "description": "Small chat model", "weightPopular": 900.0,
     "labels": [{"key": "general", "values": ["chat"],
                 "unresolvedValues": ["playgroundtype_chat"]},
                {"key": "publisher", "values": ["meta"]}]},
    # not chat -> excluded
    {"resourceId": "org/embedder", "name": "embedder",
     "description": "Embedding model", "weightPopular": 5000.0,
     "labels": [{"key": "general", "values": [],
                 "unresolvedValues": ["nim_type_run_anywhere"]},
                {"key": "publisher", "values": ["baai"]}]},
    # chat but no publisher label -> excluded (id cannot be built)
    {"resourceId": "org/orphan", "name": "orphan", "description": "x",
     "weightPopular": 1.0,
     "labels": [{"key": "general", "values": [],
                 "unresolvedValues": ["playgroundtype_chat"]}]},
]}]}


def test_ngc_chat_index_filters_and_tags(monkeypatch):
    monkeypatch.setattr(llm, "_http_get_json",
                        lambda url, t, headers=None: _NGC_PAGE)
    idx = llm._ngc_chat_index(30.0)
    assert set(idx) == {"nvidia/big-chat", "meta/small-chat"}
    assert idx["nvidia/big-chat"]["note"] == "Frontier reasoning model"
    assert idx["nvidia/big-chat"]["tags"] == ["long context", "reasoning"]
    assert idx["meta/small-chat"]["tags"] == []      # "chat" not in the allowlist


def test_ngc_chat_index_paginates(monkeypatch):
    calls = []

    def fake_get(url, timeout_s, headers=None):
        calls.append(urllib.parse.unquote(url))
        page = 1 if '"page": 1' in calls[-1] else 0
        return {"resultPageTotal": 2, "results": [{"resources": [
            {"resourceId": f"org/model-{page}", "name": f"model-{page}",
             "description": f"Model {page}", "weightPopular": 100.0 - page,
             "labels": [{"key": "general", "values": [],
                         "unresolvedValues": ["playgroundtype_chat"]},
                        {"key": "publisher", "values": ["nvidia"]}]}]}]}

    monkeypatch.setattr(llm, "_http_get_json", fake_get)
    idx = llm._ngc_chat_index(30.0)
    assert len(calls) == 2
    assert '"page": 0' in calls[0] and '"page": 1' in calls[1]
    assert set(idx) == {"nvidia/model-0", "nvidia/model-1"}


def test_compact_nim_joins_sorts_and_tags():
    idx = {"nvidia/big-chat": {"note": "big", "tags": ["reasoning"], "weight": 100.0},
           "meta/small-chat": {"note": "small", "tags": [], "weight": 900.0}}
    rows = llm._compact_nim(_NIM, idx)
    # weight desc; baai/embedder dropped (not in the NGC index)
    assert [r["id"] for r in rows] == ["meta/small-chat", "nvidia/big-chat"]
    assert rows[0]["note"] == "small"
    assert rows[1]["note"] == "big (tags: reasoning)"
    assert all(r["context"] == 0 for r in rows)      # context unknown for NIM


def test_list_nim_models_no_key_returns_empty(tmp_path, monkeypatch):
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    monkeypatch.setattr(llm, "_http_get_json",
                        lambda *a, **k: pytest.fail("no fetch without a key"))
    cache = tmp_path / "nim.json"
    assert llm.list_nim_models(_cfg(), cache_path=cache) == []
    assert not cache.exists()


def test_list_nim_models_fetches_then_caches(tmp_path, monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-x")
    calls = []

    def fake_get(url, timeout_s, headers=None):
        calls.append(url)
        if url == llm.NIM_MODELS_URL:
            assert headers == {"Authorization": "Bearer nvapi-x"}
            return _NIM
        return _NGC_PAGE

    monkeypatch.setattr(llm, "_http_get_json", fake_get)
    cache = tmp_path / "nim.json"
    first = llm.list_nim_models(_cfg(), cache_path=cache)
    second = llm.list_nim_models(_cfg(), cache_path=cache)
    assert len(calls) == 2                  # NIM ids + one NGC page, then cache
    assert first == second
    assert [r["id"] for r in first] == ["meta/small-chat", "nvidia/big-chat"]


def test_list_nim_models_stale_cache_on_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-x")
    monkeypatch.setattr(llm, "_http_get_json",
                        lambda *a, **k: (_ for _ in ()).throw(llm.LLMError("down")))
    cache = tmp_path / "nim.json"
    cache.write_text(json.dumps({"fetched_at": 0, "models": [{"id": "nvidia/x"}]}),
                     encoding="utf-8")
    assert llm.list_nim_models(_cfg(), cache_path=cache) == [{"id": "nvidia/x"}]


def test_list_nim_models_no_cache_no_network_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-x")
    monkeypatch.setattr(llm, "_http_get_json",
                        lambda *a, **k: (_ for _ in ()).throw(llm.LLMError("down")))
    with pytest.raises(llm.LLMError):
        llm.list_nim_models(_cfg(), cache_path=tmp_path / "none.json")


def test_list_models_merges_and_tags_providers(monkeypatch):
    monkeypatch.setattr(llm, "list_free_models",
                        lambda cfg, refresh=False: [
                            {"id": "a:free", "context": 1, "note": "n"}])
    monkeypatch.setattr(llm, "list_nim_models",
                        lambda cfg, refresh=False: [
                            {"id": "nvidia/b", "context": 0, "note": "m"}])
    rows = llm.list_models(_cfg())
    assert [(r["id"], r["provider"]) for r in rows] == [
        ("a:free", "openrouter"), ("nvidia/b", "nvidia")]


def test_list_models_one_catalog_down_still_serves_other(monkeypatch):
    monkeypatch.setattr(llm, "list_free_models",
                        lambda cfg, refresh=False: (_ for _ in ()).throw(
                            llm.LLMError("or down")))
    monkeypatch.setattr(llm, "list_nim_models",
                        lambda cfg, refresh=False: [
                            {"id": "nvidia/b", "context": 0, "note": "m"}])
    rows = llm.list_models(_cfg())
    assert rows == [{"id": "nvidia/b", "context": 0, "note": "m",
                     "provider": "nvidia"}]


def test_list_models_both_down_raises(monkeypatch):
    monkeypatch.setattr(llm, "list_free_models",
                        lambda cfg, refresh=False: (_ for _ in ()).throw(
                            llm.LLMError("or down")))
    monkeypatch.setattr(llm, "list_nim_models",
                        lambda cfg, refresh=False: (_ for _ in ()).throw(
                            llm.LLMError("nim down")))
    with pytest.raises(llm.LLMError, match=r"openrouter.*nvidia"):
        llm.list_models(_cfg())


def _write_nim_cache():
    cache = llm.user_root() / "nim_models_cache.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"fetched_at": 0, "models": [
        {"id": "deepseek-ai/dsv4", "context": 0, "note": ""}]}), encoding="utf-8")


def test_nim_catalog_model_routes_to_nim(monkeypatch):
    """A bare id picked from the NIM catalog goes straight to NIM, not to the
    auto-resolved provider (which would be OpenRouter and 404 there)."""
    _write_nim_cache()
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-x")
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-x")
    seen = {}

    def fake_post(url, payload, headers, timeout_s):
        seen.update(url=url, payload=payload)
        return {"choices": [{"message": {"content": "ok"}}]}

    monkeypatch.setattr(llm, "_http_post_json", fake_post)
    model, _ = llm.generate_code("t", model="deepseek-ai/dsv4", cfg=_cfg())
    assert model == "deepseek-ai/dsv4"
    assert seen["url"].startswith("https://integrate.api.nvidia.com/")
    assert seen["payload"]["model"] == "deepseek-ai/dsv4"


def test_explicit_openrouter_beats_nim_catalog_routing(monkeypatch):
    _write_nim_cache()
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-x")
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-x")
    seen = {}

    def fake_post(url, payload, headers, timeout_s):
        seen.update(url=url)
        return {"choices": [{"message": {"content": "ok"}}]}

    monkeypatch.setattr(llm, "_http_post_json", fake_post)
    llm.generate_code("t", model="deepseek-ai/dsv4", cfg=_cfg("openrouter"))
    assert seen["url"].startswith("https://openrouter.ai/")
