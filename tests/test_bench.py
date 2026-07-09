"""WP5: `memguard bench`. Runs in fts mode with token-sharing content so the
scores are deterministic and offline; also checks it never touches real stores."""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from memguard import bench, db
from memguard.cli import cli

_CFG = {"embedding": {"provider": "none"}}

_SPEC = {
    "name": "auth",
    "memories": [
        {"id": "jwt", "content": "auth uses jwt tokens not server sessions"},
        {"id": "db", "content": "primary datastore is postgres for storage"},
    ],
    "probes": [
        {"query": "auth tokens", "expect": ["jwt"]},          # shares tokens -> hit
        {"query": "banana unrelated nonsense", "expect": ["db"]},  # -> miss
    ],
}


def _invoke(args):
    return CliRunner(mix_stderr=False).invoke(cli, args, catch_exceptions=False)


# --- scoring --------------------------------------------------------------- #

def test_run_scores_hits_and_misses():
    result = bench.run([_SPEC], mode="fts", limit=5, cfg=_CFG)
    assert result.hit_rate == 0.5
    probes = result.probes
    assert probes[0].hit and probes[0].rank == 1
    assert not probes[1].hit and probes[1].rank is None
    assert result.mrr == pytest.approx(0.5)


def test_run_is_isolated(root, conn):
    """Seeding happens in a temp DB — the project and user stores stay empty."""
    bench.run([_SPEC], mode="fts", cfg=_CFG)
    assert conn.execute("SELECT COUNT(*) AS n FROM memories").fetchone()["n"] == 0
    assert not db.user_db_path().exists()


# --- spec loading + validation --------------------------------------------- #

def test_load_specs_file_and_folder(tmp_path):
    (tmp_path / "a.yaml").write_text(bench.SAMPLE_SPEC, encoding="utf-8")
    (tmp_path / "b.yml").write_text(bench.SAMPLE_SPEC.replace("name: sample", "name: two"),
                                    encoding="utf-8")
    assert len(bench.load_specs(tmp_path / "a.yaml")) == 1
    assert len(bench.load_specs(tmp_path)) == 2  # both files in the folder


def test_validation_rejects_unknown_handle(tmp_path):
    spec = tmp_path / "bad.yaml"
    spec.write_text(
        "memories:\n  - id: a\n    content: x\nprobes:\n  - query: q\n    expect: [nope]\n",
        encoding="utf-8")
    with pytest.raises(ValueError, match="unknown handle"):
        bench.load_specs(spec)


def test_validation_requires_memories_and_probes(tmp_path):
    spec = tmp_path / "empty.yaml"
    spec.write_text("memories: []\nprobes: []\n", encoding="utf-8")
    with pytest.raises(ValueError, match="needs both"):
        bench.load_specs(spec)


# --- CLI ------------------------------------------------------------------- #

def test_cli_scaffold_then_run(tmp_path):
    spec = tmp_path / "probe.yaml"
    assert "wrote sample" in _invoke(["bench", str(spec), "--scaffold"]).stdout
    assert spec.exists()
    out = _invoke(["bench", str(spec), "--mode", "fts"]).stdout
    assert "TOTAL" in out and "hit-rate" in out


def test_cli_min_hit_rate_gates(tmp_path):
    spec = tmp_path / "hit.yaml"
    spec.write_text(
        "name: t\nmemories:\n  - id: jwt\n    content: auth uses jwt tokens\n"
        "probes:\n  - query: auth tokens\n    expect: [jwt]\n", encoding="utf-8")
    ok = _invoke(["bench", str(spec), "--mode", "fts", "--min-hit-rate", "1.0"])
    assert ok.exit_code == 0

    miss = tmp_path / "miss.yaml"
    miss.write_text(
        "name: t\nmemories:\n  - id: jwt\n    content: auth uses jwt tokens\n"
        "probes:\n  - query: banana nonsense\n    expect: [jwt]\n", encoding="utf-8")
    bad = CliRunner(mix_stderr=False).invoke(cli, ["bench", str(miss), "--mode", "fts",
                                                   "--min-hit-rate", "0.9"])
    assert bad.exit_code != 0 and "below threshold" in bad.stderr


def test_cli_scaffold_refuses_overwrite(tmp_path):
    spec = tmp_path / "x.yaml"
    spec.write_text("existing", encoding="utf-8")
    r = CliRunner(mix_stderr=False).invoke(cli, ["bench", str(spec), "--scaffold"])
    assert r.exit_code != 0 and "already exists" in r.stderr
