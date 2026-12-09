"""Panel consultation: fan one question out to N models, no SDK.

The division of labor it enables: the main agent (the expensive model) frames
the question and synthesizes the answers; this module only gathers independent
opinions from a human-configured panel (`consult.panel` in config.yaml — paid
models are a decision made in a file, never by the agent). Every provider
speaks the same OpenAI-compatible chat-completions dialect over one HTTP seam.

Best-effort like embed.py: callers treat LLMError as "answer without the
panel" — consultation degrades to normal work, it never blocks it.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

from memguard.db import user_root

# provider -> (chat completions endpoint, API-key env var). Panel entries name
# the provider explicitly ("provider/model-id"), so there is no auto-pick.
PROVIDERS: dict[str, tuple[str, str]] = {
    "openrouter": ("https://openrouter.ai/api/v1/chat/completions", "OPENROUTER_API_KEY"),
    "nvidia": ("https://integrate.api.nvidia.com/v1/chat/completions", "NVIDIA_API_KEY"),
    "moonshot": ("https://api.moonshot.ai/v1/chat/completions", "KIMI_API_KEY"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
               "GEMINI_API_KEY"),
}

# Public (keyless) model catalog; the free-model list is the same for every
# project, so its cache lives in the user store (~/.memguard), not per-project.
MODELS_URL = "https://openrouter.ai/api/v1/models"

# NIM catalog: /v1/models (keyed) is the source of truth for callable ids but
# carries no descriptions; those come from NGC search (keyless, undocumented —
# the backend of build.nvidia.com), joined as "publisher/name".
NIM_MODELS_URL = "https://integrate.api.nvidia.com/v1/models"
NGC_SEARCH_URL = "https://api.ngc.nvidia.com/v2/search/catalog/resources/ENDPOINT"

_CONSULT_SYSTEM = (
    "You are one voice in a multi-model consultation. Answer directly, "
    "concretely and technically; ground every claim in the given material, "
    "state uncertainty plainly, no filler and no flattery."
)

# API quirks applied on top of the configured request parameters — provider
# level first, then model level (verified live: Moonshot rejects any
# temperature but 1 across its models, not just kimi-k3).
_PROVIDER_QUIRKS: dict[str, dict] = {
    "moonshot": {"temperature": 1},
}
_QUIRKS: dict[str, dict] = {}


class LLMError(Exception):
    """Completion failed (missing key, HTTP error, bad response)."""


def _http_post_json(url: str, payload: dict, headers: dict, timeout_s: float) -> dict:
    # seam for tests
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:  # pragma: no cover - exercised online
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise LLMError(f"HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:  # pragma: no cover
        raise LLMError(str(exc)) from exc


def _http_get_json(url: str, timeout_s: float,
                   headers: Optional[dict] = None) -> dict:  # seam for tests
    req = urllib.request.Request(
        url, headers={"Accept": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:  # pragma: no cover - exercised online
        raise LLMError(f"HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:  # pragma: no cover
        raise LLMError(str(exc)) from exc


def _compact_free(data: dict) -> list[dict]:
    """Free models from a /models response, compressed to one line of facts
    each — full descriptions would cost thousands of tokens in context."""
    out = []
    for m in data.get("data", []):
        if not str(m.get("id", "")).endswith(":free"):
            continue
        desc = " ".join(str(m.get("description") or "").split())
        desc = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", desc)  # md links -> text
        first = desc.split(". ")[0][:160]
        out.append({"id": m["id"], "context": m.get("context_length") or 0,
                    "note": first})
    return out


def list_free_models(cfg: dict, *, refresh: bool = False,
                     cache_path: Optional[Path] = None) -> list[dict]:
    """Free OpenRouter models as compact dicts (id, context, note).

    Cached for consult.models_ttl_h hours. On fetch failure a stale cache is
    served (fail-open); LLMError only when there is no cache at all.
    """
    cache_path = cache_path or (user_root() / "models_cache.json")
    now = time.time()
    cached: Optional[dict] = None
    if cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            cached = None
    ttl_s = float(cfg["consult"].get("models_ttl_h", 24)) * 3600
    if cached and not refresh and now - cached.get("fetched_at", 0) < ttl_s:
        return cached["models"]
    try:
        models = _compact_free(_http_get_json(MODELS_URL, 30.0))
    except LLMError:
        if cached:
            return cached["models"]
        raise
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps({"fetched_at": now, "models": models}),
                              encoding="utf-8")
    except OSError:  # pragma: no cover - cache is an optimization, never fatal
        pass
    return models


# Task-purpose tags surfaced from NGC labels — everything else there is
# marketing/partner noise (MoE, Frontier, cloud vendor names, ...).
_ALLOW_TAGS = {"reasoning", "coding", "code generation", "agent",
               "long context", "vision", "multilingual", "math"}


def _ngc_query_url(page: int) -> str:
    q = json.dumps({"pageSize": 100, "page": page, "query": "*",
                    "fields": ["name", "description", "labels", "weightPopular"]})
    return f"{NGC_SEARCH_URL}?q={urllib.parse.quote(q)}"


def _ngc_chat_index(timeout_s: float) -> dict[str, dict]:
    """NGC chat endpoints as 'publisher/name' -> {note, tags, weight}.

    Only resources labeled playgroundtype_chat — the catalog also lists image,
    embedding and speech endpoints a chat consultation cannot use.
    """
    out: dict[str, dict] = {}
    page, total = 0, 1
    while page < total:
        data = _http_get_json(_ngc_query_url(page), timeout_s)
        total = int(data.get("resultPageTotal", 1))
        page += 1
        for group in data.get("results", []):  # groups may repeat resources
            for r in group.get("resources", []):
                labels = {lbl.get("key"): lbl for lbl in r.get("labels", [])}
                general = labels.get("general", {})
                publisher = labels.get("publisher", {}).get("values", [])
                if ("playgroundtype_chat" not in general.get("unresolvedValues", [])
                        or not publisher):
                    continue
                desc = " ".join(str(r.get("description") or "").split())
                tags = sorted(t for t in _ALLOW_TAGS
                              if t in {v.lower() for v in general.get("values", [])})
                out[f"{publisher[0]}/{r.get('name', '')}"] = {
                    "note": desc.split(". ")[0][:160], "tags": tags,
                    "weight": float(r.get("weightPopular") or 0)}
    return out


def _compact_nim(nim_data: dict, ngc_index: dict) -> list[dict]:
    """Callable NIM ids joined with NGC metadata, most popular 30 first.

    context is 0 (unknown) — neither API reports context length."""
    known = [str(m.get("id", "")) for m in nim_data.get("data", [])
             if m.get("id") in ngc_index]
    known.sort(key=lambda mid: ngc_index[mid]["weight"], reverse=True)
    out = []
    for mid in known[:30]:
        meta = ngc_index[mid]
        note = meta["note"]
        if meta["tags"]:
            note = f"{note} (tags: {', '.join(meta['tags'])})"
        out.append({"id": mid, "context": 0, "note": note})
    return out


def list_nim_models(cfg: dict, *, refresh: bool = False,
                    cache_path: Optional[Path] = None) -> list[dict]:
    """NVIDIA NIM chat models as compact dicts (id, context, note).

    [] when NVIDIA_API_KEY is unset — NIM is not callable then. Same cache
    contract as list_free_models: TTL consult.models_ttl_h, stale cache on
    fetch failure, LLMError only when there is no cache at all.
    """
    key = os.environ.get("NVIDIA_API_KEY")
    if not key:
        return []
    cache_path = cache_path or (user_root() / "nim_models_cache.json")
    now = time.time()
    cached: Optional[dict] = None
    if cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            cached = None
    ttl_s = float(cfg["consult"].get("models_ttl_h", 24)) * 3600
    if cached and not refresh and now - cached.get("fetched_at", 0) < ttl_s:
        return cached["models"]
    try:
        nim_data = _http_get_json(NIM_MODELS_URL, 30.0,
                                  headers={"Authorization": f"Bearer {key}"})
        models = _compact_nim(nim_data, _ngc_chat_index(30.0))
    except LLMError:
        if cached:
            return cached["models"]
        raise
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps({"fetched_at": now, "models": models}),
                              encoding="utf-8")
    except OSError:  # pragma: no cover - cache is an optimization, never fatal
        pass
    return models


def list_models(cfg: dict, *, refresh: bool = False) -> list[dict]:
    """Merged consultation catalog, each row tagged with its provider.

    Each sub-catalog fails independently; LLMError only when nothing at all
    could be listed."""
    rows: list[dict] = []
    errors: list[str] = []
    for provider, lister in (("openrouter", list_free_models),
                             ("nvidia", list_nim_models)):
        try:
            rows += [{**m, "provider": provider}
                     for m in lister(cfg, refresh=refresh)]
        except LLMError as exc:
            errors.append(f"{provider}: {exc}")
    if not rows and errors:
        raise LLMError("; ".join(errors))
    return rows


ALL_PROVIDERS = (*PROVIDERS, "local")
_LOCAL_LOCK = threading.Lock()
_LOCAL_CACHE: dict[str, object] = {}


def parse_panel_entry(entry: str) -> tuple[str, str]:
    """Split 'provider/model-id' (model ids may contain '/' themselves)."""
    provider, sep, model = entry.partition("/")
    if not sep or not model or provider not in ALL_PROVIDERS:
        raise LLMError(f"invalid panel entry '{entry}' — expected provider/model-id "
                       f"with provider one of: {', '.join(ALL_PROVIDERS)}")
    return provider, model


def _slug(entry: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", entry)


# `owner/repo:file-glob`. The slash is what tells it apart from `C:\models\x.gguf`.
_HF_SPEC_RE = re.compile(r"^([\w.-]+/[\w.-]+):(.+)$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DEFAULT_LOCAL_N_CTX = 4096


def _resolve_local_spec(spec: str) -> str:
    if _ENV_NAME_RE.match(spec) and os.environ.get(spec):
        return os.environ[spec]
    return os.path.expandvars(spec)


def _local_n_ctx() -> int:
    raw = os.environ.get("MEMGUARD_LOCAL_N_CTX", "")
    try:
        n = int(raw)
    except ValueError:
        return _DEFAULT_LOCAL_N_CTX
    return n if n > 0 else _DEFAULT_LOCAL_N_CTX


def _load_local_model(spec: str):
    """Load a GGUF model via llama-cpp-python.

    *spec* is a path, a Hugging Face `owner/repo:glob`, or either of those
    behind an environment variable (`$VAR`, `${VAR}`, or the bare name of a set
    variable) - panel entries live in config.yaml, where no shell expands them.
    """
    spec = _resolve_local_spec(spec)
    p = Path(spec).expanduser()
    hf = None if p.exists() else _HF_SPEC_RE.match(spec)
    if hf is None and not p.exists():
        raise LLMError(f"local GGUF model not found: {p}")
    try:
        from llama_cpp import Llama  # type: ignore[import-not-found]  # noqa: PLC0415
    except ImportError as exc:
        raise LLMError("local provider requires llama-cpp-python "
                       '(pip install "memguard-mcp[local-llm]")') from exc
    n_ctx = _local_n_ctx()
    if hf is not None:
        return Llama.from_pretrained(repo_id=hf.group(1), filename=hf.group(2),
                                     n_ctx=n_ctx, verbose=False)
    return Llama(model_path=str(p), n_ctx=n_ctx, verbose=False)


def _consult_local(model: str, content: str, ccfg: dict) -> str:
    """Run local GGUF inference (e.g. basal-omni mini judge in `contrast`)."""
    with _LOCAL_LOCK:
        inst = _LOCAL_CACHE.get(model)
        if inst is None:
            inst = _load_local_model(model)
            _LOCAL_CACHE[model] = inst
        resp = inst.create_chat_completion(
            messages=[{"role": "system", "content": ccfg.get("system") or _CONSULT_SYSTEM},
                      {"role": "user", "content": content}],
            temperature=float(ccfg.get("temperature", 0.0)),
            max_tokens=int(ccfg.get("max_tokens", 1500)),
        )
    try:
        text = resp["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMError(f"unexpected local completion response: {exc}") from exc
    if not text or not str(text).strip():
        raise LLMError("empty completion")
    return str(text).strip()


def _consult_one(provider: str, model: str, content: str, ccfg: dict) -> str:
    if provider == "local":
        return _consult_local(model, content, ccfg)
    url, env_var = PROVIDERS[provider]
    key = os.environ.get(env_var)
    if not key:
        raise LLMError(f"{env_var} missing")
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": ccfg.get("system") or _CONSULT_SYSTEM},
                     {"role": "user", "content": content}],
        "temperature": ccfg.get("temperature", 0.4),
        "max_tokens": ccfg.get("max_tokens", 4000),
        **_PROVIDER_QUIRKS.get(provider, {}),
        **_QUIRKS.get(model, {}),
    }
    data = _http_post_json(url, payload, {"Authorization": f"Bearer {key}"},
                           float(ccfg.get("timeout_s", 480)))
    try:
        choice = data["choices"][0]
        text = choice["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMError(f"unexpected completion response: {exc}") from exc
    if not text or not text.strip():
        # Reasoning models can burn the whole budget thinking and never emit
        # an answer (kimi-k3: finish_reason=length, content empty) — name the
        # actual problem instead of the generic "empty completion".
        if isinstance(choice, dict) and choice.get("finish_reason") == "length":
            raise LLMError("reasoning exhausted max_tokens before the answer "
                           "— raise consult.max_tokens")
        raise LLMError("empty completion")
    return text.strip()


def consult(question: str, *, cfg: dict, out_dir: Path,
            panel: Optional[list[str]] = None,
            context: Optional[str] = None) -> list[dict]:
    """Fan *question* out to the panel; write each answer to a file.

    Returns one result dict per panel entry: {entry, status, path|detail,
    seconds}. Deliberately does NO synthesis — the expensive calling model
    reads the files it needs and draws its own conclusions. Answers land in
    *out_dir* so tool output stays small (token frugality).

    Raises LLMError only when the whole consultation cannot run (disabled,
    empty panel, malformed entry); per-model failures are result rows, so one
    dead endpoint never voids the other answers.
    """
    ccfg = cfg["consult"]
    if not ccfg.get("enabled", True):
        raise LLMError("disabled (consult.enabled: false)")
    entries = list(panel or ccfg.get("panel") or [])
    if not entries:
        raise LLMError("no panel configured — set consult.panel in "
                       ".memguard/config.yaml (entries: provider/model-id)")
    parsed = [(e, *parse_panel_entry(e)) for e in entries]  # fail fast on typos
    content = question if not context else f"{question}\n\n--- material ---\n{context}"
    out_dir.mkdir(parents=True, exist_ok=True)

    def one(item: tuple[str, str, str]) -> dict:
        entry, provider, model = item
        t0 = time.time()
        try:
            text = _consult_one(provider, model, content, ccfg)
        except LLMError as exc:
            return {"entry": entry, "status": "error", "detail": str(exc)[:200],
                    "seconds": round(time.time() - t0)}
        path = out_dir / f"{_slug(entry)}.md"
        path.write_text(f"# {entry}\n\n{text}\n", encoding="utf-8")
        return {"entry": entry, "status": "ok", "path": str(path),
                "seconds": round(time.time() - t0)}

    with ThreadPoolExecutor(max_workers=min(len(parsed), 6)) as pool:
        return list(pool.map(one, parsed))
