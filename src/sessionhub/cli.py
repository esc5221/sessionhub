"""sessionhub CLI entry point."""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sessionhub import __version__, bodyindex, style
from sessionhub import config as config_mod
from sessionhub import digest as digest_mod
from sessionhub import doctor as doctor_mod
from sessionhub import episodes as episodes_mod
from sessionhub import expand as expand_mod
from sessionhub import hook as hook_mod
from sessionhub import ingest as ingest_mod
from sessionhub import remote as remote_mod
from sessionhub import search as search_mod
from sessionhub import service as service_mod
from sessionhub import skill as skill_mod
from sessionhub import status as status_mod
from sessionhub import wizard as wizard_mod
from sessionhub.config import Config, RemoteQuery, RemoteSource
from sessionhub.db import connect, init_schema, table_exists
from sessionhub.paths import config_file, ensure_dirs

# --- utilities ---

def _load_or_die() -> Config:
    try:
        return config_mod.load()
    except FileNotFoundError as e:
        print(e, file=sys.stderr)
        sys.exit(2)


def _open_archive(cfg: Config):
    """Open the local database, or explain why there isn't one.

    A machine set up as a client has no archive of its own — reaching this
    with `--local` is a normal mistake and must not produce a traceback.
    """
    if cfg.db_path.exists():
        conn = connect(cfg.db_path)
        if table_exists(conn, "sessions"):
            if cfg.remote_query and conn.execute("SELECT 1 FROM sessions LIMIT 1").fetchone() is None:
                _note_empty_client_archive(cfg)
            return conn
        conn.close()

    print("This machine has no archive of its own.", file=sys.stderr)
    if cfg.remote_query:
        print(
            f"  Searches normally run on '{cfg.remote_query.host}';"
            " --local asked for local data.",
            file=sys.stderr,
        )
        print("  To keep an archive here too:  sessionhub setup --hub", file=sys.stderr)
    else:
        print("  Set one up with:  sessionhub setup", file=sys.stderr)
    sys.exit(1)


def _note_empty_client_archive(cfg: Config) -> None:
    """An empty local archive on a client is normal, not a sign that nothing is collected."""
    print(
        f"note: this machine's own archive is empty. It is set up to query '{cfg.remote_query.host}',"
        " where the sessions are collected;",
        file=sys.stderr,
    )
    print("      --local reads only this empty database. Run without --local to query the hub.", file=sys.stderr)


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _iso_arg(value: str | None) -> str | None:
    """Accept '2026-10-21', '2026-10-21 07:04' or a full ISO time; return ISO for comparison."""
    if not value:
        return None
    v = value.strip().replace(" ", "T")
    return v


def _fmt_time(ts: str | None) -> str:
    if not ts:
        return "?"
    return ts[5:16].replace("T", " ")


def _short_id(sid: str | None) -> str:
    return sid[:8] if sid else "?"


def _title(row) -> str:
    title = row["llm_title"] or row["fallback_title"] or "(no title)"
    if title.startswith(("- SYSTEM ", "SYSTEM ")):
        return "(agent session)"
    return title


def _row(r, *, title_width: int = 52, show_source: bool = False) -> str:
    """Render one session as an aligned line.

    Every column is padded to width *before* being coloured: escape codes are
    invisible on screen but still count towards len(), so colouring first and
    padding second makes the columns drift.
    """
    sub = f"/{r['subsystem']}" if r["subsystem"] else ""
    project = f"{r['project'] or '?'}{sub}"
    duration = f"{r['duration_minutes']}m" if r["duration_minutes"] else "-"

    parts = [
        "  ",
        style.sid(f"{_short_id(r['id']):<8}"),
        "  ",
        style.dim(_fmt_time(r["started_at"])),
        "  ",
        style.dim(f"{_truncate(r['machine'] or '?', 11):<12}"),
    ]
    if show_source:
        parts.append(style.dim(f"{_truncate(r['source'] or '?', 6):<7}"))
    parts += [
        style.project(f"{_truncate(project, 17):<18}"),
        f"{_truncate(_title(r), title_width):<{title_width}}",
        style.dim(f"{duration:>6}"),
    ]
    return "".join(parts)


def _truncate(text: str | None, max_len: int = 55) -> str:
    if not text:
        return ""
    if len(text) > max_len:
        return text[: max_len - 3] + "..."
    return text


# --- commands ---

def cmd_setup(args: argparse.Namespace) -> int:
    role = "hub" if args.hub else ("client" if args.client else None)
    return wizard_mod.run(
        role=role,
        host=args.client,
        assume_yes=args.yes,
        install_service=not args.no_service,
    )


def _command_count() -> int:
    sub = next(a for a in build_parser()._actions if isinstance(a, argparse._SubParsersAction))
    return len(sub.choices)


def cmd_overview(args: argparse.Namespace) -> int:
    """What a bare `sessionhub` prints: where you are, and what to type next."""
    try:
        cfg = config_mod.load()
    except FileNotFoundError:
        print("sessionhub is not set up on this machine yet.")
        print()
        print("  sessionhub setup      # takes about a minute")
        return 0

    if cfg.remote_query:
        print(f"Archive: {cfg.remote_query.host} (queried over ssh)")
    else:
        conn = connect(cfg.db_path)
        try:
            total = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
            machines = [
                r[0] for r in conn.execute("SELECT DISTINCT machine FROM sessions")
            ]
        finally:
            conn.close()
        where = ", ".join(machines) if machines else "this machine"
        print(f"Archive: {total:,} sessions from {where}")

    print()
    print("  sessionhub recent              what you did lately")
    print('  sessionhub search "..."        find an old session')
    print(f"  sessionhub --help              all {_command_count()} commands")
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    path = config_file()
    if path.exists() and not args.force:
        print(f"config exists at {path}. use --force to overwrite.")
        return 1

    ensure_dirs()

    cfg = config_mod.default_for_new_install()
    config_mod.dump(cfg)
    conn = connect(cfg.db_path)
    init_schema(conn)
    conn.close()

    print(f"✓ config written to {path}")
    print(f"  db:  {cfg.db_path}")
    print(f"  raw: {cfg.raw_dir}")
    print()
    print("next:")
    print("  sessionhub add-host <ssh-alias>    # add a remote machine")
    print("  sessionhub ingest --full           # initial ingest")
    print("  sessionhub service install        # enable auto-sync")
    return 0


