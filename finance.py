#!/usr/bin/env python3
"""finance: read-only personal finance tracker (exports + SimpleFIN -> ledger -> Finance notes).

Nothing here moves money, places trades, pays bills or logs into a bank: it only observes and
reports. Policy shown in the notes is the r/personalfinance order chosen in budget.toml;
it is tracking, not advice.

    finance ingest [FILES...] [--watch] [--no-alerts]   # parse statements/exports (~/Downloads + the store inbox by default)
    finance daily                                        # SimpleFIN pull, sweep Downloads + inbox, categorize, render, alerts
    finance categorize | render [--date D] | backup | rebuild
    finance report [--month [YYYY-MM] | --ytd] [--json]
    finance contrib | fun | 529 | tax [--year Y] | networth | status
    finance invoice list | add ... | sent ID [--on D] | paid ID [--on D] [--fp FP] | void ID [--note T]
    finance simplefin accounts | pull | claim   (claim reads a new setup token from stdin)
    finance check [--categories] [--transfers] [--balances] [--privacy] [--all]
    finance migrate-store                                # once: the legacy local rules/budget/raw -> the store

Global: --dry-run (no writes, no lock), --force (run although this machine is not the elected
host). Runs as the vault's owner only (refuses root). One machine: always active. Several
machines sharing the vault: FINANCE_HOST_GATE names the command whose `is-active` elects the one
that imports, pulls and renders, and a standby forwards downloads to the store inbox.
Shared through the vault: <output>/_store (rules.toml, budget.toml, raw/, inbox/, ledger.sql +
ledger.json). Local: ~/.local/share/finance (700: the working ledger, lock, logs, backups).
Secret: ~/.config/finance/env (600, per machine).
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.dont_write_bytecode = True  # a __pycache__ in the vault would sync to every device
# the bridge recommends at most 45 days per request; the twice-daily pulls overlap anyway
SIMPLEFIN_DAYS = 40
# a slow or briefly unavailable bridge gets one more try (the lock waits up to 10 min, so this fits)
SIMPLEFIN_RETRY_WAIT = 30
sys.path.insert(0, str(Path(__file__).resolve().parent))
import model as M  # noqa: E402
import ledger  # noqa: E402


# ------------------------------------------------------------------- plumbing
def refuse_root() -> None:
    if os.geteuid() == 0:
        sys.exit("finance: refusing to run as root; run as your user (runuser -u <user> -- finance ...)")


def load_plain_env() -> None:
    """Non-secret keys of ~/.config/finance/env (VAULT, FINANCE_OUTPUT, ...) go to os.environ,
    unless the environment already sets them; SIMPLEFIN_* secrets stay out of the environment."""
    for k, v in M.load_env().items():
        if not k.startswith("SIMPLEFIN_"):
            os.environ.setdefault(k, v)


def gate_ok(force: bool) -> bool:
    """Is this the machine that writes? Without FINANCE_HOST_GATE there is only one machine and it
    always is. With it, `<gate> is-active` decides and fails closed: a missing or broken gate, a
    timeout or a non-zero exit all mean 'not active'."""
    if force:
        return True
    g = M.paths().host_gate
    if g is None:
        return True
    try:
        return subprocess.run([str(g), "is-active"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def store_ready(p) -> bool:
    """False, after one log line, when the shared store hasn't reached this machine yet (or was
    never set up): every unit runs on every machine, so that must be a quiet no-op."""
    if p.store.is_dir():
        return True
    M.log(f"no finance store at {_shown(p, p.store)} on this machine yet (the vault has not synced it here, "
          "or this is a first run: create the folder and put rules.toml and budget.toml in it); nothing done")
    return False


def _shown(p, path: Path) -> str:
    try:
        return str(Path(path).relative_to(p.vault))
    except ValueError:
        return str(path)


class Lock:
    """fcntl.flock on ~/.local/share/finance/finance.lock (released by the kernel if we die)."""

    def __init__(self, timeout: float = 600):
        self.timeout, self.fd = timeout, None

    def __enter__(self):
        p = M.paths().lock
        p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.fd = os.open(p, os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.monotonic() > deadline:
                    os.close(self.fd)
                    raise TimeoutError("another finance run holds the lock")
                time.sleep(2)

    def __exit__(self, *exc):
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        os.close(self.fd)


def ctx():
    """(paths, rules, budget, today)."""
    p = M.paths()
    return p, M.load_rules(p), M.load_budget(p), M.today()


def open_db(dry: bool, need_existing: bool = True):
    """The working ledger, after ledger.sync_in has adopted a newer generation published by
    another machine. dry: read-only (a newer generation is loaded into memory, nothing touches
    the disk). Write runs call this inside the Lock and before any work: when the store's newer
    generation can't be restored yet, ledger.StoreBehind ends the run (main logs one line and
    exits 0: no ingest, pull, render or publish)."""
    p = M.paths()
    if need_existing and not (p.db.exists() or p.dump.exists() or p.dump_meta.exists()):
        sys.exit(f"finance: {ledger.NO_LEDGER_HINT}")
    try:
        return ledger.sync_in(readonly=dry)
    except ledger.NoLedger as e:
        sys.exit(f"finance: {e}")


def publish_step(conn) -> dict | None:
    """Hand the ledger to the other machines (ledger.publish) at the end of a write run, still
    inside the Lock. A failure is logged and never fails the run: the next write run publishes."""
    try:
        res = ledger.publish(conn)
    except Exception as e:
        M.log_exc("publish", e)
        return None
    if res.get("published"):
        M.log(f"publish: ledger generation {res['generation']} ({res['bytes']} bytes) -> store")
    elif res.get("reason") == "empty":
        M.log("publish: skipped, the ledger is empty")
    elif res.get("reason") == "behind":
        M.log(f"publish: refused, the store has generation {res['generation']}, which this machine never restored "
              "(published while this run went?); this run's changes stay local")
    return res


# --------------------------------------------------------------- pipeline steps
def after_import(conn, rules, budget) -> dict:
    """Derived state after new rows: edge shadowing, categories, transfer pairs, invoice matches.
    (Shadowing first, so the uncategorized count only covers rows that stay visible.)"""
    import classify
    import policy
    out = {"shadowed": ledger.apply_edge_shadowing(conn)}
    out["categorize"] = classify.categorize(conn, rules, budget)
    out["pairs"] = ledger.pair_transfers(conn)
    out["invoices"] = policy.match_invoices(conn, rules, budget)
    return out


def render_step(conn, rules, budget, today, dry: bool, months: list[str] | None = None, dashboard: bool = True) -> dict:
    import policy
    import render
    model = policy.build_model(conn, rules, budget, today)
    wanted = months if months is not None else policy.months_to_render(conn, today)
    monthly = [policy.build_month(conn, rules, budget, m) for m in wanted]
    res = render.render_all(model, monthly, dry=dry, dashboard=dashboard)
    if render.daily_pattern():  # opt-in: money_* keys in the last 7 days' daily notes; never fails a render
        try:
            day = M.to_date(today)
            metrics = [policy.day_metrics(conn, rules, budget, day - i * policy.DAY) for i in range(6, -1, -1)]
            res["daily_notes"] = render.update_daily_notes(metrics, dry=dry)  # {'updated': [day], 'unchanged': n, 'missing': [day]}
        except Exception as e:
            M.log_exc("daily notes", e)
    return {"model": model, "render": res}


def notify_step(conn, model: dict, today, dry: bool) -> None:
    """After the Lock: its alert_log writes go out with the next publish."""
    import render
    try:
        render.notify(conn, model.get("alerts") or [], M.iso(today), dry=dry)
    except Exception as e:  # notifications must never fail a run
        M.log_exc("notify", e)


def forward_step(files, dry: bool) -> dict:
    """Standby: recognized downloads -> the store inbox, for the elected machine (no ledger). The
    local lock keeps the path unit and the daily sweep from moving the same file at once."""
    import ingest
    if dry:
        res = ingest.forward(files, dry=True)
    else:
        with Lock():
            res = ingest.forward(files, dry=False)
    M.log("standby: not the active host;", "would forward" if dry else "forwarded",
          summarize({k: v for k, v in res.items() if k != "files"}), "to the store inbox")
    for f in res.get("files", []):
        M.log(f"  {f.get('name')}: {f.get('status')} ({f.get('source') or '?'})")
    return res


def summarize(d: dict) -> str:
    return json.dumps(d, default=str, sort_keys=True)


# ------------------------------------------------------------------- commands
def cmd_ingest(a) -> int:
    import ingest
    p, rules, budget, today = ctx()
    if not store_ready(p):
        return 0
    files = [Path(f) for f in a.files] if a.files else None
    if not gate_ok(a.force):
        if not files:  # settle and sniff Downloads; recognized files go to the store inbox
            cands = ingest.candidates(p.downloads)
            if not cands:
                M.log("not the active host (the host gate says standby); nothing to forward")
                return 0
            files = ingest.settle(cands) if a.watch else None
        forward_step(files, a.dry_run)
        return 0
    if a.watch and not files:
        cands = ingest.candidates(p.downloads) + ingest.inbox_files()
        if not cands:
            return 0
        ingest.settle(cands)
    if a.dry_run:
        res = ingest.run(None if not files else files, rules=rules, conn=None, dry=True)
        M.log("dry run:", summarize({k: v for k, v in res.items() if k != "files"}))
        for f in res.get("files", []):
            M.log(f"  {f.get('name')}: {f.get('status')} ({f.get('source', '?')}, {f.get('rows', 0)} rows)")
        return 0
    model = None
    with Lock():
        conn = open_db(False, need_existing=False)
        res = ingest.run(files, rules=rules, conn=conn, dry=False)
        M.log("ingest:", summarize({k: v for k, v in res.items() if k != "files"}))
        for f in res.get("files", []):
            M.log(f"  {f.get('name')}: {f.get('status')} ({f.get('source', '?')}, new {f.get('new', 0)}, dup {f.get('dup', 0)})")
        if res.get("new") or res.get("failed") or a.render:
            after_import(conn, rules, budget)
            if not a.no_render:
                model = render_step(conn, rules, budget, today, dry=False)["model"]
        publish_step(conn)
    if model and not a.no_alerts:
        notify_step(conn, model, today, dry=False)
    return 0 if not res.get("failed") else 3


def cmd_daily(a) -> int:
    p, rules, budget, today = ctx()
    if not store_ready(p):
        return 0
    if not gate_ok(a.force):
        import ingest
        if not ingest.candidates(p.downloads):
            M.log("not the active host (the host gate says standby); nothing done")
            return 0
        forward_step(None, a.dry_run)  # catch-up for the path unit, as on the active host
        return 0
    if a.dry_run:
        conn = open_db(True)
        out = render_step(conn, rules, budget, today, dry=True)
        M.log("dry run: would write", summarize(out["render"]))
        return 0
    import ingest
    with Lock():
        conn = open_db(False)
        if "SIMPLEFIN_ACCESS_URL" in M.load_env():
            import simplefin
            for attempt in (1, 2):
                try:
                    M.log("simplefin:", summarize(simplefin.pull(conn, rules, days=SIMPLEFIN_DAYS)))
                except Exception as e:
                    transient = isinstance(e, simplefin.BridgeUnreachable) or (
                        isinstance(e, simplefin.BridgeHTTPError) and (e.code >= 500 or e.code == 429))
                    if attempt == 1 and transient:
                        M.log(f"simplefin pull: {type(e).__name__}; retrying in {SIMPLEFIN_RETRY_WAIT}s")
                        time.sleep(SIMPLEFIN_RETRY_WAIT)
                        continue
                    M.log_exc("simplefin pull", e)
                break
        res = ingest.run(None, rules=rules, conn=conn, dry=False)  # Downloads + the store inbox
        M.log("sweep:", summarize({k: v for k, v in res.items() if k != "files"}))
        after_import(conn, rules, budget)
        try:
            ledger.backup(conn, p.backups)
        except Exception as e:
            M.log_exc("backup", e)
        out = render_step(conn, rules, budget, today, dry=False)
        M.log("render:", summarize(out["render"]))
        publish_step(conn)
    if not a.no_alerts:
        notify_step(conn, out["model"], today, dry=False)
    return 0


def cmd_categorize(a) -> int:
    import classify
    p, rules, budget, today = ctx()
    if not store_ready(p):
        return 0
    if a.dry_run:
        conn = open_db(True)
        print(summarize(classify.categorize(conn, rules, budget, dry=True)))
        return 0
    with Lock():
        conn = open_db(False)
        print(summarize(after_import(conn, rules, budget)))
        publish_step(conn)
    return 0


def cmd_render(a) -> int:
    p, rules, budget, today = ctx()
    if not store_ready(p):
        return 0
    day = M.to_date(a.date) if a.date else today
    if not a.dry_run and not gate_ok(a.force):
        M.log("not the active host (the host gate says standby); nothing done")
        return 0
    if a.dry_run:
        conn = open_db(True)
        print(summarize(render_step(conn, rules, budget, day, dry=True, dashboard=day == today)["render"]))
        return 0
    with Lock():
        conn = open_db(False)
        months = None if not a.all_months else __import__("policy").months_to_render(conn, day, all_months=True)
        # a past --date re-renders that day's embed and months; the dashboard keeps showing today
        print(summarize(render_step(conn, rules, budget, day, dry=False, months=months, dashboard=day == today)["render"]))
        publish_step(conn)  # only writes when the ledger changed (e.g. alert_log since the last publish)
    return 0


def cmd_report(a) -> int:
    import policy
    p, rules, budget, today = ctx()
    conn = open_db(True)
    if a.month is not None:
        mk = a.month or M.month_key(today)
        data = policy.build_month(conn, rules, budget, mk)
        section = "month"
    else:
        data = policy.build_model(conn, rules, budget, today)
        section = a.section or ("ytd" if a.ytd else "summary")
    print(json.dumps(data, indent=1, default=str) if a.json else policy.report_text(data, section))
    return 0


def cmd_section(section: str):
    def run(a) -> int:
        import policy
        p, rules, budget, today = ctx()
        conn = open_db(True)
        if section == "tax" and a.year:
            print(policy.report_text(policy.tax_report(conn, rules, budget, int(a.year), today), "tax"))
            return 0
        print(policy.report_text(policy.build_model(conn, rules, budget, today), section))
        return 0
    return run


def invoice_change(a, conn, today) -> dict:
    """The invoice row an `invoice add|sent|paid|void` writes."""
    if a.action == "add":
        return {"id": a.id, "client": a.client, "period_start": a.start, "period_end": a.end,
                "cents": M.to_cents(a.amount), "invoiced_on": a.on, "sent_on": a.sent,
                "status": a.status or ("sent" if a.sent else "draft"), "note": a.note or ""}
    cur = {r["id"]: dict(r) for r in ledger.invoices(conn)}
    if a.id not in cur:
        sys.exit(f"finance: no invoice {a.id!r} (see `finance invoice list`)")
    inv = cur[a.id]
    day = a.on or M.iso(today)
    if a.action == "sent":
        inv.update(sent_on=day, status="sent" if inv["status"] in ("draft", "unknown") else inv["status"])
    elif a.action == "paid":
        inv.update(paid_on=day, paid_cents=inv["cents"], status="paid", txn_fp=a.fp or inv.get("txn_fp"))
    elif a.action == "void":
        inv.update(status="void", note=a.note or inv.get("note") or "")
    return inv


def cmd_invoice(a) -> int:
    p, rules, budget, today = ctx()
    if a.action == "list":
        conn = open_db(True)
        for r in ledger.invoices(conn):
            print(f"{r['id']:<22} {r['status']:<8} {r['period_start'] or '':>10}..{r['period_end'] or '':<10} "
                  f"{M.fmt_usd(r['cents']):>11} sent {r['sent_on'] or '—'} paid {r['paid_on'] or '—'} {r['note']}")
        return 0
    if not store_ready(p):
        return 0
    if a.dry_run:
        print("would write", summarize(invoice_change(a, open_db(True), today)))
        return 0
    with Lock():
        conn = open_db(False)
        inv = invoice_change(a, conn, today)
        with ledger.tx(conn):
            ledger.upsert_invoice(conn, inv)
        print("ok", inv["id"], inv["status"])
        publish_step(conn)
    return 0


def cmd_simplefin(a) -> int:
    import simplefin
    p, rules, budget, today = ctx()
    if a.action == "claim":
        print(simplefin.claim_from_stdin())
        return 0
    if a.action == "accounts":
        for line in simplefin.list_accounts(rules):
            print(line)
        return 0
    if not store_ready(p):
        return 0
    if not gate_ok(a.force):
        M.log("not the active host (the host gate says standby); nothing done")
        return 0
    if a.dry_run:
        print(summarize(simplefin.pull(open_db(True), rules, dry=True, days=SIMPLEFIN_DAYS)))
        return 0
    with Lock():
        conn = open_db(False)
        print(summarize(simplefin.pull(conn, rules, days=SIMPLEFIN_DAYS)))
        after_import(conn, rules, budget)
        publish_step(conn)
    return 0


def cmd_status(a) -> int:
    p, rules, budget, today = ctx()
    if p.host_gate is None:
        print(f"host: {M.host_label()}, single-machine mode (FINANCE_HOST_GATE is not set): always active")
    else:
        print(f"host: {M.host_label()} is " + ("the active host" if gate_ok(False) else
                                               "on standby (the host gate's is-active fails)"))
    if not p.store.is_dir():
        print(f"store: not on this machine ({_shown(p, p.store)}); create it for a first run, or wait for the vault to sync")
    else:
        st = ledger.store_status(p)
        print("store: " + (f"generation {st['generation']}, published by {st['label']} at {st['published_at']}"
                           + ("" if st["verified"] else " (ledger.sql still syncing)") if st else "no ledger published yet"))
        try:
            waiting = sum(1 for x in p.inbox.iterdir() if x.is_file() and not x.name.startswith("."))
        except OSError:
            waiting = 0
        print("inbox:", waiting, "file(s) waiting for the active host")
    local = ledger.db_generation(p.db)
    print("local: " + ("no working copy on this machine" if local is None else f"generation {local}"))
    try:
        conn = ledger.sync_in(readonly=True)
    except ledger.NoLedger as e:
        print(f"ledger: {e}")
        return 0
    print("data through:")
    for acct, d in sorted(ledger.data_through(conn).items()):
        print(f"  {M.account_label(rules, acct):<28} {d}")
    print("imports:", conn.execute("SELECT count(*) FROM imports").fetchone()[0],
          "| last:", conn.execute("SELECT max(imported_at) FROM imports").fetchone()[0])
    print("rows:", conn.execute("SELECT count(*) FROM txn").fetchone()[0],
          "| visible:", conn.execute("SELECT count(*) FROM v_txn").fetchone()[0],
          "| uncategorized:", conn.execute("SELECT count(*) FROM v_txn WHERE category IS NULL OR category='Uncategorized'").fetchone()[0])
    failed = list((p.raw / "_failed").glob("*")) if (p.raw / "_failed").exists() else []
    print("failed files:", len(failed))
    print("simplefin:", "configured" if "SIMPLEFIN_ACCESS_URL" in M.load_env() else "not configured")
    return 0


def check_privacy(rules: dict) -> list[str]:
    """Scan the code (this checkout, or FINANCE_SOURCE) for denylisted tokens: the last-4s and
    aliases of every account in rules.toml and the names in its [privacy].denylist. Notes and the
    store hold the personal data on purpose, so they are not scanned. Reports file:line and the
    token's index, never the token."""
    p = M.paths()
    tokens = [str(t) for t in (rules.get("privacy") or {}).get("denylist") or []]
    for a in M.accounts(rules).values():
        tokens += [str(a.get("last4") or "")] + [str(x) for x in a.get("aliases") or []]
    tokens = [t for t in dict.fromkeys(tokens) if len(t) >= 4]
    scripts = Path(os.environ.get("FINANCE_SOURCE") or Path(__file__).resolve().parent)
    files = [f for f in scripts.rglob("*") if f.is_file()
             and not {"__pycache__", ".git", ".venv", ".pytest_cache"}.intersection(f.relative_to(scripts).parts)]
    hits = []
    for f in files:
        try:
            lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for n, line in enumerate(lines, 1):
            low = line.lower()
            for i, t in enumerate(tokens):
                if t.lower() in low:
                    hits.append(f"{f.relative_to(scripts)}:{n}: denylisted token #{i}")
    return hits


