"""SQLite ledger. Each machine works on a local copy at ~/.local/share/finance/ledger.sqlite
(dir 700, file 600, rollback journal); the machines hand it to each other through the shared store
(<output>/_store in the vault, carried by whatever syncs it) as a deterministic SQL dump, ledger.sql, plus
its sidecar ledger.json: publish() after every write run, sync_in() before every run.

Holds every imported row (nothing is deleted: lower-ranked duplicates are hidden by the v_txn
view and the edge matcher), balance anchors, card statements, holdings, contributions, invoices
and alert state. Derived columns (kind, category, ...) are recomputed by classify.categorize();
txn rows are rebuildable from the store's raw/ + rules.toml (`finance rebuild`); invoices and
alert_log exist only in the ledger and its dump (hence `backup`).

Read-only toward money. Stdlib only.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import model as M

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT;

CREATE TABLE IF NOT EXISTS imports (
  id INTEGER PRIMARY KEY,
  sha256 TEXT NOT NULL UNIQUE,
  source TEXT NOT NULL,
  rank INTEGER NOT NULL,
  file_name TEXT NOT NULL,            -- original basename
  archived TEXT NOT NULL DEFAULT '',  -- path under raw/ ('' for dry runs / tests)
  imported_at TEXT NOT NULL,
  rows_new INTEGER NOT NULL DEFAULT 0,
  rows_dup INTEGER NOT NULL DEFAULT 0
) STRICT;

CREATE TABLE IF NOT EXISTS windows (
  import_id INTEGER NOT NULL REFERENCES imports(id) ON DELETE CASCADE,
  account TEXT NOT NULL,
  rank INTEGER NOT NULL,
  start TEXT NOT NULL,
  end TEXT NOT NULL,
  PRIMARY KEY (import_id, account)
) STRICT;

CREATE TABLE IF NOT EXISTS txn (
  id INTEGER PRIMARY KEY,
  fp TEXT NOT NULL UNIQUE,
  account TEXT NOT NULL,
  posted TEXT NOT NULL,
  date TEXT NOT NULL,
  cents INTEGER NOT NULL,
  desc_raw TEXT NOT NULL,
  desc_key TEXT NOT NULL,
  dup_seq INTEGER NOT NULL DEFAULT 0,
  ext_id TEXT,
  payee TEXT,
  source TEXT NOT NULL,
  rank INTEGER NOT NULL,
  import_id INTEGER REFERENCES imports(id),
  extra TEXT NOT NULL DEFAULT '{}',
  imported_at TEXT NOT NULL,
  -- derived (classify.categorize / ledger): recomputable at any time
  kind TEXT,
  category TEXT,
  merchant TEXT,
  biz TEXT,
  tags TEXT NOT NULL DEFAULT '',      -- comma-separated, no spaces
  recurring_id TEXT,
  tax_class TEXT,
  rule_id TEXT,
  pair_fp TEXT,
  shadowed_by TEXT
) STRICT;
CREATE INDEX IF NOT EXISTS txn_acct_posted ON txn(account, posted);
CREATE INDEX IF NOT EXISTS txn_date ON txn(date);

CREATE TABLE IF NOT EXISTS balance (
  account TEXT NOT NULL,
  date TEXT NOT NULL,
  kind TEXT NOT NULL,
  cents INTEGER NOT NULL,
  source TEXT NOT NULL,
  import_id INTEGER,
  PRIMARY KEY (account, date, kind)
) STRICT;

CREATE TABLE IF NOT EXISTS statement (
  account TEXT NOT NULL,
  period_end TEXT NOT NULL,
  period_start TEXT NOT NULL,
  last4 TEXT NOT NULL,
  closing_date TEXT NOT NULL,
  due_date TEXT NOT NULL,
  prev_cents INTEGER NOT NULL,
  new_cents INTEGER NOT NULL,
  payments_cents INTEGER NOT NULL,
  purchases_cents INTEGER NOT NULL,
  fees_cents INTEGER NOT NULL,
  interest_cents INTEGER NOT NULL,
  min_due_cents INTEGER NOT NULL,
  credit_line_cents INTEGER NOT NULL,
  promo_end TEXT,
  mail_city TEXT,
  import_id INTEGER,
  PRIMARY KEY (account, period_end)
) STRICT;

CREATE TABLE IF NOT EXISTS holdings (
  account TEXT NOT NULL,
  as_of TEXT NOT NULL,
  symbol TEXT NOT NULL,
  description TEXT NOT NULL,
  value_cents INTEGER NOT NULL,
  quantity REAL,
  price_cents INTEGER,
  cost_basis_cents INTEGER,
  kind TEXT NOT NULL DEFAULT 'other',
  source TEXT NOT NULL DEFAULT '',
  import_id INTEGER,
  PRIMARY KEY (account, as_of, symbol)
) STRICT;

CREATE TABLE IF NOT EXISTS contrib (
  id INTEGER PRIMARY KEY,
  fp TEXT NOT NULL UNIQUE,
  account TEXT NOT NULL,
  date TEXT NOT NULL,
  cents INTEGER NOT NULL,
  tax_year INTEGER NOT NULL,
  kind TEXT NOT NULL,
  source TEXT NOT NULL,
  desc TEXT NOT NULL DEFAULT '',
  import_id INTEGER
) STRICT;

CREATE TABLE IF NOT EXISTS invoices (
  id TEXT PRIMARY KEY,                -- stable, human-readable, e.g. '<client>-2026-08'
  client TEXT NOT NULL,               -- key of budget.toml [clients.<key>]
  period_start TEXT,
  period_end TEXT,
  cents INTEGER NOT NULL,
  invoiced_on TEXT,
  sent_on TEXT,
  paid_on TEXT,
  paid_cents INTEGER NOT NULL DEFAULT 0,
  txn_fp TEXT,                        -- txn.fp of the (last) payment
  status TEXT NOT NULL CHECK (status IN ('draft','sent','partial','paid','unknown','void')),
  note TEXT NOT NULL DEFAULT ''
) STRICT;

CREATE TABLE IF NOT EXISTS alert_log (
  key TEXT PRIMARY KEY,
  first_seen TEXT NOT NULL,
  last_seen TEXT NOT NULL,
  last_notified TEXT
) STRICT;

CREATE VIEW IF NOT EXISTS v_txn AS
SELECT t.* FROM txn t
WHERE t.shadowed_by IS NULL
  AND NOT EXISTS (
    SELECT 1 FROM windows w
    WHERE w.account = t.account AND w.rank > t.rank AND t.posted BETWEEN w.start AND w.end);
"""


# ------------------------------------------------------------------ connection
def connect(path: Path | str | None = None, readonly: bool = False) -> sqlite3.Connection:
    """Open (and create/migrate) the ledger. New files are created 600 inside a 700 dir."""
    p = Path(path or M.paths().db)
    if readonly:
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=30)
    else:
        p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not p.exists():
            os.close(os.open(p, os.O_WRONLY | os.O_CREAT, 0o600))
        conn = sqlite3.connect(p, timeout=30)
    conn.isolation_level = None  # autocommit; multi-statement writes go through tx()
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    if not readonly:
        conn.execute("PRAGMA journal_mode=DELETE")
        init_schema(conn)
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    v = conn.execute("PRAGMA user_version").fetchone()[0]
    if v < SCHEMA_VERSION:
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    conn.commit()


@contextmanager
def tx(conn: sqlite3.Connection):
    """One atomic write: commit on success, roll back on any exception."""
    try:
        conn.execute("BEGIN")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def now_iso() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def get_meta(conn, key: str, default: str | None = None) -> str | None:
    r = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return r[0] if r else default


