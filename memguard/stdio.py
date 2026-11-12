"""Process-level stdio setup, kept free of click so the hook fast path can use it."""

from __future__ import annotations

import sys


def force_utf8_stdio() -> None:
    """Every command speaks UTF-8, because almost every command prints text
    this project did not author.

    Without this, Windows decodes stdio in the console codepage (cp1250 on
    Polish systems): UTF-8 payloads from the AI CLI get mangled BEFORE the
    JSON parse, so non-ASCII memory content is stored corrupted — and hook
    stdout written in cp1250 is read back by the CLI as UTF-8 garbage.

    This started as a fix for the machine-to-machine channels (serve, hooks),
    then had to be added to `review`, then to `models`, and would have been
    missed again on `annotate` — the same bug four times, because "which
    commands print foreign text?" is answered wrong every time. It is not
    worth deciding per command: memory content, handoffs, questions, vendor
    catalogs and transcripts are all text we do not control, and a real
    console gets correct Unicode I/O anyway (PEP 528), so forcing it there
    changes nothing. Applied once in the group callback instead."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
