"""Classification: rules.toml -> the derived txn columns, the lines every report uses, and
recurring-series detection.

    categorize(conn, rules, budget, dry=False)        # rewrite kind/category/merchant/... of every row
    lines(conn, rules, budget, start, end, by='date')  # visible rows, [[split]]s expanded, amortized
    recurring(conn, rules, budget, today)             # subscription-like series among visible charges
    rule_by_id(rules, rule_id)                        # the [[rule]] behind a row (client / recurring hints)

categorize() is a pure function of (row, rules.toml, budget.toml): it never reads the previous
derived values or today's date, so a second run changes nothing, and after a rules edit
`finance categorize` rewrites exactly the rows whose result moved.

Per row: the first matching [[rule]] (or the fallback: spend/refund by sign, "Uncategorized", a
merchant cleaned from the description), then every matching [[override]] in order, then tags
(529q-window -> 529q inside a budget.toml [[enrollment]] window, else dropped; splurge) and
recurring_id. Config errors (bad regex, unknown kind, an override without conditions, ...) raise
ValueError naming the entry by its index only: messages never quote patterns, amounts or row text.

Read-only toward money. Stdlib only.
"""
from __future__ import annotations

import datetime as dt
import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import NamedTuple

import ledger
import model as M

UNCATEGORIZED = "Uncategorized"
DERIVED = ("kind", "category", "merchant", "biz", "tags", "recurring_id", "tax_class", "rule_id")
CADENCES = ("monthly", "annual")                 # recurring hints that force a series
HINTS = CADENCES + ("none",)                     # "none": never a series
REC_STATUSES = ("active", "ended", "variable", "ignore")
BIZ = ("biz", "biz?")
OVERRIDE_SET = ("kind", "category", "merchant", "tags", "biz", "tax_class")
LOOKBACK_DAYS = 35                               # change = new / removed: within this many days of today
OVERDUE_AFTER = {"monthly": 45, "annual": 400}   # days without a charge
NTH_CHARGE = {"monthly": 3, "annual": 2}         # the charge that makes a series detectable ("new")


class Derived(NamedTuple):
    """The derived txn columns, in DERIVED order (tags comma-joined, sorted, no spaces)."""
    kind: str
    category: str
    merchant: str | None
    biz: str | None
    tags: str
    recurring_id: str | None
    tax_class: str | None
    rule_id: str | None


# -------------------------------------------------------------------- helpers
def slug(s) -> str:
    """'StreamCo Plus' -> 'streamco-plus' (lowercase, runs of non-alphanumerics -> '-')."""
    return re.sub(r"[^a-z0-9]+", "-", str(s or "").lower()).strip("-")


def rule_by_id(rules: dict, rule_id: str | None) -> dict | None:
    """The [[rule]] entry with this id: the hints that have no column (client, recurring) live
    there. None for no rule, an unknown id or an 'override:<i>' id."""
    if not rule_id:
        return None
    for r in (rules or {}).get("rule") or []:
        if isinstance(r, dict) and r.get("id") == rule_id:
            return r
    return None


_STATES = frozenset(
    "AL AK AZ AR CA CO CT DC DE FL GA HI IA ID IL IN KS KY LA MA MD ME MI MN MO MS MT NC ND NE NH "
    "NJ NM NV NY OH OK OR PA PR RI SC SD TN TX UT VA VI VT WA WI WV WY".split())
_NOISE = frozenset("PURCHASE MOBILE ONLINE POS CHECKCARD DEBIT RECURRING".split())
_CUT = re.compile(r"\s(?:DES|ID|INDN|CONF(?:IRMATION)?)\s*[:#]", re.I)    # ACH / Zelle tails
_PROCESSOR = re.compile(r"\b(?:SQ|TST|SP|PY|PP|DD|PAYPAL)\s?\*\s*", re.I)   # 'SQ *SHOP' -> 'SHOP'
_REF_CODE = re.compile(r"\*\S*\d\S*")                                      # 'MKTPL*AB1CD2' -> 'MKTPL'
_MASKED = re.compile(r"…\S*")
_EDGE = " .,;:/\\*-_'\"()[]{}<>|!?@$%^&=+~`"


