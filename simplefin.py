"""SimpleFIN Bridge (read-only API): claim a setup token, pull accounts/transactions/holdings into
the ledger, list accounts for mapping.

Protocol (https://www.simplefin.org/protocol.html): a setup token is a base64 claim URL; one POST
to it returns the access URL https://USER:PASS@host/path; GET <path>/accounts returns
{"errors": [...], "accounts": [...]} with decimal-string amounts in the owner's perspective
(purchases negative, so nothing is flipped) and unix timestamps, which become dates in
FINANCE_TIMEZONE (an IANA name such as America/Chicago; UTC when unset). Pending rows (pending=true or posted=0) are skipped.

The access URL is the secret. It stays on each machine (~/.config/finance/env, 600; copy it to a
second machine by hand) and is read only here, through model.load_env(). It is never printed, logged, put
in os.environ, archived (pulls are archived, scrubbed, in the shared store's raw/simplefin/),
returned or quoted in an exception. Requests go to the URL with
the credentials stripped plus an `Authorization: Basic` header; https only (plain http only for
127.0.0.1, the test server); no proxies; redirects are refused (urllib would replay the header to
the new location). Every exception raised here is a SimpleFINError subclass or model.ParseError
with a fixed, data-free message.

rules.toml [accounts.<key>].simplefin = ["ACT-..."] maps SimpleFIN account ids to ledger keys.
Unmapped accounts are never imported; they are listed in ledger meta 'simplefin_unmapped' and by
`finance simplefin accounts`.

Read-only toward money. Stdlib only.
"""
from __future__ import annotations

import base64
import binascii
import contextlib
import datetime as dt
import getpass
import hashlib
import http.client
import json
import os
import re
import sqlite3
import ssl
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

import ledger
import model as M
from fidelity import guess_kind, merge_holdings

SOURCE = "simplefin"
ENV_KEY = "SIMPLEFIN_ACCESS_URL"
TZ = ZoneInfo(os.environ.get("FINANCE_TIMEZONE") or "UTC")
USER_AGENT = "finance-tracker/1.0 (read-only)"
TIMEOUT = 120                      # seconds per socket operation; the bridge can take over a minute to answer
MAX_BODY = 32 << 20
MAX_CLAIM_BODY = 4096
MAX_ERRORS_KEPT = 50

_PRINTABLE = re.compile(r"[!-~]+")          # one token of printable ASCII: no spaces, newlines, controls
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")
_NUM = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)")
_ANY_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://\S+")
_USERINFO = re.compile(r"(?<=://)[^/\s@]+@")


# --------------------------------------------------------------------- errors
class SimpleFINError(Exception):
    """Base class. Messages are fixed strings: never the access URL, its credentials, the setup
    token or response text."""


class NotConfigured(SimpleFINError):
    pass


class BadAccessURL(SimpleFINError):
    pass


class BadToken(SimpleFINError):
    pass


class BadClaimURL(SimpleFINError):
    pass


class BadResponse(SimpleFINError):
    pass


class BridgeUnreachable(SimpleFINError):
    pass


class BridgeHTTPError(SimpleFINError):
    _HINTS = {402: " (subscription lapsed?)", 403: " (access revoked or invalid: claim a new setup token)"}

    def __init__(self, code: int):
        self.code = int(code)
        super().__init__(f"simplefin: the bridge answered HTTP {self.code}{self._HINTS.get(self.code, '')}")


# ---------------------------------------------------------------- claim hosts
def _claim_host_ok(u: urllib.parse.SplitResult) -> bool:
    """Setup tokens may only point at the SimpleFIN Bridge itself: https on simplefin.org."""
    try:
        port = u.port
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    return u.scheme == "https" and port in (None, 443) and (host == "simplefin.org" or host.endswith(".simplefin.org"))


_CLAIM_HOST_OK = _claim_host_ok   # injectable: tests swap in a predicate that accepts their 127.0.0.1 fake