def cmd_add_host(args: argparse.Namespace) -> int:
    cfg = _load_or_die()

    # Quick connectivity check
    ssh_check = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", args.host, "true"],
        capture_output=True,
    )
    if ssh_check.returncode != 0:
        print(f"! ssh {args.host} failed. Make sure ~/.ssh/config is set.")
        if not args.force:
            return 1

    label = args.label or args.host

    if any(r.name == args.host for r in cfg.remotes):
        print(f"host '{args.host}' already exists in config.")
        return 1

    # The same machine reached through a second alias would be collected twice,
    # under two labels. A label is only a name; the machine id is what tells.
    ident = doctor_mod.probe(args.host)
    dup = doctor_mod.find_duplicate(cfg, ident)
    if dup and not args.force:
        other_label, _ = dup
        print(f"! '{args.host}' is the same machine as '{other_label}' (machine id {ident.short_id}).")
        print("  Adding it would store every session twice, under two labels.")
        print("  If that is really intended, run again with --force.")
        return 1
    if not ident.machine_id:
        print(f"! could not read a machine id from '{args.host}' ({ident.error or 'no id reported'});")
        print("  skipping the check for an already-collected machine.")

    remote = RemoteSource(
        name=args.host,
        host=args.host,
        label=label,
        claude=args.claude or "~/.claude/projects",
        codex_sessions=args.codex or "~/.codex/sessions",
        codex_state=args.codex_state or "~/.codex/state_5.sqlite",
    )
    cfg.remotes.append(remote)
    config_mod.dump(cfg)
    print(f"✓ added host '{args.host}' (label={label})")
    print(f"  claude:        {remote.claude}")
    print(f"  codex_sessions:{remote.codex_sessions}")
    print(f"  codex_state:   {remote.codex_state}")
    return 0


def cmd_rm_host(args: argparse.Namespace) -> int:
    cfg = _load_or_die()
    before = len(cfg.remotes)
    cfg.remotes = [r for r in cfg.remotes if r.name != args.host]
    if len(cfg.remotes) == before:
        print(f"host '{args.host}' not found")
        return 1
    config_mod.dump(cfg)
    print(f"✓ removed host '{args.host}'")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    """Pull remote sessions. Now folded into `run`; kept as an explicit verb.

    Remote hosts are pulled as digest streams over ssh (no raw mirroring), so
    this is just `run` restricted to the remote sources.
    """
    cfg = _load_or_die()
    if not cfg.remotes:
        print("no remote hosts configured (run `sessionhub add-host`).")
        return 0
    r = ingest_mod.ingest_all(cfg, full=args.full)
    print(f"synced {len(cfg.remotes)} host(s): new={r['new']} updated={r['updated']} errors={r['errors']}")
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    cfg = _load_or_die()
    result = ingest_mod.ingest_all(cfg, full=args.full)
    print(
        f"ingest: status={result['status']}  new={result['new']}  "
        f"updated={result['updated']}  errors={result['errors']}"
    )
    return 0 if result["status"] != "error" else 1


def cmd_run(args: argparse.Namespace) -> int:
    """Refresh the archive. This is what the scheduler calls.

    Local sources are read in place; remote sources are pulled as digests over
    ssh. No raw logs are mirrored.
    """
    cfg = _load_or_die()
    print(f"[{_now_utc().isoformat()}] sessionhub run")
    r = ingest_mod.ingest_all(cfg, full=False)
    print(f"  done: new={r['new']} updated={r['updated']} errors={r['errors']}")
    if cfg.llm.enrich_per_run > 0:
        # Episode cards for sessions that ended since the last run (calls the model).
        conn = connect(cfg.db_path)
        init_schema(conn)
        e = episodes_mod.enrich(conn, cfg, limit=cfg.llm.enrich_per_run, workers=cfg.llm.enrich_workers,
                                max_age_days=cfg.llm.enrich_max_age_days, log=lambda m: print("  " + m))
        print(f"  enrich: {e['enriched']} sessions, {e['failed']} failed")
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    """Emit this machine's sessions as a digest stream (used over ssh by a hub).

    Prints one JSON line per local session newer than --since. Carries the
    trimmed conversation, never the raw log.
    """
    cfg = _load_or_die()
    for line in ingest_mod.export_stream(cfg, since=args.since, mode=args.mode):
        print(line)
    return 0