def cmd_check(a) -> int:
    p, rules, budget, today = ctx()
    every = a.all or not (a.categories or a.transfers or a.balances or a.privacy)
    bad = 0
    if a.privacy or every:
        hits = check_privacy(rules)
        print(f"privacy: {'clean' if not hits else str(len(hits)) + ' hit(s)'}")
        for h in hits:
            print("  " + h)
        bad += bool(hits)
    if not (a.categories or a.transfers or a.balances or every):
        return 1 if bad else 0
    import policy
    try:
        conn = ledger.sync_in(readonly=True)
    except ledger.NoLedger as e:
        print(f"no ledger: {e}")
        return 1 if bad else 0
    if a.balances or every:
        res = ledger.check_continuity(conn)
        fails = [r for r in res if r["ok"] is False]
        print(f"balances: {len(res)} anchors, {len(fails)} mismatched")
        for r in fails[:20]:
            print(f"  {M.account_label(rules, r['account'])} {r['date']} {r['kind']}: expected {M.fmt_usd(r['expected'])}, ledger {M.fmt_usd(r['actual'])}")
        for line in policy.verify_balances(conn, rules, budget):
            print("  " + line)
        bad += bool(fails)
    if a.transfers or every:
        pr = policy.transfer_report(conn, rules)
        print(pr["text"])
        bad += bool(pr.get("bad"))
    if a.categories or every:
        cr = policy.verify_categories(conn, rules, budget)
        print(cr["text"])
        bad += bool(cr.get("bad"))
    return 1 if bad else 0