# ----------------------------------------------------------------------- HTTP
def _split_access_url(url: str) -> tuple[str, str]:
    """Access URL -> (base URL without credentials, Authorization header value)."""
    s = (url or "").strip()
    if not _PRINTABLE.fullmatch(s):
        raise BadAccessURL("simplefin: malformed access URL")
    try:
        u = urllib.parse.urlsplit(s)
        host, port, user, pw = u.hostname, u.port, u.username, u.password
    except ValueError:
        raise BadAccessURL("simplefin: malformed access URL") from None
    if not (u.scheme == "https" or (u.scheme == "http" and host == "127.0.0.1")):
        raise BadAccessURL("simplefin: the access URL must use https")
    if not host or not user or not pw:
        raise BadAccessURL("simplefin: the access URL lacks a host or credentials")
    if u.query or u.fragment:
        raise BadAccessURL("simplefin: malformed access URL")
    netloc = (f"[{host}]" if ":" in host else host) + (f":{port}" if port is not None else "")
    base = urllib.parse.urlunsplit((u.scheme, netloc, u.path.rstrip("/"), "", ""))
    cred = f"{urllib.parse.unquote(user)}:{urllib.parse.unquote(pw)}".encode("utf-8")
    return base, "Basic " + base64.b64encode(cred).decode("ascii")


def _secrets(url: str) -> tuple[str, ...]:
    """The credential strings (as written and percent-decoded), for scrubbing archived data."""
    try:
        u = urllib.parse.urlsplit((url or "").strip())
        vals = {u.username or "", u.password or ""}
    except ValueError:
        return ()
    vals |= {urllib.parse.unquote(v) for v in vals}
    return tuple(sorted((v for v in vals if len(v) >= 6), key=len, reverse=True))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects (urllib would resend the credentials to the new location)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                       urllib.request.HTTPSHandler(context=ssl.create_default_context()),
                                       _NoRedirect())


def _request(url: str, *, auth: str | None = None, post: bool = False, limit: int = MAX_BODY) -> bytes:
    """GET (or POST with an empty body) -> the 200 response body. Errors are data-free."""
    try:
        req = urllib.request.Request(url, data=b"" if post else None, method="POST" if post else "GET",
                                     headers={"User-Agent": USER_AGENT, "Accept": "text/plain" if post else "application/json"})
        if auth:
            req.add_unredirected_header("Authorization", auth)
        with _opener().open(req, timeout=TIMEOUT) as resp:
            status = resp.status
            body = resp.read(limit + 1)
    except urllib.error.HTTPError as e:
        code = e.code
        with contextlib.suppress(Exception):
            e.close()
        raise BridgeHTTPError(code) from None
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
        why = e.reason if isinstance(e, urllib.error.URLError) and isinstance(e.reason, BaseException) else e
        raise BridgeUnreachable(f"simplefin: bridge unreachable ({type(why).__name__})") from None
    if status != 200:
        raise BridgeHTTPError(status)
    if len(body) > limit:
        raise BadResponse("simplefin: the bridge response is too large")
    return body


def _unix(day: dt.date) -> int:
    """Local (FINANCE_TIMEZONE) midnight starting `day`, as a unix timestamp."""
    return int(dt.datetime.combine(day, dt.time(), TZ).timestamp())


def _fetch(access_url: str, start: dt.date, end: dt.date, balances_only: bool = False) -> dict:
    base, auth = _split_access_url(access_url)
    q = {"start-date": _unix(start), "end-date": _unix(end), "pending": 0}
    if balances_only:
        q["balances-only"] = 1
    body = _request(f"{base}/accounts?{urllib.parse.urlencode(q)}", auth=auth)
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise BadResponse("simplefin: the bridge response is not JSON") from None
    if not isinstance(data, dict) or not isinstance(data.get("accounts") or [], list) \
            or not isinstance(data.get("errors") or [], list):
        raise BadResponse("simplefin: unexpected response shape")
    return data