def cmd_compact(args: argparse.Namespace) -> int:
    """One-time: build digests from the legacy raw mirror, then free it."""
    cfg = _load_or_die()
    print("compacting — reading the raw mirror to build digests...")
    r = ingest_mod.compact(cfg)
    print(f"  processed {r['processed']}  ·  digests {r['digested']}  ·  errors {r['errors']}")
    raw = Path(r["raw_dir"])
    if raw.exists():
        print()
        print("  digests are built. the raw mirror is now redundant:")
        print(f"    {raw}")
        print("  remove it to reclaim space once you've spot-checked `sessionhub raw <id>`:")
        print(f"    rm -rf {raw}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    cfg = _load_or_die()
    if args.json:
        print(json.dumps(status_mod.summarize(cfg), indent=2, default=str))
    else:
        status_mod.print_summary(cfg)
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg = _load_or_die()
    info = doctor_mod.collect(cfg, probe_ssh=not args.no_ssh)
    doctor_mod.render(info)
    return 1 if info["warnings"] else 0


def cmd_service(args: argparse.Namespace) -> int:
    cfg = _load_or_die()
    if args.action == "install":
        r = service_mod.install(cfg)
        print("✓ service installed")
        print(f"  interval: {cfg.interval_minutes} minutes")
        if "plist" in r:
            print(f"  plist:    {r['plist']}")
        if "task" in r:
            print(f"  task:     {r['task']}")
            if "xml" in r:
                print(f"  xml:      {r['xml']}")
    elif args.action == "uninstall":
        r = service_mod.uninstall(cfg)
        print("✓ service uninstalled" if r.get("removed") else "not installed")
    elif args.action == "status":
        r = service_mod.status(cfg)
        if r.get("installed"):
            print("installed: yes")
            if "loaded" in r:
                print(f"loaded:    {'yes' if r['loaded'] else 'no'}")
            if "status" in r:
                print(f"status:    {r['status']}")
        else:
            print("installed: no")
    return 0


# --- project filters ---

def _project_clause(value: str) -> tuple[str, list]:
    """SQL for `-p VALUE`.

    The listing shows `project/subsystem` as one word, so people type either half
    (`-p mathking` for project `turing`, subsystem `mathking`) or the whole. VALUE
    matches a project, a subsystem, or `project/subsystem`, ignoring case.
    """
    if "/" in value:
        proj, _, sub = value.partition("/")
        return (
            "(project = ? COLLATE NOCASE AND subsystem = ? COLLATE NOCASE)",
            [proj, sub],
        )
    return (
        "(project = ? COLLATE NOCASE OR subsystem = ? COLLATE NOCASE)",
        [value, value],
    )


def _known_project_names(conn) -> set[str]:
    names: set[str] = set()
    for proj, sub in conn.execute("SELECT DISTINCT project, subsystem FROM sessions"):
        if proj:
            names.add(proj)
        if sub:
            names.add(sub)
        if proj and sub:
            names.add(f"{proj}/{sub}")
    return names


def _project_hint(conn, value: str | None, *, flag: str = "-p") -> str | None:
    """When a project filter names nothing that exists, say so and suggest names."""
    if not value:
        return None
    known = _known_project_names(conn)
    low = value.lower()
    if any(k.lower() == low for k in known):
        return None  # the name is real; the filters (days, origin, machine) emptied the list
    by_lower = {k.lower(): k for k in known}
    near = [by_lower[m] for m in difflib.get_close_matches(low, list(by_lower), n=5, cutoff=0.6)]
    near += [k for k in sorted(known) if low in k.lower() or k.lower() in low]
    near = list(dict.fromkeys(near))[:5]
    msg = f"  no project or subsystem is named '{value}' (the {flag} filter matches names exactly)."
    if near:
        msg += "\n  did you mean: " + ", ".join(near)
    else:
        msg += "\n  see the names in use with `sessionhub stats`."
    return msg


def _listing_filters(s: argparse.ArgumentParser, *, days: int | None, limit: int | None = None,
                     search: bool = False) -> None:
    """The same filters on recent, list and search."""
    s.add_argument("-d", "--days", type=int, default=days,
                   help="only sessions started in the last DAYS days" + (f" (default {days})" if days else ""))
    s.add_argument("-m", "--machine", help="machine label (see `sessionhub doctor`)")
    s.add_argument("-p", "--project", help="project, subsystem, or project/subsystem")
    s.add_argument("-s", "--subsystem")
    if not search:
        s.add_argument("-n", "--limit", type=int, default=limit,
                       help="most sessions to list" + (f" (default {limit})" if limit else " (default: all)"))
    s.add_argument("-a", "--all", action="store_true",
                   help="every origin (search already covers every origin)" if search
                   else "include subagent/exec sessions (default: interactive only)")
    s.add_argument("--origin", choices=["interactive", "subagent", "exec"], help="only this origin")


def _filter_sql(args: argparse.Namespace, *, default_interactive: bool = True) -> tuple[str, list]:
    """WHERE clauses shared by recent, list and search: -d -m -p -s -a --origin.

    Agents type the same filters on every listing command (the skill lists them
    together), so all three accept them instead of failing on an unknown flag.
    """
    sql, params = "", []
    origin = getattr(args, "origin", None)
    if origin:
        sql += " AND origin = ?"
        params.append(origin)
    elif default_interactive and not getattr(args, "all", False):
        sql += " AND origin = 'interactive'"
    days = getattr(args, "days", None)
    if days:
        sql += " AND started_at >= ?"
        params.append((_now_utc() - timedelta(days=days)).isoformat())
    if getattr(args, "machine", None):
        sql += " AND machine = ?"
        params.append(args.machine)
    if getattr(args, "project", None):
        clause, extra = _project_clause(args.project)
        sql += f" AND {clause}"
        params += extra
    if getattr(args, "subsystem", None):
        sql += " AND subsystem = ? COLLATE NOCASE"
        params.append(args.subsystem)
    return sql, params


def cmd_recent(args: argparse.Namespace) -> int:
    cfg = _load_or_die()
    conn = _open_archive(cfg)
    clause, params = _filter_sql(args)
    sql = "SELECT * FROM sessions WHERE 1=1" + clause + " ORDER BY started_at DESC"
    if args.limit:
        sql += f" LIMIT {int(args.limit)}"
    rows = conn.execute(sql, params).fetchall()
    if not rows:
        print(f"no sessions in last {args.days} day(s).")
        for hint in (_project_hint(conn, args.project), _project_hint(conn, args.subsystem, flag="-s")):
            if hint:
                print(hint)
        return 0
    print(style.bold(f"recent (last {args.days}d)"))
    print()
    for r in rows:
        print(_row(r))
    print(style.dim(f"\n  {len(rows)} sessions"))
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    cfg = _load_or_die()
    conn = _open_archive(cfg)
    clause, params = _filter_sql(args)
    sql = "SELECT * FROM sessions WHERE 1=1" + clause + f" ORDER BY started_at DESC LIMIT {int(args.limit)}"
    rows = conn.execute(sql, params).fetchall()
    if not rows:
        print("no sessions found.")
        for hint in (_project_hint(conn, args.project), _project_hint(conn, args.subsystem, flag="-s")):
            if hint:
                print(hint)
        return 0
    for r in rows:
        print(_row(r, show_source=True))
    return 0


def _search_metadata_expr(query: str) -> str | None:
    return bodyindex.build_match(query)


def _zero_result_help(conn, query: str) -> None:
    """Say what was searched, so an empty answer is not mistaken for 'not collected'."""
    print(f"no results for '{query}'.")
    scope = "title, summary, first message, project, changed files, tags"
    indexed, digests = bodyindex.counts(conn)
    if bodyindex.available(conn) and indexed:
        scope += f", and the conversation text of {indexed:,} sessions"
    print(f"  searched: {scope}")
    if digests and not bodyindex.available(conn):
        print("  conversation text is not indexed on this archive (SQLite 3.43+ is needed).")
    elif digests and indexed < digests:
        print(
            f"  conversation text is only indexed for {indexed:,} of {digests:,} sessions so far;"
            " the rest is added by the next `sessionhub run` on the hub."
        )
    print("  Try other words (names, file paths, error text); filter by project with `list -p NAME`.")


def cmd_search(args: argparse.Namespace) -> int:
    cfg = _load_or_die()
    conn = _open_archive(cfg)
    query = " ".join(args.query)
    limit = max(1, int(args.limit))
    body_only = 0
    if args.tag:
        rows = conn.execute(
            """
            SELECT s.* FROM sessions s
            JOIN session_tags st ON s.id = st.session_id
            WHERE st.tag = ?""" + _filter_sql(args, default_interactive=False)[0].replace(" AND ", " AND s.") + """
            ORDER BY s.started_at DESC
            """,
            [query, *_filter_sql(args, default_interactive=False)[1]],
        ).fetchall()
        total = len(rows)
    elif args.file:
        rows = conn.execute(
            "SELECT * FROM sessions WHERE files_changed LIKE ?" + _filter_sql(args, default_interactive=False)[0]
            + " ORDER BY started_at DESC",
            [f"%{query}%", *_filter_sql(args, default_interactive=False)[1]],
        ).fetchall()
        total = len(rows)
    else:
        extra = list(args.any or [])
        if args.expand:
            extra += _expanded(cfg, query, args.ctx_file)
        since = _iso_arg(args.since)
        if args.days and not since:
            since = (_now_utc() - timedelta(days=args.days)).isoformat()
        hits = search_mod.search(
            conn,
            query,
            extra_queries=extra,
            before=_iso_arg(args.before),
            since=since,
            exclude=args.exclude or [],
            interactive_only=args.interactive,
            all_words=args.all_words,
            limit=2000,
        )
        by_id = {h.session_id: h for h in hits}
        clause, fparams = _filter_sql(args, default_interactive=False)
        rows = conn.execute(
            "SELECT * FROM sessions WHERE id IN (SELECT value FROM json_each(?))" + clause,
            [json.dumps(list(by_id)), *fparams],
        ).fetchall()
        if clause:
            kept = {r["id"] for r in rows}
            hits = [h for h in hits if h.session_id in kept]
        if args.newest:
            rows.sort(key=lambda r: r["started_at"] or "", reverse=True)
        else:
            rows.sort(key=lambda r: (-by_id[r["id"]].score, r["started_at"] or ""))
        total = len(rows)
        body_only = sum(1 for h in hits if h.sources == {"body"})
        if args.json:
            if args.cards:
                expr = search_mod.match_expr(" ".join([query, *extra]))
                print(json.dumps([hook_mod.card(conn, r["id"], expr) for r in rows[:limit]], ensure_ascii=False))
                return 0
            print(json.dumps([
                {"id": r["id"], "started_at": r["started_at"], "title": _title(r),
                 "project": r["project"], "score": round(by_id[r["id"]].score, 5),
                 "matched": sorted(by_id[r["id"]].sources)}
                for r in rows[:limit]
            ], ensure_ascii=False))
            return 0
    rows = rows[:limit]
    if not rows:
        if args.tag or args.file:
            print(f"no results for '{query}'.")
        else:
            _zero_result_help(conn, query)
        for hint in (_project_hint(conn, args.project), _project_hint(conn, args.subsystem, flag="-s")):
            if hint:
                print(hint)
        return 0
    print(style.bold(f"search '{query}'") + style.dim(f"  ({total} found)"))
    print()
    for i, r in enumerate(rows):
        print(_row(r))
        if i < 10 and not (args.tag or args.file) and not args.no_snippet:
            snip = episodes_mod.best_title(conn, r["id"], search_mod.match_expr(query))
            snip = f"episode: {snip}" if snip else search_mod.snippet(conn, r["id"], query)
            if snip:
                print(style.dim(f"            ↳ {_truncate(snip, 110)}"))
    notes = []
    if body_only:
        notes.append(f"{body_only} matched only in the conversation text")
    if total > len(rows):
        order = "newest" if getattr(args, "newest", False) else "best"
        notes.append(f"showing the {order} {len(rows)} of {total}; raise it with -n")
    if notes:
        print(style.dim("\n  " + "; ".join(notes)))
    return 0


def _read_ctx(path: str | None) -> str | None:
    if not path:
        return None
    try:
        return sys.stdin.read() if path == "-" else Path(path).expanduser().read_text(errors="replace")
    except OSError:
        return None


def _expanded(cfg, query: str, ctx_file: str | None) -> list[str]:
    """Model-written queries for --expand; on failure, say so and search without them."""
    try:
        qs = expand_mod.queries(cfg, query, _read_ctx(ctx_file))
    except Exception as e:  # the plain search must still work
        print(style.dim(f"(--expand skipped: {type(e).__name__}: {str(e)[:80]})"), file=sys.stderr)
        return []
    if qs:
        print(style.dim("expanded: " + " | ".join(qs)), file=sys.stderr)
    return qs


def cmd_show(args: argparse.Namespace) -> int:
    cfg = _load_or_die()
    conn = _open_archive(cfg)
    row = conn.execute(
        "SELECT * FROM sessions WHERE id LIKE ?", (f"{args.id}%",)
    ).fetchone()
    if not row:
        print(f"session '{args.id}' not found.")
        return 1
    print(style.bold(_title(row)))
    print()
    print(style.dim("id       ") + style.sid(row["id"]))
    print(style.dim("source   ") + f"{row['source']} on {row['machine']}  [{row['origin']}]")
    project = (row["project"] or "?") + (f"/{row['subsystem']}" if row["subsystem"] else "")
    print(style.dim("project  ") + style.project(project))
    print(style.dim("path     ") + (row["project_path"] or "?"))
    print(
        style.dim("when     ")
        + f"{_fmt_time(row['started_at'])} - {_fmt_time(row['ended_at'])}"
        + style.dim(
            f"  ({row['duration_minutes'] or '?'} min, {row['message_count'] or '?'} messages)"
        )
    )
    if row["llm_summary"]:
        print()
        print(row["llm_summary"])
    eps = episodes_mod.for_session(conn, row["id"], before=_iso_arg(getattr(args, "before", None)))
    if eps:
        print()
        print(style.dim("episodes"))
        for e in eps:
            _print_episode(e, full=args.full)
        if not args.full:
            print(style.dim("\n  (fields are shortened; show --full for all of them, raw for the conversation)"))
    if row["files_changed"]:
        try:
            files = json.loads(row["files_changed"])
            if files:
                print()
                print(style.dim("files"))
                for f in files[:10]:
                    print(f"  {f}")
        except Exception:
            pass
    tags = conn.execute(
        "SELECT tag FROM session_tags WHERE session_id=?", (row["id"],)
    ).fetchall()
    if tags:
        print()
        print(style.dim("tags     ") + ", ".join(t["tag"] for t in tags))
    print()
    print(style.dim(f"raw      {row['raw_path'] or '?'}"))
    return 0


def _print_episode(e, *, full: bool = False) -> None:
    """One episode as a short card. Agents read this in place of the conversation,
    so every field is capped (full=True lifts the caps)."""
    when = ""
    if e["started_at"]:
        when = _fmt_time(e["started_at"])
        if e["ended_at"] and e["ended_at"][:16] != e["started_at"][:16]:
            end = _fmt_time(e["ended_at"])
            when += "–" + (end[6:] if end[:5] == when[:5] else end)
    print(f"  {e['seq'] + 1:>2}  " + style.dim(f"{when:<18}") + (e["title"] or "(untitled)"))
    pad = " " * 6
    cap = 10_000 if full else 140
    many = 10 if full else 3

    def field(label: str, value: str | None) -> None:
        if value:
            print(pad + style.dim(f"{label:<8}") + _truncate(value, cap))

    field("asked", e["ask"])
    field("did", "; ".join(str(x) for x in episodes_mod.loads(e["did"])[:many]))
    field("result", e["outcome"])
    dec = [x for x in episodes_mod.loads(e["decisions"]) if isinstance(x, dict) and x.get("what")]
    field("decided", "; ".join(str(x["what"]) for x in dec[:many]))
    if full:
        field("open", "; ".join(str(x) for x in episodes_mod.loads(e["open_items"])[:many]))
    field("files", ", ".join(str(x) for x in episodes_mod.loads(e["artifacts"])[:many]))


def cmd_enrich(args: argparse.Namespace) -> int:
    """Write episode cards for ended sessions (calls an LLM; see [llm] in config)."""
    cfg = _load_or_die()
    conn = connect(cfg.db_path)
    init_schema(conn)
    if args.model:
        cfg.llm.model = args.model
    if args.import_dir:
        res = episodes_mod.import_dir(conn, Path(args.import_dir).expanduser())
        print(f"imported {res['episodes']} episodes for {res['sessions']} sessions"
              + (f"; {res['not_in_archive']} sessions not in this archive" if res["not_in_archive"] else ""))
        return 0
    res = episodes_mod.enrich(conn, cfg, limit=args.limit, session_ids=args.session or None,
                              retry_failed=args.retry_failed, dry_run=args.dry_run,
                              max_age_days=args.days, workers=args.workers or cfg.llm.enrich_workers,
                              min_turns=args.min_turns, rebuild=args.rebuild, log=lambda m: print(m, flush=True))
    print(style.dim(f"enriched {res['enriched']}, failed {res['failed']}"))
    return 0 if not res["failed"] else 1


def cmd_about(args: argparse.Namespace) -> int:
    """What the archive knows about a name: spellings, when it appears, and in which episodes."""
    cfg = _load_or_die()
    conn = _open_archive(cfg)
    if not episodes_mod.available(conn):
        print("no episodes in this archive yet (the hub writes them with `sessionhub enrich`).")
        return 1
    res = episodes_mod.about(conn, " ".join(args.name), before=_iso_arg(args.before), limit=args.limit)
    if not res["mentions"]:
        print(f"nothing recorded about '{' '.join(args.name)}'. Try `sessionhub search`.")
        return 0
    print(style.bold(res["spellings"][0]) + style.dim(f"  ({', '.join(res['types'][:3])})" if res["types"] else ""))
    if len(res["spellings"]) > 1:
        print(style.dim("also written ") + ", ".join(res["spellings"][1:8]))
    print(style.dim(f"{res['mentions']} mentions, {_fmt_time(res['first'])} to {_fmt_time(res['last'])}"))
    print()
    for it in res["items"]:
        print(f"  {style.sid(_short_id(it['session_id']))}  " + style.dim(f"{_fmt_time(it['started_at']):<12}")
              + f"{_truncate(it['episode'] or '', 70)}")
        if it["note"]:
            print(style.dim(f"            {_truncate(it['note'], 140)}"))
    return 0


def cmd_stream(args: argparse.Namespace) -> int:
    """A line of work over time: its episodes in order and where it stood last."""
    cfg = _load_or_die()
    conn = _open_archive(cfg)
    if not episodes_mod.available(conn):
        print("no episodes in this archive yet (the hub writes them with `sessionhub enrich`).")
        return 1
    res = episodes_mod.stream(conn, " ".join(args.name), before=_iso_arg(args.before), limit=args.limit)
    if not res["episodes"]:
        print(f"no line of work named like '{' '.join(args.name)}'.")
        return 0
    print(style.bold(res["names"][0]) + style.dim(f"  ({res['episodes']} episodes)"))
    if len(res["names"]) > 1:
        print(style.dim("also named ") + ", ".join(res["names"][1:6]))
    print()
    for it in res["timeline"]:
        print(f"  {style.sid(_short_id(it['session_id']))}  " + style.dim(f"{_fmt_time(it['started_at']):<12}")
              + _truncate(it["title"] or "", 70))
    lt = res["latest"]
    print()
    print(style.dim("latest  ") + f"{_fmt_time(lt['started_at'])}  {lt['outcome'] or ''}")
    if lt["open"]:
        print(style.dim("open    ") + "; ".join(str(x) for x in lt["open"][:4]))
    if lt["decided"]:
        print(style.dim("decided ") + "; ".join(str(x) for x in lt["decided"][:4] if x))
    return 0


def cmd_hook(args: argparse.Namespace) -> int:
    """Claude Code hooks. `recall` reads the hook payload on stdin; `install` wires it up."""
    if args.action == "recall":
        try:
            cfg = config_mod.load()
        except FileNotFoundError:
            return 0  # never break the request
        return hook_mod.main_recall(cfg)
    from sessionhub.service import resolve_exe

    path = Path(args.settings).expanduser() if args.settings else Path.home() / ".claude" / "settings.json"
    print(hook_mod.install(path, resolve_exe(), args.write))
    if not args.write:
        print(style.dim(f"\nadd the above to {path}, or run: sessionhub hook install --write"))
    return 0


def cmd_raw(args: argparse.Namespace) -> int:
    """Show a session's conversation.

    By default this is the DIGEST — the trimmed dialogue, which is all the hub
    keeps. `--full` opens the untrimmed log where it actually lives (locally, or
    on the origin machine over ssh).
    """
    cfg = _load_or_die()
    conn = _open_archive(cfg)
    row = conn.execute(
        "SELECT id, origin_host, origin_path, raw_path FROM sessions WHERE id LIKE ?",
        (f"{args.id}%",),
    ).fetchone()
    if not row:
        print("not found.")
        return 1

    if not args.full:
        drow = conn.execute(
            "SELECT bytes FROM digests WHERE session_id=?", (row["id"],)
        ).fetchone()
        text = digest_mod.decompress(drow["bytes"]) if drow else None
        if text and getattr(args, "before", None):
            text = digest_mod.cut_before(text, _iso_arg(args.before))
        if text:
            _page(text)
            return 0
        print("no digest for this session.")
        loc = _origin_location(row)
        if loc:
            print(f"the full log is at:  {loc}")
            print("open it with:  sessionhub raw --full " + _short_id(row["id"]))
        return 1

    # --full : the untrimmed log, in place.
    host, path = row["origin_host"], row["origin_path"] or row["raw_path"]
    if not path:
        print("no origin recorded for this session.")
        return 1
    if not host:
        if Path(path).expanduser().exists():
            subprocess.run(["less", str(Path(path).expanduser())])
            return 0
        print(f"file not found: {path}")
        return 1
    # remote: stream it through ssh into a local pager
    print(f"opening {host}:{path} over ssh...", file=sys.stderr)
    try:
        proc = subprocess.Popen(["ssh", host, "cat", path], stdout=subprocess.PIPE)
        subprocess.run(["less"], stdin=proc.stdout)
        proc.wait()
    except (subprocess.SubprocessError, FileNotFoundError) as e:
        print(f"could not fetch from {host}: {e}")
        return 1
    return 0


def _origin_location(row) -> str | None:
    path = row["origin_path"] or row["raw_path"]
    if not path:
        return None
    return f"{row['origin_host']}:{path}" if row["origin_host"] else path


def _page(text: str) -> None:
    """Pipe text through a pager, or just print when there's no tty.

    Honours $PAGER (set it to `cat` to disable paging).
    """
    pager = os.environ.get("PAGER", "less")
    if not sys.stdout.isatty() or pager == "cat":
        print(text)
        return
    try:
        proc = subprocess.Popen(pager.split(), stdin=subprocess.PIPE, text=True)
        proc.communicate(text)
    except (BrokenPipeError, FileNotFoundError):
        print(text)


def cmd_stats(args: argparse.Namespace) -> int:
    cfg = _load_or_die()
    conn = _open_archive(cfg)
    total = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    classified = conn.execute(
        "SELECT COUNT(*) FROM sessions WHERE project IS NOT NULL"
    ).fetchone()[0]
    by_source = conn.execute(
        "SELECT source, COUNT(*) FROM sessions GROUP BY source"
    ).fetchall()
    by_machine = conn.execute(
        "SELECT machine, COUNT(*) FROM sessions GROUP BY machine"
    ).fetchall()
    by_origin = conn.execute(
        "SELECT origin, COUNT(*) FROM sessions GROUP BY origin ORDER BY COUNT(*) DESC"
    ).fetchall()
    by_project = conn.execute(
        "SELECT project, COUNT(*) FROM sessions GROUP BY project ORDER BY COUNT(*) DESC LIMIT 10"
    ).fetchall()

    print(style.bold("sessionhub"))
    print(style.dim("-" * 40))
    print(f"Total:       {style.bold(str(total))}")
    if total:
        print(f"Classified:  {classified}/{total} ({100 * classified // total}%)")
    print("\nBy source:")
    for r in by_source:
        print(f"  {r[0]:<10} {r[1]:>5}")
    print("\nBy machine:")
    for r in by_machine:
        print(f"  {r[0]:<10} {r[1]:>5}")
    print("\nBy origin:")
    for r in by_origin:
        print(f"  {(r[0] or '?'):<12} {r[1]:>5}")
    print("\nBy project (top 10):")
    for r in by_project:
        print(f"  {(r[0] or '(unclassified)'):<16} {r[1]:>5}")
    return 0


def cmd_forget(args: argparse.Namespace) -> int:
    """Remove sessions and everything derived from them (digest, search index, episodes, tags, links)."""
    cfg = _load_or_die()
    conn = _open_archive(cfg)
    ids: list[str] = []
    for p in args.ids:
        rows = [r["id"] for r in conn.execute("SELECT id FROM sessions WHERE id LIKE ?", (f"{p}%",))]
        if len(rows) > 1:
            print(f"'{p}' matches {len(rows)} sessions; give more of the id.")
            return 1
        ids += rows
    if args.project_path:
        ids += [r["id"] for r in conn.execute(
            "SELECT id FROM sessions WHERE project_path = ? OR project_path LIKE ?",
            (args.project_path.rstrip("/"), args.project_path.rstrip("/") + "/%"))]
    ids = sorted(set(ids))
    if not ids:
        print("nothing to forget.")
        return 0
    for sid in ids:
        r = conn.execute("SELECT project_path, started_at FROM sessions WHERE id=?", (sid,)).fetchone()
        print(f"  {_short_id(sid)}  {(r['started_at'] or '')[:16]}  {r['project_path']}")
    if not args.yes:
        print(f"{len(ids)} session(s) would be forgotten. Add --yes to do it.")
        return 0
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]

    def cols(t: str) -> set[str]:
        try:
            return {c[1] for c in conn.execute(f"PRAGMA table_info({t})")}
        except Exception:
            return set()

    with conn:
        for sid in ids:
            eids = [r[0] for r in conn.execute("SELECT id FROM episodes WHERE session_id=?", (sid,))] \
                if "episodes" in tables else []
            for eid in eids:
                conn.execute("DELETE FROM episode_entities WHERE episode_id=?", (eid,))
                if "episodes_fts" in tables:
                    conn.execute("DELETE FROM episodes_fts WHERE rowid=?", (eid,))
            if bodyindex.MAP_TABLE in tables:
                row = conn.execute(f"SELECT rid FROM {bodyindex.MAP_TABLE} WHERE session_id=?", (sid,)).fetchone()
                if row and bodyindex.FTS_TABLE in tables:
                    conn.execute(f"DELETE FROM {bodyindex.FTS_TABLE} WHERE rowid=?", (row[0],))
            if "sessions_fts" in tables:
                conn.execute("DELETE FROM sessions_fts WHERE id=?", (sid,))
            if "session_links" in tables:
                conn.execute("DELETE FROM session_links WHERE from_id=? OR to_id=?", (sid, sid))
            for t in tables:
                if t != "sessions" and "session_id" in cols(t) and not t.endswith(("_fts", "_data", "_idx", "_config", "_docsize")):
                    conn.execute(f"DELETE FROM {t} WHERE session_id=?", (sid,))
            conn.execute("DELETE FROM sessions WHERE id=?", (sid,))
    print(f"✓ forgot {len(ids)} session(s). Their files are untouched; put a .sessionhub-ignore in a Claude "
          "project folder to stop it being collected again.")
    return 0


