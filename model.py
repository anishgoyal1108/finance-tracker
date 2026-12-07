"""Shared contract for the finance pipeline: types, money/date helpers, masking, paths, config.

Read-only toward money: nothing in this repository moves money, places trades or logs into a
bank. It only observes exports and the SimpleFIN read API, and reports.

The code stays generic: no account numbers or last-4s, no names of people or companies, no
amounts. The personal data (rules.toml, budget.toml, the archived exports in raw/, the ledger dump)
lives in the store, <output>/_store inside the vault by default, so whatever syncs the vault
carries it to the owner's other machines. Only the SimpleFIN secret stays per machine, in
~/.config/finance/env (never printed, never put in os.environ, never synced). Descriptions are
masked to last-4s on the way in, for display.

This module is the interface between the parsers, the ledger, classification, policy, taxes and
rendering (see docs/reference.md): the other modules rely on these types and signatures.
Stdlib only.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import pwd
import re
import socket
import stat
import subprocess
import tomllib
import traceback
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

# ----------------------------------------------------------------- vocabulary
KINDS = ("spend", "refund", "income", "gift", "transfer", "interest", "fee")
TAX_CLASSES = ("se", "fellowship", "w2", "interest", "dividend", "none", "unknown")
ACCOUNT_KINDS = ("checking", "savings", "credit", "brokerage", "ira-roth", "ira-trad", "solo401k", "529", "cash", "other")
OWNERS = ("self", "commingled", "unknown")
CONTRIB_KINDS = ("roth-ira", "trad-ira", "solo401k-roth", "solo401k-pretax", "solo401k-employer",
                 "taxable", "rollover-529-roth", "other")
# Precedence of overlapping sources for one account: inside a higher-ranked import's coverage
# window, lower-ranked rows are hidden (kept in the table, filtered by the v_txn view).
RANK = {"bofa-csv": 3, "bofa-estmt": 3, "fidelity-history": 3, "fidelity-positions": 3,
        "manual": 3, "simplefin": 2, "bofa-yes": 1}


class ParseError(Exception):
    """The file is ours but failed validation. The message must not contain row text, amounts or
    account numbers: it reaches the journal, alerts and notifications."""


class NotMine(Exception):
    """The parser does not recognize the file; ingest leaves it where it is."""


class AlreadyImported(Exception):
    """A file with this sha256 is already in the ledger."""


# ---------------------------------------------------------------------- types
@dataclass
class RawTxn:
    """One transaction as a parser or SimpleFIN produces it.

    Sign convention (all sources, all accounts): cents is the effect on the owner's cash in that
    account. Money out is negative. Card charges are negative and card payments positive, so a
    card payment pairs with the opposite checking row to zero. (Card statements print the card's
    perspective; the BofA parsers flip it. SimpleFIN already reports the owner's perspective.)"""
    account: str                     # ledger account key from rules.toml [accounts.<key>]
    posted: str                      # YYYY-MM-DD posting date (part of the dedupe key)
    date: str                        # YYYY-MM-DD transaction date; = posted when unknown
    cents: int
    desc_raw: str                    # already passed through mask_digits()
    source: str                      # key of RANK
    ext_id: str | None = None        # source-native id (SimpleFIN transaction id)
    payee: str | None = None         # masked payee/memo when the source has one
    pending: bool = False            # parsers drop pending rows; kept for completeness
    extra: dict = field(default_factory=dict)  # parser detail (section, ref4, ...), JSON-serializable, no secrets
    desc_key: str = ""               # filled by the ledger: desc_key_v1(desc_raw)
    dup_seq: int = 0                 # filled by the ledger: index among identical keys within one file


@dataclass
class Balance:
    account: str
    date: str                        # YYYY-MM-DD, end of that day
    cents: int                       # owner sign: an owed card balance is negative
    kind: str                        # csv_begin | csv_end | stmt_prev | stmt_new | simplefin | simplefin_available | holdings_total | manual
    source: str


@dataclass
class Statement:
    """Credit-card statement summary, amounts as printed (card perspective: owed is positive,
    payments/credits negative)."""
    account: str
    last4: str
    period_start: str                # posting-date window, inclusive
    period_end: str
    closing_date: str
    due_date: str
    prev_cents: int
    new_cents: int
    payments_cents: int              # negative
    purchases_cents: int
    fees_cents: int
    interest_cents: int
    min_due_cents: int
    credit_line_cents: int
    promo_end: str | None = None
    mail_city: str | None = None     # "CITY ST" from the mailing block (never the street address)


@dataclass
class Holding:
    account: str
    as_of: str
    symbol: str
    description: str
    value_cents: int
    quantity: float | None = None
    price_cents: int | None = None
    cost_basis_cents: int | None = None
    kind: str = "other"              # stock | etf | fund | cash | bond | other
    source: str = ""


@dataclass
class Contribution:
    account: str
    date: str
    cents: int                       # positive = money into the account
    tax_year: int
    kind: str                        # CONTRIB_KINDS
    source: str
    desc: str = ""


@dataclass
class ParsedFile:
    source: str                      # key of RANK
    rank: int
    accounts: list[str]
    windows: dict[str, tuple[str, str]]   # account -> (start, end) posting dates this file fully covers
    txns: list[RawTxn] = field(default_factory=list)
    balances: list[Balance] = field(default_factory=list)
    statement: Statement | None = None
    holdings: list[Holding] = field(default_factory=list)
    contributions: list[Contribution] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)   # data-free
    file_name: str = ""              # original basename
    sha256: str = ""