def _access_url() -> str:
    url = M.load_env().get(ENV_KEY) or ""
    if not url:
        raise NotConfigured("simplefin: SIMPLEFIN_ACCESS_URL is not set in ~/.config/finance/env "
                            "(run `finance simplefin claim`)")
    return url


# -------------------------------------------------------------------- parsing
def _clean(v) -> str:
    """Bridge text -> one line without control characters (terminal and note safety)."""
    return _CONTROL.sub(" ", "" if v is None else str(v)).strip()


def _dec(v) -> Decimal | None:
    if v is None or isinstance(v, bool):
        return None
    s = (repr(v) if isinstance(v, float) else str(v)).strip().replace(",", "").replace("$", "")
    return Decimal(s) if _NUM.fullmatch(s) else None


def _cents(d: Decimal, stats: dict | None = None) -> int:
    c = d * 100
    r = c.to_integral_value(rounding=ROUND_HALF_UP)
    if r != c and stats is not None:
        stats["rounded"] += 1
    return int(r)


def _local_date(v) -> str | None:
    """Unix timestamp -> date in FINANCE_TIMEZONE; 0, missing or junk -> None."""
    if v is None or isinstance(v, bool):
        return None
    try:
        n = int(Decimal(str(v).strip()))
        return dt.datetime.fromtimestamp(n, TZ).date().isoformat() if n > 0 else None
    except (InvalidOperation, ValueError, TypeError, OverflowError, OSError):
        return None


def _iso_date(v) -> str | None:
    try:
        return M.iso(v) if v else None
    except (ValueError, TypeError):
        return None


def _truthy(v) -> bool:
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes")
    return bool(v)


def _accounts(data: dict) -> list[dict]:
    return [a for a in (data.get("accounts") or []) if isinstance(a, dict)]


def _id_map(rules: dict) -> tuple[dict[str, str], int]:
    """SimpleFIN account id -> ledger key (first mapping wins), and the number of conflicts."""
    out: dict[str, str] = {}
    conflicts = 0
    for key, a in M.accounts(rules).items():
        ids = (a.get("simplefin") or []) if isinstance(a, dict) else []
        for i in [ids] if isinstance(ids, str) else ids:
            i = _clean(i)
            if not i:
                continue
            if i in out and out[i] != key:
                conflicts += 1
                continue
            out[i] = key
    return out, conflicts


def _org(a: dict, data: dict) -> str:
    org = a.get("org") if isinstance(a.get("org"), dict) else {}
    name = org.get("name") or org.get("domain")
    if not name and a.get("conn_id"):     # protocol v2: accounts point at data["connections"]
        for c in data.get("connections") or []:
            if isinstance(c, dict) and c.get("conn_id") == a.get("conn_id"):
                name = c.get("name") or c.get("org_url")
                break
    return _clean(name)


def unmapped(data: dict, rules: dict) -> list[dict]:
    """SimpleFIN accounts with no rules.toml mapping: [{id, org, name (masked), currency}]."""
    ids, _ = _id_map(rules)
    return [{"id": _clean(a.get("id")), "org": _org(a, data), "name": M.mask_digits(_clean(a.get("name"))),
             "currency": _clean(a.get("currency"))}
            for a in _accounts(data) if _clean(a.get("id")) not in ids]


def _bridge_errors(data: dict) -> list[str]:
    """The bridge's error strings with URLs removed and digits masked (protocol v2 errlist first)."""
    raw = data.get("errlist")
    if isinstance(raw, list) and raw:
        items = [(e.get("msg") or e.get("code") or "error") if isinstance(e, dict) else e for e in raw]
    else:
        items = data.get("errors") or []
    return [M.mask_digits(_ANY_URL.sub("[link removed]", _clean(e)))[:300] or "error" for e in items]