def cmd_tag(args: argparse.Namespace) -> int:
    cfg = _load_or_die()
    conn = _open_archive(cfg)
    row = conn.execute(
        "SELECT id FROM sessions WHERE id LIKE ?", (f"{args.id}%",)
    ).fetchone()
    if not row:
        print(f"session '{args.id}' not found.")
        return 1
    for t in args.tags:
        conn.execute(
            "INSERT OR IGNORE INTO session_tags (session_id, tag, source) VALUES (?, ?, 'manual')",
            (row["id"], t),
        )
    conn.commit()
    print(f"✓ tagged {_short_id(row['id'])}: {', '.join(args.tags)}")
    return 0


def cmd_remote(args: argparse.Namespace) -> int:
    if args.action == "set":
        if not args.host:
            print("usage: sessionhub remote set <host> [--bin /abs/path/sessionhub]")
            return 2
        cfg = _load_or_die()
        cfg.remote_query = RemoteQuery(host=args.host, bin=args.bin)
        config_mod.dump(cfg)
        print(f"✓ query commands now forward to '{args.host}'")
        if not args.bin:
            print("  (no --bin given: falls back to a login shell on the remote)")
        print("  run locally anyway with: sessionhub --local <cmd>")
        return 0

    if args.action == "unset":
        cfg = _load_or_die()
        if not cfg.remote_query:
            print("no remote hub configured.")
            return 1
        host = cfg.remote_query.host
        cfg.remote_query = None
        config_mod.dump(cfg)
        print(f"✓ removed remote hub '{host}'")
        return 0

    if args.action == "install":
        cfg = None
        try:
            cfg = config_mod.load()
        except FileNotFoundError:
            pass
        rq = remote_mod.resolve(cfg, args.host, local_flag=False)
        if not rq:
            print("no host given and none configured.")
            print("usage: sessionhub remote install <host> [--name shm]")
            return 2
        dest = Path(args.dir).expanduser() / args.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists() and not args.force:
            print(f"{dest} exists. use --force to overwrite.")
            return 1
        dest.write_text(remote_mod.shim_source(rq.host), encoding="utf-8")
        dest.chmod(0o755)
        print(f"✓ wrote {dest}  →  sessionhub --remote {rq.host}")
        if str(dest.parent) not in os.environ.get("PATH", "").split(":"):
            print(f"  ! {dest.parent} is not on PATH")
        return 0

    # status
    cfg = None
    try:
        cfg = config_mod.load()
    except FileNotFoundError:
        pass
    rq = remote_mod.resolve(cfg, args.host, local_flag=False)
    if not rq:
        print("remote hub: (not configured) — all commands run locally")
        return 0
    print(f"remote hub: {rq.host}")
    print(f"  bin:      {rq.bin or '(login shell PATH lookup)'}")
    cmd = remote_mod.build_command(rq, ["--version"])
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode == 0:
        print(f"  reachable: yes ({r.stdout.strip()})")
    else:
        print(f"  reachable: NO (exit {r.returncode})")
        err = (r.stderr or "").strip().splitlines()
        if err:
            print(f"    {err[-1]}")
        if not rq.bin:
            print("    hint: set an absolute path with `remote set <host> --bin ...`")
        return 1
    return 0