def cmd_backup(a) -> int:
    with Lock():
        conn = open_db(False)
        print(ledger.backup(conn, M.paths().backups))
    return 0


def cmd_rebuild(a) -> int:
    p = M.paths()
    if not store_ready(p):
        return 0
    if not gate_ok(a.force):
        M.log("not the active host (the host gate says standby); nothing done")
        return 0
    with Lock():
        open_db(False, need_existing=False).close()  # start from the newest generation (its invoices, alerts, meta)
        print(summarize(ledger.rebuild(p.db, p.raw)))
        p2, rules, budget, today = ctx()
        conn = open_db(False)
        print(summarize(after_import(conn, rules, budget)))
        publish_step(conn)
    return 0


# -------------------------------------------------------------- migrate-store
LEGACY_TOMLS = ("rules.toml", "budget.toml")


def migrate_plan(p) -> list[tuple[Path, Path]]:
    """(legacy file, store file): data/rules.toml, data/budget.toml and every file under data/raw/
    (hidden names and symlinks skipped)."""
    pairs = [(p.data / n, p.store / n) for n in LEGACY_TOMLS if (p.data / n).is_file()]
    raw = p.data / "raw"
    if raw.is_dir() and raw.resolve() != p.raw.resolve():
        for f in sorted(raw.rglob("*")):
            rel = f.relative_to(raw)
            if any(part.startswith(".") for part in rel.parts) or f.is_symlink() or not f.is_file():
                continue
            pairs.append((f, p.raw / rel))
    return pairs