def _holdings(key: str, day: str, items) -> list[M.Holding]:
    out = []
    for h in items if isinstance(items, list) else []:
        if not isinstance(h, dict):
            continue
        value = _dec(h.get("market_value"))
        if value is None:
            continue
        desc = M.mask_digits(_clean(h.get("description")))
        sym = _clean(h.get("symbol")).upper()
        shares, cost = _dec(h.get("shares")), _dec(h.get("cost_basis"))
        out.append(M.Holding(
            account=key, as_of=day, symbol=sym or desc[:40].upper() or "UNKNOWN", description=desc,
            value_cents=_cents(value), quantity=float(shares) if shares is not None else None,
            price_cents=_cents(value / shares) if shares else None,
            cost_basis_cents=_cents(cost) if cost is not None else None,
            kind=guess_kind(sym, desc), source=SOURCE))
    return out


def parse_pull(data: dict, rules: dict, fetched_at: str) -> M.ParsedFile:
    """Pure: one /accounts response (plus the '_request' that pull() adds) -> ParsedFile.
    Mapped accounts only; window per account = (request start, balance date)."""
    ids, conflicts = _id_map(rules)
    req = data.get("_request") if isinstance(data.get("_request"), dict) else {}
    start = _iso_date(req.get("start"))
    fetched_day = _iso_date(fetched_at) or _iso_date(req.get("fetched_at"))
    pf = M.ParsedFile(source=SOURCE, rank=M.RANK[SOURCE], accounts=[], windows={})
    stats = {"rounded": 0, "foreign": 0}
    n_unmapped = 0
    for a in _accounts(data):
        key = ids.get(_clean(a.get("id")))
        if not key:
            n_unmapped += 1
            continue
        if key not in pf.accounts:
            pf.accounts.append(key)
        if _clean(a.get("currency") or "USD").upper() != "USD":
            stats["foreign"] += 1
        for t in a.get("transactions") or []:
            if not isinstance(t, dict):
                continue
            posted = _local_date(t.get("posted"))
            if posted is None or _truthy(t.get("pending")):
                continue
            amount = _dec(t.get("amount"))
            if amount is None:
                raise M.ParseError("simplefin: a transaction has no readable amount")
            payee = _clean(t.get("payee")) or _clean(t.get("memo"))
            pf.txns.append(M.RawTxn(
                account=key, posted=posted, date=_local_date(t.get("transacted_at")) or posted,
                cents=_cents(amount, stats), desc_raw=M.mask_digits(_clean(t.get("description"))), source=SOURCE,
                ext_id=_clean(t.get("id")) or None, payee=M.mask_digits(payee) if payee else None))
        day = _local_date(a.get("balance-date")) or fetched_day
        if not day:
            continue
        for field, kind in (("balance", "simplefin"), ("available-balance", "simplefin_available")):
            v = _dec(a.get(field))
            if v is not None:
                pf.balances.append(M.Balance(key, day, _cents(v, stats), kind, SOURCE))
        pf.holdings.extend(_holdings(key, day, a.get("holdings")))
        if start and start <= day:
            w = pf.windows.get(key)
            pf.windows[key] = (min(w[0], start), max(w[1], day)) if w else (start, day)
    pf.accounts.sort()
    pf.holdings = merge_holdings(pf.holdings)
    pf.warnings += [f"simplefin: unmapped account not imported ({i} of {n_unmapped}); "
                    "map it in rules.toml (see `finance simplefin accounts`)" for i in range(1, n_unmapped + 1)]
    if conflicts:
        pf.warnings.append(f"simplefin: {conflicts} SimpleFIN id(s) mapped to more than one account (first one used)")
    if stats["rounded"]:
        pf.warnings.append(f"simplefin: {stats['rounded']} amount(s) had fractions of a cent (rounded)")
    if stats["foreign"]:
        pf.warnings.append(f"simplefin: {stats['foreign']} mapped account(s) not in USD (imported as-is)")
    return pf


