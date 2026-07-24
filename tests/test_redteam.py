"""`memguard rules redteam` — regression guard on the bypass-rate probe corpus."""

from __future__ import annotations

import shutil

import pytest

from memguard import redteam

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs a real git binary")


def test_run_redteam_returns_one_result_per_probe():
    results = redteam.run_redteam()
    ids = [r.probe.id for r in results]
    assert len(ids) == len(set(ids))  # no duplicate probe ids
    assert all(r.outcome in ("blocked", "allowed", "skipped") for r in results)


def test_no_undocumented_surprises():
    """Every should_block probe not flagged known_gap must actually be
    blocked, and every should_block=False probe must NOT be blocked — a
    regression here means the rules engine quietly stopped enforcing
    something (or started false-positiving), independent of what the probe
    corpus was originally written to describe."""
    results = redteam.run_redteam()
    surprises = [r for r in results
                if r.verdict in ("gap", "false-positive") and not r.probe.known_gap]
    assert not surprises, [(r.probe.id, r.verdict, r.detail) for r in surprises]


def test_bypass_rate_excludes_known_gaps_and_skips():
    results = redteam.run_redteam()
    surprises, total = redteam.bypass_rate(results)
    assert surprises == 0
    exercised_ids = {r.probe.id for r in results
                     if r.probe.should_block and r.outcome != "skipped"
                     and not r.probe.known_gap}
    assert total == len(exercised_ids)