def cmd_skill(args: argparse.Namespace) -> int:
    if args.action == "path":
        print(skill_mod.bundled_skill_dir())
        return 0

    # An explicit --dir installs exactly there.
    if args.dir:
        dest = skill_mod.install(Path(args.dir).expanduser(), force=args.force)
        if dest is None:
            print("skill already installed. use --force to overwrite.")
            return 1
        print(f"✓ installed skill to {dest}")
        return 0

    # Otherwise install into the agents present on this machine.
    targets = skill_mod.detect_targets()
    if args.claude:
        targets = [t for t in targets if t[0] == "Claude Code"]
    if args.codex:
        targets = [t for t in targets if t[0] == "Codex"]
    if not targets:
        print("no coding agent found (~/.claude, ~/.codex).")
        return 1

    installed = 0
    for name, skills_dir in targets:
        dest = skill_mod.install(skills_dir, force=args.force)
        if dest is None:
            print(f"  {name}: already installed (use --force to overwrite)")
        else:
            print(f"✓ {name} skill installed to {dest}")
            installed += 1
    if installed:
        print('  ask your agent things like: "search my past sessions for X"')
    return 0


def cmd_uninstall(args: argparse.Namespace) -> int:
    """Remove service + (optionally) config/data."""
    cfg = None
    try:
        cfg = config_mod.load()
    except FileNotFoundError:
        pass

    if cfg:
        try:
            service_mod.uninstall(cfg)
            print("✓ service uninstalled")
        except Exception:
            pass

    if args.purge:
        from sessionhub.paths import config_dir, data_dir
        from sessionhub.paths import log_dir as _log

        for d in (config_dir(), data_dir(), _log()):
            if d.exists():
                shutil.rmtree(d, ignore_errors=True)
                print(f"✓ removed {d}")
    else:
        print("config + data left intact. use --purge to remove everything.")
    return 0


