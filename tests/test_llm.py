"""Consultation seam: panel parsing, fan-out, quirks; model catalog (no network)."""

from __future__ import annotations

import json
import urllib.parse

import pytest

from memguard import llm


def _cfg(panel=None, enabled=True, **over):
    c = {"enabled": enabled,
         "panel": panel if panel is not None else ["nvidia/deepseek-ai/dsv4"],
         "system": None, "temperature": 0.4, "max_tokens": 4000,
         "timeout_s": 480, "models_ttl_h": 24}
    c.update(over)
    return {"consult": c}


def _ok_post(url, payload, headers, timeout_s):
    return {"choices": [{"message": {"content": f"answer from {payload['model']}"}}]}


# --- panel entry parsing ---------------------------------------------------- #

def test_parse_panel_entry_splits_on_first_slash():
    assert llm.parse_panel_entry("nvidia/deepseek-ai/deepseek-v4-flash") == \
        ("nvidia", "deepseek-ai/deepseek-v4-flash")
    assert llm.parse_panel_entry("moonshot/kimi-k3") == ("moonshot", "kimi-k3")
    assert llm.parse_panel_entry("gemini/gemini-3.5-flash") == \
        ("gemini", "gemini-3.5-flash")


@pytest.mark.parametrize("entry", ["kimi-k3", "banana/model", "nvidia/", "openrouter"])
def test_parse_panel_entry_rejects_malformed(entry):
    with pytest.raises(llm.LLMError, match="invalid panel entry"):
        llm.parse_panel_entry(entry)


# --- consult ---------------------------------------------------------------- #

def test_consult_disabled_raises(tmp_path):
    with pytest.raises(llm.LLMError, match="disabled"):
        llm.consult("q", cfg=_cfg(enabled=False), out_dir=tmp_path / "out")


def test_consult_empty_panel_raises(tmp_path):
    with pytest.raises(llm.LLMError, match="no panel configured"):
        llm.consult("q", cfg=_cfg(panel=[]), out_dir=tmp_path / "out")


def test_consult_malformed_entry_fails_fast(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "_http_post_json",
                        lambda *a, **k: pytest.fail("must not call out"))
    out = tmp_path / "out"
    with pytest.raises(llm.LLMError, match="invalid panel entry"):
        llm.consult("q", cfg=_cfg(panel=["nvidia/ok-model", "nonsense"]), out_dir=out)
    assert not out.exists() or not list(out.iterdir())


def test_consult_fans_out_and_writes_files(tmp_path, monkeypatch):
    seen = []

    def fake_post(url, payload, headers, timeout_s):
        seen.append((url, payload, headers, timeout_s))
        return _ok_post(url, payload, headers, timeout_s)

    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-x")
    monkeypatch.setenv("KIMI_API_KEY", "sk-kimi-x")
    monkeypatch.setattr(llm, "_http_post_json", fake_post)
    out = tmp_path / "out"
    results = llm.consult("big question", context="the diff",
                          cfg=_cfg(panel=["nvidia/deepseek-ai/dsv4",
                                          "moonshot/kimi-k2.7-code"]),
                          out_dir=out)
    assert [r["status"] for r in results] == ["ok", "ok"]
    for r in results:
        text = (out / f"{llm._slug(r['entry'])}.md").read_text(encoding="utf-8")
        assert text.startswith(f"# {r['entry']}\n") and "answer from" in text
        assert r["path"].endswith(".md")
    urls = sorted(u for u, *_ in seen)
    assert urls[0].startswith("https://api.moonshot.ai/")
    assert urls[1].startswith("https://integrate.api.nvidia.com/")
    for _u, payload, headers, timeout_s in seen:
        assert payload["messages"][0]["role"] == "system"
        assert "big question" in payload["messages"][1]["content"]
        assert "the diff" in payload["messages"][1]["content"]
        assert timeout_s == 480.0
    auth = {h["Authorization"] for _u, _p, h, _t in seen}
    assert auth == {"Bearer nvapi-x", "Bearer sk-kimi-x"}


def test_consult_moonshot_quirk_forces_temperature_1(tmp_path, monkeypatch):
    """Verified live: Moonshot rejects any temperature but 1 platform-wide
    (kimi-k3 AND kimi-k2.7-code) — the quirk is per provider, not per model."""
    seen = {}

    def fake_post(url, payload, headers, timeout_s):
        seen[payload["model"]] = payload["temperature"]
        return _ok_post(url, payload, headers, timeout_s)

    monkeypatch.setenv("KIMI_API_KEY", "sk-kimi-x")
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-x")
    monkeypatch.setattr(llm, "_http_post_json", fake_post)
    llm.consult("q", cfg=_cfg(panel=["moonshot/kimi-k3", "moonshot/kimi-k2.7-code",
                                     "nvidia/other"]),
                out_dir=tmp_path / "out")
    assert seen["kimi-k3"] == 1          # quirk wins over the configured 0.4
    assert seen["kimi-k2.7-code"] == 1
    assert seen["other"] == 0.4


