"""Fidelity exports -> model.ParsedFile (rank 3).

    sniff(path)                   'fidelity-positions' | 'fidelity-history' | None
    parse_positions(path, rules)  Portfolio_Positions_<Mon-DD-YYYY>.csv, a snapshot: one Holding per
                                  (account, symbol) + Balance(kind='holdings_total') per account; no
                                  coverage windows
    parse_history(path, rules)    History_for_Account_<acct>.csv / Accounts_History*.csv: RawTxn per row
                                  with a non-zero Amount ($), as printed (+ = cash into the account),
                                  + Contribution per rules.toml [fidelity].contribution match

No real export has been seen yet, so the layouts follow Fidelity's documented public formats and
the parsers are strict about headers and tolerant about values: columns are found by name (any
order, extra columns ignored, trailing empty cells allowed); a header that lacks a required column
raises ParseError("unrecognized Fidelity export") instead of guessing; values accept '$1,234.56',
'+$12.34', '-1.23%', '--' and blanks; footers (quoted disclaimers, "Date downloaded ...") end the
data. Accounts resolve by the last 4 characters of the account number through rules.toml
last4/aliases, and an unknown account raises ParseError. ParseError messages never quote row text,
amounts or account numbers.

guess_kind() and merge_holdings() are shared with simplefin.py.

Read-only toward money. Stdlib only.
"""
from __future__ import annotations

import csv
import dataclasses
import datetime as dt
import io
import re
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import model as M

POSITIONS = "fidelity-positions"
HISTORY = "fidelity-history"
UNRECOGNIZED = "unrecognized Fidelity export"
MAX_BYTES = 32 << 20

POS_SIGNATURE = ["Account Number", "Account Name", "Symbol"]
POS_REQUIRED = ("Account Number", "Account Name", "Symbol", "Description", "Quantity", "Last Price",
                "Current Value", "Cost Basis Total")
HIST_REQUIRED = ("Run Date", "Action", "Symbol", "Description", "Quantity", "Price ($)", "Amount ($)")

_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
_NA = frozenset({"", "-", "--", "n/a", "na"})
_NUMBER = re.compile(r"\d+(?:\.\d*)?|\.\d+")
_MDY = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{4})")
_NAME_DATE = re.compile(r"Positions_([A-Za-z]{3})-(\d{1,2})-(\d{4})")
_DOWNLOADED = re.compile(r"Date downloaded\W*(?:([A-Za-z]{3})[A-Za-z]*[-\s]+(\d{1,2}),?[-\s]+(\d{4})"
                         r"|(\d{1,2})/(\d{1,2})/(\d{4}))", re.I)
_FILE_ACCOUNT = re.compile(r"History_for_Account_([A-Za-z0-9]+)", re.I)
_ACCOUNT_TOKEN = re.compile(r"[A-Za-z0-9]*\d[A-Za-z0-9]*")
_PRIOR_YEAR = re.compile(r"\bPRIOR\s*(?:TAX\s*)?(?:YEAR|YR)\b", re.I)
_PENDING = re.compile(r"\s*pending\s+activity\s*", re.I)
_TOTAL = re.compile(r"\s*(?:account\s+)?totals?\s*", re.I)


# ------------------------------------------------------------ shared helpers
_CASH_SYMBOLS = frozenset({"CASH", "CORE", "FCASH", "SPAXX", "FDRXX", "FZFXX", "SPRXX"})
_CASH_DESC = re.compile(r"MONEY\s*MARKET|\bMMKT\b|\bHELD IN\b|CASH RESERVES|\bGOV(?:ERNMEN)?T CASH\b|TREASURY ONLY"
                        r"|\bSWEEP\b|\bFDIC\b|CORE POSITION|^\s*CASH\s*$|^\s*PENDING ACTIVITY\s*$", re.I)
_TICKER = re.compile(r"[A-Z]{1,5}(?:[./][A-Z]{1,2})?")
_CUSIP = re.compile(r"(?=[0-9A-Z]*\d)[0-9A-Z]{9}")


def guess_kind(symbol: str, description: str = "") -> str:
    """Holding kind (model.Holding.kind) from the symbol and description: money market, core,
    sweep and cash positions ('SPAXX**', 'HELD IN MONEY MARKET') -> cash; 5 letters ending in X
    -> fund; 'ETF' in the description -> etf; a CUSIP -> bond; a plain ticker -> stock; else other."""
    s = (symbol or "").strip().upper()
    d = (description or "").strip()
    if s.endswith("*") or s.rstrip("*") in _CASH_SYMBOLS or _CASH_DESC.search(d):
        return "cash"
    s = s.rstrip("*")
    if re.fullmatch(r"[A-Z]{4}X", s):
        return "fund"
    if re.search(r"\bETF\b", d, re.I):
        return "etf"
    if _CUSIP.fullmatch(s):
        return "bond"
    if _TICKER.fullmatch(s):
        return "stock"
    return "other"