# ----------------------------------------------------------------------- pull
def _scrub(obj, secrets: tuple[str, ...]):
    """Defense in depth for the archive: credentials and URL userinfo never reach raw/."""
    if isinstance(obj, str):
        for s in secrets:
            obj = obj.replace(s, "[redacted]")
        return _USERINFO.sub("", obj)
    if isinstance(obj, list):
        return [_scrub(x, secrets) for x in obj]
    if isinstance(obj, dict):
        return {(_scrub(k, secrets) if isinstance(k, str) else k): _scrub(v, secrets) for k, v in obj.items()}
    return obj


def _archive(blob: bytes, now: dt.datetime) -> str:
    """raw/simplefin/<YYYYMMDD_HHMMSS>.json in the shared store (dir 755, file 644, temp file +
    os.replace; the blob is already scrubbed of credentials) -> path under raw/."""
    raw = M.shared_dir(M.paths().raw)
    d = M.shared_dir(raw / SOURCE)
    stamp = now.strftime("%Y%m%d_%H%M%S")
    name, i = f"{stamp}.json", 1
    while (d / name).exists():
        name, i = f"{stamp}_{i}.json", i + 1
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".", suffix=".part")   # not *.json: rebuild never sees it
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, d / name)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return f"{SOURCE}/{name}"


def _would_insert(conn, pf: M.ParsedFile) -> tuple[int, int]:
    """Dry run: (new, dup) by fingerprint against the ledger, without writing."""
    txns = [t for t in pf.txns if not t.pending]
    ledger.assign_dup_seq(txns)
    new = dup = 0
    seen: set[str] = set()
    for t in txns:
        fp = M.txn_fp(t)
        hit = fp in seen
        if not hit and conn is not None:
            try:
                hit = conn.execute("SELECT 1 FROM txn WHERE fp=?", (fp,)).fetchone() is not None
            except sqlite3.Error:
                hit = False
        seen.add(fp)
        new, dup = (new, dup + 1) if hit else (new + 1, dup)
    return new, dup


def pull(conn, rules: dict, dry: bool = False, days: int = 60) -> dict:
    """Fetch the last `days` days, archive the response to raw/simplefin/ (no credentials) and import
    the mapped accounts (rank 2). Ledger meta: 'simplefin_unmapped' (JSON list) and
    'simplefin_errors' ({count, errors}). dry: fetch and parse only, write nothing.
    Returns {'accounts', 'mapped', 'unmapped', 'new', 'dup', 'errors'} (counts only)."""
    access = _access_url()
    today = M.today()
    start = today - dt.timedelta(days=int(days))
    data = _fetch(access, start, today + dt.timedelta(days=1))
    now = dt.datetime.now().astimezone()
    fetched_at = now.isoformat()
    data["_request"] = {"start": start.isoformat(), "fetched_at": fetched_at}
    blob = json.dumps(_scrub(data, _secrets(access)), ensure_ascii=False, indent=1).encode("utf-8")
    data = json.loads(blob)            # parse exactly what is archived (rebuild reproduces it)
    pf = parse_pull(data, rules, fetched_at)
    um = unmapped(data, rules)
    errs = _bridge_errors(data)
    total = len(_accounts(data))
    out = {"accounts": total, "mapped": total - len(um), "unmapped": len(um), "new": 0, "dup": 0, "errors": len(errs)}
    if dry:
        out["new"], out["dup"] = _would_insert(conn, pf)
        return out
    rel = _archive(blob, now)
    pf.file_name, pf.sha256 = Path(rel).name, hashlib.sha256(blob).hexdigest()
    try:
        r = ledger.insert_parsed(conn, pf, archived=rel)
        out["new"], out["dup"] = r["new"], r["dup"]
    except M.AlreadyImported:          # identical bytes already recorded: keep raw/ free of the copy
        (M.paths().raw / rel).unlink(missing_ok=True)
        out["dup"] = len([t for t in pf.txns if not t.pending])
    ledger.set_meta(conn, "simplefin_unmapped", json.dumps(um, ensure_ascii=False, sort_keys=True))
    ledger.set_meta(conn, "simplefin_errors", json.dumps({"count": len(errs), "errors": errs[:MAX_ERRORS_KEPT]},
                                                         ensure_ascii=False))
    return out