def clean_merchant(desc: str) -> str:
    """A short display name for a row no rule names: drop digits, '#', masked numbers ('…1234'),
    reference codes, card words (PURCHASE, MOBILE, ONLINE, POS, CHECKCARD, ...) and the trailing
    city + state; keep at most 3 words, title-cased. 'CHECKCARD 1015 SNACK SHOP SPRINGFIELD IL
    …0231' -> 'Snack Shop'. Nothing left -> 'Unknown'."""
    s = (desc or "").strip()
    m = _CUT.search(s)
    if m:
        s = s[:m.start()]
    s = _REF_CODE.sub(" ", _PROCESSOR.sub(" ", _MASKED.sub(" ", s)))
    words = []
    for tok in s.split():
        w = re.sub(r"[\d#…]", "", tok).strip(_EDGE)
        if any(ch.isalpha() for ch in w) and w.upper() not in _NOISE:
            words.append(w)
    if len(words) >= 2 and len(words[-1]) == 2 and words[-1].upper() in _STATES:
        words.pop()                    # state
        if len(words) >= 2:
            words.pop()                # city (one word, and never the whole name)
    return " ".join(w[:1].upper() + w[1:].lower() for w in words[:3]) or "Unknown"


def _by_sign(cents: int) -> str:
    return "spend" if cents < 0 else "refund"


def _tag_list(s: str | None) -> list[str]:
    return [t for t in (s or "").split(",") if t]


def _div_round(cents: int, n: int) -> int:
    return int((Decimal(cents) / n).quantize(Decimal(1), rounding=ROUND_HALF_UP))