def _same_bytes(a: Path, b: Path) -> bool:
    try:
        return b.is_file() and M.sha256_file(a) == M.sha256_file(b)
    except OSError:
        return False


def copy_new(src: Path, dst: Path) -> str:
    """Copy src to dst (644, mtime kept, missing parents 755) unless dst exists, never replacing
    it: 'copied' | 'same' (dst already has these bytes) | 'differ' (dst has others; kept)."""
    if os.path.lexists(dst):
        return "same" if _same_bytes(src, dst) else "differ"
    M.shared_dir(dst.parent)
    st = src.stat()
    fd, tmp = tempfile.mkstemp(prefix=".migrate-", suffix=".tmp", dir=dst.parent)
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
            shutil.copyfileobj(inp, out)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp, 0o644)
        os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
        try:
            os.link(tmp, dst)  # fails instead of replacing an existing dst
        except FileExistsError:
            return "same" if _same_bytes(src, dst) else "differ"
        except OSError:  # no hard links on this filesystem
            if os.path.lexists(dst):
                return "same" if _same_bytes(src, dst) else "differ"
            os.rename(tmp, dst)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return "copied"


def store_modes(store: Path) -> int:
    """Dirs 755, files 644 throughout the store (symlinks untouched). Returns the number fixed."""
    fixed = 0
    for root, dirs, files in os.walk(store):
        for name, want in [(d, 0o755) for d in dirs] + [(f, 0o644) for f in files]:
            q = Path(root) / name
            try:
                st = q.lstat()
                if not q.is_symlink() and (st.st_mode & 0o7777) != want:
                    os.chmod(q, want)
                    fixed += 1
            except OSError:
                continue
    if (store.stat().st_mode & 0o7777) != 0o755:
        os.chmod(store, 0o755)
        fixed += 1
    return fixed