def set_meta(conn, key: str, value: str) -> None:
    conn.execute("INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


# --------------------------------------------------------------------- imports
def assign_dup_seq(txns: list[M.RawTxn]) -> None:
    """Fill desc_key and give identical (account, posted, cents, desc_key) rows within one file
    the occurrence indexes 0, 1, 2, ... in file order, so re-importing the same or an overlapping
    export reproduces the same fingerprints. Rows with ext_id keep dup_seq 0."""
    seen: dict[tuple, int] = {}
    for t in txns:
        if not t.desc_key:
            t.desc_key = M.desc_key_v1(t.desc_raw)
        if t.ext_id:
            t.dup_seq = 0
            continue
        k = (t.account, t.posted, t.cents, t.desc_key)
        t.dup_seq = seen.get(k, 0)
        seen[k] = t.dup_seq + 1


def is_imported(conn, sha256: str) -> bool:
    return conn.execute("SELECT 1 FROM imports WHERE sha256=?", (sha256,)).fetchone() is not None


def insert_parsed(conn: sqlite3.Connection, pf: M.ParsedFile, archived: str = "") -> dict:
    """Record one parsed file atomically: the import row, its coverage windows, transactions
    (INSERT OR IGNORE by fingerprint), balances, statement, holdings and contributions.
    Raises M.AlreadyImported when pf.sha256 is already recorded. Returns
    {'import_id', 'new', 'dup'}. Pending rows are skipped."""
    if pf.sha256 and is_imported(conn, pf.sha256):
        raise M.AlreadyImported(pf.file_name)
    txns = [t for t in pf.txns if not t.pending]
    assign_dup_seq(txns)
    stamp = now_iso()
    new = dup = 0
    with tx(conn):
        cur = conn.execute(
            "INSERT INTO imports(sha256, source, rank, file_name, archived, imported_at) VALUES(?,?,?,?,?,?)",
            (pf.sha256 or M.sha1("nosha", pf.file_name, stamp, id(pf)), pf.source, pf.rank, pf.file_name, archived, stamp))
        imp = cur.lastrowid
        for acct, (start, end) in (pf.windows or {}).items():
            conn.execute("INSERT OR REPLACE INTO windows(import_id, account, rank, start, end) VALUES(?,?,?,?,?)",
                         (imp, acct, pf.rank, M.iso(start), M.iso(end)))
        for t in txns:
            fp = M.txn_fp(t)
            row = (t.account, M.iso(t.posted), M.iso(t.date or t.posted), int(t.cents), M.mask_digits(t.desc_raw),
                   t.desc_key, t.dup_seq, t.ext_id, M.mask_digits(t.payee) if t.payee else None, t.source, pf.rank, imp,
                   json.dumps(t.extra or {}, sort_keys=True, default=str))
            have = conn.execute("SELECT rank FROM txn WHERE fp=?", (fp,)).fetchone()
            if have is None:
                conn.execute(
                    "INSERT INTO txn(fp, account, posted, date, cents, desc_raw, desc_key, dup_seq, ext_id, payee,"
                    " source, rank, import_id, extra, imported_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (fp, *row, stamp))
                new += 1
                continue
            dup += 1
            if pf.rank > have["rank"]:
                # the same row seen first from a lower-ranked source (e.g. a year-end summary imported
                # before its statement): the higher-ranked source takes it over, so the window filter
                # in v_txn doesn't hide it
                conn.execute("UPDATE txn SET date=?, desc_raw=?, payee=?, source=?, rank=?, import_id=?, extra=? WHERE fp=?",
                             (row[2], row[4], row[8], row[9], row[10], row[11], row[12], fp))
        for b in pf.balances:
            conn.execute("INSERT OR REPLACE INTO balance(account, date, kind, cents, source, import_id) VALUES(?,?,?,?,?,?)",
                         (b.account, M.iso(b.date), b.kind, int(b.cents), b.source, imp))
        if pf.statement:
            s = pf.statement
            conn.execute(
                "INSERT OR REPLACE INTO statement(account, period_end, period_start, last4, closing_date, due_date, prev_cents,"
                " new_cents, payments_cents, purchases_cents, fees_cents, interest_cents, min_due_cents, credit_line_cents,"
                " promo_end, mail_city, import_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (s.account, M.iso(s.period_end), M.iso(s.period_start), s.last4, M.iso(s.closing_date), M.iso(s.due_date),
                 s.prev_cents, s.new_cents, s.payments_cents, s.purchases_cents, s.fees_cents, s.interest_cents,
                 s.min_due_cents, s.credit_line_cents, s.promo_end, s.mail_city, imp))
        for h in pf.holdings:
            conn.execute(
                "INSERT OR REPLACE INTO holdings(account, as_of, symbol, description, value_cents, quantity, price_cents,"
                " cost_basis_cents, kind, source, import_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (h.account, M.iso(h.as_of), h.symbol, h.description, h.value_cents, h.quantity, h.price_cents,
                 h.cost_basis_cents, h.kind, h.source or pf.source, imp))
        seq: dict[tuple, int] = {}
        for c in pf.contributions:
            k = (c.account, M.iso(c.date), c.cents, c.kind, c.desc)
            n = seq.get(k, 0)
            seq[k] = n + 1
            conn.execute(
                "INSERT OR IGNORE INTO contrib(fp, account, date, cents, tax_year, kind, source, desc, import_id)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (M.sha1("contrib", *k, n), c.account, M.iso(c.date), c.cents, int(c.tax_year), c.kind, c.source, c.desc, imp))
        conn.execute("UPDATE imports SET rows_new=?, rows_dup=? WHERE id=?", (new, dup, imp))
    return {"import_id": imp, "new": new, "dup": dup}


# --------------------------------------------------------------------- queries
def visible(conn, account: str | None = None, start: str | None = None, end: str | None = None,
            by: str = "date", kinds: tuple[str, ...] | None = None) -> list[sqlite3.Row]:
    """Rows of v_txn (precedence and edge shadowing applied), optionally filtered by account,
    an inclusive [start, end] window on `by` ('date' or 'posted') and kinds."""
    assert by in ("date", "posted")
    q, args = "SELECT * FROM v_txn WHERE 1=1", []
    if account:
        q += " AND account=?"
        args.append(account)
    if start:
        q += f" AND {by}>=?"
        args.append(M.iso(start))
    if end:
        q += f" AND {by}<=?"
        args.append(M.iso(end))
    if kinds:
        q += f" AND kind IN ({','.join('?' * len(kinds))})"
        args.extend(kinds)
    return conn.execute(q + f" ORDER BY {by}, id", args).fetchall()


def data_through(conn) -> dict[str, str]:
    """account -> the latest date this ledger has complete data for: the max of coverage-window
    ends and posted dates of visible rows."""
    out: dict[str, str] = {}
    for r in conn.execute("SELECT account, max(end) FROM windows GROUP BY account"):
        out[r[0]] = r[1]
    for r in conn.execute("SELECT account, max(posted) FROM v_txn GROUP BY account"):
        if r[1] and (r[0] not in out or r[1] > out[r[0]]):
            out[r[0]] = r[1]
    return out


ANCHOR_PRIORITY = {"csv_end": 0, "stmt_new": 1, "simplefin": 2, "manual": 3, "holdings_total": 4, "csv_begin": 5, "stmt_prev": 6}


def latest_balance(conn, account: str) -> dict | None:
    """Best current balance: the newest balance anchor (ties broken by ANCHOR_PRIORITY), plus
    visible rows posted after it. Card statement anchors are stored in owner sign (owed < 0).
    Returns {'date', 'cents', 'anchor_kind', 'anchor_date'} or None."""
    rows = conn.execute("SELECT date, kind, cents FROM balance WHERE account=? AND kind NOT IN ('simplefin_available')",
                        (account,)).fetchall()
    if not rows:
        return None
    rows.sort(key=lambda r: (r["date"], -ANCHOR_PRIORITY.get(r["kind"], 9)))
    a = rows[-1]
    after = conn.execute("SELECT coalesce(sum(cents),0), max(posted) FROM v_txn WHERE account=? AND posted>?",
                         (account, a["date"])).fetchone()
    return {"date": max(a["date"], after[1] or a["date"]), "cents": a["cents"] + after[0],
            "anchor_kind": a["kind"], "anchor_date": a["date"]}


def latest_statement(conn, account: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM statement WHERE account=? ORDER BY period_end DESC LIMIT 1", (account,)).fetchone()


# -------------------------------------------------------------------- invoices
INVOICE_COLS = ("id", "client", "period_start", "period_end", "cents", "invoiced_on", "sent_on", "paid_on",
                "paid_cents", "txn_fp", "status", "note")


def upsert_invoice(conn, inv: dict) -> None:
    row = {k: inv.get(k) for k in INVOICE_COLS}
    row["paid_cents"] = int(row.get("paid_cents") or 0)
    row["note"] = row.get("note") or ""
    cols = ",".join(INVOICE_COLS)
    conn.execute(f"INSERT INTO invoices({cols}) VALUES({','.join('?' * len(INVOICE_COLS))})"
                 f" ON CONFLICT(id) DO UPDATE SET {','.join(f'{c}=excluded.{c}' for c in INVOICE_COLS if c != 'id')}",
                 [row[c] for c in INVOICE_COLS])


def invoices(conn, client: str | None = None) -> list[sqlite3.Row]:
    if client:
        return conn.execute("SELECT * FROM invoices WHERE client=? ORDER BY coalesce(period_start, invoiced_on)", (client,)).fetchall()
    return conn.execute("SELECT * FROM invoices ORDER BY client, coalesce(period_start, invoiced_on)").fetchall()


# ------------------------------------------------------------------- alert state
def alert_touch(conn, key: str, day: str) -> dict:
    """Record that alert `key` is active on `day`; returns {'first_seen', 'last_notified'}."""
    conn.execute("INSERT INTO alert_log(key, first_seen, last_seen) VALUES(?,?,?)"
                 " ON CONFLICT(key) DO UPDATE SET last_seen=excluded.last_seen", (key, day, day))
    r = conn.execute("SELECT first_seen, last_notified FROM alert_log WHERE key=?", (key,)).fetchone()
    return {"first_seen": r[0], "last_notified": r[1]}


def alert_notified(conn, key: str, day: str) -> None:
    conn.execute("UPDATE alert_log SET last_notified=? WHERE key=?", (day, key))


# ----------------------------------- shadowing, transfer pairs, continuity, rebuild
import bisect  # noqa: E402
import itertools  # noqa: E402
import re  # noqa: E402
import tempfile  # noqa: E402
import time  # noqa: E402
from collections import defaultdict  # noqa: E402

# Words nearly every bank description carries: they never count as a shared merchant token.
_SHADOW_STOPWORDS = frozenset(
    "PURCHASE MOBILE PAYMENT ONLINE BANKING CONF DES INDN PPD WEB CO ID THE AND FOR FROM WWW COM".split())
_LETTERS = re.compile(r"[^\W\d_]+")
_HARD_ANCHORS = frozenset(("csv_begin", "csv_end", "stmt_prev", "stmt_new"))
_ANCHOR_ORDER = {"csv_begin": 0, "stmt_prev": 1, "csv_end": 2, "stmt_new": 3, "simplefin": 4,
                 "simplefin_available": 5, "holdings_total": 6, "manual": 7}
_BACKUP_NAME = re.compile(r"^ledger-\d{8}\.sqlite$")
_LABELED_BACKUP = re.compile(r"^ledger-\d{8}-[A-Za-z0-9-]+\.sqlite$")
_KEPT_TABLES = ("invoices", "alert_log", "meta")


def apply_edge_shadowing(conn, days: int = 5) -> int:
    """Hide near-edge duplicates that the window filter in v_txn misses, e.g. a year-end-summary
    row dated 12/18 that posted 12/21 inside the first statement's window, or a SimpleFIN row
    posted the day after a CSV export ends.

    For every lower-ranked row that is visible in v_txn and whose posted date lies within `days`
    of a higher-ranked window edge of the same account (start - days <= posted < start, or
    end < posted <= end + days), find a higher-ranked row of the same account with equal cents,
    |date difference| <= days and at least one shared alphabetic token of 3+ letters in desc_key
    (or the same leading merchant word), not already claimed; match one-to-one, nearest date
    first, and set shadowed_by = <higher row fp> on the lower row. Idempotent: clears and
    recomputes shadowed_by for all rows each run. Returns the number of rows shadowed.

    Details: dates compare `date` (else `posted`); stopwords (PURCHASE, ONLINE, ...) never count
    as shared tokens and the leading word is used only when one side has no other token. Ranks
    are matched level by level (2 against 3, then 1 against 2-3). Rows already hidden by a window
    take part as claimants without being changed, so a higher row whose duplicate the window
    already hides is not claimed again by a genuinely new same-amount row just past the edge; a
    higher row and the rows matched to it count as one transaction per level. On a read-only
    connection the count is computed but nothing is stored."""
    days = int(days)
    with tx(conn):
        persist = _try_write(conn, "UPDATE txn SET shadowed_by=NULL WHERE shadowed_by IS NOT NULL")
        wins: dict[str, list[tuple[int, int, int]]] = defaultdict(list)
        for w in conn.execute("SELECT account, rank, start, end FROM windows"):
            wins[w["account"]].append((w["rank"], _ordinal(w["start"]), _ordinal(w["end"])))
        visible = {r[0] for r in conn.execute(_WINDOW_VISIBLE_IDS)}
        rows: dict[str, list[_ShadowRow]] = defaultdict(list)
        for r in conn.execute("SELECT id, fp, account, posted, date, cents, desc_key, rank FROM txn"):
            if r["account"] in wins:
                rows[r["account"]].append(_ShadowRow(r, r["id"] in visible))
        updates = [u for acct, rs in rows.items() for u in _shadow_account(rs, wins[acct], days)]
        if persist:
            conn.executemany("UPDATE txn SET shadowed_by=? WHERE id=?", updates)
    return len(updates)


def pair_transfers(conn, max_days: int = 4) -> dict:
    """Pair internal transfers one-to-one: rows with kind='transfer' and 'internal' in tags,
    visible in v_txn, opposite cents, different accounts, |date difference| <= max_days, nearest
    first; set pair_fp on both rows (clearing old pairs first). Returns
    {'paired': n_pairs, 'unpaired': [{'account','date','cents'}...]} where unpaired lists only
    rows inside the window that both accounts' data covers (data_through/windows), because
    payments before the card statements start have no counterpart by construction.

    Details: the distance is the posted-date difference (transaction dates break ties); zero
    rows never pair. 'unpaired' rows carry 'fp' too and are limited to posted dates inside the
    range every account with internal transfers has data for (latest coverage start .. earliest
    coverage end, coverage = windows plus visible rows). On a read-only connection (`finance
    check`) the pairs are computed but not stored."""
    max_days = int(max_days)
    with tx(conn):
        persist = _try_write(conn, "UPDATE txn SET pair_fp=NULL WHERE pair_fp IS NOT NULL")
        cands = [r for r in conn.execute("SELECT id, fp, account, posted, date, cents, tags FROM v_txn"
                                         " WHERE kind='transfer' AND cents<>0 ORDER BY posted, id")
                 if "internal" in _tag_set(r["tags"])]
        outflows: dict[int, list] = defaultdict(list)
        for r in cands:
            if r["cents"] < 0:
                outflows[-r["cents"]].append(r)
        pairs = []
        for a in cands:
            if a["cents"] <= 0:
                continue
            pa, da = _ordinal(a["posted"]), _ordinal(a["date"] or a["posted"])
            for b in outflows.get(a["cents"], ()):
                if b["account"] == a["account"]:
                    continue
                dp = abs(pa - _ordinal(b["posted"]))
                if dp <= max_days:
                    dd = abs(da - _ordinal(b["date"] or b["posted"]))
                    pairs.append((dp, dd, min(a["id"], b["id"]), max(a["id"], b["id"]), a, b))
        pairs.sort(key=lambda p: p[:4])
        used: set[int] = set()
        updates = []
        for *_, a, b in pairs:
            if a["id"] in used or b["id"] in used:
                continue
            used.update((a["id"], b["id"]))
            updates += [(b["fp"], a["id"]), (a["fp"], b["id"])]
        if persist:
            conn.executemany("UPDATE txn SET pair_fp=? WHERE id=?", updates)
        lo, hi = _joint_coverage(conn, {r["account"] for r in cands})
    unpaired = [{"account": r["account"], "date": r["date"] or r["posted"], "cents": r["cents"], "fp": r["fp"]}
                for r in cands if r["id"] not in used and lo is not None and lo <= r["posted"] <= hi]
    return {"paired": len(updates) // 2, "unpaired": unpaired}


def check_continuity(conn) -> list[dict]:
    """Balance continuity per account, the ledger's main correctness check. Start from the
    earliest anchor; walk visible rows by posted date and compare the running balance with every
    later anchor (csv_end, stmt_prev/stmt_new, simplefin). Card statements additionally chain:
    each statement's prev equals the previous statement's new. Returns one dict per anchor:
    {'account','date','kind','expected','actual','ok'} (simplefin mismatches are warnings:
    'ok' is None).

    Details: the start is the earliest csv_begin/stmt_prev anchor (else the earliest anchor) and
    is not itself reported. Every other anchor dated on or after it gets expected = the anchor,
    actual = start + sum(v_txn.cents for start date < posted <= anchor date) (anchors are end of
    day). The statement chain follows: stmt_prev(n+1) and stmt_new(n) share a date and both must
    equal the walk. 'ok' is True/False for csv_*/stmt_* anchors and None for simplefin,
    simplefin_available, holdings_total and manual."""
    out: list[dict] = []
    for (acct,) in conn.execute("SELECT DISTINCT account FROM balance ORDER BY account").fetchall():
        anchors = [dict(r) for r in conn.execute("SELECT date, kind, cents FROM balance WHERE account=?", (acct,))]
        begins = [a for a in anchors if a["kind"] in ("csv_begin", "stmt_prev")]
        if begins:
            start = min(begins, key=lambda a: (a["date"], _ANCHOR_ORDER[a["kind"]]))
        else:
            pool = [a for a in anchors if a["kind"] != "simplefin_available"] or anchors
            start = min(pool, key=lambda a: (a["date"], ANCHOR_PRIORITY.get(a["kind"], 9)))
        rows = conn.execute("SELECT posted, cents FROM v_txn WHERE account=? AND posted>? ORDER BY posted, id",
                            (acct, start["date"])).fetchall()
        posted = [r["posted"] for r in rows]
        running = list(itertools.accumulate(r["cents"] for r in rows))
        later = sorted((a for a in anchors if a is not start and a["date"] >= start["date"]),
                       key=lambda a: (a["date"], _ANCHOR_ORDER.get(a["kind"], 9), a["kind"]))
        for a in later:
            i = bisect.bisect_right(posted, a["date"])
            actual = start["cents"] + (running[i - 1] if i else 0)
            out.append({"account": acct, "date": a["date"], "kind": a["kind"], "expected": a["cents"],
                        "actual": actual, "ok": (actual == a["cents"]) if a["kind"] in _HARD_ANCHORS else None})
    return out


def rebuild(db_path: Path, raw_dir: Path) -> dict:
    """Recreate txn/imports/windows/balance/statement/holdings/contrib from the archived files in
    raw/ (the store's raw/; re-parsing each with the parser for its source dir) and the store's
    rules.toml, keeping invoices and alert_log. Writes a fresh database next to the old one, then
    os.replace()s it (old copy kept in backups/). Returns counts. `finance rebuild` syncs in
    first and re-derives and publishes afterwards.

    Details: the fresh DB is <db>.rebuild (600); invoices, alert_log and meta are copied over;
    every file in raw/<source>/ (not _failed/ or bofa-estmt-deposit/) goes through
    ingest.PARSERS under its original download name (parsers may read the account from it), and
    raw/simplefin/*.json through PARSERS['simplefin'] (parse_pull). Order: higher rank first,
    then oldest archive name, so a fingerprint shared by a statement row and a lower-ranked copy
    keeps the statement's row. Original imported_at stamps are kept. The rebuild is abandoned,
    leaving the ledger unchanged (RuntimeError, tracebacks in logs/), when any file fails to
    parse or when raw/ holds nothing although the ledger has imports (wrong machine, raw/ gone).
    Returns {'files','new','dup','skipped','missing','sources': {source: {'files','new','dup'}},
    'kept': {table: rows}, 'backup': path | None}; 'missing' counts old imports whose archived
    file is no longer in raw/ (their rows are gone from the new ledger)."""
    import ingest  # call time: ingest imports this module

    db_path, raw_dir = Path(db_path), Path(raw_dir)
    tmp = db_path.with_name(db_path.name + ".rebuild")
    _unlink_db(tmp)
    rules = M.load_rules()
    old = connect(db_path) if db_path.exists() else None
    new = None
    try:
        new = connect(tmp)
        os.chmod(tmp, 0o600)
        kept = _copy_kept(old, new)
        known = {} if old is None else {
            r["sha256"]: (r["file_name"], r["imported_at"], r["archived"])
            for r in old.execute("SELECT sha256, file_name, imported_at, archived FROM imports")}
        jobs, skipped = _rebuild_jobs(raw_dir, ingest)
        if not jobs and known:
            raise RuntimeError("rebuild abandoned: raw/ holds no archived files but the ledger has imports")
        sources: dict[str, dict] = {}
        rebuilt: set[str] = set()
        failed = 0
        with tempfile.TemporaryDirectory(prefix=".rebuild-", dir=db_path.parent) as work:
            for _, _, src, f in jobs:
                st = sources.setdefault(src, {"files": 0, "new": 0, "dup": 0})
                try:
                    sha = M.sha256_file(f)
                    parts = ingest.archive_parts(f.name)
                    name = (known.get(sha) or (None,))[0] or (parts[2] if parts else f.name)
                    pf = _reparse(ingest, src, f, Path(name).name, rules, Path(work))
                    pf.file_name, pf.sha256 = name, sha
                    res = insert_parsed(new, pf, archived=f"{src}/{f.name}")
                except M.AlreadyImported:  # a second archived copy of the same bytes
                    skipped += 1
                    continue
                except Exception as e:
                    failed += 1
                    M.log_exc(f"rebuild {src}", e)
                    continue
                rebuilt.add(sha)
                st["files"] += 1
                st["new"] += res["new"]
                st["dup"] += res["dup"]
                stamp = (known.get(sha) or (None, None))[1]
                if stamp:
                    with tx(new):
                        new.execute("UPDATE imports SET imported_at=? WHERE id=?", (stamp, res["import_id"]))
                        new.execute("UPDATE txn SET imported_at=? WHERE import_id=?", (stamp, res["import_id"]))
        missing = sum(1 for sha, (_, _, arch) in known.items() if arch and sha not in rebuilt)
        if missing:
            M.log(f"rebuild: {missing} earlier import(s) have no archived file in raw/ any more")
        if failed:
            M.log(f"rebuild: {failed} archived file(s) failed to parse; ledger unchanged")
            raise RuntimeError(f"rebuild abandoned: {failed} archived file(s) failed to parse (see logs/)")
        if new.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise RuntimeError("rebuild abandoned: the new ledger failed its integrity check")
        new.close()
        new = None
        saved = None
        if old is not None:
            saved = backup(old, db_path.parent / "backups")
            old.close()
            old = None
        os.replace(tmp, db_path)
        os.chmod(db_path, 0o600)
    finally:
        if new is not None:
            new.close()
        if old is not None:
            old.close()
        _unlink_db(tmp)
    return {"files": sum(s["files"] for s in sources.values()), "new": sum(s["new"] for s in sources.values()),
            "dup": sum(s["dup"] for s in sources.values()), "skipped": skipped, "missing": missing,
            "sources": sources, "kept": kept, "backup": str(saved) if saved else None}


def backup(conn, backups_dir: Path, keep: int = 14, label: str = "") -> Path:
    """Online backup with sqlite3.Connection.backup() to backups/ledger-YYYYMMDD.sqlite (600);
    keeps the newest `keep` files. Returns the path.

    Details: YYYYMMDD is M.today(); the copy is written to a private temp file in backups/ (700)
    and os.replace()d over any same-day backup, so a reader never sees a half-written file.
    label (letters, digits, '-'): backups/ledger-YYYYMMDD-<label>.sqlite instead, kept apart from
    the daily ones (sync_in saves the copy it replaces as 'before-g<N>'); the newest `keep`
    labeled files are kept."""
    d = Path(backups_dir)
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(d, 0o700)
    label = re.sub(r"[^A-Za-z0-9-]", "", label or "")
    final = d / (f"ledger-{M.today():%Y%m%d}-{label}.sqlite" if label else f"ledger-{M.today():%Y%m%d}.sqlite")
    fd, name = tempfile.mkstemp(prefix=f".{final.name}.", suffix=".tmp", dir=d)
    os.close(fd)
    tmp = Path(name)
    try:
        dst = sqlite3.connect(tmp)
        try:
            conn.backup(dst)
        finally:
            dst.close()
        os.chmod(tmp, 0o600)
        os.replace(tmp, final)
    finally:
        _unlink_db(tmp)
    _prune_backups(d, keep)
    return final


# -------------------------------------------------------------------- private
# v_txn's window filter alone (ignores shadowed_by, so it also works before/without clearing it)
_WINDOW_VISIBLE_IDS = ("SELECT t.id FROM txn t WHERE NOT EXISTS (SELECT 1 FROM windows w WHERE w.account = t.account"
                       " AND w.rank > t.rank AND t.posted BETWEEN w.start AND w.end)")


def _try_write(conn, sql: str, args=()) -> bool:
    """Run one write; False (nothing written) on a read-only connection."""
    try:
        conn.execute(sql, args)
        return True
    except sqlite3.OperationalError as e:
        if "readonly" in str(e).lower():
            return False
        raise


class _ShadowRow:
    __slots__ = ("id", "fp", "rank", "cents", "p", "d", "tokens", "lead", "visible")

    def __init__(self, r, visible: bool):
        self.id, self.fp, self.rank, self.cents = r["id"], r["fp"], r["rank"], r["cents"]
        self.p = _ordinal(r["posted"])
        self.d = _ordinal(r["date"] or r["posted"])
        words = _LETTERS.findall((r["desc_key"] or "").upper())
        self.tokens = {w for w in words if len(w) >= 3 and w not in _SHADOW_STOPWORDS}
        self.lead = words[0] if words and len(words[0]) >= 2 and words[0] not in _SHADOW_STOPWORDS else None
        self.visible = visible


def _same_merchant(a: _ShadowRow, b: _ShadowRow) -> bool:
    if a.tokens & b.tokens:
        return True
    # short merchant names ("BP#1234") have no 3+ letter token: fall back to the leading word
    return (not a.tokens or not b.tokens) and a.lead is not None and a.lead == b.lead


def _near_edge(posted: int, rank: int, wins: list[tuple[int, int, int]], days: int) -> bool:
    return any(wr > rank and (s - days <= posted < s or e < posted <= e + days) for wr, s, e in wins)


def _shadow_account(rows: list[_ShadowRow], wins: list[tuple[int, int, int]], days: int) -> list[tuple[str, int]]:
    """[(higher fp, lower row id)] for one account (see apply_edge_shadowing)."""
    top = max(w[0] for w in wins)
    parent: dict[int, int] = {}  # lower row id -> the row it was matched to

    def root(i: int) -> int:
        while i in parent:
            i = parent[i]
        return i

    out = []
    for rank in sorted({r.rank for r in rows if r.rank < top}, reverse=True):
        targets: dict[int, list[_ShadowRow]] = defaultdict(list)
        for t in rows:
            if t.rank > rank and t.visible:
                targets[t.cents].append(t)
        for lst in targets.values():
            lst.sort(key=lambda t: (t.d, t.id))
        dates = {c: [t.d for t in lst] for c, lst in targets.items()}
        pairs = []
        for c in rows:
            if c.rank != rank or c.cents not in targets:
                continue
            lst, ds = targets[c.cents], dates[c.cents]
            for t in lst[bisect.bisect_left(ds, c.d - days):bisect.bisect_right(ds, c.d + days)]:
                if _same_merchant(c, t):
                    pairs.append((abs(c.d - t.d), abs(c.p - t.p), c.id, t.id, c, t))
        pairs.sort(key=lambda p: p[:4])
        matched: set[int] = set()
        claimed: set[int] = set()
        for *_, c, t in pairs:
            g = root(t.id)
            if c.id in matched or g in claimed:
                continue
            matched.add(c.id)
            claimed.add(g)
            parent[c.id] = g
            if c.visible and _near_edge(c.p, rank, wins, days):
                out.append((t.fp, c.id))
    return out


def _ordinal(day) -> int:
    return M.to_date(day).toordinal()


def _tag_set(tags) -> set[str]:
    return {t.strip() for t in (tags or "").split(",") if t.strip()}


def _joint_coverage(conn, accounts: set[str]) -> tuple[str | None, str | None]:
    """(latest coverage start, earliest coverage end) over `accounts`; coverage = windows plus
    the posted dates of visible rows, from complete sources only (rank >= 2): a year-end summary
    lists charges but no payments, so it can't hold the counterpart of a transfer."""
    starts, ends = [], []
    for acct in accounts:
        w = conn.execute("SELECT min(start), max(end) FROM windows WHERE account=? AND rank>=2", (acct,)).fetchone()
        v = conn.execute("SELECT min(posted), max(posted) FROM v_txn WHERE account=? AND rank>=2", (acct,)).fetchone()
        lo = [x for x in (w[0], v[0]) if x]
        hi = [x for x in (w[1], v[1]) if x]
        if not lo or not hi:
            return None, None
        starts.append(min(lo))
        ends.append(max(hi))
    if not starts:
        return None, None
    return max(starts), min(ends)


def _copy_kept(old, new) -> dict[str, int]:
    """Copy invoices, alert_log and meta (the state that exists nowhere else) into `new`."""
    kept = {t: 0 for t in _KEPT_TABLES}
    if old is None:
        return kept
    with tx(new):
        for table in _KEPT_TABLES:
            try:
                rows = old.execute(f"SELECT * FROM {table}").fetchall()
            except sqlite3.OperationalError:  # table missing in an old file
                continue
            if not rows:
                continue
            have = {r[1] for r in new.execute(f"PRAGMA table_info({table})")}
            cols = [c for c in rows[0].keys() if c in have]
            new.executemany(f"INSERT OR REPLACE INTO {table}({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                            [tuple(r[c] for c in cols) for r in rows])
            kept[table] = len(rows)
    return kept


def _rebuild_jobs(raw_dir: Path, ingest) -> tuple[list[tuple], int]:
    """[(-rank, archive name, source, path)] sorted: higher rank first, then oldest name."""
    jobs, skipped = [], 0
    if not raw_dir.is_dir():
        return jobs, skipped
    for d in sorted(raw_dir.iterdir()):
        if not d.is_dir() or d.name.startswith(".") or d.name in (ingest.FAILED, ingest.DEPOSIT):
            continue
        files = [f for f in sorted(d.iterdir()) if f.is_file() and not f.name.startswith(".")]
        if d.name == "simplefin":
            use = [f for f in files if f.suffix.lower() == ".json"]
        else:
            use = files if d.name in ingest.PARSERS else []
        skipped += len(files) - len(use)
        jobs += [(-M.RANK.get(d.name, 0), f.name, d.name, f) for f in use]
    jobs.sort(key=lambda j: j[:3])
    return jobs, skipped


def _reparse(ingest, src: str, path: Path, name: str, rules: dict, work: Path) -> M.ParsedFile:
    parse = ingest.parser_for(src)
    if src == "simplefin":
        data = json.loads(path.read_text(encoding="utf-8"))
        return parse(data, rules, _fetched_at(path, data))
    with ingest.named_view(path, name, work) as view:
        return parse(view, rules)


_STAMP = re.compile(r"(\d{4})-?(\d{2})-?(\d{2})(?:[T_ -]?(\d{2})[:-]?(\d{2})(?:[:-]?(\d{2}))?)?")


def _fetched_at(path: Path, data) -> str:
    """When an archived SimpleFIN pull was fetched: the value simplefin.pull stored with it
    ('_request.fetched_at', or a top-level 'fetched_at'), else a YYYYMMDD[_HHMMSS] stamp in the
    file name, else the file's mtime (local, ISO seconds)."""
    if isinstance(data, dict):
        req = data.get("_request")
        for v in ((req.get("fetched_at") if isinstance(req, dict) else None), data.get("fetched_at")):
            if isinstance(v, str) and v.strip():
                return v.strip()
    m = _STAMP.search(path.stem)
    if m:
        try:
            return dt.datetime(*(int(x) if x else 0 for x in m.groups())).isoformat(timespec="seconds")
        except ValueError:
            pass
    return dt.datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds")


def _unlink_db(p: Path) -> None:
    for suffix in ("", "-journal", "-wal", "-shm"):
        Path(f"{p}{suffix}").unlink(missing_ok=True)


def _prune_backups(d: Path, keep: int) -> None:
    files = sorted((p for p in d.iterdir() if _BACKUP_NAME.match(p.name) and p.is_file()),
                   key=lambda p: p.name, reverse=True)
    for p in files[max(1, int(keep)):]:
        p.unlink(missing_ok=True)
    labeled = sorted((p for p in d.iterdir() if _LABELED_BACKUP.match(p.name) and p.is_file()),
                     key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
    for p in labeled[max(1, int(keep)):]:
        p.unlink(missing_ok=True)
    cutoff = time.time() - 86400  # temp files of a crashed backup
    for p in d.glob(".ledger-*.tmp"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
        except OSError:
            pass


# ------------------------------------------------------- cross-device handoff
# Every machine works on its own copy of the ledger. The copy travels as store/ledger.sql (dump_text)
# plus store/ledger.json, the sidecar {generation, sha256, bytes, machine_id, label, published_at,
# schema}; the vault's sync (Obsidian Sync, Syncthing, git) carries both to every machine. A write run ends with publish(); every
# run starts with sync_in(), which adopts a newer generation once its dump has fully arrived.
import hashlib  # noqa: E402
import math  # noqa: E402
import shutil  # noqa: E402
import sys  # noqa: E402

LOCAL_META = ("generation",)       # meta keys that stay on this machine: never in the dump
DUMP_HEADER = "-- finance ledger dump (ledger.dump_text): tables by name, rows by rowid; restored by ledger.sync_in"
MAX_DUMP_BYTES = 256 << 20
SYNC_WAIT = 60.0                   # a write run waits this long for a dump that is still syncing
SYNC_POLL = 2.0
_DUMP_BREAKS = re.compile(r"[\x00\n\r]")


class NoLedger(Exception):
    """No local working copy and no verified dump in the store to start from. The message is
    data-free and says what to do."""


class StoreBehind(Exception):
    """A write run must not start: the store holds a newer generation than this machine's copy
    and it can't be restored yet (its dump is still syncing, needs newer code, or failed to
    load). The message is the one log line, e.g. 'ledger dump from host-a g12 still syncing;
    skipped'; `finance` logs it and exits 0, and the next run tries again."""


NO_LEDGER_HINT = ("no ledger on this machine and none published in the store yet: run `finance ingest` to start "
                  "one, or `finance migrate-store` on a machine that still has a ledger from before the store")


def dump_text(conn) -> str:
    """The whole ledger as SQL text, deterministic: the same content always gives the same bytes.
    PRAGMA user_version, then every table sorted by name (its CREATE statement and its rows ORDER
    BY rowid), then indexes, views and triggers by name. Text with NUL/CR/LF is spelled with char(),
    so each row is one line (git diffs stay row-sized). The local-only meta keys (LOCAL_META) are
    left out. Loading it into an empty database and dumping again gives the same bytes."""
    uv = int(conn.execute("PRAGMA user_version").fetchone()[0])
    lines = [DUMP_HEADER, "PRAGMA foreign_keys=OFF;", "BEGIN TRANSACTION;", f"PRAGMA user_version={uv};"]
    objs = sorted((tuple(r) for r in conn.execute("SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL")),
                  key=lambda o: (o[1], o[0]))
    for kind, name, sql in objs:
        if kind != "table" or name.startswith("sqlite_"):
            continue
        lines.append(f"{sql};")
        q, args = f"SELECT * FROM {_ident(name)}", ()
        if name == "meta":
            q, args = q + f" WHERE key NOT IN ({','.join('?' * len(LOCAL_META))})", LOCAL_META
        lines += [f"INSERT INTO {_ident(name)} VALUES({','.join(map(_literal, row))});"
                  for row in conn.execute(q + " ORDER BY rowid", args)]
    if any(o[1] == "sqlite_sequence" for o in objs):  # AUTOINCREMENT counters (none in today's schema)
        lines.append('DELETE FROM "sqlite_sequence";')
        lines += [f"INSERT INTO \"sqlite_sequence\" VALUES({','.join(map(_literal, row))});"
                  for row in conn.execute('SELECT * FROM "sqlite_sequence" ORDER BY rowid')]
    for kind in ("index", "view", "trigger"):
        lines += [f"{sql};" for k, _, sql in objs if k == kind]
    lines.append("COMMIT;")
    return "\n".join(lines) + "\n"


def read_sidecar(p: M.Paths | None = None) -> dict:
    """store/ledger.json as a dict ({} when it is missing, unreadable or not a JSON object, e.g.
    while it syncs)."""
    p = p or M.paths()
    try:
        raw = p.dump_meta.read_bytes()
        d = json.loads(raw.decode("utf-8")) if len(raw) <= 65536 else None
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def local_generation(conn) -> int:
    """The generation this ledger was published or restored as (meta 'generation'; 0 if never)."""
    try:
        return _gen(get_meta(conn, "generation"))
    except sqlite3.Error:
        return 0


def db_generation(path: Path | None = None) -> int | None:
    """local_generation() of the ledger file at `path` (default: the working copy), read-only;
    None when there is no such file."""
    path = Path(path or M.paths().db)
    if not path.exists():
        return None
    try:
        conn = connect(path, readonly=True)
    except sqlite3.Error:
        return 0
    try:
        return local_generation(conn)
    finally:
        conn.close()


def store_status(p: M.Paths | None = None) -> dict:
    """The published ledger as the sidecar describes it, for `finance status`: {'generation',
    'label', 'machine_id', 'published_at', 'bytes', 'verified'} (verified: ledger.sql matches its
    sha256, i.e. it has fully arrived); {} when nothing is published."""
    p = p or M.paths()
    side = read_sidecar(p)
    if not side:
        return {}
    return {"generation": _gen(side.get("generation")), "label": _label(side), "machine_id": str(side.get("machine_id") or ""),
            "published_at": str(side.get("published_at") or "?"), "bytes": _gen(side.get("bytes")),
            "verified": _file_sha256(p.dump) == side.get("sha256")}


def publish(conn) -> dict:
    """Hand this ledger to the other machines. Writes store/ledger.sql (dump_text) and then
    store/ledger.json {generation, sha256, bytes, machine_id, label, published_at, schema}, each
    through a temp file in the store (fsync, 644, os.replace), and finally records the generation
    in the local meta. The generation is max(local, sidecar) + 1.

    Nothing is written when the dump's sha256 equals the sidecar's and ledger.sql still holds it
    (git and the vault's sync stay quiet; the local generation catches up with the sidecar's), when the
    ledger has no imports and no invoices (a fresh machine never publishes an empty ledger over
    the store), or when the sidecar's generation is greater than the local one: a newer
    generation was published that this machine never restored, and it is never overwritten
    (sync_in stops write runs in that state; this is the backstop, e.g. for a machine that
    published while this run was going). A failed publish leaves the store behind; the next
    write run publishes, because its dump differs from the sidecar. Returns {'published',
    'generation', 'bytes', 'sha256', 'reason'} (reason: None | 'unchanged' | 'empty' |
    'behind'; generation: the store's after the call)."""
    p = M.paths()
    data = dump_text(conn).encode("utf-8")
    sha = hashlib.sha256(data).hexdigest()
    side = read_sidecar(p)
    side_gen, local_gen = _gen(side.get("generation")), local_generation(conn)
    out = {"published": False, "generation": max(local_gen, side_gen), "bytes": len(data), "sha256": sha, "reason": None}
    if side.get("sha256") == sha and _file_sha256(p.dump) == sha:
        if side_gen > local_gen:
            with tx(conn):
                set_meta(conn, "generation", str(side_gen))
        out["reason"] = "unchanged"
        return out
    if _empty(conn):
        out["reason"] = "empty"
        return out
    if side_gen > local_gen:
        out["reason"] = "behind"
        return out
    gen = max(local_gen, side_gen) + 1
    M.shared_dir(p.store)
    _write_shared(p.dump, data)
    meta = {"generation": gen, "sha256": sha, "bytes": len(data), "machine_id": M.machine_id(), "label": M.host_label(),
            "published_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"), "schema": uv_of(conn)}
    _write_shared(p.dump_meta, (json.dumps(meta, sort_keys=True) + "\n").encode("utf-8"))
    with tx(conn):
        set_meta(conn, "generation", str(gen))
    out.update(published=True, generation=gen)
    return out


def sync_in(readonly: bool = False, wait: float | None = None) -> sqlite3.Connection:
    """Open this machine's working ledger, first adopting a newer published one.

    The store wins when the sidecar's generation is greater than the local one (0 without a local
    ledger) and sha256(ledger.sql) matches the sidecar. A mismatch means the dump is still
    syncing. A dump from newer code (schema above SCHEMA_VERSION) is not restored either.

    Restore: the dump is loaded into a temp DB in data/ (ATTACH disabled), user_version and meta
    'generation' are set and integrity_check must be ok; the existing local ledger is backed up
    (backups/ledger-YYYYMMDD-before-g<N>.sqlite) and replaced with os.replace (600). readonly
    (reports, dry runs): a newer dump is loaded into :memory: instead and nothing touches the disk.

    A newer generation that can't be restored: a write run waits up to `wait` seconds (default
    $FINANCE_SYNC_WAIT or SYNC_WAIT) for the dump to arrive and then raises StoreBehind ('ledger
    dump from <label> g<N> still syncing; skipped'): it must not run on an older copy, whose
    publish would overwrite that generation. readonly: noted on stderr, and the local copy is
    used (NoLedger without one).

    Without any local ledger: a write run starts an empty one only when the store has nothing
    published either (signs of a dump that hasn't fully arrived raise StoreBehind too); readonly
    raises NoLedger when there is nothing to read."""
    p = M.paths()
    conn, local_gen = _open_local(p, readonly)
    side, data = read_sidecar(p), None
    if _gen(side.get("generation")) > local_gen:
        data, side = _verified_dump(p, side, 0.0 if readonly else _sync_wait(wait))
    side_gen, label = _gen(side.get("generation")), _label(side)
    if side_gen <= local_gen:  # (also when a sidecar that arrived while we waited is no newer)
        return conn if conn is not None else _new_ledger(p, readonly)
    problem = None
    if data is None:
        problem = "still syncing"
    elif _gen(side.get("schema")) > SCHEMA_VERSION:
        problem = f"needs newer code (schema {_gen(side.get('schema'))} > {SCHEMA_VERSION})"
    else:
        try:
            if readonly:
                mem = _memory_copy(data, side)
                if conn is not None:
                    conn.close()
                return mem
            if conn is not None:
                conn.close()
                conn = None
            saved = _restore(p, data, side)
            M.log(f"store: restored ledger generation {side_gen} from {label}"
                  + (f" (the local copy is in {saved.parent.name}/{saved.name})" if saved else ""))
            return connect(p.db)
        except Exception as e:
            if readonly:  # nothing on disk or stdout from a read-only run
                problem = f"could not be loaded ({type(e).__name__})"
            else:
                M.log_exc("store restore", e)
                problem = "could not be restored"
    what = f"ledger dump from {label} g{side_gen} {problem}"
    if not readonly:
        if conn is not None:
            conn.close()
        raise StoreBehind(f"{what}; skipped")
    if conn is None:
        raise NoLedger(f"{what}, and this machine has no usable local copy; try again shortly")
    _note(readonly, f"store: {what}; using the local copy (generation {local_gen})")
    return conn


def uv_of(conn) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


# ---------------------------------------------------------- private (handoff)
def _open_local(p: M.Paths, readonly: bool) -> tuple[sqlite3.Connection | None, int]:
    """(connection, generation) of the working copy; (None, 0) when there is none or it can't be
    opened (a verified dump then replaces it; the old file is kept in backups/)."""
    if not p.db.exists():
        return None, 0
    try:
        conn = connect(p.db, readonly=readonly)
    except sqlite3.DatabaseError as e:
        if not readonly:
            M.log_exc("open the local ledger", e)
        return None, 0
    return conn, local_generation(conn)


def _new_ledger(p: M.Paths, readonly: bool) -> sqlite3.Connection:
    """No usable local copy and nothing newer to restore: start an empty ledger, unless the store
    shows signs of a published one that hasn't fully arrived (ledger.sql or ledger.json without a
    readable sidecar generation)."""
    if readonly:
        raise NoLedger(NO_LEDGER_HINT)
    if p.dump.exists() or p.dump_meta.exists():
        raise StoreBehind("ledger dump in the store still syncing (no readable ledger.json yet); skipped")
    return connect(p.db)
def _ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _literal(v) -> str:
    """One value as a SQL literal that reads back as the same value and type."""
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return str(int(v))
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if math.isnan(v):
            return "NULL"  # SQLite stores NaN as NULL anyway
        if math.isinf(v):
            return "9e999" if v > 0 else "-9e999"
        return repr(v) if v != 0 else "0.0"  # repr: the shortest text that reads back exactly
    if isinstance(v, (bytes, bytearray, memoryview)):
        return f"X'{bytes(v).hex().upper()}'"
    s, parts, last = str(v), [], 0
    for m in _DUMP_BREAKS.finditer(s):
        if m.start() > last:
            parts.append("'" + s[last:m.start()].replace("'", "''") + "'")
        parts.append(f"char({ord(m.group())})")
        last = m.end()
    if last < len(s) or not parts:
        parts.append("'" + s[last:].replace("'", "''") + "'")
    return "||".join(parts)


def _gen(v) -> int:
    if isinstance(v, bool):
        return 0
    try:
        return max(int(str(v).strip()), 0)
    except (TypeError, ValueError):
        return 0


def _label(side: dict) -> str:
    return re.sub(r"[^\w.-]", "", str(side.get("label") or ""))[:64] or "another machine"


def _empty(conn) -> bool:
    try:
        return not conn.execute("SELECT EXISTS(SELECT 1 FROM imports) OR EXISTS(SELECT 1 FROM invoices)").fetchone()[0]
    except sqlite3.Error:
        return False


def _file_sha256(path: Path) -> str | None:
    try:
        return M.sha256_file(path)
    except OSError:
        return None


def _sync_wait(wait: float | None) -> float:
    if wait is not None:
        return max(0.0, float(wait))
    try:
        return max(0.0, float(os.environ.get("FINANCE_SYNC_WAIT", SYNC_WAIT)))
    except ValueError:
        return SYNC_WAIT


def _note(readonly: bool, msg: str) -> None:
    """Read-only runs print reports (some as JSON) on stdout, so their notes go to stderr."""
    if readonly:
        print(dt.datetime.now().strftime("%H:%M:%S"), msg, file=sys.stderr, flush=True)
    else:
        M.log(msg)


def _read_dump(path: Path) -> bytes | None:
    try:
        if path.stat().st_size > MAX_DUMP_BYTES:
            return None
        return path.read_bytes()
    except OSError:
        return None


def _verified_dump(p: M.Paths, side: dict, wait: float) -> tuple[bytes | None, dict]:
    """(ledger.sql bytes, sidecar) once sha256(bytes) equals the sidecar's sha256, polling up to
    `wait` seconds (the sidecar is re-read too: a newer one may arrive meanwhile); (None, sidecar)
    if it never does. The bytes returned are the ones hashed, so a file still changing can't slip
    through between the check and the load."""
    deadline = time.monotonic() + wait
    while True:
        data = _read_dump(p.dump)
        if data is not None and hashlib.sha256(data).hexdigest() == side.get("sha256"):
            return data, side
        left = deadline - time.monotonic()
        if left <= 0:
            return None, side
        time.sleep(min(SYNC_POLL, left))
        side = read_sidecar(p) or side


def _load_dump(conn: sqlite3.Connection, data: bytes, side: dict) -> None:
    """Execute a dump into an empty database, then set user_version (from the sidecar's schema)
    and the local meta generation, and require integrity_check == ok. ATTACH is disabled first,
    so the script can't touch any other file (VACUUM INTO needs ATTACH too)."""
    conn.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
    conn.executescript(data.decode("utf-8"))
    conn.execute(f"PRAGMA user_version={_gen(side.get('schema')) or SCHEMA_VERSION}")
    init_schema(conn)  # tables a dump from older code lacks
    conn.execute("INSERT INTO meta(key, value) VALUES('generation', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (str(_gen(side.get("generation"))),))
    conn.commit()
    if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise RuntimeError("restore abandoned: the loaded ledger failed its integrity check")


def _memory_copy(data: bytes, side: dict) -> sqlite3.Connection:
    mem = sqlite3.connect(":memory:")
    try:
        _load_dump(mem, data, side)
    except BaseException:
        mem.close()
        raise
    mem.isolation_level = None
    mem.row_factory = sqlite3.Row
    mem.execute("PRAGMA foreign_keys=ON")
    return mem


def _restore(p: M.Paths, data: bytes, side: dict) -> Path | None:
    """Replace the working copy with the dump (see sync_in); returns the backup of the old copy."""
    gen = _gen(side.get("generation"))
    p.data.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(prefix=".ledger-restore-", suffix=".sqlite", dir=p.data)
    os.close(fd)
    tmp = Path(name)
    saved = None
    try:
        new = sqlite3.connect(tmp)
        try:
            _load_dump(new, data, side)
        finally:
            new.close()
        os.chmod(tmp, 0o600)
        if p.db.exists():
            saved = _backup_before_restore(p, gen)
        os.replace(tmp, p.db)
        os.chmod(p.db, 0o600)
        for suffix in ("-journal", "-wal", "-shm"):  # a stale journal must never meet the new file
            Path(f"{p.db}{suffix}").unlink(missing_ok=True)
    finally:
        _unlink_db(tmp)
    return saved


def _backup_before_restore(p: M.Paths, gen: int) -> Path:
    """Keep the copy a restore replaces: backups/ledger-YYYYMMDD-before-g<N>.sqlite. Opening it
    read-write first rolls back a hot journal; an unreadable file is kept byte for byte."""
    label = f"before-g{gen}"
    try:
        old = connect(p.db)
        try:
            return backup(old, p.backups, label=label)
        finally:
            old.close()
    except sqlite3.Error:
        p.backups.mkdir(parents=True, exist_ok=True, mode=0o700)
        dst = p.backups / f"ledger-{M.today():%Y%m%d}-{label}-raw.sqlite"
        shutil.copyfile(p.db, dst)
        os.chmod(dst, 0o600)
        return dst


def _write_shared(path: Path, data: bytes) -> None:
    """Atomically replace a store file: a hidden temp file in the same dir, fsync, 644,
    os.replace, then fsync the dir."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    try:
        dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass
