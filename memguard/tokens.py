"""Token counting: tiktoken when installed, chars/4 heuristic otherwise.

Budgets here bound context injection, so an approximation is fine — the
heuristic overshoots rarely and only by a little.
"""

from __future__ import annotations

_ENCODER = None
_TRIED = False


def count_tokens(text: str) -> int:
    global _ENCODER, _TRIED
    if not text:
        return 0
    if not _TRIED:
        _TRIED = True
        try:
            import tiktoken  # noqa: PLC0415 - optional dependency

            _ENCODER = tiktoken.get_encoding("cl100k_base")
        except Exception:  # noqa: BLE0001 - any failure -> heuristic
            _ENCODER = None
    if _ENCODER is not None:
        try:
            return len(_ENCODER.encode(text))
        except Exception:  # noqa: BLE0001
            pass
    return max(1, len(text) // 4)