# --------------------------------------------------------------- config parsing
def _dollars(v, what: str) -> int:
    """TOML dollars (int, float or numeric string) -> int cents, half-up."""
    if isinstance(v, bool):
        raise ValueError(f"{what}: not a dollar amount")
    try:
        return int((Decimal(str(v)) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError):
        raise ValueError(f"{what}: not a dollar amount") from None


def _int(v, what: str, field: str) -> int:
    if isinstance(v, bool) or not isinstance(v, int):
        raise ValueError(f"{what}: {field} must be an integer")
    return v


def _date(v, what: str) -> str:
    try:
        return M.iso(v)
    except (TypeError, ValueError):
        raise ValueError(f"{what}: not a date") from None


def _regex(v, what: str) -> re.Pattern:
    if not isinstance(v, str):
        raise ValueError(f"{what}: match must be a string")
    try:
        return re.compile(v, re.I)
    except re.error:
        raise ValueError(f"{what}: invalid match regex") from None


def _text(v, what: str) -> str | None:
    if v is None or v == "":
        return None
    if not isinstance(v, str):
        raise ValueError(f"{what}: expected a string")
    return v


def _accounts(v, what: str) -> frozenset[str] | None:
    """account = "key" | ["key", ...]; absent or empty = any account."""
    if v is None or v == "" or v == []:
        return None
    if isinstance(v, str):
        return frozenset((v,))
    if isinstance(v, list) and all(isinstance(x, str) for x in v):
        return frozenset(v)
    raise ValueError(f"{what}: account must be a string or a list of strings")


def _tags(v, what: str) -> tuple[str, ...]:
    """A tags list (or comma-separated string) -> unique tags without spaces, in order."""
    if v is None or v == "":
        return ()
    items = [v] if isinstance(v, str) else v
    if not isinstance(items, (list, tuple)):
        raise ValueError(f"{what}: tags must be a list")
    out: list[str] = []
    for item in items:
        for t in str(item).split(","):
            t = re.sub(r"\s+", "-", t.strip())
            if t and t not in out:
                out.append(t)
    return tuple(out)


@dataclass(frozen=True, slots=True)
class _Rule:
    id: str
    rx: re.Pattern
    accounts: frozenset | None
    sign: str | None             # in | out
    lo: int | None               # |cents| bounds, inclusive
    hi: int | None
    frm: str | None              # transaction-date window, inclusive
    to: str | None
    kind: str | None
    category: str | None
    merchant: str | None
    biz: str | None
    tags: tuple
    tax_class: str | None
    hint: str | None             # recurring hint: monthly | annual | none

    def matches(self, r) -> bool:
        c = r["cents"]
        return ((self.accounts is None or r["account"] in self.accounts)
                and (self.sign is None or (c > 0 if self.sign == "in" else c < 0))
                and (self.lo is None or abs(c) >= self.lo)
                and (self.hi is None or abs(c) <= self.hi)
                and (self.frm is None or r["date"] >= self.frm)
                and (self.to is None or r["date"] <= self.to)
                and self.rx.search(r["desc_raw"] or "") is not None)


@dataclass(frozen=True, slots=True)
class _Pick:
    """Conditions that pick one transaction ([[override]], [[split]]): account, date (= the row's
    date or posted), exact cents, regex. Only the given ones are checked."""
    accounts: frozenset | None
    date: str | None
    cents: int | None
    rx: re.Pattern | None

    def empty(self) -> bool:
        return self.accounts is None and self.date is None and self.cents is None and self.rx is None

    def matches(self, r) -> bool:
        return ((self.accounts is None or r["account"] in self.accounts)
                and (self.date is None or self.date in (r["date"], r["posted"]))
                and (self.cents is None or r["cents"] == self.cents)
                and (self.rx is None or self.rx.search(r["desc_raw"] or "") is not None))


@dataclass(frozen=True, slots=True)
class _Override:
    idx: int
    pick: _Pick
    values: dict                 # the given OVERRIDE_SET keys, normalized


@dataclass(frozen=True, slots=True)
class _Part:
    name: str
    category: str | None
    cents: int
    tags: tuple
    start: dt.date | None        # amortization: first month
    months: int                  # 0 = not amortized


@dataclass(frozen=True, slots=True)
class _Split:
    pick: _Pick
    final: bool                  # status final and the parts sum exactly to the row
    pending_category: str | None
    parts: tuple


def _pick(o: dict, what: str) -> _Pick:
    return _Pick(accounts=_accounts(o.get("account"), what),
                 date=None if o.get("date") is None else _date(o["date"], what),
                 cents=None if o.get("cents") is None else _int(o["cents"], what, "cents"),
                 rx=None if o.get("match") is None else _regex(o["match"], what))


def _compile_rules(rules: dict) -> list[_Rule]:
    out: list[_Rule] = []
    seen: set[str] = set()
    for i, r in enumerate(rules.get("rule") or []):
        what = f"rules.toml [[rule]] #{i}"
        if not isinstance(r, dict):
            raise ValueError(f"{what}: not a table")
        rid = r.get("id")
        if not isinstance(rid, str) or not rid.strip():
            raise ValueError(f"{what}: missing id")
        if rid in seen or rid.startswith("override:"):
            raise ValueError(f"{what}: duplicate or reserved id")
        seen.add(rid)
        if "match" not in r:
            raise ValueError(f"{what}: missing match")
        kind, tc, sign, hint, biz = (r.get(k) for k in ("kind", "tax_class", "sign", "recurring", "biz"))
        if kind is not None and kind not in M.KINDS:
            raise ValueError(f"{what}: unknown kind")
        if tc is not None and tc not in M.TAX_CLASSES:
            raise ValueError(f"{what}: unknown tax_class")
        if sign not in (None, "in", "out"):
            raise ValueError(f"{what}: sign must be in or out")
        if hint not in (None, *HINTS):
            raise ValueError(f"{what}: recurring must be monthly, annual or none")
        if biz not in (None, "", *BIZ):
            raise ValueError(f"{what}: biz must be biz or biz?")
        out.append(_Rule(
            id=rid, rx=_regex(r["match"], what), accounts=_accounts(r.get("account"), what), sign=sign,
            lo=None if r.get("min") is None else abs(_dollars(r["min"], what)),
            hi=None if r.get("max") is None else abs(_dollars(r["max"], what)),
            frm=None if r.get("from") is None else _date(r["from"], what),
            to=None if r.get("to") is None else _date(r["to"], what),
            kind=kind, category=_text(r.get("category"), what), merchant=_text(r.get("merchant"), what),
            biz=biz or None, tags=_tags(r.get("tags"), what), tax_class=tc, hint=hint))
    return out


def _compile_overrides(rules: dict) -> list[_Override]:
    out: list[_Override] = []
    for i, o in enumerate(rules.get("override") or []):
        what = f"rules.toml [[override]] #{i}"
        if not isinstance(o, dict):
            raise ValueError(f"{what}: not a table")
        pick = _pick(o, what)
        if pick.empty():
            raise ValueError(f"{what}: no conditions (it would match every row)")
        s = o.get("set")
        if not isinstance(s, dict) or not s:
            raise ValueError(f"{what}: missing set")
        if set(s) - set(OVERRIDE_SET) - {"note"}:
            raise ValueError(f"{what}: set takes only {', '.join(OVERRIDE_SET)} and note")
        vals: dict = {}
        if "kind" in s:
            if s["kind"] not in M.KINDS:
                raise ValueError(f"{what}: unknown kind")
            vals["kind"] = s["kind"]
        for k in ("category", "merchant"):
            if k in s:
                if not isinstance(s[k], str) or not s[k].strip():
                    raise ValueError(f"{what}: {k} must be a non-empty string")
                vals[k] = s[k]
        if "tags" in s:
            vals["tags"] = _tags(s["tags"], what)
        if "biz" in s:
            if s["biz"] not in ("", *BIZ):
                raise ValueError(f"{what}: biz must be biz, biz? or empty")
            vals["biz"] = s["biz"] or None
        if "tax_class" in s:
            if s["tax_class"] not in ("", *M.TAX_CLASSES):
                raise ValueError(f"{what}: unknown tax_class")
            vals["tax_class"] = s["tax_class"] or None
        out.append(_Override(i, pick, vals))
    return out


def _compile_splits(rules: dict) -> list[_Split]:
    out: list[_Split] = []
    for i, s in enumerate(rules.get("split") or []):
        what = f"rules.toml [[split]] #{i}"
        if not isinstance(s, dict):
            raise ValueError(f"{what}: not a table")
        pick = _pick(s, what)
        if pick.accounts is None or pick.date is None or pick.cents is None:
            raise ValueError(f"{what}: account, date and cents are required")
        status = s.get("status", "pending")
        if status not in ("pending", "final"):
            raise ValueError(f"{what}: status must be pending or final")
        parts = []
        for j, p in enumerate(s.get("part") or []):
            pw = f"{what} part #{j}"
            if not isinstance(p, dict):
                raise ValueError(f"{pw}: not a table")
            name = p.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ValueError(f"{pw}: missing name")
            start, months, am = None, 0, p.get("amortize")
            if am is not None:
                if not isinstance(am, dict) or am.get("start") is None:
                    raise ValueError(f"{pw}: amortize needs start and months")
                months = _int(am.get("months"), pw, "amortize.months")
                if months < 1:
                    raise ValueError(f"{pw}: amortize.months must be at least 1")
                start = M.to_date(_date(am["start"], pw))
            parts.append(_Part(name, _text(p.get("category"), pw), _int(p.get("cents", 0), pw, "cents"),
                               _tags(p.get("tags"), pw), start, months))
        final = status == "final" and bool(parts) and sum(p.cents for p in parts) == pick.cents
        out.append(_Split(pick, final, _text(s.get("pending_category"), what), tuple(parts)))
    return out


def _check_recurring(rules: dict) -> None:
    rec = rules.get("recurring") or {}
    if not isinstance(rec, dict):
        raise ValueError("rules.toml [recurring]: not a table")
    for n, o in enumerate(rec.values()):
        what = f"rules.toml [recurring] entry #{n}"
        if not isinstance(o, dict):
            raise ValueError(f"{what}: not a table")
        if o.get("status") not in (None, *REC_STATUSES):
            raise ValueError(f"{what}: unknown status")
        if o.get("cadence") not in (None, *HINTS):
            raise ValueError(f"{what}: cadence must be monthly, annual or none")
        if o.get("ended") is not None:
            _date(o["ended"], what)
        kp = o.get("known_prices") or []
        if not isinstance(kp, list):
            raise ValueError(f"{what}: known_prices must be a list")
        for p in kp:
            _dollars(p, what)


def _enrollment(budget: dict) -> list[tuple[str, str]]:
    out = []
    for i, e in enumerate(budget.get("enrollment") or []):
        what = f"budget.toml [[enrollment]] #{i}"
        if not isinstance(e, dict) or e.get("start") is None or e.get("end") is None:
            raise ValueError(f"{what}: start and end are required")
        out.append((_date(e["start"], what), _date(e["end"], what)))
    return out


class _Engine:
    """rules.toml + budget.toml compiled once (regexes included); derive() classifies one row."""

    def __init__(self, rules: dict, budget: dict):
        rules, budget = rules or {}, budget or {}
        self.rules = _compile_rules(rules)
        self.overrides = _compile_overrides(rules)
        _compile_splits(rules)          # used by lines(); checked here so config errors surface on categorize
        _check_recurring(rules)
        self.windows = _enrollment(budget)
        pol = budget.get("policy") or {}
        th = pol.get("splurge_threshold")
        self.splurge_cents = None if th is None else _dollars(th, "budget.toml [policy] splurge_threshold")
        self.discretionary = frozenset(pol.get("discretionary") or ())
        self.splurge_exclude = frozenset(pol.get("splurge_exclude_categories") or ())

    def derive(self, r) -> Derived:
        cents = r["cents"]
        rule = next((x for x in self.rules if x.matches(r)), None)
        if rule is None:
            cur = {"kind": _by_sign(cents), "category": UNCATEGORIZED, "merchant": clean_merchant(r["desc_raw"]),
                   "biz": None, "tags": (), "tax_class": None}
            rule_id = hint = None
        else:
            kind = rule.kind or _by_sign(cents)
            if kind == "spend" and cents > 0:
                kind = "refund"          # money back from a merchant a spend rule names
            elif kind == "refund" and cents < 0:
                kind = "spend"
            cur = {"kind": kind, "category": rule.category or UNCATEGORIZED,
                   "merchant": rule.merchant or clean_merchant(r["desc_raw"]),
                   "biz": rule.biz, "tags": rule.tags, "tax_class": rule.tax_class}
            rule_id, hint = rule.id, rule.hint
        for o in self.overrides:
            if o.pick.matches(r):
                new = {**cur, **o.values}
                if {**new, "tags": set(new["tags"])} != {**cur, "tags": set(cur["tags"])}:
                    cur, rule_id = new, f"override:{o.idx}"
        kind, category, merchant, biz = cur["kind"], cur["category"], cur["merchant"], cur["biz"]
        tags = set(cur["tags"])
        if "529q-window" in tags:
            tags.discard("529q-window")
            if any(lo <= r["date"] <= hi for lo, hi in self.windows):
                tags.add("529q")
        if (self.splurge_cents is not None and kind == "spend" and category in self.discretionary
                and category not in self.splurge_exclude and abs(cents) > self.splurge_cents
                and hint not in CADENCES and not biz and "splurge-exempt" not in tags):
            tags.add("splurge")
        rec = (slug(merchant) or None) if hint in CADENCES else None
        return Derived(kind, category, merchant, biz, ",".join(sorted(tags)), rec, cur["tax_class"], rule_id)


class _Stored:
    """Derived values of a v_txn row: the stored columns, or, for a row categorize() has not
    seen yet (kind IS NULL), computed on the fly (never written)."""

    def __init__(self, rules: dict, budget: dict):
        self.rules, self.budget, self.eng = rules, budget, None

    def __call__(self, r) -> Derived:
        if r["kind"] is not None:
            return Derived(*(r[c] for c in DERIVED))
        if self.eng is None:
            self.eng = _Engine(self.rules, self.budget)
        return self.eng.derive(r)


# ------------------------------------------------------------------ categorize
def categorize(conn, rules: dict, budget: dict, dry: bool = False) -> dict:
    """Recompute the derived columns of every txn row (shadowed ones too) and write the rows whose
    values changed, in one transaction; dry computes the same counts and writes nothing (works on
    a read-only connection). Returns {'rows', 'changed', 'uncategorized' (rows visible in v_txn
    left "Uncategorized"), 'by_rule': {rule_id: rows}} (over all rows; an override that changed a
    row counts as 'override:<index>')."""
    eng = _Engine(rules, budget)
    rows = conn.execute(f"SELECT id, account, posted, date, cents, desc_raw, {', '.join(DERIVED)}"
                        " FROM txn ORDER BY id").fetchall()
    visible = {r[0] for r in conn.execute("SELECT id FROM v_txn")}
    updates, by_rule, uncategorized = [], Counter(), 0
    for r in rows:
        d = eng.derive(r)
        if d.rule_id:
            by_rule[d.rule_id] += 1
        if d.category == UNCATEGORIZED and r["id"] in visible:
            uncategorized += 1
        if d != tuple(r[c] for c in DERIVED):
            updates.append((*d, r["id"]))
    if updates and not dry:
        with ledger.tx(conn):
            conn.executemany(f"UPDATE txn SET {', '.join(c + '=?' for c in DERIVED)} WHERE id=?", updates)
    return {"rows": len(rows), "changed": len(updates), "uncategorized": uncategorized,
            "by_rule": dict(sorted(by_rule.items()))}


# ----------------------------------------------------------------------- lines
def _amortize(cents: int, start: dt.date, months: int) -> list[tuple[str, int]]:
    """cents spread over `months` months from start's month, dated the 1st: cents // months each,
    the remainder on the last."""
    each = cents // months
    out = []
    for k in range(months):
        y, m = divmod(start.month - 1 + k, 12)
        out.append((dt.date(start.year + y, m + 1, 1).isoformat(),
                    each if k < months - 1 else cents - each * (months - 1)))
    return out


def lines(conn, rules: dict, budget: dict, start, end, by: str = "date") -> list[dict]:
    """The rows every report uses: ledger.visible() with [[split]]s and amortization applied,
    kept when line[by] lies in [start, end] (inclusive; None = open), sorted by `by`.

    Line keys: fp, account, date, posted, cents, kind, category, merchant, biz, tags (list),
    tax_class, desc (= desc_raw), recurring_id, rule_id, split, amortized. A [[split]] (account,
    date = row date or posted, exact cents, optional match) with status "final" whose parts sum to
    the row replaces it by one line per part (fp '<row fp>#<i>', merchant = part name, category and
    tags from the part as given, the rest from the row); otherwise the row stays one line with
    category = pending_category and split = "pending". A part with amortize = {start, months}
    becomes `months` lines ('<part fp>@<YYYY-MM>', amortized=True) whose date and posted are the
    1st of each month, so both windows filter them by that synthetic date."""
    if by not in ("date", "posted"):
        raise ValueError("by must be 'date' or 'posted'")
    lo, hi = (M.iso(start) if start else None), (M.iso(end) if end else None)
    splits = _compile_splits(rules or {})
    derived = _Stored(rules or {}, budget or {})
    out: list[dict] = []
    for r in ledger.visible(conn, by=by):
        d = derived(r)
        base = {"fp": r["fp"], "account": r["account"], "date": r["date"], "posted": r["posted"],
                "cents": r["cents"], "kind": d.kind, "category": d.category, "merchant": d.merchant,
                "biz": d.biz, "tags": _tag_list(d.tags), "tax_class": d.tax_class, "desc": r["desc_raw"],
                "recurring_id": d.recurring_id, "rule_id": d.rule_id, "split": None, "amortized": False}
        sp = next((s for s in splits if s.pick.matches(r)), None)
        if sp is None:
            out.append(base)
        elif not sp.final:
            out.append({**base, "category": sp.pending_category or base["category"], "split": "pending"})
        else:
            for i, p in enumerate(sp.parts):
                part = {**base, "fp": f"{r['fp']}#{i}", "cents": p.cents, "category": p.category or base["category"],
                        "merchant": p.name, "tags": sorted(p.tags), "split": p.name}
                if not p.months:
                    out.append(part)
                    continue
                for day, cents in _amortize(p.cents, p.start, p.months):
                    out.append({**part, "fp": f"{part['fp']}@{day[:7]}", "date": day, "posted": day,
                                "cents": cents, "tags": sorted(p.tags), "amortized": True})
    keep = [x for x in out if (lo is None or x[by] >= lo) and (hi is None or x[by] <= hi)]
    keep.sort(key=lambda x: x[by])          # stable: visible() order within a day
    return keep


# ------------------------------------------------------------------- recurring
def _rec_override(overrides: dict, merchant: str) -> dict:
    """[recurring."<merchant>"], matched exactly or by slug ('OldSub' ~ 'Oldsub')."""
    o = overrides.get(merchant)
    if o is None:
        s = slug(merchant)
        o = next((v for k, v in overrides.items() if slug(k) == s), None)
    return o if isinstance(o, dict) else {}


def _cadence(ch: list, ov: dict, hints: dict) -> str | None:
    """[recurring].cadence, else the recurring hint of the newest charge's rule, forces it
    ('none': never a series); otherwise detect: monthly = 3+ charges with a median gap of 26-35
    days, annual = 2+ charges with a median gap of 350-380 days."""
    forced = ov.get("cadence")
    if forced is None:
        forced = next((hints[c[3]] for c in reversed(ch) if hints.get(c[3])), None)
    if forced is not None:
        return forced if forced in CADENCES else None
    gaps = [(b[0] - a[0]).days for a, b in zip(ch, ch[1:])]
    if not gaps:
        return None
    med = statistics.median(gaps)
    if len(ch) >= 3 and 26 <= med <= 35:
        return "monthly"
    if len(ch) >= 2 and 350 <= med <= 380:
        return "annual"
    return None


def _price_changed(prev: int, last: int, ov: dict) -> bool:
    """The last two charges differ by more than $0.50 and more than 3% (of the earlier one), and
    they are not both known prices."""
    a, b = abs(last), abs(prev)
    diff = abs(a - b)
    if diff <= 50 or diff * 100 <= 3 * b:
        return False
    known = {abs(_dollars(p, "rules.toml [recurring] known_prices")) for p in ov.get("known_prices") or []}
    return not (a in known and b in known)


def _series(merchant: str, ch: list, cadence: str, ov: dict, today: dt.date) -> dict:
    last_d, last_c, last_biz = ch[-1][0], ch[-1][1], ch[-1][2]
    limit = OVERDUE_AFTER[cadence]
    if ov.get("status") in ("ended", "variable"):
        status = ov["status"]
    elif (today - last_d).days > limit:
        status = "overdue"
    else:
        status = "active"
    change = prev = None
    if status == "ended":
        ended = M.to_date(ov["ended"]) if ov.get("ended") is not None else last_d
        if 0 <= (today - ended).days <= LOOKBACK_DAYS:
            change = "removed"
    elif status == "overdue":
        since = last_d + dt.timedelta(days=limit + 1)        # the first day it counted as overdue
        if 0 <= (today - since).days <= LOOKBACK_DAYS:
            change = "removed"
    else:
        k = NTH_CHARGE[cadence]
        if len(ch) >= k and 0 <= (today - ch[k - 1][0]).days <= LOOKBACK_DAYS:
            change = "new"
        elif status == "active" and len(ch) >= 2 and _price_changed(ch[-2][1], last_c, ov):
            change, prev = "price", ch[-2][1]
    return {"id": slug(merchant), "merchant": merchant, "cadence": cadence, "last_cents": last_c,
            "last_date": last_d.isoformat(), "status": status, "change": change, "prev_cents": prev,
            "monthly_equiv_cents": last_c if cadence == "monthly" else _div_round(last_c, 12),
            "biz": last_biz, "count": len(ch)}


def recurring(conn, rules: dict, budget: dict, today) -> list[dict]:
    """Series among visible spend/fee charges (cents < 0, dated <= today), grouped by merchant.

    Cadence: see _cadence(). [recurring."<merchant>"]: status ignore (omit) | ended | variable |
    active, ended (date), known_prices (dollars), cadence. Status: ended | variable (override),
    overdue (no charge for > 45 days monthly / > 400 annual), else active. Change: removed (ended,
    or became overdue, within the last 35 days), new (the 3rd monthly / 2nd annual charge within
    the last 35 days), price (active only: the last two charges differ by > $0.50 and > 3%, unless
    both are known prices; prev_cents is then the earlier charge, else None), or None. Items
    {'id','merchant','cadence','last_cents','last_date','status','change','prev_cents',
    'monthly_equiv_cents','biz','count'}, sorted by merchant."""
    today = M.to_date(today)
    rules = rules or {}
    hints = {r["id"]: r.get("recurring") for r in rules.get("rule") or [] if isinstance(r, dict) and r.get("id")}
    overrides = rules.get("recurring") or {}
    derived = _Stored(rules, budget or {})
    groups: dict[str, list] = defaultdict(list)
    for r in ledger.visible(conn, end=today):
        if r["cents"] >= 0:
            continue
        d = derived(r)
        if d.kind in ("spend", "fee") and d.merchant:
            groups[d.merchant].append((M.to_date(r["date"]), r["cents"], d.biz, d.rule_id))
    items = []
    for merchant, ch in groups.items():
        ov = _rec_override(overrides, merchant)
        if ov.get("status") == "ignore":
            continue
        ch.sort(key=lambda c: c[0])
        cadence = _cadence(ch, ov, hints)
        if cadence is not None:
            items.append(_series(merchant, ch, cadence, ov, today))
    return sorted(items, key=lambda x: x["merchant"])