def cmd_migrate_store(a) -> int:
    """Once per vault, on the machine that has the legacy data: copy ~/.local/share/finance's
    rules.toml, budget.toml and raw/** into the store (existing store files are never replaced),
    set 644/755, then publish this machine's ledger. Idempotent; prints counts only."""
    p = M.paths()
    if not gate_ok(a.force):
        M.log("not the active host (the host gate says standby): migrate on the elected machine, or pass --force")
        return 0
    plan = migrate_plan(p)
    counts = {"copied": 0, "same": 0, "differ": 0}
    if a.dry_run:
        for src, dst in plan:
            counts["copied" if not os.path.lexists(dst) else "same" if _same_bytes(src, dst) else "differ"] += 1
        print(summarize({"dry_run": True, "would_copy": counts["copied"], "same": counts["same"],
                         "differ": counts["differ"], "local_ledger": p.db.exists()}))
        return 0
    with Lock():
        # sync in first: a newer generation is adopted (or the run stops) before anything is copied
        have = p.db.exists() or p.dump.exists() or p.dump_meta.exists()
        conn = open_db(False, need_existing=False) if have else None
        for d in (p.store, p.raw, p.inbox):
            M.shared_dir(d)
        for src, dst in plan:
            counts[copy_new(src, dst)] += 1
        counts["modes_fixed"] = store_modes(p.store)
        res = publish_step(conn) if conn is not None else None
        counts["published"] = bool(res and res.get("published"))
        counts["generation"] = (res or {}).get("generation", 0)
    print(summarize(counts))
    return 0