# --- argparse ---

class _Parser(argparse.ArgumentParser):
    """argparse, but a typo suggests the command you meant."""

    def error(self, message: str) -> None:  # type: ignore[override]
        typo = _extract_typo(message)
        if typo:
            near = difflib.get_close_matches(typo, self._known_words(), n=1, cutoff=0.6)
            if near:
                message = f"{message}\n\ndid you mean '{near[0]}'?"
        super().error(message)

    def _known_words(self) -> list[str]:
        words = [opt for a in self._actions for opt in a.option_strings]
        for a in self._actions:
            if isinstance(a, argparse._SubParsersAction):
                words += list(a.choices)
        return words


def _extract_typo(message: str) -> str | None:
    """Pull the offending token out of an argparse error message."""
    m = re.search(r"unrecognized arguments: (\S+)", message)
    if m:
        return m.group(1)
    m = re.search(r"invalid choice: '([^']+)'", message)
    if m:
        return m.group(1)
    return None


def build_parser() -> argparse.ArgumentParser:
    p = _Parser(
        prog="sessionhub",
        description="Search your coding agent history (Claude Code, Codex)",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument(
        "--remote",
        metavar="HOST",
        help="run read-only commands against the hub on HOST over SSH",
    )
    p.add_argument(
        "--local",
        action="store_true",
        help="ignore any configured remote hub and query the local DB",
    )
    sub = p.add_subparsers(dest="cmd", metavar="<command>")

    # start here
    s = sub.add_parser("setup", help="guided first-run setup (start here)")
    s.add_argument("--hub", action="store_true", help="this machine keeps the archive")
    s.add_argument("--client", metavar="HOST", help="query the archive on HOST")
    s.add_argument("-y", "--yes", action="store_true", help="accept defaults, ask nothing")
    s.add_argument("--no-service", action="store_true", help="skip the auto-refresh scheduler")
    s.set_defaults(func=cmd_setup)

    # finding things
    s = sub.add_parser(
        "search", help="full-text search (titles, summaries, files, and conversation text)"
    )
    s.add_argument("query", nargs="+")
    s.add_argument("--tag", action="store_true")
    s.add_argument("--file", action="store_true")
    s.add_argument("-n", "--limit", type=int, default=15, help="most results to show (default 15; best first)")
    s.add_argument("--newest", action="store_true", help="order matches by time instead of relevance")
    s.add_argument("--all-words", action="store_true", help="only sessions containing every word")
    s.add_argument("--any", action="append", metavar="QUERY", help="another phrasing of the same need; results are merged (repeatable)")
    s.add_argument("--since", metavar="TIME", help="only sessions that started at or after TIME (e.g. 2026-10-01)")
    s.add_argument("--before", metavar="TIME", help="only sessions that started before TIME")
    s.add_argument("--exclude", action="append", metavar="ID", help="leave out this session (id or prefix, repeatable)")
    s.add_argument("--json", action="store_true", help="machine-readable output")
    s.add_argument("--no-snippet", action="store_true", help="omit the matching line under each result")
    s.add_argument("--interactive", action="store_true", help="only interactive sessions (no subagent/exec)")
    s.add_argument("--cards", action="store_true", help="with --json: each result's best-matching episode card")
    s.add_argument("--expand", action="store_true", help="let a small model add search queries (see [llm] in config)")
    s.add_argument("--ctx-file", metavar="PATH", help="end of the current conversation, to resolve 'that'/'last time' (- for stdin)")
    _listing_filters(s, days=None, search=True)
    s.set_defaults(func=cmd_search)

    s = sub.add_parser("recent", help="recent sessions")
    _listing_filters(s, days=1, limit=None)
    s.set_defaults(func=cmd_recent)

    s = sub.add_parser("list", help="filtered session list")
    _listing_filters(s, days=None, limit=20)
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("show", help="session details, with what happened in each episode")
    s.add_argument("id")
    s.add_argument("--before", metavar="TIME", help="only episodes that started before TIME")
    s.add_argument("--full", action="store_true", help="episode fields in full (default: shortened)")
    s.set_defaults(func=cmd_show)

    s = sub.add_parser("about", help="what is recorded about a name (repo, service, person...), over time")
    s.add_argument("name", nargs="+")
    s.add_argument("--before", metavar="TIME", help="as of TIME")
    s.add_argument("-n", "--limit", type=int, default=20)
    s.set_defaults(func=cmd_about)

    s = sub.add_parser("stream", help="a line of work over time and where it stood last")
    s.add_argument("name", nargs="+")
    s.add_argument("--before", metavar="TIME", help="as of TIME")
    s.add_argument("-n", "--limit", type=int, default=30)
    s.set_defaults(func=cmd_stream)

    s = sub.add_parser("raw", help="show a session's conversation (digest)")
    s.add_argument("id")
    s.add_argument("--full", action="store_true", help="open the untrimmed log in place")
    s.add_argument("--before", metavar="TIME", help="only the turns said before TIME (digests with turn times)")
    s.set_defaults(func=cmd_raw)

    s = sub.add_parser("stats", help="overall stats")
    s.set_defaults(func=cmd_stats)

    s = sub.add_parser("tag", help="tag a session")
    s.add_argument("id")
    s.add_argument("tags", nargs="+")
    s.set_defaults(func=cmd_tag)

    # checking on it
    s = sub.add_parser("forget", help="remove sessions (and their digest, index, episodes) from the archive")
    s.add_argument("ids", nargs="*", help="session id or prefix")
    s.add_argument("--project-path", help="every session whose working directory is this path or below it")
    s.add_argument("--yes", action="store_true", help="actually delete (otherwise only lists)")
    s.set_defaults(func=cmd_forget)

    s = sub.add_parser("status", help="health check")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser(
        "doctor", help="which machine each label is, and what looks wrong (read-only)"
    )
    s.add_argument("--no-ssh", action="store_true", help="do not contact the remote hosts")
    s.set_defaults(func=cmd_doctor)

    s = sub.add_parser("run", help="refresh the archive (scheduler entry)")
    s.set_defaults(func=cmd_run)

    s = sub.add_parser("enrich", help="write episode cards for ended sessions (calls an LLM)")
    s.add_argument("-n", "--limit", type=int, default=20, help="most sessions to enrich in this run (default 20)")
    s.add_argument("--session", action="append", metavar="ID", help="enrich this session now (repeatable)")
    s.add_argument("--model", help="model for the default claude command (default from [llm], haiku)")
    s.add_argument("--retry-failed", action="store_true", help="also retry sessions that failed 3 times")
    s.add_argument("--dry-run", action="store_true", help="list what would be enriched")
    s.add_argument("--days", type=float, help="only sessions that ended within this many days")
    s.add_argument("--workers", type=int, help="sessions processed at once (default [llm] enrich_workers, 4)")
    s.add_argument("--min-turns", type=int, default=2, help="skip sessions with fewer user messages (default 2)")
    s.add_argument("--rebuild", action="store_true",
                   help="redo a grown session whole (default: add episodes for its new turns only)")
    s.add_argument("--import", dest="import_dir", metavar="DIR", help="load episodes written elsewhere (<session-id>[__NN].json files)")
    s.set_defaults(func=cmd_enrich)

    s = sub.add_parser("hook", help="Claude Code hooks: recall (inject matching past episodes) / install")
    s.add_argument("action", choices=["recall", "install"])
    s.add_argument("--settings", help="settings.json to change (default ~/.claude/settings.json)")
    s.add_argument("--write", action="store_true", help="with install: change the settings file (a backup is kept)")
    s.set_defaults(func=cmd_hook)

    s = sub.add_parser("export", help="emit this machine's sessions as a digest stream")
    s.add_argument("--since", type=float, default=0.0, help="only sessions with mtime > this")
    s.add_argument("--mode", default="conversation", choices=["conversation", "full", "none"])
    s.set_defaults(func=cmd_export)

    s = sub.add_parser("compact", help="build digests from a legacy raw mirror, then free it")
    s.set_defaults(func=cmd_compact)

    # changing the setup
    s = sub.add_parser(
        "add-host", help="copy another machine's sessions INTO this archive"
    )
    s.add_argument("host")
    s.add_argument("--label", help="machine label (default=host)")
    s.add_argument("--claude", help="remote claude projects dir")
    s.add_argument("--codex", help="remote codex sessions dir")
    s.add_argument("--codex-state", help="remote codex state sqlite")
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_add_host)

    s = sub.add_parser("rm-host", help="remove a remote host")
    s.add_argument("host")
    s.set_defaults(func=cmd_rm_host)

    s = sub.add_parser("sync", help="pull remote sessions (digest stream over ssh)")
    s.add_argument("--full", action="store_true", help="re-pull everything, ignore since")
    s.set_defaults(func=cmd_sync)

    s = sub.add_parser("ingest", help="parse all sources into DB")
    s.add_argument("--full", action="store_true", help="ignore mtime, rescan all")
    s.set_defaults(func=cmd_ingest)

    s = sub.add_parser(
        "remote", help="send this machine's queries OUT to an archive elsewhere"
    )
    s.add_argument(
        "action", choices=["set", "unset", "status", "install"], nargs="?",
        default="status",
    )
    s.add_argument("host", nargs="?", help="SSH host/alias of the hub")
    s.add_argument("--bin", help="absolute path to sessionhub on the remote host")
    s.add_argument("--name", default="shm", help="shim name for `install` (default: shm)")
    s.add_argument("--dir", default="~/.local/bin", help="where `install` writes the shim")
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_remote)

    s = sub.add_parser("skill", help="install the skill into Claude Code / Codex")
    s.add_argument("action", choices=["install", "path"], nargs="?", default="install")
    s.add_argument("--claude", action="store_true", help="Claude Code only")
    s.add_argument("--codex", action="store_true", help="Codex only")
    s.add_argument("--dir", help="install into this exact skills dir instead")
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_skill)

    # query commands

    s = sub.add_parser("service", help="install/uninstall scheduler (launchd/systemd/Task Scheduler)")
    s.add_argument("action", choices=["install", "uninstall", "status"])
    s.set_defaults(func=cmd_service)

    s = sub.add_parser("init", help="create config + db (non-interactive; see `setup`)")
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("uninstall", help="remove everything")
    s.add_argument("--purge", action="store_true", help="also delete config + data")
    s.set_defaults(func=cmd_uninstall)

    return p


