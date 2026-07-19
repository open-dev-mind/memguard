"""Embeddings without an SDK: NVIDIA NIM over one urllib call, or local
sentence-transformers (optional extra), or nothing.

Everything is best-effort by design: callers treat None/EmbedError as "work
without vectors" — FTS5 search always keeps functioning offline and keyless.

NIM specifics learned the hard way: the embeddings endpoint validates
`input_type` ("query"/"passage" — nv-embedqa models are asymmetric) and
`encoding_format` strictly; omitting either is a 400.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Optional

NIM_URL = "https://integrate.api.nvidia.com/v1/embeddings"
_TIMEOUT_S = 30


class EmbedError(Exception):
    """Embedding failed (missing key, HTTP error, bad response)."""


def _http_post_json(url: str, payload: dict, headers: dict,
                    timeout: float = _TIMEOUT_S) -> dict:  # seam for tests
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:  # pragma: no cover - exercised online
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise EmbedError(f"HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:  # pragma: no cover
        raise EmbedError(str(exc)) from exc


_ST_CACHE: dict = {}


def _local_embed(texts: list[str], model_name: str) -> list[list[float]]:  # pragma: no cover
    """Offline embeddings via sentence-transformers (optional extra)."""
    try:
        from sentence_transformers import SentenceTransformer  # noqa: PLC0415
    except ImportError as exc:
        raise EmbedError(
            "sentence-transformers not installed (pip install memguard[local-embeddings])"
        ) from exc
    model = _ST_CACHE.get(model_name)
    if model is None:
        model = _ST_CACHE[model_name] = SentenceTransformer(model_name)
    return [list(map(float, v)) for v in model.encode(texts, normalize_embeddings=True)]


def resolve_provider(cfg: dict) -> str:
    """Resolve 'auto' against the environment: nvidia when a key exists, else none."""
    provider = cfg["embedding"].get("provider", "auto")
    if provider == "auto":
        return "nvidia" if os.environ.get("NVIDIA_API_KEY") else "none"
    return provider


def embed_texts(texts: list[str], *, input_type: str = "query",
                timeout: Optional[float] = None, cfg: dict) -> Optional[list[list[float]]]:
    """Embed *texts*; None when embeddings are disabled/unavailable.

    *input_type*: "passage" when storing memories, "query" when searching.
    *timeout*: HTTP timeout override (default 30s); the per-prompt recall path
    passes a short one so a hung API cannot stall every prompt.
    Raises EmbedError on provider failures (callers degrade to FTS).
    """
    if not texts:
        return []
    provider = resolve_provider(cfg)
    if provider == "none":
        return None
    if provider == "local":
        return _local_embed(texts, cfg["embedding"].get("local_model", "all-MiniLM-L6-v2"))

    key = os.environ.get("NVIDIA_API_KEY")
    if not key:
        raise EmbedError("NVIDIA_API_KEY missing — set it in .env")
    data = _http_post_json(
        NIM_URL,
        {
            "model": cfg["embedding"].get("model", "nvidia/nv-embedqa-e5-v5"),
            "input": texts,
            "input_type": input_type,
            "encoding_format": "float",
        },
        {"Authorization": f"Bearer {key}"},
        timeout=_TIMEOUT_S if timeout is None else timeout,
    )
    try:
        return [[float(x) for x in item["embedding"]] for item in data["data"]]
    except (KeyError, TypeError) as exc:
        raise EmbedError(f"unexpected embeddings response: {exc}") from exc
