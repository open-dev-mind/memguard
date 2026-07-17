"""Cheap-model code drafting: one chat-completions call, no SDK.

The division of labor it enables: the main agent (the expensive model) plans,
decides, reviews and tests; the *writing* of code is delegated here to a cheap
model over an OpenAI-compatible endpoint (OpenRouter or NVIDIA NIM). This
module only produces a draft — the caller always reviews before applying.

Best-effort like embed.py: callers treat LLMError as "write the code yourself"
— delegation degrades to normal work, it never blocks it.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

from memguard.db import user_root

# provider -> (chat completions endpoint, API-key env var). `auto` picks the
# first provider whose key is set, in this order.
PROVIDERS: dict[str, tuple[str, str]] = {
    "openrouter": ("https://openrouter.ai/api/v1/chat/completions", "OPENROUTER_API_KEY"),
    "nvidia": ("https://integrate.api.nvidia.com/v1/chat/completions", "NVIDIA_API_KEY"),
}

# Public (keyless) model catalog; the free-model list is the same for every
# project, so its cache lives in the user store (~/.memguard), not per-project.
MODELS_URL = "https://openrouter.ai/api/v1/models"

_SYSTEM_PROMPT = (
    "You are a code-writing subagent. Implement exactly what the task specifies — "
    "respect the given interfaces, constraints and surrounding code style. Return "
    "the code plus at most a one-line note per non-obvious choice; no plans, no "
    "restating of the task, no apologies."
)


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


def _http_get_json(url: str, timeout_s: float) -> dict:  # seam for tests
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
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

    Cached for delegate.models_ttl_h hours. On fetch failure a stale cache is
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
    ttl_s = float(cfg["delegate"].get("models_ttl_h", 24)) * 3600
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


def resolve_provider(cfg: dict) -> str:
    """Resolve 'auto' against the environment: first provider with a key wins."""
    dcfg = cfg["delegate"]
    if not dcfg.get("enabled", True):
        return "none"
    provider = dcfg.get("provider", "auto")
    if provider == "auto":
        for name, (_, env_var) in PROVIDERS.items():
            if os.environ.get(env_var):
                return name
        return "none"
    return provider


def generate_code(task: str, *, context: Optional[str] = None,
                  model: Optional[str] = None, cfg: dict) -> tuple[str, str]:
    """Draft code for *task* with the configured cheap model.

    *model* overrides the configured one — the agent picks per task from
    list_free_models(). Returns (model, text) so the caller can attribute the
    draft. Raises LLMError when delegation is unavailable or the call fails —
    callers fall back to writing the code themselves.

    A ':free' model always routes to OpenRouter when its key is set — the
    catalog is OpenRouter-only — with NIM as fallback for the nvidia/* models
    it hosts (catches OpenRouter's low free-tier daily limits). Non-free
    models go to the configured provider unchanged.
    """
    provider = resolve_provider(cfg)
    if provider == "none":
        raise LLMError("not configured — set OPENROUTER_API_KEY or NVIDIA_API_KEY "
                       "(or delegate.provider in .memguard/config.yaml)")
    if provider not in PROVIDERS:
        raise LLMError(f"unknown delegate provider '{provider}' "
                       f"(available: {', '.join(PROVIDERS)})")

    dcfg = cfg["delegate"]
    model = model or dcfg.get("model", "nvidia/nemotron-3-ultra-550b-a55b:free")

    attempts: list[tuple[str, str]] = []
    if model.endswith(":free"):
        bare = model[: -len(":free")]  # ':free' is OpenRouter routing syntax, not NIM's
        if os.environ.get("OPENROUTER_API_KEY"):
            attempts.append(("openrouter", model))
        if bare.startswith("nvidia/") and os.environ.get("NVIDIA_API_KEY"):
            attempts.append(("nvidia", bare))
        if not attempts:
            if bare.startswith("nvidia/"):
                raise LLMError("OPENROUTER_API_KEY and NVIDIA_API_KEY missing — "
                               "set one in .env")
            raise LLMError(f"OPENROUTER_API_KEY missing — catalog (':free') model "
                           f"{model} is OpenRouter-only")
    else:
        _, env_var = PROVIDERS[provider]
        if not os.environ.get(env_var):
            raise LLMError(f"{env_var} missing — set it in .env")
        attempts.append((provider, model))

    content = task if not context else f"{task}\n\n--- context ---\n{context}"
    # each failure names its provider/model: "HTTP 404" alone sends the caller
    # chasing the wrong endpoint (e.g. an OpenRouter-only model on NIM)
    errors: list[str] = []
    for prov, mod in attempts:
        url, env_var = PROVIDERS[prov]
        key = os.environ.get(env_var)
        try:
            data = _http_post_json(
                url,
                {
                    "model": mod,
                    "messages": [
                        {"role": "system", "content": _SYSTEM_PROMPT},
                        {"role": "user", "content": content},
                    ],
                    "temperature": dcfg.get("temperature", 0.2),
                    "max_tokens": dcfg.get("max_tokens", 8192),
                },
                {"Authorization": f"Bearer {key}"},
                float(dcfg.get("timeout_s", 180)),
            )
        except LLMError as exc:
            errors.append(f"{prov} / {mod}: {exc}")
            continue
        try:
            text = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            errors.append(f"{prov} / {mod}: unexpected completion response: {exc}")
            continue
        if not text or not text.strip():
            errors.append(f"{prov} / {mod}: empty completion")
            continue
        return mod, text
    raise LLMError("; ".join(errors))