def merge_holdings(items: list[M.Holding]) -> list[M.Holding]:
    """One Holding per (account, as_of, symbol), the holdings table's key: lots of one security
    (a position held in both Cash and Margin, several tax lots) are summed. Quantity and cost
    basis become None when any lot lacks them; the first known price is kept."""
    out: dict[tuple, M.Holding] = {}
    for h in items:
        k = (h.account, h.as_of, h.symbol)
        a = out.get(k)
        if a is None:
            out[k] = dataclasses.replace(h)
            continue
        a.value_cents += h.value_cents
        a.quantity = None if a.quantity is None or h.quantity is None else a.quantity + h.quantity
        a.cost_basis_cents = (None if a.cost_basis_cents is None or h.cost_basis_cents is None
                              else a.cost_basis_cents + h.cost_basis_cents)
        if a.price_cents is None:
            a.price_cents = h.price_cents
    return list(out.values())


# ------------------------------------------------------------------- values
def _decimal(text) -> Decimal | None:
    """'$1,234.56', '+$12.34', '-$1.00', '$-1.00', '(5.00)', '-1.23%', '1,234.567' -> Decimal;
    '--', 'n/a' and blanks -> None; anything else raises ParseError (data-free)."""
    s = str(text if text is not None else "").strip().replace("−", "-")
    if s.lower() in _NA:
        return None
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg, s = True, s[1:-1].strip()
    if s[:1] in ("+", "-"):
        neg = neg != (s[0] == "-")
        s = s[1:].strip()
    s = s.replace("$", "").replace(",", "").strip()
    if s[:1] == "-":  # "$-12.00"
        neg, s = not neg, s[1:].strip()
    if s.endswith("%"):
        s = s[:-1].strip()
    if not _NUMBER.fullmatch(s):
        raise M.ParseError("Fidelity export: a value is not a number")
    d = Decimal(s)
    return -d if neg else d