# ----------------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="finance", description=__doc__.split("\n\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="no writes, no lock")
    ap.add_argument("--force", action="store_true", help="run even if this machine is not the elected host")
    # the same flags after the subcommand (`finance ingest --dry-run`); SUPPRESS keeps the top-level value otherwise
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--dry-run", action="store_true", default=argparse.SUPPRESS)
    common.add_argument("--force", action="store_true", default=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="cmd", required=True)
    _add = sub.add_parser
    sub.add_parser = lambda *args, **kw: _add(*args, parents=[common], **kw)  # type: ignore[method-assign]

    s = sub.add_parser("ingest", help="parse statements/exports (default: matching files in ~/Downloads and the store inbox)")
    s.add_argument("files", nargs="*")
    s.add_argument("--watch", action="store_true", help="service mode: exit fast when nothing matches, wait for downloads to settle")
    s.add_argument("--no-alerts", action="store_true", help="no desktop notifications (backfill)")
    s.add_argument("--no-render", action="store_true")
    s.add_argument("--render", action="store_true", help="re-render even if nothing new")
    s.set_defaults(fn=cmd_ingest)

    s = sub.add_parser("daily", help="SimpleFIN pull + sweep + categorize + render + alerts (the 06:00/18:00 timer)")
    s.add_argument("--no-alerts", action="store_true")
    s.set_defaults(fn=cmd_daily)

    sub.add_parser("categorize", help="re-apply rules.toml to every row").set_defaults(fn=cmd_categorize)
    s = sub.add_parser("render", help="render Finance notes")
    s.add_argument("--date")
    s.add_argument("--all-months", action="store_true")
    s.set_defaults(fn=cmd_render)

    s = sub.add_parser("report", help="print a report")
    s.add_argument("--month", nargs="?", const="", default=None, metavar="YYYY-MM")
    s.add_argument("--ytd", action="store_true")
    s.add_argument("--section")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_report)
    for name in ("contrib", "fun", "529", "networth", "next", "investments", "alerts"):
        sub.add_parser(name, help=f"print the {name} section").set_defaults(fn=cmd_section(name))
    s = sub.add_parser("tax", help="estimated tax vs reserve")
    s.add_argument("--year")
    s.set_defaults(fn=cmd_section("tax"))

    s = sub.add_parser("invoice", help="receivables")
    s.add_argument("action", choices=("list", "add", "sent", "paid", "void"))
    s.add_argument("id", nargs="?")
    s.add_argument("--client")
    s.add_argument("--start")
    s.add_argument("--end")
    s.add_argument("--amount")
    s.add_argument("--on", help="date (YYYY-MM-DD) for invoiced/sent/paid")
    s.add_argument("--sent", help="add: date sent")
    s.add_argument("--status")
    s.add_argument("--fp", help="paid: txn fingerprint of the payment")
    s.add_argument("--note")
    s.set_defaults(fn=cmd_invoice)

    s = sub.add_parser("simplefin", help="SimpleFIN Bridge (read-only API)")
    s.add_argument("action", choices=("accounts", "pull", "claim"))
    s.set_defaults(fn=cmd_simplefin)

    sub.add_parser("status", help="data freshness and health").set_defaults(fn=cmd_status)
    s = sub.add_parser("check", help="verification")
    for f in ("categories", "transfers", "balances", "privacy", "all"):
        s.add_argument(f"--{f}", action="store_true")
    s.set_defaults(fn=cmd_check)
    sub.add_parser("backup", help="online backup of the ledger").set_defaults(fn=cmd_backup)
    sub.add_parser("rebuild", help="re-import everything in the store's raw/").set_defaults(fn=cmd_rebuild)
    sub.add_parser("migrate-store", help="copy the legacy ~/.local/share/finance rules, budget and raw/ into the "
                   "store (never replacing a store file), then publish").set_defaults(fn=cmd_migrate_store)
    return ap


def main(argv: list[str] | None = None) -> int:
    refuse_root()
    os.umask(0o077)
    load_plain_env()
    a = build_parser().parse_args(argv)
    try:
        return a.fn(a) or 0
    except ledger.StoreBehind as e:  # a newer generation is still syncing here: this write run doesn't run
        M.log(str(e))
        return 0
    except TimeoutError as e:
        M.log(str(e))
        return 75
    except SystemExit:
        raise
    except Exception as e:
        M.log_exc(f"finance {a.cmd}", e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
