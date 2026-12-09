"""Embeddings without an SDK: NVIDIA NIM over one urllib call, or local
sentence-transformers (optional extra), or nothing.

Everything is best-effort by design: callers treat None/EmbedError as "work
without vectors" — FTS5 search always keeps functioning offline and keyless.

NIM specifics learned the hard way: the embeddings endpoint validates
`input_type` ("query"/"passage" — the retrieval models are asymmetric) and
`encoding_format` strictly; omitting either is a 400.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from typing import Optional

from memguard.db import blob_to_vec, vec_to_blob

NIM_URL = "https://integrate.api.nvidia.com/v1/embeddings"
# Reranking lives on a DIFFERENT NIM host than embeddings (ai.api.nvidia.com,
# not integrate.api.nvidia.com) - confirmed by probing both live, not assumed.
# The model id doubles as the URL path segment, e.g. .../nvidia/nemotron-3.5-
# rerank-8b/reranking. NIM retires models with HTTP 410 Gone and no notice in
# the catalog: llama-3.2-nv-rerankqa-1b-v2 went 2026-05-18, llama-nemotron-
# rerank-1b-v2 (with nv-embedqa-e5-v5) 2026-08-25. Rerankers are not listed in
# /v1/models at all - only probing the endpoint tells a live one from a dead one.
RERANK_URL_TMPL = "https://ai.api.nvidia.com/v1/retrieval/{model}/reranking"
_DEFAULT_RERANK_MODEL = "nvidia/nemotron-3.5-rerank-8b"
_TIMEOUT_S = 30


class EmbedError(Exception):
    """Embedding failed (missing key, HTTP error, bad response)."""


def _http_post_json(url: str, payload: dict, headers: dict,
                    timeout: float = _TIMEOUT_S) -> dict:  # seam for tests
    # Imported here: every hook call imports this module, and urllib.request
    # is a quarter of that import for a request most hook calls never make.
    import urllib.error  # noqa: PLC0415
    import urllib.request  # noqa: PLC0415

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
            "sentence-transformers not installed (pip install memguard-mcp[local-embeddings])"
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
            "model": cfg["embedding"].get("model", "nvidia/nemotron-3.5-embed-8b"),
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


def _content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def embed_passages_cached(conn: Optional[sqlite3.Connection], texts: list[str], *,
                          cfg: dict, embed_fn=None) -> Optional[list[list[float]]]:
    """embed_texts(..., input_type="passage"), but content already embedded
    before (same text, same model) is served from embedding_cache instead of
    hitting the API again (WP7/D1). *conn* is None-safe (falls back to a
    plain embed call) so callers without a store still work.

    *embed_fn* lets a caller pass its OWN module-local `embed_texts` name
    (default: this module's) so tests that monkeypatch e.g. `memory.embed_texts`
    still take effect here instead of silently hitting the real one.

    Query embeds (recall's per-prompt search) deliberately do NOT go through
    this: a user prompt essentially never repeats verbatim, so caching it
    would only add DB round-trips for a cache that never hits.
    """
    if not texts:
        return []
    fn = embed_fn if embed_fn is not None else embed_texts
    if conn is None:
        return fn(texts, input_type="passage", cfg=cfg)
    model = cfg["embedding"].get("model", "nvidia/nemotron-3.5-embed-8b")
    hashes = [_content_hash(t) for t in texts]
    cached: dict[str, list[float]] = {}
    placeholders = ",".join("?" * len(hashes))
    rows = conn.execute(
        f"SELECT hash, embedding FROM embedding_cache WHERE model = ? "
        f"AND hash IN ({placeholders})", [model, *hashes])
    for r in rows:
        cached[r["hash"]] = blob_to_vec(r["embedding"])
    missing = [i for i, h in enumerate(hashes) if h not in cached]
    if missing:
        fresh = fn([texts[i] for i in missing], input_type="passage", cfg=cfg)
        if fresh is None:
            return None  # provider unavailable - same degradation as embed_texts
        if len(fresh) != len(missing):
            # a short response used to surface as a KeyError out of the cache
            # lookup below, which callers do not catch - so a provider hiccup
            # lost the whole write instead of storing it without a vector
            raise EmbedError(
                f"provider returned {len(fresh)} embedding(s) for {len(missing)} input(s)")
        for i, vec in zip(missing, fresh):
            cached[hashes[i]] = vec
            conn.execute(
                "INSERT INTO embedding_cache (hash, model, embedding) VALUES (?, ?, ?) "
                "ON CONFLICT(hash, model) DO NOTHING",
                (hashes[i], model, vec_to_blob(vec)))
        conn.commit()
    return [cached[h] for h in hashes]


def rerank(query: str, passages: list[str], *, cfg: dict,
          timeout: Optional[float] = None) -> Optional[list[float]]:
    """Relevance scores (logit, higher = more relevant) for *passages*
    against *query*, in the SAME order as *passages* (WP7/K5).

    NIM's reranking endpoint returns results pre-sorted with an `index`
    back-reference into the request's passage list; this restores request
    order so a caller can zip the scores straight onto its own hit list.

    None when reranking has no NVIDIA backend to run on (provider is
    "local"/"none" - there is no offline reranker in this project). Raises
    EmbedError on an actual provider failure, same contract as embed_texts.
    """
    if not passages:
        return []
    if resolve_provider(cfg) != "nvidia":
        return None  # rerank is NVIDIA-only; no local/offline equivalent
    key = os.environ.get("NVIDIA_API_KEY")
    if not key:
        raise EmbedError("NVIDIA_API_KEY missing — set it in .env")
    model = cfg["recall"].get("rerank", {}).get("model", _DEFAULT_RERANK_MODEL)
    data = _http_post_json(
        RERANK_URL_TMPL.format(model=model),
        {
            "model": model,
            "query": {"text": query},
            "passages": [{"text": p} for p in passages],
            "truncate": "END",
        },
        {"Authorization": f"Bearer {key}"},
        timeout=_TIMEOUT_S if timeout is None else timeout,
    )
    try:
        scores = [0.0] * len(passages)
        for r in data["rankings"]:
            scores[int(r["index"])] = float(r["logit"])
        return scores
    except (KeyError, TypeError, IndexError, ValueError) as exc:
        raise EmbedError(f"unexpected reranking response: {exc}") from exc