def _round_cents(d: Decimal | None) -> int | None:
    """Dollars -> cents, rounded half up (prices such as bond quotes carry sub-cent digits)."""
    return None if d is None else int((d * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _exact_cents(text) -> int | None:
    """Cash amounts must be whole cents."""
    d = _decimal(text)
    if d is None:
        return None
    c = d * 100
    if c != c.to_integral_value():
        raise M.ParseError("Fidelity export: an amount has fractions of a cent")
    return int(c)


def _lenient(text) -> float | None:
    """Detail-only numbers (quantity, price in RawTxn.extra): unreadable -> None."""
    try:
        d = _decimal(text)
    except M.ParseError:
        return None
    return float(d) if d is not None else None


def _date(y, m, d) -> dt.date | None:
    try:
        return dt.date(int(y), int(m), int(d))
    except (TypeError, ValueError):
        return None


def _mdy(text) -> dt.date | None:
    m = _MDY.fullmatch(str(text or "").strip())
    return _date(m.group(3), m.group(1), m.group(2)) if m else None


def _mon_dd_yyyy(mon: str, day: str, year: str) -> dt.date | None:
    return _date(year, _MONTHS.get(mon[:3].lower()), day)


# ------------------------------------------------------------------- reading
def _read(path: Path) -> str:
    if path.stat().st_size > MAX_BYTES:
        raise M.ParseError("Fidelity export: file too large")
    raw = path.read_bytes()
    if b"\x00" in raw:
        raise M.ParseError(UNRECOGNIZED)
    return raw.decode("utf-8-sig", errors="replace")


def _rows(text: str) -> list[list[str]]:
    try:
        return list(csv.reader(io.StringIO(text, newline="")))
    except csv.Error:
        raise M.ParseError(UNRECOGNIZED) from None


def _fields(line: str) -> list[str]:
    try:
        return next(csv.reader([line]), [])
    except csv.Error:
        return []


def _nonblank(cells) -> bool:
    return any(c.strip() for c in cells)


def _header(row: list[str]) -> list[str]:
    h = [c.strip().lstrip("\ufeff").strip() for c in row]
    while h and not h[-1]:
        h.pop()
    return h


def _columns(header: list[str], required: tuple[str, ...]) -> dict[str, int]:
    col: dict[str, int] = {}
    for i, name in enumerate(header):
        if name and name not in col:
            col[name] = i
    if any(r not in col for r in required):
        raise M.ParseError(UNRECOGNIZED)
    return col


def _cell(row: list[str], col: dict[str, int], name: str) -> str:
    i = col.get(name)
    return row[i].strip() if i is not None and i < len(row) else ""


def _account_token(text: str) -> str | None:
    """'Z00009876', 'ROTH IRA 200004321', 'Individual (Z00009876)' -> the trailing account number."""
    toks = _ACCOUNT_TOKEN.findall(text or "")
    return toks[-1] if toks and len(toks[-1]) >= 4 else None


def _account_key(rules: dict, token: str | None) -> str:
    if not token:
        raise M.ParseError("Fidelity export: a row has no account number")
    key = M.account_for_last4(rules, token[-4:])
    if not key:
        raise M.ParseError("unknown Fidelity account (add its last 4 to rules.toml)")
    return key


# --------------------------------------------------------------------- sniff
def sniff(path) -> str | None:
    """'fidelity-positions' when the first non-empty line starts with Account Number,Account
    Name,Symbol; 'fidelity-history' when a line starts with Run Date,; else None. Never raises."""
    try:
        with open(path, "rb") as f:
            head = f.read(64 << 10)
    except OSError:
        return None
    if not head or b"\x00" in head:
        return None
    lines = head.decode("utf-8-sig", errors="replace").splitlines()
    first = next((ln for ln in lines if ln.strip()), "")
    if [c.strip() for c in _fields(first)[:3]] == POS_SIGNATURE:
        return POSITIONS
    for ln in lines[:100]:
        f = _fields(ln)
        if len(f) > 1 and f[0].strip().lstrip("\ufeff") == "Run Date":
            return HISTORY
    return None


# ----------------------------------------------------------------- positions
def _positions_as_of(text: str, name: str) -> str:
    """The "Date downloaded" footer line (intrinsic to the file), else the file name's date."""
    d = None
    m = _DOWNLOADED.search(text)
    if m:
        d = _mon_dd_yyyy(m.group(1), m.group(2), m.group(3)) if m.group(1) else _date(m.group(6), m.group(4), m.group(5))
    if d is None:
        m = _NAME_DATE.search(name)
        d = _mon_dd_yyyy(*m.groups()) if m else None
    if d is None:
        raise M.ParseError("Fidelity positions: no as-of date (file name or 'Date downloaded' line)")
    return d.isoformat()


def parse_positions(path, rules: dict) -> M.ParsedFile:
    path = Path(path)
    text = _read(path)
    rows = _rows(text)
    start = next((i for i, r in enumerate(rows) if _nonblank(r)), None)
    if start is None:
        raise M.ParseError(UNRECOGNIZED)
    header = _header(rows[start])
    col = _columns(header, POS_REQUIRED)
    n, need = len(header), max(col[c] for c in POS_REQUIRED) + 1
    as_of = _positions_as_of(text, path.name)
    keys: dict[str, str] = {}      # account-number token -> ledger key
    holdings: list[M.Holding] = []
    totals: dict[str, int] = {}
    skipped = 0
    for r in rows[start + 1:]:
        if not _nonblank(r):
            continue
        if len(r) < need:
            break                  # footer: disclaimers, "Date downloaded ..."
        if _nonblank(r[n:]):
            raise M.ParseError("Fidelity positions: a row does not match the header")
        sym, desc = _cell(r, col, "Symbol"), _cell(r, col, "Description")
        if _TOTAL.fullmatch(sym) or _TOTAL.fullmatch(desc):
            continue
        tok = _account_token(_cell(r, col, "Account Number"))
        if not tok:
            skipped += 1
            continue
        if tok not in keys:
            keys[tok] = _account_key(rules, tok)
        key = keys[tok]
        value = _round_cents(_decimal(_cell(r, col, "Current Value")))
        pending = bool(_PENDING.fullmatch(sym) or _PENDING.fullmatch(desc))
        if value is None:
            skipped += 0 if pending else 1
            continue
        totals[key] = totals.get(key, 0) + value
        if pending:   # "Pending Activity": value only, counted in the account total like Fidelity does
            holdings.append(M.Holding(key, as_of, "PENDING", "Pending activity", value, kind="cash", source=POSITIONS))
            continue
        qty = _decimal(_cell(r, col, "Quantity"))
        masked = M.mask_digits(desc)
        holdings.append(M.Holding(
            account=key, as_of=as_of, symbol=sym.rstrip("*").strip().upper() or masked[:40].upper() or "UNKNOWN",
            description=masked, value_cents=value, quantity=float(qty) if qty is not None else None,
            price_cents=_round_cents(_decimal(_cell(r, col, "Last Price"))),
            cost_basis_cents=_round_cents(_decimal(_cell(r, col, "Cost Basis Total"))),
            kind=guess_kind(sym, desc), source=POSITIONS))
    pf = M.ParsedFile(source=POSITIONS, rank=M.RANK[POSITIONS], accounts=sorted(set(keys.values())), windows={},
                      holdings=merge_holdings(holdings),
                      balances=[M.Balance(k, as_of, c, "holdings_total", POSITIONS) for k, c in sorted(totals.items())],
                      file_name=path.name, sha256=M.sha256_file(path))
    if skipped:
        pf.warnings.append(f"fidelity positions: {skipped} row(s) without an account or value skipped")
    if not holdings:
        pf.warnings.append("fidelity positions: no positions in the file")
    return pf


# ------------------------------------------------------------------- history
def _contribution_rules(rules: dict) -> list[tuple[re.Pattern, str, set[str] | None]]:
    out = []
    for r in (rules.get("fidelity") or {}).get("contribution") or []:
        try:
            pat = re.compile(str(r["match"]), re.I)
        except (KeyError, TypeError, re.error):
            raise M.ParseError("rules.toml [fidelity].contribution: a rule has no valid 'match' regex") from None
        kind = str(r.get("kind") or "")
        if kind not in M.CONTRIB_KINDS:
            raise M.ParseError("rules.toml [fidelity].contribution: unknown kind (see model.CONTRIB_KINDS)")
        acct = r.get("account")
        accts = None if not acct else ({str(acct)} if isinstance(acct, str) else {str(a) for a in acct})
        out.append((pat, kind, accts))
    return out


def parse_history(path, rules: dict) -> M.ParsedFile:
    path = Path(path)
    text = _read(path)
    rows = _rows(text)
    hi = next((i for i, r in enumerate(rows) if r and r[0].strip().lstrip("\ufeff").strip() == "Run Date"), None)
    if hi is None:
        raise M.ParseError(UNRECOGNIZED)
    header = _header(rows[hi])
    col = _columns(header, HIST_REQUIRED)
    n = len(header)
    m = _FILE_ACCOUNT.search(path.name)
    file_tok = _account_token(m.group(1)) if m else None
    crules = _contribution_rules(rules)
    keys: dict[str, str] = {}
    txns: list[M.RawTxn] = []
    contribs: list[M.Contribution] = []
    span: dict[str, tuple[dt.date, dt.date]] = {}
    footer = False
    for r in rows[hi + 1:]:
        if not _nonblank(r):
            continue
        run = _mdy(_cell(r, col, "Run Date"))
        if run is None:
            footer = True          # disclaimers, "Date downloaded ..."
            continue
        if footer:
            raise M.ParseError("Fidelity history: a row without a readable run date inside the data")
        if _nonblank(r[n:]):
            raise M.ParseError("Fidelity history: a row does not match the header")
        tok = None
        for c in ("Account Number", "Account"):
            tok = _account_token(_cell(r, col, c)) if c in col else None
            if tok:
                break
        tok = tok or file_tok
        if tok not in keys:
            keys[tok] = _account_key(rules, tok)
        key = keys[tok]
        lo, hi_ = span.get(key, (run, run))
        span[key] = (min(lo, run), max(hi_, run))
        cents = _exact_cents(_cell(r, col, "Amount ($)"))
        if not cents:
            continue
        action, symbol = _cell(r, col, "Action"), _cell(r, col, "Symbol")
        settle = _mdy(_cell(r, col, "Settlement Date"))
        extra: dict = {"symbol": symbol} if symbol else {}
        for k, c in (("quantity", "Quantity"), ("price", "Price ($)")):
            v = _lenient(_cell(r, col, c))
            if v:
                extra[k] = v
        if _cell(r, col, "Type"):
            extra["type"] = _cell(r, col, "Type")
        txns.append(M.RawTxn(account=key, posted=(settle or run).isoformat(), date=run.isoformat(), cents=cents,
                             desc_raw=M.mask_digits(" ".join(x for x in (action, symbol) if x)), source=HISTORY,
                             extra=extra))
        if cents > 0:
            masked = M.mask_digits(action)
            kind = next((k for pat, k, accts in crules if (accts is None or key in accts) and pat.search(masked)), None)
            if kind:
                tax_year = run.year - 1 if _PRIOR_YEAR.search(action) else run.year   # CURRENT YEAR -> run year
                contribs.append(M.Contribution(key, run.isoformat(), cents, tax_year, kind, HISTORY, masked))
    pf = M.ParsedFile(source=HISTORY, rank=M.RANK[HISTORY], accounts=sorted(span),
                      windows={k: (a.isoformat(), b.isoformat()) for k, (a, b) in sorted(span.items())},
                      txns=txns, contributions=contribs, file_name=path.name, sha256=M.sha256_file(path))
    if not span:
        pf.warnings.append("fidelity history: no activity rows in the file")
    return pf
