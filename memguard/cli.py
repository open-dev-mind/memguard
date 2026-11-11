"""MemGuard CLI.

Subcommands:
  init     — wire memory + rules into a project (idempotent)
  add / search / context / stats / reembed / gc — work with memory by hand
  annotate — fix an existing memory's anchor / intent / type
  similar  — read-only diagnostic: candidate pairs worth a manual supersede
  consult  — fan a question out to the configured model panel
  models   — list free models usable in consult panels
  serve    — run the MCP server (stdio) for AI CLIs
  hook     — hook dispatcher used by .claude/settings.json (not for humans)
  rules    — show / validate .memguard/rules.yaml
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import click

from memguard import __version__, db, worklog
from memguard import memory as mem
from memguard import rules as rules_mod
from memguard.config import CONFIG_NAME, load_config, load_dotenv
from memguard.hooks import EVENTS, handle_hook


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, prog_name="memguard")
def cli() -> None:
    """MemGuard — shared project memory for AI CLIs + hard-enforced rules."""
    _force_utf8_stdio()
    load_dotenv()


@cli.command()
@click.argument("target", type=click.Path(), default=".")
@click.option("--style", default=None,
              help="Also inject a working-style block (e.g. 'fable') into "
                   "CLAUDE.md, GEMINI.md and AGENTS.md.")
def init(target: str, style: str | None) -> None:
    """Wire MemGuard into TARGET project (default: current directory)."""
    from memguard.bootstrap import STYLE_BLOCKS, init_project  # noqa: PLC0415

    if style is not None and style not in STYLE_BLOCKS:
        raise click.BadParameter(
            f"unknown style '{style}' (available: {', '.join(STYLE_BLOCKS)})",
            param_hint="--style")
    try:
        init_project(Path(target), click.echo, style=style)
    except db.WorktreeError as exc:
        raise click.ClickException(str(exc)) from exc

    from memguard import doctor as doc  # noqa: PLC0415

    root = db.find_root(Path(target))
    if root is not None:
        click.echo("")
        checks = doc.run_checks(root, Path.home(), load_config(), probe=False)
        click.echo(doc.capability_matrix(checks))


def _project_root() -> Path:
    """Project root for project-scope commands — or a readable error.

    Never fall back to `<cwd>/.memguard/`: silently creating a store wherever
    the user happens to run the command is worse than refusing (the MCP server
    already refuses the same way).
    """
    root = db.find_root()
    if root is None:
        raise click.ClickException(
            f"no {db.DIR_NAME}/ found walking up from {Path.cwd()} - run `memguard init` "
            "in the project root (commands with --scope=user work without a project)")
    return root


def _project_conn():
    return db.connect(_project_root() / db.DIR_NAME / db.DB_NAME)


_STATUS_TAG = {"ok": "[ OK ]", "warn": "[WARN]", "fail": "[FAIL]", "skip": "[skip]"}


@cli.command()
@click.option("--fix", "do_fix", is_flag=True,
              help="Re-run init's idempotent merges to repair MCP/hook registrations.")
@click.option("--no-probe", is_flag=True,
              help="Skip the live embedding call (offline / no key spend).")
def doctor(do_fix: bool, no_probe: bool) -> None:
    """Diagnose this project's MemGuard wiring (config, keys, MCP, hooks, DB)."""
    from memguard import doctor as doc  # noqa: PLC0415

    root = db.find_root()
    if root is None:
        raise click.ClickException("no .memguard here (run `memguard init`)")
    home = Path.home()

    if do_fix:
        doc.apply_fixes(root, home, click.echo)
        click.echo("")

    cfg = load_config()
    checks = doc.run_checks(root, home, cfg, probe=not no_probe)
    width = max(len(c.name) for c in checks)
    for c in checks:
        click.echo(f"{_STATUS_TAG[c.status]} {c.name.ljust(width)}  {c.detail}")

    fails = [c for c in checks if c.status == "fail"]
    warns = [c for c in checks if c.status == "warn"]
    click.echo("")
    click.echo(f"{len(fails)} fail, {len(warns)} warn, "
               f"{sum(c.status == 'ok' for c in checks)} ok")
    if fails and not do_fix and any(c.fixable for c in fails):
        click.echo("Some failures are auto-fixable: rerun `memguard doctor --fix`.")
    click.echo("")
    click.echo(doc.capability_matrix(checks))
    if fails:
        raise SystemExit(1)


# --------------------------------------------------------------------------- #
# memory
# --------------------------------------------------------------------------- #