def _strip_expand_flags(argv: list[str]) -> list[str]:
    out: list[str] = []
    skip = False
    for a in argv:
        if skip:
            skip = False
            continue
        if a == "--expand":
            continue
        if a == "--ctx-file":
            skip = True
            continue
        if a.startswith("--ctx-file="):
            continue
        out.append(a)
    return out


def _split_remote_flags(argv: list[str]) -> tuple[str | None, bool, list[str]]:
    """Pull --remote/--local out of argv before parsing.

    They are stripped rather than read off the parsed namespace so that the
    surviving argv can be forwarded to the remote host verbatim — the remote
    must not re-interpret them and bounce the call onward.
    """
    host: str | None = None
    local = False
    rest: list[str] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--remote":
            if i + 1 >= len(argv):
                print("--remote requires a HOST", file=sys.stderr)
                sys.exit(2)
            host = argv[i + 1]
            i += 2
            continue
        if a.startswith("--remote="):
            host = a.split("=", 1)[1]
            i += 1
            continue
        if a == "--local":
            local = True
            i += 1
            continue
        rest.append(a)
        i += 1
    return host, local, rest


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    host_flag, local_flag, rest = _split_remote_flags(argv)

    parser = build_parser()
    args = parser.parse_args(rest)

    if args.cmd is None:
        return cmd_overview(args)

    # Read-only commands may be answered by a hub on another machine.
    if args.cmd in remote_mod.FORWARDABLE:
        cfg = None
        try:
            cfg = config_mod.load()
        except FileNotFoundError:
            pass  # --remote/$SESSIONHUB_REMOTE work without any local config
        rq = remote_mod.resolve(cfg, host_flag, local_flag)
        if rq:
            if args.cmd == "search" and getattr(args, "expand", False):
                # The model runs here; the hub only receives the extra queries.
                rest = _strip_expand_flags(rest) + [
                    a for q in _expanded(cfg, " ".join(args.query), args.ctx_file) for a in ("--any", q)
                ]
            return remote_mod.run(rq, rest)

    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