def test_consult_one_failure_never_voids_other_answers(tmp_path, monkeypatch):
    def fake_post(url, payload, headers, timeout_s):
        if payload["model"] == "bad":
            raise llm.LLMError("HTTP 429: rate-limited")
        return _ok_post(url, payload, headers, timeout_s)

    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-x")
    monkeypatch.setattr(llm, "_http_post_json", fake_post)
    results = llm.consult("q", cfg=_cfg(panel=["nvidia/bad", "nvidia/good"]),
                          out_dir=tmp_path / "out")
    by = {r["entry"]: r for r in results}
    assert by["nvidia/bad"]["status"] == "error"
    assert "429" in by["nvidia/bad"]["detail"]
    assert by["nvidia/good"]["status"] == "ok"
    assert (tmp_path / "out" / "nvidia_good.md").exists()


def test_consult_missing_key_is_an_error_row(tmp_path, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(llm, "_http_post_json",
                        lambda *a, **k: pytest.fail("no key -> no call"))
    results = llm.consult("q", cfg=_cfg(panel=["gemini/gemini-3.5-flash"]),
                          out_dir=tmp_path / "out")
    assert results[0]["status"] == "error"
    assert "GEMINI_API_KEY" in results[0]["detail"]


def test_consult_custom_system_prompt(tmp_path, monkeypatch):
    seen = {}

    def fake_post(url, payload, headers, timeout_s):
        seen["system"] = payload["messages"][0]["content"]
        return _ok_post(url, payload, headers, timeout_s)

    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-x")
    monkeypatch.setattr(llm, "_http_post_json", fake_post)
    llm.consult("q", cfg=_cfg(system="be brief"), out_dir=tmp_path / "out")
    assert seen["system"] == "be brief"


@pytest.mark.parametrize("response", [{"weird": True},
                                      {"choices": [{"message": {"content": "  "}}]}])
def test_consult_bad_or_empty_response_is_an_error_row(tmp_path, monkeypatch, response):
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-x")
    monkeypatch.setattr(llm, "_http_post_json", lambda *a, **k: response)
    results = llm.consult("q", cfg=_cfg(), out_dir=tmp_path / "out")
    assert results[0]["status"] == "error"


# --- OpenRouter free catalog ------------------------------------------------ #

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


# --- NVIDIA NIM catalog ----------------------------------------------------- #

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


def test_local_provider_caches_model_and_returns_completion(tmp_path, monkeypatch):
    loads = []

    class _FakeLlama:
        def create_chat_completion(self, messages, temperature, max_tokens):
            return {"choices": [{"message": {"content": '{"applies": 2}'}}]}

    def fake_load(spec):
        loads.append(spec)
        return _FakeLlama()

    monkeypatch.setattr(llm, "_LOCAL_CACHE", {})
    monkeypatch.setattr(llm, "_load_local_model", fake_load)
    assert llm.parse_panel_entry("local/basal-omni-mini.gguf") == ("local", "basal-omni-mini.gguf")
    out1 = llm._consult_one("local", "basal-omni-mini.gguf", "q1", {})
    out2 = llm._consult_one("local", "basal-omni-mini.gguf", "q2", {})
    assert out1 == '{"applies": 2}' and out2 == '{"applies": 2}'
    assert loads == ["basal-omni-mini.gguf"]  # loaded once, reused across calls


def test_local_spec_resolves_environment_variables(monkeypatch):
    monkeypatch.setenv("MEMGUARD_LOCAL_GGUF", "/models/judge.gguf")
    assert llm._resolve_local_spec("MEMGUARD_LOCAL_GGUF") == "/models/judge.gguf"
    assert llm._resolve_local_spec("$MEMGUARD_LOCAL_GGUF") == "/models/judge.gguf"
    assert llm._resolve_local_spec("${MEMGUARD_LOCAL_GGUF}") == "/models/judge.gguf"
    monkeypatch.delenv("MEMGUARD_LOCAL_GGUF")
    assert llm._resolve_local_spec("judge.gguf") == "judge.gguf"


def test_local_n_ctx_comes_from_environment_with_a_safe_fallback(monkeypatch):
    monkeypatch.delenv("MEMGUARD_LOCAL_N_CTX", raising=False)
    assert llm._local_n_ctx() == 4096
    monkeypatch.setenv("MEMGUARD_LOCAL_N_CTX", "8192")
    assert llm._local_n_ctx() == 8192
    for bad in ("lots", "0", "-5"):
        monkeypatch.setenv("MEMGUARD_LOCAL_N_CTX", bad)
        assert llm._local_n_ctx() == 4096


def test_missing_windows_path_is_not_mistaken_for_a_hub_repo(tmp_path):
    # the drive colon used to route this to Llama.from_pretrained(repo_id="C")
    with pytest.raises(llm.LLMError, match="not found"):
        llm._load_local_model(r"C:\no\such\model.gguf")
    with pytest.raises(llm.LLMError, match="not found"):
        llm._load_local_model(str(tmp_path / "missing.gguf"))
    assert llm._HF_SPEC_RE.match("owner/repo:*Q4_K_M.gguf").groups() == (
        "owner/repo", "*Q4_K_M.gguf")
