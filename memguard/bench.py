"""`memguard bench` — measure recall quality on a probe folder (WP5).

Productises the mgtest methodology: a *probe* seeds a set of memories and asks a
set of questions, each tagged with which memories *should* come back. bench
seeds them into a throwaway store, runs every query through the real search
path, and scores whether the expected memory surfaced in the top-K — an
evaluation sheet you can re-run as the search or the embedding model changes.

A probe is a YAML file (or a folder of them):

    name: auth-recall
    memories:
      - id: jwt                       # a local handle, not a DB id
        type: decision
        content: "Auth uses JWT tokens, not server sessions."
      - id: db
        content: "Primary datastore is Postgres."
    probes:
      - query: "how do we authenticate users?"
        expect: [jwt]                 # handle(s) that should be recalled
      - query: "where is data stored?"
        expect: [db]

Metrics: hit-rate (share of probes whose expected memory was in the top-K) and
MRR (mean reciprocal rank of the first expected hit). Everything runs against a
temp DB, so the project and user stores are never touched.
"""

from __future__ import annotations

import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import yaml

from memguard import db
from memguard import memory as mem
from memguard.embed import resolve_provider

SAMPLE_SPEC = """\
# memguard bench probe — seed memories, then ask questions that should recall them.
name: sample
memories:
  - id: jwt
    type: decision
    content: "Auth uses JWT tokens, not server sessions."
  - id: db
    type: architecture
    content: "Primary datastore is Postgres; Redis is cache only."
probes:
  - query: "how do we authenticate users?"
    expect: [jwt]
  - query: "where is application data stored?"
    expect: [db]
"""


@dataclass
class ProbeResult:
    query: str
    expected: list[str]
    rank: Optional[int]  # 1-based rank of the first expected hit; None = miss

    @property
    def hit(self) -> bool:
        return self.rank is not None


@dataclass
class SpecResult:
    name: str
    probes: list[ProbeResult]

    @property
    def hit_rate(self) -> float:
        return _mean([1.0 if p.hit else 0.0 for p in self.probes])

    @property
    def mrr(self) -> float:
        return _mean([1.0 / p.rank if p.rank else 0.0 for p in self.probes])


@dataclass
class BenchResult:
    specs: list[SpecResult]

    @property
    def probes(self) -> list[ProbeResult]:
        return [p for s in self.specs for p in s.probes]

    @property
    def hit_rate(self) -> float:
        return _mean([1.0 if p.hit else 0.0 for p in self.probes])

    @property
    def mrr(self) -> float:
        return _mean([1.0 / p.rank if p.rank else 0.0 for p in self.probes])


def _mean(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def load_specs(path: Path) -> list[dict]:
    """Load one probe file or every *.yaml/*.yml in a folder; validate handles."""
    if path.is_dir():
        files = sorted(p for p in path.iterdir()
                       if p.suffix.lower() in (".yaml", ".yml"))
    else:
        files = [path]
    specs: list[dict] = []
    for f in files:
        doc = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        if not isinstance(doc, dict):
            raise ValueError(f"{f.name}: top level must be a mapping")
        _validate(f.name, doc)
        doc.setdefault("name", f.stem)
        specs.append(doc)
    if not specs:
        raise ValueError(f"no probe files (*.yaml) found at {path}")
    return specs


def _validate(where: str, doc: dict) -> None:
    memories = doc.get("memories") or []
    probes = doc.get("probes") or []
    if not memories or not probes:
        raise ValueError(f"{where}: needs both 'memories' and 'probes'")
    handles = {m.get("id") for m in memories}
    if None in handles:
        raise ValueError(f"{where}: every memory needs an 'id' handle")
    for p in probes:
        if not p.get("query"):
            raise ValueError(f"{where}: a probe is missing 'query'")
        unknown = [h for h in (p.get("expect") or []) if h not in handles]
        if unknown:
            raise ValueError(f"{where}: probe expects unknown handle(s) {unknown}")


def run(specs: list[dict], *, mode: str = "hybrid", limit: int = 5,
        cfg: Optional[dict] = None) -> BenchResult:
    """Seed each spec into a temp DB and score its probes. Never touches real DBs."""
    # a truthy offline default: {} would make add_memory/search fall back to
    # load_config() (and resolve_provider would KeyError on 'embedding')
    cfg = cfg or {"embedding": {"provider": "none"}}
    embed = mode != "fts" and resolve_provider(cfg) != "none"
    results: list[SpecResult] = []
    for spec in specs:
        with tempfile.TemporaryDirectory() as td:
            conn = db.connect(Path(td) / "bench.db")
            try:
                handle_to_id: dict[str, int] = {}
                for m in spec["memories"]:
                    rid, _ = mem.add_memory(conn, m["content"], m.get("type", "decision"),
                                            cfg=cfg, embed=embed)
                    handle_to_id[m["id"]] = rid
                probe_results = []
                for p in spec["probes"]:
                    # probes are natural-language questions, like real prompts —
                    # score them the way automatic recall searches (OR/any-token).
                    rows = mem.search(conn, p["query"], mode=mode, limit=limit,
                                      cfg=cfg, touch_hits=False, match_any=True)
                    ranked = [r["id"] for r in rows]
                    expected = {handle_to_id[h] for h in (p.get("expect") or [])}
                    rank = next((i + 1 for i, rid in enumerate(ranked) if rid in expected), None)
                    probe_results.append(ProbeResult(p["query"], list(p.get("expect") or []), rank))
            finally:
                conn.close()
        results.append(SpecResult(spec.get("name", "bench"), probe_results))
    return BenchResult(results)


def format_report(result: BenchResult, *, mode: str, limit: int) -> str:
    lines = [f"memguard bench  (mode={mode}, top-{limit})", ""]
    for spec in result.specs:
        lines.append(f"# {spec.name}")
        for p in spec.probes:
            mark = f"hit  @{p.rank}" if p.hit else "MISS   "
            q = " ".join(p.query.split())
            if len(q) > 56:
                q = q[:55] + "~"
            lines.append(f"  [{mark}] {q}")
        lines.append(f"  -> hit-rate {spec.hit_rate:.0%}, MRR {spec.mrr:.2f} "
                     f"({len(spec.probes)} probe(s))")
        lines.append("")
    n = len(result.probes)
    hits = sum(1 for p in result.probes if p.hit)
    lines.append(f"TOTAL: {hits}/{n} hit  |  hit-rate {result.hit_rate:.0%}  |  "
                 f"MRR {result.mrr:.2f}")
    return "\n".join(lines)