# ---------------------------------------------------------------------- paths
@dataclass(frozen=True)
class Paths:
    home: Path
    data: Path        # this machine only (700/600): db, lock, logs/, backups/
    conf: Path
    env_file: Path    # the SimpleFIN credential, per machine (never synced)
    vault: Path
    out: Path         # where the notes go: FINANCE_OUTPUT, default <vault>/Finance
    db: Path          # the working ledger: a local copy of the published one
    rules: Path       # store/rules.toml
    budget: Path      # store/budget.toml
    raw: Path         # store/raw/<source>/, raw/simplefin/, raw/_failed/
    logs: Path
    backups: Path
    lock: Path
    downloads: Path
    host_gate: Path | None   # FINANCE_HOST_GATE: the election command; None = single-machine mode
    store: Path       # <output>/_store: shared with the owner's other machines through the vault (755/644)
    dump: Path        # store/ledger.sql: the published ledger (ledger.publish / ledger.sync_in)
    dump_meta: Path   # store/ledger.json: its sidecar {generation, sha256, bytes, machine_id, label, published_at, schema}
    inbox: Path       # store/inbox/: downloads a standby machine forwarded to the elected one


# without VAULT (the environment or ~/.config/finance/env) the vault is the current directory
VAULT_DEFAULT = Path.cwd()


def paths() -> Paths:
    """Resolved on every call so the environment (and tests) can override FINANCE_DATA,
    FINANCE_CONF, VAULT, FINANCE_OUTPUT, FINANCE_STORE, FINANCE_DOWNLOADS and FINANCE_HOST_GATE.
    HOME comes from the passwd entry, not $HOME (which may be someone else's under sudo). The
    store (FINANCE_STORE, default <output>/_store) is shared by every machine; data (the working
    ledger, lock, logs, backups) stays on this one. host_gate is None unless FINANCE_HOST_GATE
    names a command: without one this is the only machine and it is always active."""
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    data = Path(os.environ.get("FINANCE_DATA") or home / ".local/share/finance")
    conf = Path(os.environ.get("FINANCE_CONF") or home / ".config/finance")
    vault = Path(os.environ.get("VAULT") or VAULT_DEFAULT)
    out = Path(os.environ.get("FINANCE_OUTPUT") or vault / "Finance")
    store = Path(os.environ.get("FINANCE_STORE") or out / "_store")
    return Paths(
        home=home, data=data, conf=conf, env_file=conf / "env", vault=vault,
        out=out, db=data / "ledger.sqlite", rules=store / "rules.toml",
        budget=store / "budget.toml", raw=store / "raw", logs=data / "logs", backups=data / "backups",
        lock=data / "finance.lock",
        downloads=Path(os.environ.get("FINANCE_DOWNLOADS") or home / "Downloads"),
        host_gate=Path(os.environ["FINANCE_HOST_GATE"]) if os.environ.get("FINANCE_HOST_GATE") else None,
        store=store, dump=store / "ledger.sql", dump_meta=store / "ledger.json", inbox=store / "inbox",
    )