@cli.command()
@click.argument("content", required=False)
@click.option("--type", "mtype", type=click.Choice(mem.MEMORY_TYPES), default="decision")
@click.option("--project", default=None)
@click.option("--tags", default=None, help="Comma-separated tags.")
@click.option("--from-file", "from_file", type=click.Path(exists=True), default=None,
              help="Read the memory content from a file (e.g. PLAN.md before /clear).")
@click.option("--no-embed", is_flag=True, help="Skip the embedding call (FTS only).")
@click.option("--supersedes", type=int, default=None,
              help="Mark this as replacing memory #N (which drops out of recall).")
@click.option("--anchor", default=None,
              help="Tie this memory to code (glob 'src/auth/*.py' or 'grep:PATTERN').")
@click.option("--intent", default=None,
              help="The goal this answers, as someone would ask it beforehand "
                   "('how to mock the filesystem in CI'). Required for --type failure.")
@click.option("--scope", type=click.Choice(["project", "user"]), default="project",
              help="Where to store it: this project, or your ~/.memguard (all projects).")
def add(content, mtype, project, tags, from_file, no_embed, supersedes, anchor,
        intent, scope) -> None:
    """Save a memory."""
    from memguard import scopes  # noqa: PLC0415

    if from_file:
        content = Path(from_file).read_text(encoding="utf-8")
    if not content or not content.strip():
        raise click.ClickException("provide CONTENT or --from-file")
    root = _project_root() if scope == "project" else db.find_root()
    conn = scopes.write_conn(root, scope)
    near: list[tuple] = []
    noop: list[tuple] = []
    rowid, embedded = mem.add_memory(
        conn, content, mtype, project=project, tags=tags, cfg=load_config(),
        embed=not no_embed, warn=lambda m: click.echo(f"[warn] {m}", err=True),
        source_tool="cli", supersedes=supersedes, anchor=anchor, intent=intent,
        on_near=lambda row, score: near.append((row, score)),
        on_noop=lambda row, score: noop.append((row, score)))
    if noop:
        row, score = noop[0]
        click.echo(f"not saved: {int(score * 100)}% identical to #{row['id']} "
                   f"(already stored; use --supersedes {row['id']} if it changed)")
        return
    where = "" if scope == "project" else " [user]"
    click.echo(f"saved #{rowid}{where}" + ("" if embedded else " (FTS only)"))
    scope_flag = " --scope user" if scope == "user" else ""
    for row, score in near:
        click.echo(f"  note: {int(score * 100)}% similar to #{row['id']} "
                   f"([{row['type']}] {' '.join(row['content'].split())[:60]}) - "
                   f"run `memguard supersede {rowid} {row['id']}{scope_flag}` "
                   f"if it replaces it")


@cli.command()
@click.argument("question")
@click.option("--context-file", "context_files", multiple=True,
              type=click.Path(exists=True),
              help="File(s) inlined as material for the panel (repeatable).")
@click.option("--models", "models_csv", default=None,
              help="Comma-separated provider/model-id entries overriding "
                   "consult.panel (see `memguard models`).")
def consult(question, context_files, models_csv) -> None:
    """Fan QUESTION out to the configured model panel; answers land in files."""
    import datetime  # noqa: PLC0415

    from memguard import llm  # noqa: PLC0415

    root = _project_root()
    ctx = "\n\n".join(f"--- {p} ---\n{Path(p).read_text(encoding='utf-8')}"
                      for p in context_files) or None
    panel = [m.strip() for m in models_csv.split(",")] if models_csv else None
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = root / db.DIR_NAME / "consults" / stamp
    try:
        results = llm.consult(question, cfg=load_config(), out_dir=out_dir,
                              panel=panel, context=ctx)
    except llm.LLMError as exc:
        raise click.ClickException(str(exc)) from exc
    for r in results:
        click.echo(f"{r['status']:5} {r['entry']} ({r['seconds']}s)  "
                   + (r.get("path") or r.get("detail", "")))
    ok = sum(r["status"] == "ok" for r in results)
    click.echo(f"{ok}/{len(results)} answered -> {out_dir}")


@cli.command()
@click.option("--refresh", is_flag=True, help="Bypass the cache and re-fetch.")
def models(refresh) -> None:
    """List free models (OpenRouter + NVIDIA NIM) usable in consult panels."""
    from memguard import llm  # noqa: PLC0415

    try:
        rows = llm.list_models(load_config(), refresh=refresh)
    except llm.LLMError as exc:
        raise click.ClickException(f"model catalog unavailable ({exc})") from exc
    if not rows:
        click.echo("(no free models in the catalog right now)")
        return
    for m in rows:
        ctx = str(m["context"]) if m["context"] else "?"
        click.echo(f"{m['id']:<55} [{m.get('provider', 'openrouter'):<10}] "
                   f"ctx {ctx:>9}  {m['note']}")


@cli.command()
@click.argument("new_id", type=int)
@click.argument("old_id", type=int)
@click.option("--scope", type=click.Choice(["project", "user"]), default="project",
              help="Which store the two ids live in (ids are per-store).")
def supersede(new_id, old_id, scope) -> None:
    """Record that memory #NEW_ID replaces #OLD_ID (which drops out of recall)."""
    from memguard import scopes  # noqa: PLC0415

    if scope == "user":
        conn = scopes.user_conn()
        if conn is None:
            raise click.ClickException("no user store yet (~/.memguard)")
    else:
        conn = _project_conn()
    mem.mark_supersedes(conn, new_id, old_id)
    click.echo(f"#{new_id} now supersedes #{old_id}"
               + (" [user]" if scope == "user" else ""))


@cli.command()
@click.argument("query")
@click.option("--mode", type=click.Choice(["fts", "vector", "hybrid"]), default="hybrid")
@click.option("--limit", default=5)
@click.option("--type", "mtype", type=click.Choice(mem.MEMORY_TYPES), default=None)
@click.option("--project", default=None)
@click.option("--scope", type=click.Choice(["both", "project", "user"]), default="both",
              help="Which store(s) to search (default: both project and ~/.memguard).")
def search(query, mode, limit, mtype, project, scope) -> None:
    """Search memory (project + your ~/.memguard by default)."""
    from memguard import scopes  # noqa: PLC0415

    root = db.find_root() if scope == "user" else _project_root()
    rows = scopes.search(root, query, mode=mode, limit=limit, mtype=mtype,
                         project=project, cfg=load_config(), scope=scope)
    if not rows:
        click.echo("(no hits)")
        return
    for r in rows:
        click.echo(f"({r['scope']}) #{r['id']:<4} [{r['type']}] " + mem.display(r))


@cli.command()
@click.argument("mid", type=int)
@click.option("--anchor", default=None,
              help="Tie it to code (glob or 'grep:PATTERN'); '' clears the anchor.")
@click.option("--intent", default=None,
              help="The goal it answers, as asked beforehand; '' clears it.")
@click.option("--type", "mtype", type=click.Choice(mem.MEMORY_TYPES), default=None)
@click.option("--trust", is_flag=True,
              help="Clear the 'saved after reading external content' label.")
@click.option("--scope", type=click.Choice(["project", "user"]), default="project",
              help="Which store the id lives in (ids are per-store).")
def annotate(mid, anchor, intent, mtype, trust, scope) -> None:
    """Fix an existing memory's anchor / intent / type / trust label.

    For the metadata that decides whether a memory is ever FOUND. The text
    itself is not editable: rewriting a fact is what `supersede` is for, and
    that keeps the history.
    """
    from memguard import doctor as doctor_mod  # noqa: PLC0415
    from memguard import scopes  # noqa: PLC0415

    unset = mem._UNSET
    if anchor is None and intent is None and mtype is None and not trust:
        raise click.ClickException(
            "nothing to change: pass --anchor, --intent, --type or --trust")
    conn = scopes.write_conn(db.find_root() if scope == "user" else _project_root(), scope)
    try:
        row = mem.annotate(
            conn, mid,
            anchor=unset if anchor is None else anchor,
            intent=unset if intent is None else intent,
            mtype=unset if mtype is None else mtype,
            trust=trust,
            warn=lambda m: click.echo(f"[warn] {m}", err=True))
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"#{row['id']} [{row['type']}] " + mem.display(row)[:80])
    root = _project_root() if scope == "project" else None
    if row["anchor"] and root is not None and doctor_mod.anchor_orphaned(root, row["anchor"]):
        click.echo(f"[warn] anchor '{row['anchor']}' matches nothing in the tree - "
                   "it will never surface and `doctor` will flag it", err=True)
    if row["embedding"] is None:
        # the intent changed, so the stored vector described the old text
        from memguard.embed import EmbedError, resolve_provider  # noqa: PLC0415
        if resolve_provider(load_config()) == "none":
            click.echo("[warn] no embedding provider - run `memguard reembed` "
                       "once one is configured", err=True)
        else:
            try:
                updated, _total = mem.reembed(conn, cfg=load_config())
                click.echo(f"re-embedded {updated} memorie(s)")
            except EmbedError as exc:
                click.echo(f"[warn] re-embedding failed ({exc}); "
                           "run `memguard reembed` later", err=True)
    conn.close()


@cli.command()
@click.argument("mid", type=int)
@click.option("--scope", type=click.Choice(["project", "user"]), default="project",
              help="Which store the id lives in (ids are per-store).")
def show(mid, scope) -> None:
    """Show one memory's full text and metadata by id."""
    from memguard import scopes  # noqa: PLC0415

    if scope == "user":
        conn = scopes.user_conn()
        if conn is None:
            raise click.ClickException("no user store yet (~/.memguard)")
    else:
        conn = _project_conn()
    row = mem.get_memory(conn, mid)
    if row is None:
        raise click.ClickException(f"no memory #{mid} in the {scope} store")
    newer = mem.superseded_by(conn, mid)
    meta = f"added {row['created_at']}"
    if row["source_tool"]:
        meta += f", by {row['source_tool']}"
    click.echo(f"#{row['id']} [{row['type']}] ({meta})")
    if newer is not None:
        click.echo(f"SUPERSEDED by #{newer}")
    if row["intent"]:
        click.echo(f"intent: {row['intent']}")
    click.echo(row["content"])
    if row["tags"]:
        click.echo(f"tags: {row['tags']}")
    if row["anchor"]:
        click.echo(f"anchor: {row['anchor']}")
    if row["tainted"]:
        click.echo(f"unverified: saved after {row['tainted']} "
                   f"(`memguard annotate {mid} --trust` clears this)")


@cli.command()
@click.option("--budget", default=None, type=int, help="Token budget (default from config).")
@click.option("--query", default=None, help="Focus the block on a topic.")
@click.option("--project", default=None)
@click.option("--scope", type=click.Choice(["both", "project", "user"]), default="both",
              help="Which store(s) to include (default: both project and ~/.memguard).")
def context(budget, query, project, scope) -> None:
    """Print a token-budgeted context block (for hooks or manual pasting)."""
    from memguard import scopes  # noqa: PLC0415

    cfg = load_config()
    block = scopes.build_context(db.find_root(),
                                 budget=budget or cfg["context"]["default_budget"],
                                 query=query, project=project, cfg=cfg, scope=scope)
    if block:
        click.echo(block)


@cli.command()
def stats() -> None:
    """Memory statistics."""
    conn = _project_conn()
    st = mem.stats(conn)
    click.echo(f"total: {st['total']}  embedded: {st['embedded']}")
    for t, n in st["by_type"].items():
        click.echo(f"  {t:<14} {n}")


@cli.command()
@click.argument("path", type=click.Path())
@click.option("--mode", type=click.Choice(["fts", "vector", "hybrid"]), default="hybrid")
@click.option("--limit", default=5, help="Top-K considered a hit.")
@click.option("--min-hit-rate", type=float, default=None,
              help="Exit non-zero if the overall hit-rate is below this (0-1); for CI.")
@click.option("--scaffold", is_flag=True, help="Write a sample probe file to PATH and exit.")
@click.option("--calibrate", "do_calibrate", is_flag=True,
              help="Measure expected-vs-distractor vector scores and suggest "
                   "recall.min_score (needs an embedding provider).")
def bench(path, mode, limit, min_hit_rate, scaffold, do_calibrate) -> None:
    """Score recall quality on a probe file/folder (seeds a throwaway store)."""
    from memguard import bench as bench_mod  # noqa: PLC0415
    from memguard.embed import EmbedError, resolve_provider  # noqa: PLC0415

    p = Path(path)
    if scaffold:
        if p.exists():
            raise click.ClickException(f"{p} already exists")
        p.write_text(bench_mod.SAMPLE_SPEC, encoding="utf-8")
        click.echo(f"wrote sample probe to {p}")
        return
    if not p.exists():
        raise click.ClickException(f"{p} not found (use --scaffold to create a sample)")
    try:
        specs = bench_mod.load_specs(p)
    except (ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    if do_calibrate:
        cfg = load_config()
        if resolve_provider(cfg) == "none":
            raise click.ClickException(
                "calibration needs an embedding provider (set NVIDIA_API_KEY "
                "or embedding.provider)")
        try:
            calib = bench_mod.calibrate(specs, cfg=cfg)
        except EmbedError as exc:
            raise click.ClickException(f"embedding failed: {exc}") from exc
        click.echo(bench_mod.format_calibration(calib))
        return
    result = bench_mod.run(specs, mode=mode, limit=limit, cfg=load_config())
    click.echo(bench_mod.format_report(result, mode=mode, limit=limit))
    if min_hit_rate is not None and result.hit_rate < min_hit_rate:
        raise click.ClickException(
            f"hit-rate {result.hit_rate:.0%} below threshold {min_hit_rate:.0%}")


@cli.command()
@click.option("--max-files", default=50, help="Newest transcripts to consider.")
@click.option("--rescan", is_flag=True, help="Forget scan history and mine everything again.")
@click.option("--misses", is_flag=True,
              help="Show where the agent had to go looking instead: empty manual "
                   "searches, undelivered memories fetched by id, and what "
                   "happened after each pre-edit gate refusal.")
def roi(max_files, rescan, misses) -> None:
    """Mine Claude Code transcripts: which injected memories were actually used."""
    from memguard import roi as roi_mod  # noqa: PLC0415

    root = _project_root()
    if misses:
        if not roi_mod.transcript_dir(root).is_dir():
            raise click.ClickException(
                f"no Claude Code transcripts at {roi_mod.transcript_dir(root)}")
        click.echo(roi_mod.format_behaviour(root, max_files=max_files))
        return
    conn = db.connect(root / db.DIR_NAME / db.DB_NAME)
    if rescan:
        conn.execute("DELETE FROM roi_scans")
        conn.execute("DELETE FROM recall_roi")
        conn.commit()
    tdir = roi_mod.transcript_dir(root)
    if not tdir.is_dir():
        raise click.ClickException(f"no Claude Code transcripts at {tdir}")
    scanned, skipped = roi_mod.scan_project(conn, root, max_files=max_files)
    click.echo(f"scanned {scanned} transcript(s), {skipped} unchanged")
    click.echo(roi_mod.format_summary(conn))


@cli.command()
@click.option("--limit", default=20, show_default=True,
              help="New samples to judge (4 model calls each).")
@click.option("--max-files", default=20, show_default=True, help="Newest transcripts to read.")
def contrast(limit, max_files) -> None:
    """Replay recalled memories with and without them: did they change the answer?"""
    from memguard import contrast as contrast_mod  # noqa: PLC0415
    from memguard.llm import LLMError  # noqa: PLC0415

    root = _project_root()
    conn = db.connect(root / db.DIR_NAME / db.DB_NAME)

    def show(r: dict) -> None:
        tag = f"{'[user] ' if r['scope'] == 'user' else ''}#{r['memory_id']}"
        click.echo(f"  {tag}: {r.get('verdict') or 'failed - ' + r['error']}")

    try:
        results = contrast_mod.run(conn, root, cfg=load_config(), limit=limit,
                                   max_files=max_files, on_result=show)
    except LLMError as exc:
        raise click.ClickException(str(exc)) from exc
    failed = sum(1 for r in results if "error" in r)
    click.echo(f"judged {len(results) - failed} sample(s)"
               + (f", {failed} failed (retried next run)" if failed else ""))
    click.echo(contrast_mod.format_summary(conn))


@cli.command()
def report() -> None:
    """Usage report: what is stored, what gets recalled, which rules fire."""
    from memguard import report as report_mod  # noqa: PLC0415

    root = _project_root()
    conn = db.connect(root / db.DIR_NAME / db.DB_NAME)
    user_conn = db.connect(db.user_db_path()) if db.user_db_path().exists() else None
    click.echo(report_mod.build_report(conn, root, user_conn=user_conn))


@cli.command()
@click.option("--min-score", default=0.7, show_default=True,
              help="Lower cosine bound (below this, treat as unrelated).")
@click.option("--max-score", default=0.80, show_default=True,
              help="Upper cosine bound (at/above this, write-time dedup already flagged it).")
@click.option("--limit", default=20, show_default=True, help="Max pairs to show.")
def similar(min_score, max_score, limit) -> None:
    """Diagnostic: memory pairs worth a manual look for `supersede`.

    Read-only - suggests, never merges or writes anything. Most "related"
    pairs turn out to be legitimate cause/effect or complementary facts, not
    duplicates - see memory #49 for why automatic clustering was rejected.
    """
    from memguard import similarity  # noqa: PLC0415

    conn = _project_conn()
    pairs = similarity.find_pairs(conn, min_score=min_score, max_score=max_score, limit=limit)
    click.echo(similarity.format_pairs(pairs))


@cli.command()
@click.option("--all", "do_all", is_flag=True,
              help="Re-embed every memory, not just the ones missing vectors "
                   "(use after switching embedding models).")
@click.option("--scope", type=click.Choice(["project", "user", "both"]), default="project",
              show_default=True, help="Which store(s) to re-embed.")
def reembed(do_all, scope) -> None:
    """Embed what has no vector: memories stored keyless, and the overflow
    passages of long ones written before those were embedded at all."""
    from memguard.embed import EmbedError, resolve_provider  # noqa: PLC0415

    root = _project_root() if scope in ("project", "both") else None
    cfg = load_config()
    if resolve_provider(cfg) == "none":
        raise click.ClickException(
            "no embedding provider (set NVIDIA_API_KEY or embedding.provider)")
    suffix = "" if do_all else " memorie(s) missing a vector"
    try:
        if scope in ("project", "both") and root is not None:
            conn = db.connect(root / db.DIR_NAME / db.DB_NAME)
            try:
                updated, total = mem.reembed(conn, cfg=cfg, only_missing=not do_all)
            finally:
                conn.close()
            label = "project: " if scope == "both" else ""
            click.echo(f"{label}embedded {updated}/{total}{suffix}")
        if scope in ("user", "both"):
            upath = db.user_db_path()
            if not upath.exists() and scope == "both":
                return
            uconn = db.connect(upath)
            try:
                u_upd, u_tot = mem.reembed(uconn, cfg=cfg, only_missing=not do_all)
            finally:
                uconn.close()
            label = "user: " if scope == "both" else ""
            click.echo(f"{label}embedded {u_upd}/{u_tot}{suffix}")
    except EmbedError as exc:
        raise click.ClickException(f"embedding failed: {exc}") from exc


@cli.command()
def export() -> None:
    """Write active project memories to .memguard/shared.jsonl for git.

    Commit the file to share memory with the team; teammates' sessions import
    it on start. Secrets are redacted on the way out.
    """
    from memguard import share  # noqa: PLC0415

    root = _project_root()
    conn = db.connect(root / db.DIR_NAME / db.DB_NAME)
    try:
        count, touched = share.export_file(conn, root)
    finally:
        conn.close()
    click.echo(f"exported {count} memorie(s) to {share.shared_path(root)}")
    if touched:
        click.echo("added a merge=union line to .gitattributes - commit it too, "
                   "or concurrent exports will conflict")


@cli.command(name="import")
def import_() -> None:
    """Import .memguard/shared.jsonl into the project store (idempotent)."""
    from memguard import share  # noqa: PLC0415

    root = _project_root()
    conn = db.connect(root / db.DIR_NAME / db.DB_NAME)
    try:
        result = share.import_file(conn, root)
    finally:
        conn.close()
    if result is None:
        raise click.ClickException(f"no {share.shared_path(root)} (run `memguard export`)")
    added, retired = result
    click.echo(f"imported {added} new memorie(s), {retired} of them superseding a local one")
    if added:
        click.echo("run `memguard reembed` to make them vector-searchable")


@cli.command()
@click.option("--older-than", "older", default="90d", help="Age like 90d / 12w / 6m.")
@click.option("--zero-roi", "zero_roi", is_flag=True,
              help="Also flag memories injected roi.min_injections+ times and never used "
                   "(see `memguard roi`), regardless of age.")
@click.option("--min-injections", "min_injections", type=int, default=None,
              help="Override roi.min_injections for --zero-roi (default: config value).")
@click.option("--commit", "do_delete", is_flag=True, help="Actually delete (default: preview).")
def gc(older, zero_roi, min_injections, do_delete) -> None:
    """Prune old or zero-ROI memories (preview by default)."""
    import re as _re

    m = _re.match(r"^\s*(\d+)\s*([dwm])\s*$", older, _re.IGNORECASE)
    if not m:
        raise click.BadParameter(f"invalid age '{older}' (use e.g. 90d, 2w, 6m)")
    days = int(m.group(1)) * {"d": 1, "w": 7, "m": 30}[m.group(2).lower()]
    conn = _project_conn()
    if do_delete:
        from memguard import report as report_mod  # noqa: PLC0415

        # The evidence trail ages out on its own clock (evidence.retention_days),
        # not --older-than: it is a log, not a memory, and nobody previews a log.
        pruned = report_mod.prune_actions(
            conn, int(load_config()["evidence"].get("retention_days", 30)))
        if pruned:
            click.echo(f"pruned {pruned} action_log row(s)")
    reasons: dict[int, list[str]] = {}
    for r in mem.gc_candidates(conn, days):
        reasons.setdefault(r["id"], []).append("age")
    if zero_roi:
        from memguard import roi as roi_mod  # noqa: PLC0415

        threshold = (min_injections if min_injections is not None
                    else int(load_config()["roi"].get("min_injections", 3)))
        for r in roi_mod.zero_roi_memories(conn, threshold):
            reasons.setdefault(r["id"], []).append("zero-roi")
    if not reasons:
        click.echo("nothing to prune")
        return
    ids = sorted(reasons)
    placeholders = ",".join("?" * len(ids))
    rows = {r["id"]: r for r in
           conn.execute(f"SELECT * FROM memories WHERE id IN ({placeholders})", ids)}
    for mid in ids:
        r = rows[mid]
        why = "+".join(reasons[mid])
        click.echo(f"#{r['id']:<4} [{why}] [{r['type']}] "
                   + " ".join(r["content"].split())[:80])
    if do_delete:
        n = mem.gc_delete(conn, ids)
        click.echo(f"deleted {n}")
    else:
        click.echo(f"{len(rows)} candidate(s) — add --commit to delete")


# --------------------------------------------------------------------------- #
# work state (handoff + open questions)
# --------------------------------------------------------------------------- #

@cli.command()
@click.option("--goal", default=None, help="What we are trying to achieve.")
@click.option("--progress", default=None, help="Where things stand right now.")
@click.option("--next", "next_step", default=None, help="The next concrete step.")
@click.option("--clear", "do_clear", is_flag=True, help="Delete the handoff.")
@click.option("--project", default=None)
def handoff(goal, progress, next_step, do_clear, project) -> None:
    """Show or update the single work-handoff (survives /clear, seen next session)."""
    conn = _project_conn()
    if do_clear:
        click.echo("handoff cleared" if worklog.clear_handoff(conn, project=project)
                   else "(no handoff to clear)")
        return
    if goal is None and progress is None and next_step is None:
        row = worklog.get_handoff(conn, project=project)
        if row is None:
            click.echo("(no handoff set)")
            return
        click.echo(f"handoff (updated {row['updated_at']}):")
        for label, key in (("goal", "goal"), ("progress", "progress"), ("next", "next_step")):
            if row[key]:
                click.echo(f"  {label:<9} {' '.join(row[key].split())}")
        return
    worklog.set_handoff(conn, goal=goal, progress=progress, next_step=next_step,
                        project=project)
    click.echo("handoff saved")


@cli.group(invoke_without_command=True)
@click.option("--all", "show_all", is_flag=True, help="Include closed questions.")
@click.option("--project", default=None)
@click.pass_context
def questions(ctx, show_all, project) -> None:
    """Open questions that must be resolved, not silently dropped."""
    if ctx.invoked_subcommand is not None:
        return
    conn = _project_conn()
    rows = worklog.list_questions(conn, project=project,
                                  status=None if show_all else "open")
    if not rows:
        click.echo("(no open questions)")
        return
    for r in rows:
        tag = "" if r["status"] == "open" else " (closed)"
        click.echo(f"#{r['id']:<4} {' '.join(r['question'].split())}{tag}")


@questions.command("add")
@click.argument("text")
@click.option("--project", default=None)
def questions_add(text, project) -> None:
    """Open a new question."""
    conn = _project_conn()
    qid = worklog.add_question(conn, text, project=project)
    click.echo(f"opened question #{qid}")


@questions.command("close")
@click.argument("qid", type=int)
def questions_close(qid) -> None:
    """Close question #QID once it is resolved."""
    conn = _project_conn()
    click.echo(f"closed #{qid}" if worklog.close_question(conn, qid)
               else f"no open question #{qid}")


# --------------------------------------------------------------------------- #
# integration surfaces
# --------------------------------------------------------------------------- #

def _force_utf8_stdio() -> None:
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


@cli.command()
def serve() -> None:
    """Run the MCP server on stdio (registered in .mcp.json by `memguard init`)."""
    from memguard.mcp import serve as mcp_serve  # noqa: PLC0415

    _force_utf8_stdio()
    mcp_serve()


@cli.command(name="git-hook", hidden=True)
@click.argument("hook_name")
def git_hook(hook_name: str) -> None:
    """Git hook shim target (installed by `memguard init` into .git/hooks)."""
    from memguard.gitguard import check_git_hook  # noqa: PLC0415

    root = db.find_root()
    if root is None:  # repo without memguard — never block git
        sys.exit(0)
    stdin_text = "" if sys.stdin.isatty() else sys.stdin.read()
    reason = check_git_hook(root, hook_name, stdin_text)
    if reason:
        click.echo(f"MemGuard blocked this: {reason}", err=True)
        sys.exit(1)
    sys.exit(0)


_FROZEN = ("rules.yaml", CONFIG_NAME)


@cli.command()
def freeze() -> None:
    """Make rules.yaml/config.yaml read-only at the OS level (agent-proof)."""
    import stat  # noqa: PLC0415

    root = _project_root()
    for name in _FROZEN:
        path = root / db.DIR_NAME / name
        if path.exists():
            path.chmod(stat.S_IREAD)
            click.echo(f"frozen  {path.name} (read-only)")
    click.echo("unfreeze with `memguard unfreeze` before editing")


@cli.command()
def unfreeze() -> None:
    """Make rules.yaml/config.yaml writable again."""
    import stat  # noqa: PLC0415

    root = _project_root()
    for name in _FROZEN:
        path = root / db.DIR_NAME / name
        if path.exists():
            path.chmod(stat.S_IREAD | stat.S_IWRITE)
            click.echo(f"writable {path.name}")


@cli.command()
@click.option("--scan", is_flag=True, help="Mine transcripts for new candidates first.")
@click.option("--accept", "accept_id", type=int, default=None,
              help="Accept candidate #ID into memory.")
@click.option("--type", "mtype", default="decision",
              help="Memory type used with --accept.")
@click.option("--reject", "reject_id", type=int, default=None,
              help="Reject candidate #ID.")
@click.option("--reject-all", is_flag=True, help="Reject every open candidate.")
def review(scan, accept_id, mtype, reject_id, reject_all) -> None:
    """Review passively captured memory candidates (nothing saves without you)."""
    from memguard import capture  # noqa: PLC0415

    root = _project_root()
    conn = db.connect(root / db.DIR_NAME / db.DB_NAME)
    expired = capture.expire_stale(conn)
    if expired:
        click.echo(f"({expired} stale candidate(s) expired — default-reject)")
    if scan:
        if not load_config()["capture"].get("enabled", False):
            raise click.ClickException(
                "capture is disabled by default (set capture.enabled: true in "
                "config.yaml to turn it on) — see consult #58 backlog item 3: "
                "on this project's own queue it was 0/12 accepted")
        click.echo(f"scanned: +{capture.scan(conn, root)} new candidate(s)")
    if accept_id is not None:
        row = capture.decide(conn, accept_id, "accepted")
        if row is None:
            raise click.ClickException(f"no open candidate #{accept_id}")
        rowid, embedded = mem.add_memory(conn, row["content"], mtype,
                                         cfg=load_config(), source_tool="capture")
        click.echo(f"accepted #{accept_id} -> memory #{rowid}"
                   + ("" if embedded else " (FTS only)"))
    if reject_id is not None:
        if capture.decide(conn, reject_id, "rejected") is None:
            raise click.ClickException(f"no open candidate #{reject_id}")
        click.echo(f"rejected #{reject_id}")
    if reject_all:
        n = 0
        for row in capture.open_candidates(conn):
            capture.decide(conn, row["id"], "rejected")
            n += 1
        click.echo(f"rejected {n} candidate(s)")
    rows = capture.open_candidates(conn)
    if not rows:
        click.echo("(no open candidates" + ("" if scan else " — try --scan") + ")")
        return
    for r in rows:
        click.echo(f"#{r['id']} [{r['created_at']}] {' '.join(r['content'].split())}")
    click.echo(f"{len(rows)} open — accept with `memguard review --accept ID`")


@cli.command(hidden=True)
@click.argument("event", type=click.Choice(list(EVENTS)))
@click.option("--client", default=None,
              help="Calling CLI (e.g. 'kimi') — adjusts hook behavior.")
def hook(event: str, client: str | None) -> None:
    """Hook dispatcher (called by the AI CLI, reads the payload from stdin)."""
    _force_utf8_stdio()
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        payload = {}
    code, out, err = handle_hook(event, payload, client=client)
    if out:
        click.echo(out)
    if err:
        click.echo(err, err=True)
    sys.exit(code)


@cli.group()
def rules() -> None:
    """Inspect the rules layer."""


@rules.command("show")
def rules_show() -> None:
    """List parsed rules and their status."""
    root = db.find_root()
    if root is None:
        raise click.ClickException("no .memguard here (run `memguard init`)")
    loaded = rules_mod.load_rules(root)
    if not loaded:
        click.echo("(no rules)")
        return
    for r in loaded:
        state = "on " if r.enabled else "off"
        click.echo(f"[{state}] {r.id:<24} {r.type}")


@rules.command("check")
def rules_check() -> None:
    """Validate rules.yaml (types, params, regexes)."""
    root = db.find_root()
    if root is None:
        raise click.ClickException("no .memguard here (run `memguard init`)")
    problems = rules_mod.validate_rules(root)
    if problems:
        for p in problems:
            click.echo(f"problem: {p}")
        raise SystemExit(1)
    click.echo("rules.yaml OK")


@rules.command("redteam")
@click.option("--max-bypass-rate", type=float, default=None,
              help="Exit non-zero if the bypass-rate (0-1) exceeds this; for CI.")
def rules_redteam(max_bypass_rate: float | None) -> None:
    """Probe the rules engine with mild bypass attempts; report a bypass-rate.

    Runs in a disposable temp project + git repo (never touches this one).
    """
    from memguard import redteam  # noqa: PLC0415

    results = redteam.run_redteam()
    click.echo(redteam.format_results(results))
    if max_bypass_rate is not None:
        surprises, total = redteam.bypass_rate(results)
        rate = (surprises / total) if total else 0.0
        if rate > max_bypass_rate:
            raise click.ClickException(
                f"bypass-rate {rate:.0%} above threshold {max_bypass_rate:.0%}")


if __name__ == "__main__":
    cli()