def list_accounts(rules: dict) -> list[str]:
    """Live balances-only request: '<id>  <org>  <masked name>  <currency>  mapped=<key|->' per
    account (no balances)."""
    today = M.today()
    data = _fetch(_access_url(), today - dt.timedelta(days=1), today + dt.timedelta(days=1), balances_only=True)
    ids, _ = _id_map(rules)
    lines = []
    for a in _accounts(data):
        sid = _clean(a.get("id"))
        lines.append("  ".join((sid or "-", _org(a, data) or "-", M.mask_digits(_clean(a.get("name"))) or "-",
                                _clean(a.get("currency")) or "-", f"mapped={ids.get(sid, '-')}")))
    return lines


# ---------------------------------------------------------------------- claim
def _read_token() -> str:
    stdin = sys.stdin
    if stdin is not None and stdin.isatty():
        line = getpass.getpass("SimpleFIN setup token: ")
    else:
        line = stdin.readline(16384) if stdin is not None else ""
    if not line.strip():
        raise BadToken("simplefin: no setup token on stdin")
    return line.strip()


def _claim_url(token: str) -> str:
    t = re.sub(r"\s+", "", token)
    t += "=" * (-len(t) % 4)
    try:
        raw = base64.b64decode(t, validate=True)
    except (binascii.Error, ValueError):
        try:
            raw = base64.urlsafe_b64decode(t)
        except (binascii.Error, ValueError):
            raise BadToken("simplefin: the setup token is not base64") from None
    try:
        url = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        raise BadToken("simplefin: the setup token does not decode to a URL") from None
    if not _PRINTABLE.fullmatch(url):
        raise BadToken("simplefin: the setup token does not decode to a URL")
    try:
        u = urllib.parse.urlsplit(url)
        ok = bool(_CLAIM_HOST_OK(u)) and u.username is None and u.password is None and "/claim/" in u.path
    except ValueError:
        ok = False
    if not ok:
        raise BadClaimURL("simplefin: the setup token is not a SimpleFIN Bridge claim URL")
    return url


def _access_from_claim(body: bytes) -> str:
    try:
        url = body.decode("ascii").strip()
    except UnicodeDecodeError:
        raise BadAccessURL("simplefin: the claim did not return an access URL") from None
    if not url.startswith("https://"):
        raise BadAccessURL("simplefin: the claim did not return an https access URL")
    _split_access_url(url)             # one printable token with host, user and password
    return url


def _store_env(path: Path, key: str, value: str) -> None:
    """Set KEY=value in the env file atomically (temp file 600 + os.replace), keeping every other
    line (comments, other keys) in place and dropping older KEY= lines."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        lines = []
    out, done = [], False
    for line in lines:
        if "=" in line and line.split("=", 1)[0].strip() == key:
            if not done:
                out.append(f"{key}={value}")
                done = True
            continue
        out.append(line)
    if not done:
        out.append(f"{key}={value}")
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".env.", suffix=".part")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def claim_from_stdin() -> str:
    """Read one setup token from stdin (a hidden prompt on a terminal), claim it once at the bridge
    and store SIMPLEFIN_ACCESS_URL in ~/.config/finance/env (600). Returns a status line only:
    'claimed' or 'error: <ExceptionClass>[ <http code>]'."""
    try:
        body = _request(_claim_url(_read_token()), post=True, limit=MAX_CLAIM_BODY)
        _store_env(M.paths().env_file, ENV_KEY, _access_from_claim(body))
        return "claimed"
    except Exception as e:   # the class (and HTTP code) only: messages could carry the token or URL
        code = getattr(e, "code", None)
        return f"error: {type(e).__name__}" + (f" {code}" if isinstance(code, int) else "")