def shared_dir(d: Path) -> Path:
    """Create `d` and any missing parents as shared store dirs (755, whatever the umask) and make
    `d` itself 755. Returns `d`."""
    d = Path(d)
    missing = []
    q = d
    while not q.exists() and q.parent != q:
        missing.append(q)
        q = q.parent
    for q in reversed(missing):
        try:
            q.mkdir(mode=0o755)
        except FileExistsError:
            pass
        os.chmod(q, 0o755)
    if stat.S_IMODE(d.stat().st_mode) != 0o755:
        os.chmod(d, 0o755)
    return d


# ------------------------------------------------------------------- machine
_LABEL: dict[str, str] = {}


def machine_id() -> str:
    """This machine's identity in the published ledger's sidecar: /etc/machine-id
    (FINANCE_MACHINE_ID overrides it, for tests)."""
    v = (os.environ.get("FINANCE_MACHINE_ID") or "").strip()
    if v:
        return v
    try:
        return Path("/etc/machine-id").read_text(encoding="ascii").strip() or "unknown"
    except (OSError, UnicodeDecodeError):
        return "unknown"


def host_label() -> str:
    """A readable name for this machine: the first label of its Tailscale DNS name when
    `tailscale status --self --json` answers, else the hostname. FINANCE_HOST_LABEL overrides it.
    Cached per process."""
    v = (os.environ.get("FINANCE_HOST_LABEL") or "").strip()
    if v:
        return v
    if "label" not in _LABEL:
        name = ""
        try:
            r = subprocess.run(["tailscale", "status", "--self", "--json"], stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=10)
            if r.returncode == 0:
                name = str(json.loads(r.stdout)["Self"]["DNSName"]).split(".")[0]
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            pass
        name = re.sub(r"[^\w.-]", "", name or socket.gethostname())[:64]
        _LABEL["label"] = name or "unknown"
    return _LABEL["label"]


# ---------------------------------------------------------------------- money
_AMOUNT = re.compile(r"\d+(?:\.\d+)?|\.\d+")


def to_cents(text) -> int:
    """'1,234.56', '-1,234.56', '$1,234.56', '-$1,234.56', '(1,234.56)', '+12.3', Decimal('1.5')
    -> integer cents, exactly. Anything else (including sub-cent amounts) raises ParseError."""
    if isinstance(text, Decimal):
        d, neg = text, False
    else:
        s = str(text).strip().replace("−", "-")
        neg = False
        if s.startswith("(") and s.endswith(")"):
            neg, s = True, s[1:-1].strip()
        if s.startswith("-"):
            neg, s = not neg, s[1:].strip()
        elif s.startswith("+"):
            s = s[1:].strip()
        s = s.replace("$", "").replace(",", "").strip()
        if s.startswith("-"):  # "$-12.00"
            neg, s = not neg, s[1:]
        if not _AMOUNT.fullmatch(s):
            raise ParseError("not a money amount")
        try:
            d = Decimal(s)
        except InvalidOperation:
            raise ParseError("not a money amount") from None
    c = d * 100
    if c != c.to_integral_value():
        raise ParseError("amount has fractions of a cent")
    c = int(c)
    return -c if neg else c


def fmt_usd(cents: int | None, plus: bool = False) -> str:
    """12345 -> '$123.45', -500 -> '-$5.00' (exact, via Decimal); None -> '—'."""
    if cents is None:
        return "—"
    s = f"${Decimal(abs(int(cents))).scaleb(-2):,.2f}"
    if cents < 0:
        return "-" + s
    return ("+" + s) if plus and cents > 0 else s


# -------------------------------------------------------------------- masking
_CARD_NO = re.compile(r"\b(?:\d{4}[ -]){3}(\d{1,7})\b")
_LONG_RUN = re.compile(r"\d{7,}")


def mask_digits(s: str) -> str:
    """Spaced card numbers and any run of 7+ digits -> '…' + last 4. Applied to every description
    before it is stored; last-4s are the only account identifiers kept anywhere."""
    s = _CARD_NO.sub(lambda m: "…" + m.group(1)[-4:], s or "")
    return _LONG_RUN.sub(lambda m: "…" + m.group(0)[-4:], s)


def desc_key_v1(desc: str) -> str:
    """Frozen normalizer inside the dedupe fingerprint. Never edit it in place (that would
    silently duplicate rows on the next import): add desc_key_v2 and run `finance rebuild`."""
    s = (desc or "").upper()
    s = re.sub(r"CONF(?:IRMATION)?\s*#\s*\S+", "CONF#", s)
    s = re.sub(r"…\d{1,4}", "#", s)
    s = re.sub(r"\d{5,}", "#", s)
    return re.sub(r"\s+", " ", s).strip()


def sha1(*parts) -> str:
    return hashlib.sha1("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()


def txn_fp(t: RawTxn) -> str:
    """Stable row identity, kept across rebuilds (overrides, splits and invoices refer to it)."""
    if t.ext_id:
        return sha1("ext", t.source, t.account, t.ext_id)
    return sha1(t.account, t.posted, t.cents, t.desc_key or desc_key_v1(t.desc_raw), t.dup_seq)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


# ----------------------------------------------------------------------- dates
def today() -> dt.date:
    """FINANCE_TODAY=YYYY-MM-DD pins the date (tests, re-rendering a past day)."""
    v = os.environ.get("FINANCE_TODAY")
    return dt.date.fromisoformat(v) if v else dt.date.today()


def to_date(v) -> dt.date:
    if isinstance(v, dt.datetime):
        return v.date()
    if isinstance(v, dt.date):
        return v
    return dt.date.fromisoformat(str(v)[:10])


def iso(v) -> str:
    return to_date(v).isoformat()


def month_key(v) -> str:
    return to_date(v).strftime("%Y-%m")


# ---------------------------------------------------------------------- config
def load_toml(path: Path) -> dict:
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        return {}


def load_rules(p: Paths | None = None) -> dict:
    return load_toml((p or paths()).rules)


def load_budget(p: Paths | None = None) -> dict:
    return load_toml((p or paths()).budget)


def load_env(path: Path | None = None) -> dict[str, str]:
    """KEY=VALUE lines of ~/.config/finance/env. The values are secrets: never print or log them,
    and never copy them into os.environ (child processes would inherit them)."""
    out: dict[str, str] = {}
    try:
        text = Path(path or paths().env_file).read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        if re.fullmatch(r"[A-Z][A-Z0-9_]*", k.strip()):
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def accounts(rules: dict) -> dict[str, dict]:
    return dict(rules.get("accounts") or {})


def account_for_last4(rules: dict, last4: str) -> str | None:
    last4 = str(last4).strip()
    for key, a in accounts(rules).items():
        if str(a.get("last4", "")) == last4 or last4 in [str(x) for x in a.get("aliases") or []]:
            return key
    return None


def account_label(rules: dict, key: str) -> str:
    a = accounts(rules).get(key) or {}
    label = a.get("label") or key
    return f"{label} …{a['last4']}" if a.get("last4") else label


def account_owner(rules: dict, key: str) -> str:
    return (accounts(rules).get(key) or {}).get("owner") or "unknown"


# --------------------------------------------------------------------- logging
def log(*parts) -> None:
    """stdout -> journald for services. Counts and statuses only: no amounts, descriptions or
    account numbers."""
    print(dt.datetime.now().strftime("%H:%M:%S"), *parts, flush=True)


def log_exc(where: str, exc: BaseException) -> None:
    """The full traceback goes to ~/.local/share/finance/logs/ (600); only the exception type and
    location reach stdout/journald, because exception messages can quote row text."""
    p = paths()
    tb = traceback.extract_tb(exc.__traceback__)
    loc = f"{Path(tb[-1].filename).name}:{tb[-1].lineno}" if tb else "?"
    try:
        p.logs.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(p.logs / f"finance-{today():%Y%m}.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(f"--- {dt.datetime.now().isoformat(timespec='seconds')} {where}\n")
            traceback.print_exception(exc, file=f)
    except OSError:
        pass
    log(f"{where}: {type(exc).__name__} at {loc} (traceback in logs/)")
