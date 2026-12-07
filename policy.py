"""Policy layer: budgets, fun fund, reserves, the next-dollar list, capacity, contributions, 529,
invoices, alerts and plain-text reports, computed from the ledger and budget.toml.

Tracking, not advice: every target and every ordering here is the policy the owner wrote into
budget.toml (`policy_note`); this module only measures the ledger against it. Tax items are
framed as lowering the tax burden (deductions, credits, deferrals, penalty avoidance), and exist
only for years with a [tax.<year>] table: any other year is out of scope and emits no tax figures.

Read-only: every function except match_invoices() works on a read-only connection. Money is int
cents, dates are ISO strings, every returned structure is JSON-serializable. Exception and
warning texts are data-free. Stdlib only; classify, taxes and ingest are imported lazily.
"""
from __future__ import annotations

import calendar
import datetime as dt
import json
import re
from bisect import bisect_right
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import ledger
import model as M

SPEND_KINDS = ("spend", "refund", "fee")
INVEST_KINDS = ("brokerage", "ira-roth", "ira-trad", "solo401k")
OPEN_INVOICE = ("draft", "sent", "partial")
SECTIONS = ("summary", "ytd", "month", "contrib", "fun", "529", "tax", "networth", "next", "investments", "alerts")
SEVERITY = {"crit": 0, "warn": 1, "info": 2}
DEFAULT_NOTE = "Tracking against the policy in budget.toml; not advice."
DEFAULT_TAX_PAYMENT_CATEGORIES = ("Estimated tax",)
DAY = dt.timedelta(days=1)


# --------------------------------------------------------------------- helpers
def _d(v) -> dt.date:
    return M.to_date(v)


def _iso(v) -> str | None:
    return None if v in (None, "") else M.iso(v)


def _cents(v) -> int | None:
    """budget.toml dollars (int, float or numeric string) -> int cents, half-up; else None."""
    if v is None or isinstance(v, bool):
        return None
    try:
        d = Decimal(str(v).replace(",", "").replace("$", "").strip())
    except InvalidOperation:
        return None
    if not d.is_finite():
        return None
    return int((d * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _share(v) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None


def _mul(cents: int, share) -> int:
    return int((Decimal(int(cents)) * Decimal(str(share))).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _div(cents: int, n: int) -> int:
    return int((Decimal(int(cents)) / Decimal(n)).quantize(Decimal(1), rounding=ROUND_HALF_UP)) if n else 0


def _pos(v: int | None) -> int | None:
    return v if v and v > 0 else None


def _first(d: dt.date) -> dt.date:
    return d.replace(day=1)


def _last(d: dt.date) -> dt.date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def _add_months(d: dt.date, n: int) -> dt.date:
    y, m = divmod(d.year * 12 + d.month - 1 + n, 12)
    return dt.date(y, m + 1, 1)


def _month_start(v) -> dt.date:
    s = str(v)
    return _d(s + "-01") if len(s) == 7 else _first(_d(v))


def _tags(v) -> list[str]:
    if isinstance(v, str):
        return [t for t in v.split(",") if t]
    return [str(t) for t in (v or [])]


def _fmt(c) -> str:
    return M.fmt_usd(c)


def _pct(x) -> str:
    return "—" if x is None else f"{x * 100:.1f}%"


def _is_spend(line: dict) -> bool:
    """Spending: kinds spend/refund/fee plus interest charged. Transfers, gifts, income and
    interest earned are not spending."""
    k = line.get("kind")
    return k in SPEND_KINDS or (k == "interest" and int(line.get("cents") or 0) < 0)


def _spent(line: dict) -> int:
    """Positive = money spent; refunds come out negative and reduce their category."""
    return -int(line.get("cents") or 0)


def _biz_share(line: dict, budget: dict) -> tuple[float, bool]:
    """(business share, pending): biz -> 1; biz? -> budget [biz_use][merchant] when numeric,
    else 0 and listed as pending."""
    b = line.get("biz")
    if b == "biz":
        return 1.0, False
    if b == "biz?":
        v = _share((budget.get("biz_use") or {}).get(line.get("merchant") or ""))
        if v is None:
            return 0.0, True
        return max(0.0, min(1.0, v)), False
    return 0.0, False


def _is_invest(acfg: dict) -> bool:
    k = str(acfg.get("kind") or "")
    return bool(acfg.get("investment")) or k in INVEST_KINDS or k.startswith("ira-")


def _rule(rules: dict, rule_id: str | None) -> dict | None:
    """The [[rule]] with this id (classify.rule_by_id when available)."""
    if not rule_id:
        return None
    try:
        import classify
        f = getattr(classify, "rule_by_id", None)
    except ImportError:
        f = None
    if f is not None:
        try:
            return f(rules, rule_id)
        except TypeError:
            pass
    return next((r for r in rules.get("rule") or [] if r.get("id") == rule_id), None)


# --------------------------------------------------------------------- context
class _Ctx:
    """One computation: inputs plus memoized queries. Never writes."""

    def __init__(self, conn, rules, budget, today):
        self.conn, self.rules, self.budget = conn, rules or {}, budget or {}
        self.today = _d(today)
        self.year = self.today.year
        self.pol = self.budget.get("policy") or {}
        self.warnings: list[str] = []
        self._memo: dict = {}

    def memo(self, key, fn):
        if key not in self._memo:
            self._memo[key] = fn()
        return self._memo[key]

    def warn(self, msg: str) -> None:
        if msg not in self.warnings:
            self.warnings.append(msg)

    def guard(self, name: str, fn, default):
        """Run one section; a failure becomes a data-free warning instead of a failed render.
        Configuration errors (ValueError, e.g. from classify's rule compiler) propagate."""
        try:
            return fn()
        except ValueError:
            raise
        except Exception as e:  # noqa: BLE001 - reported, never silently dropped
            M.log_exc(f"policy {name}", e)
            self.warn(f"{name}: not computed ({type(e).__name__}; traceback in logs/)")
            return default() if callable(default) else default

    def lines(self, start, end) -> list[dict]:
        s, e = M.iso(start), M.iso(end)

        def get():
            import classify
            return [dict(x) for x in classify.lines(self.conn, self.rules, self.budget, s, e, by="date")]
        return self.memo(("lines", s, e), get)

    def recurring(self, day=None) -> list[dict]:
        d = M.iso(day or self.today)

        def get():
            import classify
            return [dict(x) for x in classify.recurring(self.conn, self.rules, self.budget, _d(d)) or []]
        return self.memo(("recurring", d), get)

    @property
    def data_through(self) -> dict:
        return self.memo("dtr", lambda: dict(ledger.data_through(self.conn)))

    @property
    def accts(self) -> list[dict]:
        return self.memo("accts", lambda: _accounts(self))

    def acct(self, key) -> dict | None:
        return next((a for a in self.accts if a["key"] == key), None) if key else None

    def acfg(self, key) -> dict:
        return dict(M.accounts(self.rules).get(key) or {})

    def hist(self, key) -> "_BalHistory":
        return self.memo(("hist", key), lambda: _BalHistory(self.conn, key, self.acfg(key)))

    @property
    def covered(self) -> set:
        return set(((self.budget.get("budget") or {}).get("covered") or {}).get("categories") or [])

    @property
    def monthly_budget(self) -> dict:
        return dict((self.budget.get("budget") or {}).get("monthly") or {})

    def tax_cfg(self, year) -> dict:
        return dict((self.budget.get("tax") or {}).get(str(year)) or {})

    def contrib_cfg(self, year) -> dict:
        return dict((self.budget.get("contrib") or {}).get(str(year)) or {})

    def todo(self, tid: str) -> dict | None:
        return next((t for t in self.budget.get("todo") or [] if t.get("id") == tid), None)

    def rule_ids(self) -> dict:
        return self.memo("rids", lambda: {r[0]: r[1] for r in self.conn.execute("SELECT fp, rule_id FROM v_txn")})

    def client_of_rule(self, rid) -> str | None:
        return self.memo(("client", rid), lambda: ((_rule(self.rules, rid) or {}).get("client")) or None)

    def income_of(self, line: dict) -> dict | None:
        """The budget [[income]] entry a line belongs to (by rule id, else by client)."""
        rid = line.get("rule_id") or self.rule_ids().get(line.get("fp"))
        for inc in self.budget.get("income") or []:
            if inc.get("account") and line.get("account") != inc.get("account"):
                continue
            if inc.get("rule") and rid == inc.get("rule"):
                return inc
            if inc.get("client") and rid and self.client_of_rule(rid) == inc.get("client"):
                return inc
        return None


class _BalHistory:
    """Balance of one account as of any day: the latest anchor <= day (ties broken by
    ledger.ANCHOR_PRIORITY, as latest_balance does) plus visible rows posted after it up to that
    day. Accounts without anchors fall back to rules.toml manual_balance/manual_as_of."""

    def __init__(self, conn, account: str, acfg: dict):
        rows = conn.execute("SELECT date, kind, cents FROM balance WHERE account=? AND kind<>'simplefin_available'",
                            (account,)).fetchall()
        rows = sorted(rows, key=lambda r: (r["date"], -ledger.ANCHOR_PRIORITY.get(r["kind"], 9)))
        self.table = bool(rows)          # anchors from the balance table (not only rules.toml manual)
        per: dict[str, int] = {}
        for r in rows:
            per[r["date"]] = int(r["cents"])
        if not per and acfg.get("manual_balance") is not None:
            per[_iso(acfg.get("manual_as_of")) or "0001-01-01"] = _cents(acfg.get("manual_balance")) or 0
        self.dates = sorted(per)
        self.vals = [per[d] for d in self.dates]
        tx = conn.execute("SELECT posted, cents FROM v_txn WHERE account=? ORDER BY posted, id", (account,)).fetchall()
        self.posted = [r[0] for r in tx]
        self.cum = [0]
        for r in tx:
            self.cum.append(self.cum[-1] + int(r[1]))

    def first(self) -> str | None:
        return self.dates[0] if self.dates else None

    def asof(self, day) -> int | None:
        s = M.iso(day)
        i = bisect_right(self.dates, s) - 1
        if i < 0:
            return None
        lo, hi = bisect_right(self.posted, self.dates[i]), bisect_right(self.posted, s)
        return self.vals[i] + self.cum[max(hi, lo)] - self.cum[lo]


# ------------------------------------------------------------ balance sections
def _accounts(c: _Ctx) -> list[dict]:
    out = []
    for key, a in M.accounts(c.rules).items():
        b = ledger.latest_balance(c.conn, key)
        if b:
            cents, date, ak = int(b["cents"]), b["date"], b["anchor_kind"]
        elif a.get("manual_balance") is not None:
            cents, date, ak = _cents(a.get("manual_balance")), _iso(a.get("manual_as_of")), "manual"
        else:
            cents = date = ak = None
            c.warn(f"no balance data for account {key}")
        out.append({"key": key, "label": M.account_label(c.rules, key), "last4": str(a.get("last4") or ""),
                    "kind": a.get("kind") or "other", "owner": M.account_owner(c.rules, key),
                    "institution": a.get("institution") or "", "investment": _is_invest(a),
                    "cents": cents, "date": date, "anchor_kind": ak})
    return out


def _networth(c: _Ctx) -> dict:
    tot = {"self": 0, "commingled": 0, "unknown": 0}
    for a in c.accts:
        if a["cents"] is not None:
            tot[a["owner"] if a["owner"] in tot else "unknown"] += a["cents"]
    hists = [c.hist(a["key"]) for a in c.accts if a["owner"] == "self" and a["cents"] is not None]
    start = c.today - 179 * DAY
    firsts = [h.first() for h in hists if h.first()]
    if firsts:
        start = max(start, _d(max(firsts)))
    series, d = [], start
    while hists and d <= c.today:
        vals = [h.asof(d) for h in hists]
        if all(v is not None for v in vals):
            series.append([d.isoformat(), sum(vals)])
        d += DAY
    delta = None
    if len(series) >= 2 and series[-1][0] == c.today.isoformat() and series[-2][0] == (c.today - DAY).isoformat():
        delta = series[-1][1] - series[-2][1]
    return {"yours_cents": tot["self"], "commingled_cents": tot["commingled"], "unknown_cents": tot["unknown"],
            "delta_1d_cents": delta, "series": series}


def _checking(c: _Ctx) -> dict | None:
    key = c.pol.get("checking_account")
    a = c.acct(key)
    if not a:
        return None
    floor = _cents(c.pol.get("checking_floor")) or 0
    cents = a["cents"]
    return {"account": key, "label": a["label"], "cents": cents, "date": a["date"], "floor_cents": floor,
            "below_floor": (cents < floor) if cents is not None else None}


def _statement(c: _Ctx):
    key = c.pol.get("card_account")
    return c.memo("stmt", lambda: ledger.latest_statement(c.conn, key) if key else None)


def _card(c: _Ctx) -> dict | None:
    key = c.pol.get("card_account")
    a = c.acct(key)
    st = _statement(c)
    if not a or st is None:
        return None
    owed = max(int(st["new_cents"]), 0)
    line = int(st["credit_line_cents"] or 0) or (_cents(c.acfg(key).get("credit_line")) or 0)
    paid = 0
    for r in c.conn.execute("SELECT cents, tags FROM v_txn WHERE account=? AND posted>? AND kind='transfer' AND cents>0",
                            (key, st["closing_date"])):
        if "internal" in _tags(r["tags"]):
            paid += int(r["cents"])
    if owed == 0 or paid >= owed:
        pif = True
    elif c.today > _d(st["due_date"]):
        pif = False
    else:
        pif = None
    return {"account": key, "label": a["label"], "statement_cents": owed, "closing_date": st["closing_date"],
            "due_date": st["due_date"], "credit_line_cents": line,
            "utilization": round(owed / line, 4) if line > 0 else None,
            "autopay": c.pol.get("card_autopay") or "none", "paid_since_close_cents": paid, "paid_in_full": pif}


# ----------------------------------------------------------- spending sections
def _fun_fund(c: _Ctx) -> dict:
    ff = c.budget.get("fun_fund") or {}
    start = _iso(ff.get("start"))
    monthly, opening = _cents(ff.get("monthly")) or 0, _cents(ff.get("opening")) or 0
    active = bool(start) and _d(start) <= c.today
    accrued = spent = 0
    if active:
        s = _d(start)
        accrued = monthly * ((c.today.year - s.year) * 12 + c.today.month - s.month + 1)
        cats, tags = set(ff.get("categories") or []), set(ff.get("tags") or [])
        for x in c.lines(s, c.today):  # each line once: category OR tag
            if _is_spend(x) and (x.get("category") in cats or tags.intersection(_tags(x.get("tags")))):
                spent += _spent(x)
    return {"active": active, "start": start, "monthly_cents": monthly, "accrued_cents": accrued,
            "spent_cents": spent, "balance_cents": opening + accrued - spent}


def _yesterday(c: _Ctx) -> dict:
    y = c.today - DAY
    rows = [{"account": x["account"], "label": M.account_label(c.rules, x["account"]), "merchant": x.get("merchant"),
             "category": x.get("category"), "cents": int(x["cents"]), "desc": x.get("desc") or ""}
            for x in c.lines(y, y) if not x.get("amortized")]
    dtr = c.data_through
    return {"date": y.isoformat(), "complete": bool(dtr) and all(v >= y.isoformat() for v in dtr.values()),
            "rows": rows}


def _spend_by_cat(c: _Ctx, lines: list[dict]) -> tuple[dict, set]:
    """category -> [spent, business part]; plus merchants whose business share is pending."""
    cats: dict = defaultdict(lambda: [0, 0])
    pending: set = set()
    for x in lines:
        if not _is_spend(x):
            continue
        amt = _spent(x)
        share, pend = _biz_share(x, c.budget)
        row = cats[x.get("category") or "Uncategorized"]
        row[0] += amt
        if share:
            row[1] += _mul(amt, share)
        if pend:
            pending.add(x.get("merchant") or "?")
    return dict(cats), pending


def _cash_spent(c: _Ctx, cats: dict) -> int:
    """Spending counted against the cash budget: covered (529-paid) categories excluded."""
    return sum(v[0] for k, v in cats.items() if k not in c.covered)


def _category_rows(c: _Ctx, cats: dict, extra=None) -> list[dict]:
    monthly = c.monthly_budget
    rows = []
    for n in dict.fromkeys(list(cats) + list(monthly)):
        spent, biz = cats.get(n, (0, 0))
        r = {"category": n, "spent_cents": spent, "budget_cents": _cents(monthly[n]) if n in monthly else None,
             "biz_cents": biz}
        if extra:
            r.update(extra(n))
        rows.append(r)
    rows.sort(key=lambda r: (-r["spent_cents"], r["category"]))
    return rows


def _month(c: _Ctx) -> dict:
    s, e = _first(c.today), _last(c.today)
    lines = c.lines(s, e)
    cats, _ = _spend_by_cat(c, lines)
    by = _category_rows(c, cats)
    cash = [r for r in by if r["category"] not in c.covered]
    return {"month": s.strftime("%Y-%m"), "days_elapsed": c.today.day, "days_in_month": e.day,
            "spent_cents": sum(r["spent_cents"] for r in cash), "budget_cents": sum(r["budget_cents"] or 0 for r in cash),
            "income_cents": sum(int(x["cents"]) for x in lines if x.get("kind") == "income"),
            "biz_cents": sum(r["biz_cents"] for r in cash), "by_category": by}


# --------------------------------------------------------- investment sections
def _holdings_raw(c: _Ctx, key: str) -> list[dict]:
    def get():
        r = c.conn.execute("SELECT max(as_of) FROM holdings WHERE account=?", (key,)).fetchone()
        if not r or not r[0]:
            return []
        return [dict(h) for h in c.conn.execute(
            "SELECT symbol, description, value_cents, kind FROM holdings WHERE account=? AND as_of=?"
            " ORDER BY value_cents DESC, symbol", (key, r[0]))]
    return c.memo(("holdings", key), get)


def _investments(c: _Ctx) -> list[dict]:
    out = []
    jan1 = dt.date(c.year, 1, 1)
    for a in c.accts:
        if not a["investment"]:
            continue
        h, val = c.hist(a["key"]), a["cents"]
        d1 = mtd = ytd = None
        if val is not None and a["date"] and h.table:
            v = _d(a["date"])
            base = (h.asof(v - DAY), h.asof(_first(v) - DAY), h.asof(dt.date(v.year - 1, 12, 31)))
            d1, mtd, ytd = ((val - b) if b is not None else None for b in base)
        flows = sum(int(r["cents"]) for r in ledger.visible(c.conn, account=a["key"], start=jan1, end=c.today,
                                                             kinds=("transfer",)))
        raw = _holdings_raw(c, a["key"])
        total = sum(int(x["value_cents"]) for x in raw)
        holds = [{"symbol": x["symbol"], "description": x["description"], "value_cents": int(x["value_cents"]),
                  "weight": round(int(x["value_cents"]) / total, 4) if total else None} for x in raw]
        out.append({"account": a["key"], "label": a["label"], "owner": a["owner"], "value_cents": val,
                    "date": a["date"], "delta_1d_cents": d1, "delta_mtd_cents": mtd, "delta_ytd_cents": ytd,
                    "net_flows_ytd_cents": flows, "holdings": holds})
    return out


def _individual_stocks(c: _Ctx) -> dict:
    """Share of kind="stock" holdings in self-owned investment accounts (holdings snapshot where
    there is one, else the account value counts as non-stock) vs the policy cap."""
    cap = c.pol.get("individual_stocks_cap") or [0.05, 0.10]
    lo, hi = float(cap[0]), float(cap[-1])
    stock = total = 0
    for a in c.accts:
        if not a["investment"] or a["owner"] != "self":
            continue
        raw = _holdings_raw(c, a["key"])
        if raw:
            total += sum(int(x["value_cents"]) for x in raw)
            stock += sum(int(x["value_cents"]) for x in raw if x["kind"] == "stock")
        elif a["cents"]:
            total += max(int(a["cents"]), 0)
    share = round(stock / total, 4) if total > 0 else None
    return {"value_cents": stock, "share": share, "cap_low": lo, "cap_high": hi,
            "over_cap": (share > hi) if share is not None else None}


# ------------------------------------------------------------- contributions
def _contrib_group(kind: str) -> str | None:
    if kind in ("roth-ira", "rollover-529-roth"):
        return "roth-ira"
    if kind.startswith("solo401k"):
        return "solo401k"
    return "taxable" if kind == "taxable" else None


def _contrib_kinds(c: _Ctx, year: int) -> dict:
    """Tax-year contributions by kind: the contrib table plus budget [[contribution]] entries
    dated <= today (manual entries are already in cents)."""
    def get():
        out: dict = defaultdict(int)
        for r in c.conn.execute("SELECT kind, coalesce(sum(cents), 0) FROM contrib WHERE tax_year=? GROUP BY kind",
                                (int(year),)):
            out[r[0]] += int(r[1])
        for e in c.budget.get("contribution") or []:
            if not e.get("date") or _d(e["date"]) > c.today:
                continue
            if int(e.get("tax_year") or _d(e["date"]).year) == int(year):
                out[str(e.get("kind") or "other")] += int(e.get("cents") or 0)
        return dict(out)
    return c.memo(("contrib", int(year)), get)


def _contrib_ytd(c: _Ctx, year: int) -> dict:
    g: dict = defaultdict(int)
    for k, v in _contrib_kinds(c, year).items():
        if _contrib_group(k):
            g[_contrib_group(k)] += v
    return g


def _pace(ytd: int, target: int | None, deadline: str, year: int, today: dt.date) -> str:
    """ahead | on | behind vs the elapsed fraction of [Jan 1, deadline] (behind < 90% of pace)."""
    if not target:
        return "n/a"
    if ytd >= target:
        return "ahead"
    start, dl = dt.date(int(year), 1, 1), _d(deadline)
    if today >= dl:
        return "behind"
    expected = target * max(0, (today - start).days) / max(1, (dl - start).days)
    if ytd < 0.9 * expected:
        return "behind"
    return "ahead" if ytd > 1.1 * expected else "on"


def _solo_opened(c: _Ctx) -> bool | None:
    """The [[todo]] id "solo401k-open": None when absent, else whether it is done."""
    t = c.todo("solo401k-open")
    return None if t is None else str(t.get("status") or "") == "done"


def _solo_ceiling(c: _Ctx, year: int, projected: bool = False) -> int | None:
    """Solo 401(k) ceiling on net SE income to date, or projected to Dec 31."""
    def get():
        import taxes
        inc = _inc_for(c, year, projected)
        gross, exp = inc["se_gross_cents"], inc["biz_expense_cents"]
        net = gross - exp - min(inc["home_office_cents"], max(0, gross - exp))
        v = (taxes.solo401k_ceiling(net, int(year), c.budget, w2_cents=inc["w2_cents"]) or {}).get("total_cents")
        return int(v) if v is not None else None
    return c.memo(("solo-ceiling", int(year), projected), get)


def _contributions(c: _Ctx) -> dict:
    """Tax-year contributions (deferrals are tax items: none for an out-of-scope year)."""
    year, cfg, tax = c.year, c.contrib_cfg(c.year), c.tax_cfg(c.year)
    if not _in_scope(c, year):
        return {"year": year, "items": [], "out_of_scope": True}
    ytd = _contrib_ytd(c, year)
    items = []

    def item(kind, label, target, limit, deadline, note):
        y = int(ytd.get(kind, 0))
        items.append({"kind": kind, "label": label, "ytd_cents": y, "target_cents": target, "limit_cents": limit,
                      "deadline": deadline, "pace": _pace(y, target, deadline, year, c.today), "note": note})
    item("roth-ira", "Roth IRA", _pos(_cents(cfg.get("roth_ira"))), _cents(tax.get("ira_limit")),
         _iso(cfg.get("roth_deadline")) or f"{year + 1}-04-15",
         "via 529→Roth rollover" if cfg.get("roth_via_529_rollover") else "")
    item("solo401k", "Solo 401(k)", _pos(_cents(cfg.get("solo401k"))),
         c.guard("solo401k ceiling", lambda: _solo_ceiling(c, year, projected=True), None),
         _iso(cfg.get("solo401k_deadline")) or f"{year}-12-31",
         "plan not opened" if _solo_opened(c) is False else "")
    item("taxable", "Taxable brokerage", _pos(_cents(cfg.get("taxable"))), None, f"{year}-12-31", "")
    return {"year": year, "items": items}


# ---------------------------------------------------------------- receivables
def _period(r) -> str | None:
    if not (r["period_start"] or r["period_end"]):
        return None
    return f"{r['period_start'] or ''}..{r['period_end'] or ''}"


def _receivables(c: _Ctx) -> dict:
    """Open invoices (draft/sent/partial summed as cents - paid_cents; unknown listed only)."""
    items, open_c = [], 0
    for r in ledger.invoices(c.conn):
        st = r["status"]
        if st not in OPEN_INVOICE and st != "unknown":
            continue
        if st in OPEN_INVOICE:
            open_c += int(r["cents"]) - int(r["paid_cents"] or 0)
        items.append({"id": r["id"], "client": r["client"], "period": _period(r), "cents": int(r["cents"]),
                      "status": st, "invoiced_on": r["invoiced_on"], "sent_on": r["sent_on"],
                      "days_outstanding": (c.today - _d(r["sent_on"])).days if r["sent_on"] else None})
    return {"open_cents": open_c, "items": items}


# ------------------------------------------------------------------------ 529
def _five29(c: _Ctx) -> dict:
    """Withdrawals YTD vs qualified expenses YTD. Lines tagged 529q-or-credit count for the 529
    or the education credit, not both: only the part needed to cover withdrawals goes to the 529.
    The reconciliation is a tax item: an out-of-scope year gets status "n/a" and no figures."""
    f = c.budget.get("five29") or {}
    if not _in_scope(c, c.year):
        return {"year": c.year, "withdrawals_cents": None, "qualified_cents": None, "pending_cents": None,
                "balance_cents": None, "owner": f.get("owner") or "", "status": "n/a", "note": _scope_note(c, c.year),
                "credit_candidate_cents": None, "out_of_scope": True}
    wcat = f.get("withdrawal_category") or "529 withdrawal"
    qtags = set(f.get("qualified_tags") or ["529q"])
    w = q = p = cc = 0
    for x in c.lines(dt.date(c.year, 1, 1), c.today):
        tg = set(_tags(x.get("tags")))
        if x.get("category") == wcat:
            w += int(x["cents"])
        elif not _is_spend(x):
            continue
        elif x.get("split") == "pending":
            p += _spent(x)
        elif "529q-or-credit" in tg:
            cc += _spent(x)
        elif tg & qtags:
            q += _spent(x)
    need = w - q
    alloc = min(max(need, 0), max(cc, 0))
    short = need - alloc
    status = "ok" if short <= 0 else ("pending" if p >= short else "short")
    notes = []
    if alloc:
        notes.append(f"{_fmt(alloc)} of 529-or-credit expenses allocated to the 529; "
                     f"{_fmt(cc - alloc)} left for the education credit")
    if short > 0:
        notes.append(f"withdrawals exceed qualified expenses by {_fmt(short)}")
    if p:
        notes.append(f"{_fmt(p)} in pending splits")
    bal = _cents(f.get("balance"))
    if bal is None and f.get("account"):
        a = c.acct(f.get("account"))
        bal = a["cents"] if a else None
    return {"year": c.year, "withdrawals_cents": w, "qualified_cents": q, "pending_cents": p, "balance_cents": bal,
            "owner": f.get("owner") or "", "status": status, "note": "; ".join(notes),
            "credit_candidate_cents": cc}


# ---------------------------------------------------------------------- taxes
def _tax_payment_categories(c: _Ctx) -> set:
    t = (c.budget.get("reserves") or {}).get("tax") or {}
    return set(t.get("payment_categories") or DEFAULT_TAX_PAYMENT_CATEGORIES)


def _tax_inputs(c: _Ctx, year: int) -> tuple[dict, list, list]:
    """(taxes.estimate inc, merchants with a pending business share, dated estimated payments)."""
    def get():
        y = int(year)
        key = {"se": "se_gross_cents", "fellowship": "fellowship_cents", "w2": "w2_cents",
               "interest": "interest_cents", "dividend": "dividends_cents"}
        inc = dict.fromkeys(("se_gross_cents", "biz_expense_cents", "home_office_cents", "fellowship_cents",
                             "w2_cents", "interest_cents", "dividends_cents", "retirement_pretax_cents",
                             "solo401k_pretax_cents", "credits_cents"), 0)
        pending: set = set()
        for x in c.lines(dt.date(y, 1, 1), dt.date(y, 12, 31)):
            cents, tc = int(x["cents"]), x.get("tax_class")
            if tc in key and cents > 0 and x.get("kind") not in ("transfer", "gift", "refund"):
                inc[key[tc]] += cents
            if _is_spend(x):
                share, pend = _biz_share(x, c.budget)
                if share:
                    inc["biz_expense_cents"] += _mul(_spent(x), share)
                if pend:
                    pending.add(x.get("merchant") or "?")
        ho = c.budget.get("home_office") or {}
        if ho.get("exclusive") is True:
            inc["home_office_cents"] = _mul(500, min(_share(ho.get("sqft")) or 0, 300))
        kinds = _contrib_kinds(c, y)
        inc["solo401k_pretax_cents"] = kinds.get("solo401k-pretax", 0) + kinds.get("solo401k-employer", 0)
        inc["retirement_pretax_cents"] = inc["solo401k_pretax_cents"] + kinds.get("trad-ira", 0)
        cats = _tax_payment_categories(c)
        paid = [{"date": x["date"], "cents": -int(x["cents"])}
                for x in c.lines(f"{y}-02-01", f"{y + 1}-01-31") if x.get("category") in cats and int(x["cents"]) < 0]
        return inc, sorted(pending), paid
    return c.memo(("taxin", int(year)), get)


def tax_inputs(conn, rules, budget, year: int) -> dict:
    """The `inc` dict policy passes to taxes.estimate for `year` (ledger lines by tax_class,
    business expenses with biz_use shares, the home office, pretax retirement contributions).
    Raises ValueError (data-free) for a year without a [tax.<year>] table: out of scope."""
    c = _Ctx(conn, rules, budget, M.today())
    if not _in_scope(c, year):
        raise ValueError(_scope_note(c, year))
    return dict(_tax_inputs(c, int(year))[0])


# ----------------------------------------------------------------- tax scope
def _in_scope(c: _Ctx, year) -> bool:
    """Tax items exist only for years with a [tax.<year>] table: every other year (2025, already
    handled, or a year not set up yet) is out of scope and emits no tax figures at all."""
    return bool(c.tax_cfg(int(year)))


def _scope_note(c: _Ctx, year) -> str:
    """The refusal text for an out-of-scope tax year: the year only, no figures."""
    y = int(year)
    years = [int(k) for k in (c.budget.get("tax") or {}) if str(k).isdigit()]
    if years and y < min(years):
        return f"Tax year {y} is already handled and out of scope here (budget.toml has no [tax.{y}] table)."
    return f"Tax year {y} is out of scope: budget.toml has no [tax.{y}] table."


def _out_of_scope_taxes(c: _Ctx, year) -> dict:
    return {**_empty_taxes(int(year)), "notes": [_scope_note(c, year)], "out_of_scope": True}


_INC_KEY = {"se": "se_gross_cents", "fellowship": "fellowship_cents", "w2": "w2_cents",
            "interest": "interest_cents", "dividend": "dividends_cents"}


def _projection(c: _Ctx, year: int) -> dict:
    """Income still expected in `year` after today, assumed received by Dec 31 (current tax year
    only): the remaining scheduled payments (`monthly` on `day`, inside start/end) of each
    [[income]] stream without a client (one already received early this month is not counted
    again), and for client streams their open invoices (draft/sent/partial, never void/unknown)
    with period_end <= Dec 31, at cents - paid_cents. Returns {'add': {inc key: cents},
    'labels': [streams with payments left], 'invoices': n, 'notes': [...]}."""
    def get():
        y_end = dt.date(int(year), 12, 31)
        add: dict = defaultdict(int)
        labels, notes, seen = [], [], set()
        n_inv = inv_cents = 0
        for inc in c.budget.get("income") or []:
            tc = inc.get("tax_class") or (_rule(c.rules, inc.get("rule")) or {}).get("tax_class")
            label = str(inc.get("label") or inc.get("id") or "income")
            if inc.get("client"):
                key = _INC_KEY.get(tc or "se")
                if inc["client"] in seen or key is None:
                    continue
                seen.add(inc["client"])
                for r in ledger.invoices(c.conn, inc["client"]):
                    left = int(r["cents"]) - int(r["paid_cents"] or 0)
                    if r["status"] in OPEN_INVOICE and r["period_end"] and r["period_end"] <= y_end.isoformat() and left > 0:
                        add[key] += left
                        n_inv += 1
                        inv_cents += left
                continue
            monthly, key = _cents(inc.get("monthly")), _INC_KEY.get(tc or "")
            if not monthly or not inc.get("day") or key is None:
                continue
            s = _d(inc["start"]) if inc.get("start") else None
            e = _d(inc["end"]) if inc.get("end") else None
            n, m = 0, _first(c.today)
            while m <= y_end:
                pay = _anchor_date(m.year, m.month, int(inc["day"]))
                if c.today < pay <= y_end and (s is None or pay >= s) and (e is None or pay <= e):
                    early = m == _first(c.today) and _income_received(c, inc, min(m, pay - 5 * DAY), c.today)
                    n += not early
                m = _add_months(m, 1)
            if n:
                add[key] += monthly * n
                labels.append(label)
                notes.append(f"projected: {label}, {n} more payment(s) of {_fmt(monthly)}")
        if n_inv:
            notes.append(f"projected: {n_inv} open invoice(s), {_fmt(inv_cents)}")
        return {"add": dict(add), "labels": labels, "invoices": n_inv, "notes": notes}
    return c.memo(("proj", int(year)), get)


def _inc_for(c: _Ctx, year: int, projected: bool) -> dict:
    inc = dict(_tax_inputs(c, year)[0])
    if projected:
        for k, v in _projection(c, year)["add"].items():
            inc[k] = inc.get(k, 0) + v
    return inc


def _tax_estimate(c: _Ctx, year: int, with_prior: bool = True, projected: bool = False) -> dict:
    """taxes.estimate on income received to date (cash basis), or with `projected` (the current
    tax year only) on that plus the income still expected by Dec 31."""
    def get():
        import taxes
        paid = _tax_inputs(c, year)[2]
        inc = _inc_for(c, year, projected)
        cfg = c.tax_cfg(year)
        # one level only (never the prior year's prior year), and only an in-scope prior year
        if with_prior and cfg.get("prior_year") and _in_scope(c, cfg["prior_year"]):
            prior = _tax_estimate(c, int(cfg["prior_year"]), with_prior=False).get("total_cents")
            if prior is not None:
                inc["prior_year_total_cents"] = int(prior)
        kw = {"paid": paid or None}
        if cfg.get("income_start"):
            kw["income_start"] = M.iso(cfg["income_start"])
        return dict(taxes.estimate(int(year), inc, c.budget, **kw) or {})
    return c.memo(("taxest", int(year), with_prior, projected), get)


def _taxes(c: _Ctx, year: int | None = None) -> dict:
    """The taxes section. The current tax year is a full-year projection (income still expected
    by Dec 31 added; business expenses to date) and the cash-basis result stays as to_date_*;
    other years are cash basis only. A year without a [tax.<year>] table is out of scope: no
    figures, only the refusal note (`out_of_scope`: true)."""
    y = int(year or c.year)
    if not _in_scope(c, y):
        return _out_of_scope_taxes(c, y)
    proj = y == c.year
    cash = _tax_estimate(c, y)
    est = _tax_estimate(c, y, projected=True) if proj else cash
    pending = _tax_inputs(c, y)[1]
    inc = _inc_for(c, y, proj)
    total = est.get("total_cents")
    paid = int(est.get("paid_cents") or 0)
    quarters = [{"due": _iso(q.get("due")), "amount_cents": int(q.get("amount_cents") or 0),
                 "paid_cents": int(q.get("paid_cents") or 0)} for q in est.get("quarters") or []]
    nxt = next(({"date": q["due"], "amount_cents": q["amount_cents"] - q["paid_cents"]} for q in quarters
                if q["due"] and q["due"] >= c.today.isoformat() and q["amount_cents"] > q["paid_cents"]), None)
    racct = ((c.budget.get("reserves") or {}).get("tax") or {}).get("account") or ""
    ra = c.acct(racct) if racct else None
    lines = {str(k): int(v) for k, v in (est.get("lines") or {}).items() if isinstance(v, int) and not isinstance(v, bool)}
    for k in ("fellowship", "w2", "interest"):
        lines.setdefault(k, inc[f"{k}_cents"])
    lines.setdefault("dividends", inc["dividends_cents"])
    lines.setdefault("biz_expenses", inc["biz_expense_cents"])
    lines["paid"] = paid
    notes = [str(n) for n in est.get("notes") or []]
    assumption = str(est.get("assumption") or "")
    if proj:
        p = _projection(c, y)
        notes += p["notes"]
        parts = ([f"remaining {', '.join(p['labels'])} payments"] if p["labels"] else []) + (
            ["open invoices"] if p["invoices"] else [])
        assumption += "; projected: " + (" and ".join(parts) + " assumed received by Dec 31" if parts
                                         else "no income expected beyond what was received to date")
    if pending:
        notes.append('business share pending (biz_use "?") for: ' + ", ".join(pending))
    if racct and ra is None:
        notes.append("[reserves.tax] account is not in rules.toml")
    if total is None:
        notes.append("not estimated: the reserve target shows 0")
    return {"year": y, "assumption": assumption, "total_cents": total,
            "federal_cents": est.get("federal_cents"), "se_cents": est.get("se_cents"),
            "state_local_cents": est.get("state_local_cents"), "reserve_cents": ra["cents"] if ra else None,
            "reserve_target_cents": max(int(total) - paid, 0) if total is not None else 0, "next_due": nxt,
            "quarters": quarters, "marginal_rate": est.get("marginal_rate"), "lines": lines,
            "notes": list(dict.fromkeys(notes)), "required_cents": est.get("required_cents"),
            "to_date_total_cents": cash.get("total_cents"),
            "to_date_lines": {str(k): int(v) for k, v in (cash.get("lines") or {}).items()
                              if isinstance(v, int) and not isinstance(v, bool)}}


def tax_report(conn, rules, budget, year: int, today) -> dict:
    """The taxes section of the report model for a year with a [tax.<year>] table (`finance tax
    --year Y`). Any other year is refused: {year, out_of_scope: True, notes: [refusal]} and no
    figures; report_text(..., "tax") then prints only the refusal."""
    return _taxes(_Ctx(conn, rules, budget, today), int(year))


# ------------------------------------------------------------------- capacity
def _active_incomes(c: _Ctx, ref: dt.date) -> list[dict]:
    s, e = _first(ref), _last(ref)
    return [i for i in c.budget.get("income") or []
            if not (i.get("start") and _d(i["start"]) > e) and not (i.get("end") and _d(i["end"]) < s)]


def _split(c: _Ctx, cap: dict, year: int, investable: int) -> tuple[list, bool]:
    """[capacity].split: bucket = share (<= 1) | dollars per month | "rest"; default: the
    [contrib.<year>] Roth IRA and Solo 401(k) targets / 12, the rest to taxable."""
    room, out, rest = max(investable, 0), [], None
    spec = cap.get("split")
    if isinstance(spec, dict) and spec:
        for bucket, v in spec.items():
            if isinstance(v, str) and v.strip().lower() == "rest":
                rest = len(out)
                out.append({"bucket": str(bucket), "cents": 0})
                continue
            s = _share(v)
            out.append({"bucket": str(bucket), "cents": _mul(room, s) if s is not None and 0 <= s <= 1 else (_cents(v) or 0)})
    else:
        cfg = c.contrib_cfg(year)
        for key, label in (("roth_ira", "Roth IRA"), ("solo401k", "Solo 401(k)")):
            v = _cents(cfg.get(key)) or 0
            if v > 0:
                out.append({"bucket": label, "cents": _div(v, 12)})
        rest = len(out)
        out.append({"bucket": "Taxable", "cents": 0})
    used = sum(x["cents"] for x in out)
    if rest is not None:
        out[rest]["cents"] = max(room - used, 0)
    return out, used > room


def _avg_spending(c: _Ctx, ref: dt.date) -> tuple[int, str]:
    """Average monthly cash-budget spending over the 3 months before ref's month (months with data)."""
    m0 = _first(ref)
    lines = c.lines(_add_months(m0, -3), m0 - DAY)
    months = sorted({x["date"][:7] for x in lines})
    if not months:
        return 0, ""
    cats, _ = _spend_by_cat(c, lines)
    return _div(_cash_spent(c, cats), len(months)), f"{months[0]}..{months[-1]}"


def _capacity(c: _Ctx, ref: dt.date | None = None) -> dict:
    """Plan numbers from [capacity] (year, basis, gross, tax_reserve, spending, split, note);
    missing ones derive from [[income]] monthly, [reserves.tax] and [budget.monthly]."""
    ref = ref or c.today
    cap = c.budget.get("capacity") or {}
    year = int(cap.get("year") or ref.year)
    incs = _active_incomes(c, ref)
    t = (c.budget.get("reserves") or {}).get("tax") or {}
    pct, mfrom = t.get("pct_of") or {}, t.get("monthly_from") or {}
    if cap.get("gross") is not None:
        gross = _cents(cap["gross"]) or 0
    else:
        gross = sum(_cents(i.get("monthly")) or 0 for i in incs)
    if cap.get("tax_reserve") is not None:
        reserve = _cents(cap["tax_reserve"]) or 0
    else:
        reserve = 0
        for i in incs:
            if _share(pct.get(i.get("id"))) is not None:
                reserve += _mul(_cents(i.get("monthly")) or 0, _share(pct[i["id"]]))
            reserve += _cents(mfrom.get(i.get("id"))) or 0
    if cap.get("spending") is not None:
        spending = _cents(cap["spending"]) or 0
    else:
        spending = sum(_cents(v) or 0 for k, v in c.monthly_budget.items() if k not in c.covered)
    after = gross - reserve
    split, over = _split(c, cap, year, after - spending)
    avg, span = _avg_spending(c, ref)
    note = f"actual spending {_fmt(avg)}/month on average ({span})" if span else "no spending data in the prior 3 months"
    if over:
        note += "; the planned buckets exceed the investable amount"
    if cap.get("note"):
        note += f"; {cap['note']}"
    return {"basis": str(cap.get("basis") or f"{year} plan (budget.toml)"), "gross_cents": gross,
            "tax_reserve_cents": reserve, "after_tax_reserve_cents": after, "spending_cents": spending,
            "investable_cents": after - spending, "split": split, "note": note}


# ------------------------------------------------- recurring and budget lists
_REC_ORDER = {"active": 0, "variable": 1, "overdue": 2, "ended": 3}


def _recurring(c: _Ctx) -> dict:
    """classify.recurring without long-dead series (last charge > 400 days ago); the monthly
    total counts active charge series only (not overdue/ended/variable)."""
    cutoff = (c.today - 400 * DAY).isoformat()
    rows = [r for r in c.recurring() if r.get("status") != "ignore" and str(r.get("last_date") or "") >= cutoff]
    rows.sort(key=lambda r: (_REC_ORDER.get(r.get("status"), 4), -abs(int(r.get("monthly_equiv_cents") or 0)),
                             str(r.get("merchant") or "")))
    total = sum(abs(int(r.get("monthly_equiv_cents") or 0)) for r in rows
                if r.get("status") == "active" and int(r.get("last_cents") or 0) < 0)
    return {"monthly_total_cents": total, "items": [
        {"merchant": r.get("merchant"), "cadence": r.get("cadence"), "last_cents": r.get("last_cents"),
         "last_date": r.get("last_date"), "status": r.get("status"), "change": r.get("change"),
         "prev_cents": r.get("prev_cents")} for r in rows]}


def _levers(c: _Ctx, tx: dict) -> list[dict]:
    """[[lever]]s; the Schedule C lever (id sched-c / schedule-c, or estimate = "biz_expenses")
    gets est_savings_cents = business expenses YTD x the marginal rate (the tax they lower)."""
    out = []
    for lv in c.budget.get("lever") or []:
        est = None
        if lv.get("estimate") == "biz_expenses" or lv.get("id") in ("sched-c", "schedule-c"):
            rate = tx.get("marginal_rate")
            ln = tx.get("lines") or {}
            if rate is not None:
                est = _mul(int(ln.get("biz_expenses") or 0) + int(ln.get("home_office") or 0), rate)
        elif lv.get("est_savings") is not None:
            est = _cents(lv.get("est_savings"))
        out.append({"id": str(lv.get("id") or ""), "title": str(lv.get("title") or ""),
                    "status": str(lv.get("status") or "todo"), "est_savings_cents": est,
                    "detail": str(lv.get("detail") or "")})
    return out


def _todos(c: _Ctx) -> list[dict]:
    return [{"id": str(t.get("id") or ""), "title": str(t.get("title") or ""), "status": str(t.get("status") or "todo"),
             "due": _iso(t.get("due"))} for t in c.budget.get("todo") or []]


def _questions(c: _Ctx) -> list[dict]:
    return [{"id": str(q.get("id") or ""), "text": str(q.get("text") or ""), "status": str(q.get("status") or "open")}
            for q in c.budget.get("question") or []]


# ---------------------------------------------------------------- next dollar
def _item(m: dict, kind: str) -> dict:
    return next((i for i in (m.get("contributions") or {}).get("items") or [] if i["kind"] == kind), {})


def _next_dollar(c: _Ctx, m: dict) -> list[dict]:
    """The budget.toml order for the next dollar (r/personalfinance flowchart), measured."""
    out: list[dict] = []

    def add(step, sid, title, status, amount=None, detail=""):
        out.append({"step": step, "id": sid, "title": title, "status": status, "amount_cents": amount,
                    "detail": detail})
    ck, card, tx, year = m.get("checking"), m.get("card"), m.get("taxes") or {}, c.year
    # 1 checking floor
    if not ck or ck["cents"] is None:
        add(1, "floor", "Keep checking at its floor", "n/a", None, "no checking balance")
    else:
        det = f"{_fmt(ck['cents'])} vs the {_fmt(ck['floor_cents'])} floor"
        add(1, "floor", "Keep checking at its floor", "todo" if ck["below_floor"] else "done",
            ck["floor_cents"] - ck["cents"] if ck["below_floor"] else None, det)
    # 2 card statement in full
    autopay = c.pol.get("card_autopay") or "none"
    if not card:
        add(2, "card", "Pay the card statement in full", "n/a", None, "no card statement yet")
    else:
        left = max(card["statement_cents"] - card["paid_since_close_cents"], 0)
        det = (f"statement closing {card['closing_date']}: {_fmt(card['statement_cents'])}, due {card['due_date']}; "
               f"paid since closing {_fmt(card['paid_since_close_cents'])}; autopay {autopay}")
        add(2, "card", "Pay the card statement in full", "done" if card["paid_in_full"] else "todo",
            None if card["paid_in_full"] else left, det)
    # 3 tax reserve
    racct = ((c.budget.get("reserves") or {}).get("tax") or {}).get("account") or ""
    target = int(tx.get("reserve_target_cents") or 0)
    title = f"Tax reserve for {tx.get('year') or year} estimated taxes"
    oos = not _in_scope(c, year)      # no [tax.<year>] table: steps 3, 6 and 7 carry no tax-year items
    if oos or tx.get("out_of_scope"):
        add(3, "tax-reserve", "Tax reserve for estimated taxes", "n/a", None, "this tax year is out of scope")
    elif tx.get("total_cents") is None:
        add(3, "tax-reserve", title, "n/a", None, "not estimated (see the taxes notes)")
    elif target <= 0:
        add(3, "tax-reserve", title, "done", None, "estimated payments cover the estimate")
    elif not racct:
        add(3, "tax-reserve", title, "todo", target, f"target {_fmt(target)}; reserve account not opened")
    else:
        have = int(tx.get("reserve_cents") or 0)
        add(3, "tax-reserve", title, "done" if have >= target else "todo", None if have >= target else target - have,
            f"reserve {_fmt(have)} of {_fmt(target)} in {_where(c, racct)}")
    # 4 emergency fund
    em = (c.budget.get("reserves") or {}).get("emergency") or {}
    target = _cents(em.get("target")) or 0
    if target <= 0:
        add(4, "emergency", "Emergency fund", "n/a", None, "no [reserves.emergency] target")
    elif not em.get("account"):
        add(4, "emergency", "Emergency fund", "todo", target, f"target {_fmt(target)}; account not designated")
    else:
        have = int((c.acct(em["account"]) or {}).get("cents") or 0)
        add(4, "emergency", "Emergency fund", "done" if have >= target else "todo",
            None if have >= target else target - have, f"{_fmt(have)} of {_fmt(target)} in {_where(c, em['account'])}")
    # 5 high-interest debt: a card balance carried past its due date
    st = _statement(c)
    if not card or st is None:
        add(5, "debt", "High-interest debt", "n/a", None, "no card statement yet")
    else:
        left = max(card["statement_cents"] - card["paid_since_close_cents"], 0)
        late = c.today > _d(card["due_date"]) and left > 0
        interest = int(st["interest_cents"] or 0) > 0
        if late or interest:
            why = "balance carried past the due date" if late else "interest charged on the latest statement"
            add(5, "debt", "High-interest debt", "todo", left or None, why)
        else:
            add(5, "debt", "High-interest debt", "done", None, "no card balance carried past a due date")
    # 6 Roth IRA
    it, cfg = _item(m, "roth-ira"), c.contrib_cfg(year)
    title = f"Roth IRA {year}"
    if oos:
        add(6, "roth", "Roth IRA", "n/a", None, "this tax year is out of scope")
    elif not it.get("target_cents"):
        add(6, "roth", title, "n/a", None, f"no Roth IRA target in [contrib.{year}]")
    else:
        done = it["ytd_cents"] >= it["target_cents"]
        if cfg.get("roth_via_529_rollover"):
            # funded entirely by a 529→Roth rollover: a to-do with a deadline, never a call on cash
            dl = cfg.get("roth_rollover_deadline") or (c.budget.get("five29") or {}).get("roth_rollover_deadline")
            add(6, "roth", f"{title} from the 529", "done" if done else "todo", None,
                f"no cash: {_fmt(it['ytd_cents'])} of {_fmt(it['target_cents'])} rolled over from the 529; "
                f"529→Roth rollover by {_iso(dl) or f'{year}-12-31'}")
        else:
            add(6, "roth", title, "done" if done else "todo", None if done else it["target_cents"] - it["ytd_cents"],
                f"{_fmt(it['ytd_cents'])} of {_fmt(it['target_cents'])} by {it['deadline']}")
    # 7 Solo 401(k)
    it = _item(m, "solo401k")
    title = f"Solo 401(k) {year}"
    ceiling, target, ytd = it.get("limit_cents"), it.get("target_cents"), int(it.get("ytd_cents") or 0)
    to_date = None if oos else c.guard("solo401k ceiling", lambda: _solo_ceiling(c, year), None)
    cdet = f"ceiling {_fmt(ceiling)} on projected net SE income ({_fmt(to_date)} on income to date)"
    if oos:
        add(7, "solo401k", "Solo 401(k)", "n/a", None, "this tax year is out of scope")
    elif _solo_opened(c) is False:
        add(7, "solo401k", title, "blocked", None, f"plan not opened (to-do solo401k-open); {cdet}")
    else:
        cap = min(v for v in (target, ceiling) if v is not None) if (target or ceiling) is not None else None
        if not target or cap is None:
            add(7, "solo401k", title, "n/a", None, f"no Solo 401(k) target in [contrib.{year}]; {cdet}")
        else:
            add(7, "solo401k", title, "done" if ytd >= cap else "todo", None if ytd >= cap else cap - ytd,
                f"{_fmt(ytd)} of {_fmt(cap)}; {cdet}")
    # 8 taxable brokerage (surplus)
    it = _item(m, "taxable")
    if not it.get("target_cents"):
        to = c.pol.get("surplus_to")
        add(8, "taxable", "Taxable brokerage", "n/a", None, f"surplus after steps 1–7{f' → {to}' if to else ''}; no target")
    else:
        done = it["ytd_cents"] >= it["target_cents"]
        add(8, "taxable", "Taxable brokerage", "done" if done else "todo",
            None if done else it["target_cents"] - it["ytd_cents"],
            f"surplus after steps 1–7: {_fmt(it['ytd_cents'])} of {_fmt(it['target_cents'])}")
    # 9 fun fund
    ff = m.get("fun_fund") or {}
    if ff.get("active"):
        add(9, "fun", "Fun fund", "done", ff["monthly_cents"],
            f"{_fmt(ff['monthly_cents'])}/month accrues; balance {_fmt(ff['balance_cents'])}")
    else:
        add(9, "fun", "Fun fund", "n/a", None, f"starts {ff['start']}" if ff.get("start") else "no [fun_fund]")
    return out



def _where(c: _Ctx, key: str) -> str:
    """The designated account's label, flagged when no balance has been seen for it yet."""
    a = c.acct(key) or {}
    return M.account_label(c.rules, key) + ("" if a.get("cents") is not None else " (not linked yet)")

# --------------------------------------------------------------------- alerts
def _alert(c: _Ctx, key: str, sev: str, title: str, detail: str, kind: str = "state") -> dict:
    """Titles carry no amounts or merchant names (they reach notifications); details may."""
    return {"key": key, "severity": sev, "title": title, "detail": detail, "kind": kind,
            "since": c.today.isoformat(), "notify": kind == "event" or sev in ("warn", "crit")}


def _recent(c: _Ctx, day, imported_at) -> bool:
    """Event recency: the row is dated within 7 days AND was imported within 7 days."""
    lo = (c.today - 7 * DAY).isoformat()
    return bool(day) and str(day)[:10] >= lo and bool(imported_at) and str(imported_at)[:10] >= lo


def _hkey(s) -> str:
    return M.sha1(s)[:10]


def _anchor_date(y: int, m: int, day: int) -> dt.date:
    return dt.date(y, m, min(max(day, 1), calendar.monthrange(y, m)[1]))


def _period_of(d: dt.date, anchor: int) -> tuple[dt.date, dt.date]:
    """The monthly billing period [start, end] containing d, periods starting on the anchor day."""
    s = _anchor_date(d.year, d.month, anchor)
    if d < s:
        p = _add_months(_first(d), -1)
        s = _anchor_date(p.year, p.month, anchor)
    n = _add_months(_first(s), 1)
    return s, _anchor_date(n.year, n.month, anchor) - DAY


def _due_periods(anchor: int, first: str | None, today: dt.date, grace: int) -> list[tuple[dt.date, dt.date]]:
    """Billing periods that ended more than `grace` days ago, oldest first: back to the one
    containing `first` (the client's first invoiced period), else only the latest; at most 12."""
    out: list = []
    s, e = _period_of(today, anchor)
    for _ in range(36):
        if (today - e).days > grace:
            out.append((s, e))
        if (first and s <= _d(first)) or (not first and out) or len(out) >= 12:
            break
        s, e = _period_of(s - DAY, anchor)
    return out[::-1]


def _covers(r, s: dt.date, e: dt.date) -> bool:
    if not r["period_start"]:
        return False
    mid = (s + (e - s) / 2).isoformat()
    end = r["period_end"] or (_d(r["period_start"]) + 30 * DAY).isoformat()
    return r["period_start"] <= mid <= end


def _series_row(c: _Ctx, r: dict):
    q = ("SELECT imported_at FROM v_txn WHERE date=? AND cents=?{} ORDER BY imported_at DESC LIMIT 1")
    args = (r.get("last_date"), r.get("last_cents"))
    return (c.conn.execute(q.format(" AND (merchant=? OR recurring_id=?)"), args + (r.get("merchant"), r.get("id"))).fetchone()
            or c.conn.execute(q.format(""), args).fetchone())


def _income_received(c: _Ctx, inc: dict, lo, hi) -> bool:
    """A row of this [[income]] stream dated in [lo, hi]: its account, and its rule, else its
    client's rules, else any income row."""
    q, args = "SELECT 1 FROM v_txn WHERE cents>0 AND date BETWEEN ? AND ?", [M.iso(lo), M.iso(hi)]
    if inc.get("account"):
        q += " AND account=?"
        args.append(inc["account"])
    if inc.get("rule"):
        q += " AND rule_id=?"
        args.append(inc["rule"])
    elif inc.get("client"):
        ids = [r.get("id") for r in c.rules.get("rule") or [] if r.get("client") == inc["client"] and r.get("id")]
        q += f" AND rule_id IN ({','.join('?' * len(ids)) or 'NULL'})"
        args += ids
    else:
        q += " AND kind='income'"
    return c.conn.execute(q + " LIMIT 1", args).fetchone() is not None


def _income_alerts(c: _Ctx, add) -> None:
    """[[income]] entries with a `day`: no matching row this month after day + grace_days ->
    warn, but only when that account's data reaches today; otherwise an info alert."""
    s, e = _first(c.today), _last(c.today)
    mk = s.strftime("%Y-%m")
    for inc in c.budget.get("income") or []:
        if not inc.get("day"):
            continue
        if (inc.get("start") and _d(inc["start"]) > c.today) or (inc.get("end") and _d(inc["end"]) < s):
            continue
        exp = _anchor_date(c.today.year, c.today.month, int(inc["day"]))
        grace = int(inc.get("grace_days") or 0)
        if (inc.get("start") and _d(inc["start"]) > exp) or c.today <= exp + grace * DAY:
            continue
        acct = inc.get("account") or c.pol.get("checking_account")
        if _income_received(c, inc, min(s, exp - 5 * DAY), c.today):
            continue
        label, iid = inc.get("label") or inc.get("id") or "income", inc.get("id") or _hkey(inc.get("label"))
        through = c.data_through.get(acct)
        if through and through >= c.today.isoformat():
            add(f"income-late:{iid}:{mk}", "warn", "Expected income not received",
                f"{label}: expected around {exp.isoformat()} (+{grace} days grace)")
        else:
            add(f"income-late:{iid}:{mk}:unverified", "info", "Expected income can't be verified yet",
                f"{label}: can't verify: data ends {through or 'nowhere'}")


def _alerts(c: _Ctx, m: dict) -> list[dict]:
    out: list[dict] = []

    def add(key, sev, title, detail, kind="state"):
        out.append(_alert(c, key, sev, title, detail, kind))
    pol, today = c.pol, c.today
    ck = m.get("checking")
    if ck and ck.get("below_floor"):
        add("checking-floor", "crit" if ck["cents"] < 0 else "warn", "Checking below its floor",
            f"{_fmt(ck['cents'])} on {ck['date']}; floor {_fmt(ck['floor_cents'])}, short {_fmt(ck['floor_cents'] - ck['cents'])}")
    card = m.get("card")
    umax = _share(pol.get("card_utilization_max"))
    if card and umax is not None and card["utilization"] is not None and card["utilization"] > umax:
        add("card-utilization", "warn", "Card utilization above the policy maximum",
            f"{_pct(card['utilization'])} of the line on the {card['closing_date']} statement (max {_pct(umax)})")
    if pol.get("card_account") and (pol.get("card_autopay") or "none") != "full":
        add("card-autopay", "info", "Card statement not on full autopay",
            f"autopay is {pol.get('card_autopay') or 'none'}; policy step 2 pays the statement in full")
    # events: only rows dated and imported within the last 7 days
    for r in c.guard("recurring", c.recurring, []):
        ch = r.get("change")
        if ch not in ("new", "price"):
            continue
        row = _series_row(c, r)
        if not row or not _recent(c, r.get("last_date"), row[0]):
            continue
        h, last = _hkey(r.get("id") or r.get("merchant")), int(r.get("last_cents") or 0)
        if ch == "new":
            add(f"recurring-new:{h}:{r['last_date']}", "info", "New recurring charge",
                f"{r.get('merchant')}: {_fmt(abs(last))} {r.get('cadence')}, last {r['last_date']}", "event")
        else:
            prev = int(r.get("prev_cents") or 0)
            add(f"recurring-price:{h}:{r['last_date']}", "warn" if last < prev else "info", "Recurring charge changed price",
                f"{r.get('merchant')}: {_fmt(abs(prev))} → {_fmt(abs(last))} on {r['last_date']}", "event")
    lo = (today - 7 * DAY).isoformat()
    for r in c.conn.execute("SELECT fp, date, cents, merchant, category, imported_at FROM v_txn WHERE date>=?"
                            " AND (',' || tags || ',') LIKE '%,splurge,%' ORDER BY date, id", (lo,)):
        if _recent(c, r["date"], r["imported_at"]):
            add(f"splurge:{r['fp'][:12]}", "info", "Splurge-size purchase",
                f"{r['merchant'] or r['category'] or 'purchase'}: {_fmt(-int(r['cents']))} on {r['date']}", "event")
    lim = _cents(pol.get("game_store_7d_max"))
    if lim is not None:
        gl = [x for x in c.lines(today - 6 * DAY, today) if _is_spend(x) and "gamestore" in _tags(x.get("tags"))]
        tot = sum(_spent(x) for x in gl)
        if tot > lim:
            add(f"game-stores-7d:{max(x['date'] for x in gl)}", "warn", "Gaming purchases over the 7-day limit",
                f"{_fmt(tot)} in the last 7 days (limit {_fmt(lim)})", "event")
    # taxes: the next installment within 14 days (in January also the prior year's last one)
    dues = [m.get("taxes") or {}]
    if today.month == 1 and c.tax_cfg(c.year - 1):
        dues.append(c.guard("taxes (prior year)", lambda: _taxes(c, c.year - 1), {}))
    for t in dues:
        nd = t.get("next_due")
        if nd and 0 <= (_d(nd["date"]) - today).days <= 14 and nd["amount_cents"] > 0:
            res = t.get("reserve_cents")
            add(f"tax-deadline:{nd['date']}", "warn" if res is None or res < nd["amount_cents"] else "info",
                "Estimated tax payment due soon",
                f"due {nd['date']}: {_fmt(nd['amount_cents'])}; reserve {_fmt(res) if res is not None else 'not opened'}")
    # invoices
    clients = c.budget.get("clients") or {}
    for ck_, cl in clients.items():
        if str(cl.get("cadence") or "monthly") != "monthly":
            continue
        invs = [r for r in ledger.invoices(c.conn, ck_) if r["status"] != "void"]
        starts = [r["period_start"] for r in invs if r["period_start"]]
        first = min(starts) if starts else _iso(cl.get("start"))
        grace = int(cl.get("send_grace_days") or 0)
        for s, e in _due_periods(int(cl.get("period_anchor_day") or 1), first, today, grace):
            if not any(r["status"] in ("sent", "partial", "paid") and _covers(r, s, e) for r in invs):
                add(f"invoice-unsent:{ck_}:{s.isoformat()}", "warn", "Invoice not sent for a billing period",
                    f"{cl.get('label') or ck_} {s.isoformat()}..{e.isoformat()}: ended {(today - e).days} days ago")
    for r in ledger.invoices(c.conn):
        if r["status"] in ("sent", "partial") and r["sent_on"]:
            due = _d(r["sent_on"]) + int((clients.get(r["client"]) or {}).get("terms_days") or 30) * DAY
            if due < today:
                add(f"invoice-unpaid:{r['id']}", "warn", "Invoice past its payment terms",
                    f"{r['id']}: sent {r['sent_on']}, due {due.isoformat()} ({(today - due).days} days late); "
                    f"open {_fmt(int(r['cents']) - int(r['paid_cents'] or 0))}")
    contrib = m.get("contributions") or {}
    for it in contrib.get("items") or []:
        ccfg = c.contrib_cfg(contrib.get("year")) if contrib.get("year") else {}
        if it["kind"] == "roth-ira" and ccfg.get("roth_via_529_rollover"):
            if it["ytd_cents"] < it["target_cents"]:
                dl = _d(ccfg.get("roth_rollover_deadline") or f"{contrib.get('year')}-12-31")
                add(f"roth-rollover:{contrib.get('year')}", "warn" if (dl - today).days <= 30 else "info",
                    "529→Roth rollover not done yet",
                    f"{it['label']}: {_fmt(it['ytd_cents'])} of {_fmt(it['target_cents'])} rolled over; no cash needed; "
                    f"do it by {dl.isoformat()}")
            continue
        if it["pace"] == "behind":
            near = (_d(it["deadline"]) - today).days <= 30
            add(f"contribution-pace:{it['kind']}:{contrib.get('year')}", "warn" if near else "info",
                "Contribution behind pace",
                f"{it['label']}: {_fmt(it['ytd_cents'])} of {_fmt(it['target_cents'])} by {it['deadline']}")
    f = m.get("five29") or {}
    if today >= dt.date(c.year, 12, 1) and f.get("status") in ("short", "pending"):
        add(f"five29-excess:{c.year}", "warn", "529 withdrawals exceed qualified expenses", f.get("note") or "")
    _income_alerts(c, add)
    for s in m.get("stale") or []:
        inv = (c.acct(s["account"]) or {}).get("investment")
        add(f"stale-data:{s['account']}", "info" if inv else "warn", "Account data is stale",
            f"{s['label']}: data ends {c.data_through.get(s['account'])} ({s['days']} days ago)")
    failed = c.guard("failed files", lambda: list(__import__("ingest").failed_files()), [])
    if failed:
        add("failed-files", "warn", "Files failed to import",
            f"{len(failed)} file(s) in raw/_failed (latest {max(str(x.get('date') or '') for x in failed)})")
    unc = {x["fp"].split("#")[0] for x in c.lines(today - 60 * DAY, today)
           if (x.get("category") or "Uncategorized") == "Uncategorized"}
    if unc:
        add("uncategorized", "info", "Uncategorized transactions", f"{len(unc)} row(s) in the last 60 days")
    n = c.conn.execute("SELECT count(*) FROM v_txn WHERE (',' || tags || ',') LIKE '%,review,%'").fetchone()[0]
    if n:
        add("review", "info", "Transactions tagged for review", f"{n} row(s)")
    um = _count_meta(ledger.get_meta(c.conn, "simplefin_unmapped"))
    if um:
        add("simplefin-unmapped", "info", "SimpleFIN accounts not mapped",
            f"{um} account(s) not in rules.toml; see `finance simplefin accounts`")
    ne = _simplefin_error_count(ledger.get_meta(c.conn, "simplefin_errors"))
    if ne:
        add("simplefin-errors", "warn", "SimpleFIN reported connection errors",
            f"the last pull reported {ne} error(s); open SimpleFIN Bridge to fix the connection")
    failing = _simplefin_failing(c)
    if failing:
        add("simplefin-failing", "warn", "SimpleFIN pulls are failing", failing)
    out.sort(key=lambda a: (SEVERITY.get(a["severity"], 9), a["key"]))
    return out


def _simplefin_error_count(v) -> int:
    """Ledger meta 'simplefin_errors' ({"count": n, "errors": [...]}, written by simplefin.pull)
    -> n (the errors list's length when count is missing; 0 when unreadable)."""
    if not v:
        return 0
    try:
        x = json.loads(v)
    except (TypeError, ValueError):
        return 0
    if isinstance(x, dict):
        n = x.get("count")
        if isinstance(n, (int, float)) and not isinstance(n, bool):
            return max(int(n), 0)
        x = x.get("errors")
    return len(x) if isinstance(x, list) else 0


def _simplefin_mapped(rules: dict) -> bool:
    """Some [accounts.*] has a non-empty `simplefin` id (a string or a list of ids)."""
    for a in M.accounts(rules).values():
        ids = a.get("simplefin") if isinstance(a, dict) else None
        if any(str(i).strip() for i in ([ids] if isinstance(ids, str) else ids or [])):
            return True
    return False


def _simplefin_failing(c: _Ctx) -> str | None:
    """With a SimpleFIN mapping: the detail when the newest successful pull (an `imports` row with
    source 'simplefin'; imports after the model's day are ignored) is more than
    [policy].simplefin_stale_days (default 2) days before the model's day, or there is none."""
    if not _simplefin_mapped(c.rules):
        return None
    v = c.pol.get("simplefin_stale_days")
    stale = 2 if v is None else int(v)
    r = c.conn.execute("SELECT max(imported_at) FROM imports WHERE source='simplefin' AND substr(imported_at, 1, 10) <= ?",
                       (c.today.isoformat(),)).fetchone()
    last = str(r[0])[:10] if r and r[0] else None
    days = (c.today - _d(last)).days if last else None
    if days is not None and days <= stale:
        return None
    when = f"last successful pull {last} ({days} days ago)" if last else "no successful pull recorded"
    return f"{when}; check `journalctl --user -u finance-daily`"


def _count_meta(v) -> int:
    if not v:
        return 0
    try:
        x = json.loads(v)
    except (TypeError, ValueError):
        return 1 if str(v).strip() else 0
    if isinstance(x, (list, dict)):
        return len(x)
    return int(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else int(bool(x))


# ------------------------------------------------------------------ the models
MODEL_KEYS = ("as_of", "policy_note", "data_through", "stale", "accounts", "networth", "checking", "card", "fun_fund",
              "yesterday", "month", "investments", "individual_stocks", "next_dollar", "alerts", "contributions",
              "receivables", "five29", "taxes", "capacity", "recurring", "levers", "todos", "questions", "warnings")


def _stale(c: _Ctx) -> list[dict]:
    sd = int(c.pol.get("stale_days") or 7)
    out = []
    for acct, d in sorted(c.data_through.items()):
        days = (c.today - _d(d)).days
        if days > sd:
            out.append({"account": acct, "label": M.account_label(c.rules, acct), "days": days})
    return out


def _empty_taxes(year: int) -> dict:
    return {"year": year, "assumption": "", "total_cents": None, "federal_cents": None, "se_cents": None,
            "state_local_cents": None, "reserve_cents": None, "reserve_target_cents": 0, "next_due": None,
            "quarters": [], "marginal_rate": None, "lines": {}, "notes": [], "required_cents": None,
            "to_date_total_cents": None, "to_date_lines": {}}


def _empty_capacity() -> dict:
    return {"basis": "", "gross_cents": 0, "tax_reserve_cents": 0, "after_tax_reserve_cents": 0, "spending_cents": 0,
            "investable_cents": 0, "split": [], "note": ""}


def build_model(conn, rules, budget, today) -> dict:
    """The report model (docs/reference.md, "Report model"): read-only, JSON-serializable."""
    c = _Ctx(conn, rules, budget, today)
    g, y = c.guard, c.year
    m: dict = {"as_of": c.today.isoformat(), "policy_note": str(c.budget.get("policy_note") or DEFAULT_NOTE)}
    m["data_through"] = g("data_through", lambda: dict(c.data_through), {})
    m["stale"] = g("stale", lambda: _stale(c), [])
    m["accounts"] = g("accounts", lambda: list(c.accts), [])
    m["networth"] = g("networth", lambda: _networth(c), lambda: {"yours_cents": 0, "commingled_cents": 0,
                                                               "unknown_cents": 0, "delta_1d_cents": None, "series": []})
    m["checking"] = g("checking", lambda: _checking(c), None)
    m["card"] = g("card", lambda: _card(c), None)
    m["fun_fund"] = g("fun_fund", lambda: _fun_fund(c), lambda: {"active": False, "start": None, "monthly_cents": 0,
                                                               "accrued_cents": 0, "spent_cents": 0, "balance_cents": 0})
    m["yesterday"] = g("yesterday", lambda: _yesterday(c),
                       lambda: {"date": (c.today - DAY).isoformat(), "complete": False, "rows": []})
    m["month"] = g("month", lambda: _month(c), lambda: {
        "month": c.today.strftime("%Y-%m"), "days_elapsed": c.today.day, "days_in_month": _last(c.today).day,
        "spent_cents": 0, "budget_cents": 0, "income_cents": 0, "biz_cents": 0, "by_category": []})
    m["investments"] = g("investments", lambda: _investments(c), [])
    m["individual_stocks"] = g("individual_stocks", lambda: _individual_stocks(c), lambda: {
        "value_cents": 0, "share": None, "cap_low": 0.05, "cap_high": 0.10, "over_cap": None})
    m["contributions"] = g("contributions", lambda: _contributions(c), lambda: {"year": y, "items": []})
    m["receivables"] = g("receivables", lambda: _receivables(c), lambda: {"open_cents": 0, "items": []})
    m["five29"] = g("five29", lambda: _five29(c), lambda: {
        "year": y, "withdrawals_cents": 0, "qualified_cents": 0, "pending_cents": 0, "balance_cents": None,
        "owner": "", "status": "pending", "note": "not computed", "credit_candidate_cents": 0})
    m["taxes"] = g("taxes", lambda: _taxes(c), lambda: _empty_taxes(y))
    m["capacity"] = g("capacity", lambda: _capacity(c), _empty_capacity)
    m["recurring"] = g("recurring", lambda: _recurring(c), lambda: {"monthly_total_cents": 0, "items": []})
    m["levers"] = g("levers", lambda: _levers(c, m["taxes"]), [])
    m["todos"] = g("todos", lambda: _todos(c), [])
    m["questions"] = g("questions", lambda: _questions(c), [])
    m["next_dollar"] = g("next_dollar", lambda: _next_dollar(c, m), [])
    m["alerts"] = g("alerts", lambda: _alerts(c, m), [])
    m["warnings"] = list(c.warnings)
    return {k: m[k] for k in MODEL_KEYS}


# ------------------------------------------------------- daily-note metrics
DAY_CASH_KINDS = ("checking", "savings")


def _coverage(conn) -> dict[str, tuple[str, str]]:
    """account -> (first, last) day of its transaction data: last is ledger.data_through, first
    the earliest coverage-window start or visible posting date."""
    first: dict[str, str] = {}
    for q in ("SELECT account, min(start) FROM windows GROUP BY account",
              "SELECT account, min(posted) FROM v_txn GROUP BY account"):
        for acct, d in conn.execute(q):
            if d and (acct not in first or d < first[acct]):
                first[acct] = d
    return {acct: (first.get(acct, last), last) for acct, last in ledger.data_through(conn).items()}


def day_metrics(conn, rules, budget, day) -> dict:
    """Money as of the end of `day`, for the daily note's money_* frontmatter
    (render.update_daily_notes), with build_model's definitions. Read-only.

    Balances are your accounts only (owner "self": commingled and unknown ones are left out), from
    the history behind the net-worth series: the latest anchor on or before `day` plus the rows
    posted after it through `day`. net_worth: every such account; cash: checking + savings; card:
    what the credit accounts owe, positive (a credit balance comes out negative); invested: the
    investment accounts. A figure is None when it has no accounts with balance data, or one of
    them has no anchor on or before `day` yet.

    spent / spent_mtd: the daily embed's month-to-date spending (spend, refunds, fees and interest
    charged, covered categories excluded) for the lines dated `day` / dated the 1st through `day`;
    None when no account's transaction data covers `day`. complete: every account's transaction
    data covers `day` (starts on or before it and runs through it)."""
    c = _Ctx(conn, rules, budget, day)
    d = c.today
    s = d.isoformat()

    def balance(pick, sign: int = 1) -> int | None:
        vals = [c.hist(a["key"]).asof(d) for a in c.accts if a["owner"] == "self" and a["cents"] is not None and pick(a)]
        return sign * sum(vals) if vals and all(v is not None for v in vals) else None

    cov = _coverage(conn)
    spent = mtd = None
    if any(lo <= s <= hi for lo, hi in cov.values()):
        lines = c.lines(_first(d), d)
        mtd = _cash_spent(c, _spend_by_cat(c, lines)[0])
        spent = _cash_spent(c, _spend_by_cat(c, [x for x in lines if x["date"] == s])[0])
    return {"day": s,
            "net_worth_cents": balance(lambda a: True),
            "cash_cents": balance(lambda a: a["kind"] in DAY_CASH_KINDS),
            "card_cents": balance(lambda a: a["kind"] == "credit", -1),
            "invested_cents": balance(lambda a: a["investment"]),
            "spent_cents": spent,
            "spent_mtd_cents": mtd,
            "complete": bool(cov) and all(lo <= s <= hi for lo, hi in cov.values())}


def build_month(conn, rules, budget, month: str) -> dict:
    """The month model (docs/reference.md): spending by category with a 3-month trend, income, gifts, 529
    withdrawals, surplus after the tax set-aside rule, recurring changes, amortized lines."""
    s = _month_start(month)
    e = _last(s)
    c = _Ctx(conn, rules, budget, min(e, max(s, M.today())))
    lines = c.lines(s, e)
    cats, pending = _spend_by_cat(c, lines)
    prev = [_spend_by_cat(c, c.lines(_add_months(s, -k), _last(_add_months(s, -k))))[0] for k in (3, 2, 1)]
    by = _category_rows(c, cats, extra=lambda n: {"trend": [p.get(n, (0, 0))[0] for p in prev]})
    cash = [r for r in by if r["category"] not in c.covered]
    spent, bud, biz = (sum(r[k] or 0 for r in cash) for k in ("spent_cents", "budget_cents", "biz_cents"))
    wcat = (c.budget.get("five29") or {}).get("withdrawal_category") or "529 withdrawal"
    t = (c.budget.get("reserves") or {}).get("tax") or {}
    pct, mfrom = t.get("pct_of") or {}, t.get("monthly_from") or {}
    incomes: dict = {}
    income = gifts = w529 = set_aside = 0
    received: set = set()
    for x in lines:
        cents, kind = int(x["cents"]), x.get("kind")
        if x.get("category") == wcat:
            w529 += cents
        if kind == "gift":
            gifts += cents
        if kind != "income":
            continue
        income += cents
        inc = c.income_of(x)
        label = str((inc or {}).get("label") or x.get("merchant") or x.get("category") or "Income")
        row = incomes.setdefault(label, {"label": label, "cents": 0, "tax_class": x.get("tax_class")})
        row["cents"] += cents
        iid = (inc or {}).get("id")
        if iid is not None and _share(pct.get(iid)) is not None:
            set_aside += _mul(cents, _share(pct[iid]))
        if iid is not None and iid in mfrom and iid not in received:
            received.add(iid)
            set_aside += _cents(mfrom[iid]) or 0
    cap = c.guard("capacity", lambda: _capacity(c, s), _empty_capacity)
    changes = [{"merchant": r.get("merchant"), "change": r.get("change"), "cents": r.get("last_cents"),
                "prev_cents": r.get("prev_cents")}
               for r in c.guard("recurring", lambda: c.recurring(c.today), [])
               if r.get("change") and (r.get("change") == "removed" or s.isoformat() <= str(r.get("last_date")) <= e.isoformat())]
    dtr = dict(c.data_through)
    complete = bool(dtr) and all(v >= e.isoformat() for v in dtr.values())
    notes = [f"data for {k} ends {v}" for k, v in sorted(dtr.items()) if v < e.isoformat()]
    if pending:
        notes.append('business share pending (biz_use "?") for: ' + ", ".join(sorted(pending)))
    unc = sum(1 for x in lines if (x.get("category") or "Uncategorized") == "Uncategorized")
    if unc:
        notes.append(f"{unc} uncategorized line(s)")
    if c.covered & set(cats):
        notes.append("covered categories are shown but not counted in the cash budget: " + ", ".join(sorted(c.covered & set(cats))))
    notes += c.warnings
    return {"month": s.strftime("%Y-%m"), "complete": complete, "data_through": dtr, "by_category": by,
            "income": sorted(incomes.values(), key=lambda r: -r["cents"]), "income_cents": income, "gifts_cents": gifts,
            "withdrawals_529_cents": w529, "spent_cents": spent, "budget_cents": bud, "biz_cents": biz,
            "personal_cents": spent - biz,
            "surplus": {"cents": income - spent - set_aside, "target_cents": cap["investable_cents"],
                        "note": f"income {_fmt(income)} − spending {_fmt(spent)} − tax set-aside {_fmt(set_aside)}"},
            "recurring_changes": changes, "capacity": cap,
            "amortized": [{"name": str(x.get("merchant") or x.get("category") or ""), "cents": int(x["cents"])}
                          for x in lines if x.get("amortized")],
            "notes": notes}


def months_to_render(conn, today, all_months: bool = False) -> list[str]:
    """all_months: every month from the first visible row to today's. Otherwise the current month,
    the previous one while today.day <= 7, and months of rows imported since yesterday."""
    t = _d(today)
    cur = t.strftime("%Y-%m")
    if all_months:
        r = conn.execute("SELECT min(date) FROM v_txn").fetchone()[0]
        d, out = _first(min(_d(r), t) if r else t), []
        while d <= t:
            out.append(d.strftime("%Y-%m"))
            d = _add_months(d, 1)
        return out
    want = {cur}
    if t.day <= 7:
        want.add(_add_months(_first(t), -1).strftime("%Y-%m"))
    for r in conn.execute("SELECT DISTINCT substr(date, 1, 7) FROM v_txn WHERE imported_at >= ?", ((t - DAY).isoformat(),)):
        if r[0] and r[0] <= cur:
            want.add(r[0])
    return sorted(want)


# ------------------------------------------------------------------- invoices
def _inv_bound(i: dict) -> str | None:
    """A payment can only settle an invoice whose period (or invoice/send date) began by then."""
    return i.get("period_start") or i.get("invoiced_on") or i.get("sent_on")


def _inv_order(i: dict):
    sent = bool(i.get("sent_on")) or i["status"] in ("sent", "partial", "paid")
    return (0 if sent else 1, i.get("period_start") or i.get("invoiced_on") or i.get("sent_on") or "9999", i["id"])


def match_invoices(conn, rules, budget) -> dict:
    """Allocate client payments (visible rows > 0 whose rule has `client`; rows changed by an
    [[override]] count when their category is a client rule's category) to that client's
    invoices, oldest first, sent before draft, never void/unknown: full -> paid (paid_on = row
    date, paid_cents, txn_fp), part -> partial. The allocation is replayed from the rows each run,
    so it is idempotent and a later payment can complete a partial invoice. An invoice marked
    paid by hand (its txn_fp is not one of the client's rows) absorbs a payment but is never
    rewritten. The only writer here. Returns {'matched', 'unallocated_cents'}."""
    rules = rules or {}
    by_cat: dict = defaultdict(set)
    for r in rules.get("rule") or []:
        if r.get("client") and r.get("category"):
            by_cat[r["category"]].add(r["client"])
    by_client: dict = defaultdict(list)
    for r in conn.execute("SELECT fp, date, cents, rule_id, category FROM v_txn WHERE cents>0 ORDER BY date, id"):
        rid = r["rule_id"] or ""
        if rid.startswith("override:"):
            cl = by_cat.get(r["category"] or "") or set()
            client = next(iter(cl)) if len(cl) == 1 else None
        else:
            client = (_rule(rules, rid) or {}).get("client") if rid else None
        if client:
            by_client[client].append(r)
    matched = unalloc = 0
    updates = []
    for client, crow in by_client.items():
        fps = {r["fp"] for r in crow}
        invs = [dict(r) for r in ledger.invoices(conn, client)]
        pool = sorted((i for i in invs if i["status"] in OPEN_INVOICE or i["status"] == "paid"), key=_inv_order)
        sticky = {i["id"] for i in pool if i["status"] == "paid" and i["txn_fp"] not in fps}
        bounds = [b for b in (_inv_bound(i) for i in invs if i["status"] != "void") if b]
        first = min(bounds) if bounds else None
        paid, last = {i["id"]: 0 for i in pool}, {}
        for r in crow:
            rem = int(r["cents"])
            for i in pool:
                if rem <= 0:
                    break
                need = int(i["cents"]) - paid[i["id"]]
                if need <= 0 or (_inv_bound(i) and r["date"] < _inv_bound(i)):
                    continue
                take = min(need, rem)
                paid[i["id"]] += take
                rem -= take
                last[i["id"]] = r
            if rem > 0 and first and r["date"] >= first:
                unalloc += rem
        for i in pool:
            if i["id"] in sticky:
                continue
            p, lr, new = paid[i["id"]], last.get(i["id"]), dict(i)
            if p > 0 and p >= int(i["cents"]):
                new.update(status="paid", paid_cents=p, paid_on=lr["date"], txn_fp=lr["fp"])
            elif p > 0:
                new.update(status="partial", paid_cents=p, paid_on=None, txn_fp=lr["fp"])
            elif i["status"] in ("partial", "paid"):
                new.update(status="sent" if i.get("sent_on") else "draft", paid_cents=0, paid_on=None, txn_fp=None)
            else:
                continue
            if any(new[k] != i[k] for k in ("status", "paid_cents", "paid_on", "txn_fp")):
                updates.append(new)
                matched += new["status"] in ("paid", "partial")
    if updates:
        with ledger.tx(conn):
            for u in updates:
                ledger.upsert_invoice(conn, u)
    return {"matched": matched, "unallocated_cents": unalloc}


# --------------------------------------------------------------- verification
def _verify_account(c: _Ctx, key: str) -> str | None:
    """A [verify.balances] key: an account key, or "checking" / an account kind ("savings")."""
    accts = M.accounts(c.rules)
    if key in accts:
        return key
    if key == "checking" and c.pol.get("checking_account") in accts:
        return c.pol["checking_account"]
    return next((k for k, a in accts.items() if a.get("kind") == key), None)


def verify_balances(conn, rules, budget) -> list[str]:
    """[verify.balances]: <account> = {date, amount} (or a list) vs the ledger balance as of that
    date; card_statement = {date, amount, due} vs the statement with that period end."""
    c = _Ctx(conn, rules, budget, M.today())
    out = []
    for key, val in (((budget or {}).get("verify") or {}).get("balances") or {}).items():
        for v in (val if isinstance(val, list) else [val]):
            if not isinstance(v, dict) or not v.get("date"):
                out.append(f"verify {key}: needs date and amount")
                continue
            day, want = M.iso(v["date"]), _cents(v.get("amount"))
            if key == "card_statement":
                st = conn.execute("SELECT * FROM statement WHERE account=? AND (period_end=? OR closing_date=?)",
                                  (c.pol.get("card_account"), day, day)).fetchone()
                if st is None:
                    out.append(f"verify card statement {day}: no statement with that period end")
                    continue
                ok = want is not None and int(st["new_cents"]) == want
                line = f"verify card statement {day}: expected {_fmt(want)}, ledger {_fmt(st['new_cents'])}"
                if v.get("due"):
                    ok = ok and st["due_date"] == M.iso(v["due"])
                    line += f"; due expected {M.iso(v['due'])}, ledger {st['due_date']}"
                out.append(f"{line}: {'ok' if ok else 'MISMATCH'}")
                continue
            acct = _verify_account(c, key)
            if acct is None:
                out.append(f"verify {key}: no such account in rules.toml")
                continue
            have = c.hist(acct).asof(day)
            ok = have is not None and want is not None and have == want
            out.append(f"verify {M.account_label(c.rules, acct)} {day}: expected {_fmt(want)}, ledger {_fmt(have)}:"
                       f" {'ok' if ok else 'MISMATCH'}")
    return out


def transfer_report(conn, rules) -> dict:
    """Internal transfers from the stored pair_fp state: pairs, unpaired rows inside the window
    every involved account's data covers, their net, and rows matching an internal-transfer rule
    (card payments) or credited to a card that are classified as spend (`bad` if any)."""
    rules = rules or {}
    rows = [dict(r) for r in conn.execute("SELECT account, date, posted, cents, kind, tags, pair_fp, desc_raw FROM v_txn")]
    internal = [r for r in rows if r["kind"] == "transfer" and "internal" in _tags(r["tags"])]
    paired = sum(1 for r in internal if r["pair_fp"]) // 2
    accts = sorted({r["account"] for r in internal})
    dtr = ledger.data_through(conn)
    starts: dict = {}
    # complete sources only (rank >= 2): a year-end summary lists charges but never the payments
    for q in ("SELECT account, min(start) FROM windows WHERE rank>=2 GROUP BY account",
              "SELECT account, min(posted) FROM v_txn WHERE rank>=2 GROUP BY account"):
        for a, d in conn.execute(q):
            if d and (a not in starts or d < starts[a]):
                starts[a] = d
    lo = max((starts[a] for a in accts if a in starts), default=None)
    hi = min((dtr[a] for a in accts if a in dtr), default=None)
    inside = [r for r in internal if lo and hi and lo <= r["posted"] <= hi]
    unpaired = [r for r in inside if not r["pair_fp"]]
    pats = [re.compile(r["match"], re.I) for r in rules.get("rule") or []
            if r.get("match") and r.get("kind") == "transfer" and "internal" in (r.get("tags") or [])]
    cards = {k for k, a in M.accounts(rules).items() if a.get("kind") == "credit"}
    wrong = [r for r in rows if r["kind"] == "spend"
             and ((r["account"] in cards and r["cents"] > 0) or any(p.search(r["desc_raw"] or "") for p in pats))]
    lines = [f"transfers: {paired} pair(s); window {lo or '—'}..{hi or '—'}: {len(unpaired)} unpaired internal row(s),"
             f" net {_fmt(sum(r['cents'] for r in inside))}; {len(wrong)} card-payment row(s) classified as spend"]
    lines += [f"  unpaired {M.account_label(rules, r['account'])} {r['date']} {_fmt(r['cents'])}" for r in unpaired[:20]]
    lines += [f"  spend? {M.account_label(rules, r['account'])} {r['date']} {_fmt(r['cents'])}" for r in wrong[:20]]
    return {"text": "\n".join(lines), "bad": bool(wrong)}


def _verify_sources(v: dict) -> set | None:
    """[verify].sources: the import sources counted (a name or a list); None = all."""
    s = v.get("sources")
    if not s:
        return None
    return {str(s)} if isinstance(s, str) else {str(x) for x in s}


def _verify_accepted(v: dict) -> dict:
    """[verify.accepted]: category (or "TOTAL") = {amount = dollars, note = "..."} (or a bare
    number of dollars) -> (cents, note)."""
    out = {}
    for k, x in (v.get("accepted") or {}).items():
        amt, note = (x.get("amount"), str(x.get("note") or "")) if isinstance(x, dict) else (x, "")
        cents = _cents(amt)
        if cents is not None:
            out[str(k)] = (cents, note)
    return out


def verify_categories(conn, rules, budget) -> dict:
    """[verify] start, end, sources (import sources counted, e.g. ["bofa-csv"]; default all),
    exclude (categories), exclude_rules, tolerance (dollars, default 1), total,
    [verify.categories] {category = expected dollars} and [verify.accepted] {category = {amount =
    dollars, note}} (an explained residual): ledger spending by transaction date per category
    (lines of excluded rules, split parts included, left out). A category passes when
    |ledger - expected - accepted| <= tolerance; one with an accepted residual is marked
    "accepted"; `bad` when any category (or TOTAL) fails."""
    v = (budget or {}).get("verify") or {}
    if not v.get("start") or not v.get("end"):
        return {"text": "categories: no [verify] start/end in budget.toml", "bad": False}
    c = _Ctx(conn, rules, budget, M.today())
    s, e = M.iso(v["start"]), M.iso(v["end"])
    excl, xr = set(v.get("exclude") or []), set(v.get("exclude_rules") or [])
    srcs = _verify_sources(v)
    tol = _cents(v.get("tolerance") if v.get("tolerance") is not None else 1) or 0
    expected = {str(k): _cents(x) for k, x in (v.get("categories") or {}).items()}
    accepted = _verify_accepted(v)
    rid = c.rule_ids()
    source = {r[0]: r[1] for r in conn.execute("SELECT fp, source FROM v_txn")} if srcs is not None else {}
    cats: dict = defaultdict(int)
    for x in c.lines(s, e):
        cat, fp = x.get("category") or "Uncategorized", x["fp"].split("#")[0]
        if not _is_spend(x) or cat in excl or (x.get("rule_id") or rid.get(fp)) in xr:
            continue
        if srcs is not None and source.get(fp) not in srcs:
            continue
        cats[cat] += _spent(x)
    rows = []
    for n in sorted(set(cats) | set(expected)):
        led, exp = cats.get(n, 0), expected.get(n)
        rows.append((n, led, exp, None if exp is None else led - exp))
    total = _cents(v["total"]) if v.get("total") is not None else None
    rows.append(("TOTAL", sum(cats.values()), total, None if total is None else sum(cats.values()) - total))
    bad, marks = 0, []
    for n, led, exp, d in rows:
        acc, note = accepted.get(n, (0, ""))
        if d is None:
            marks.append("  (accepted entry ignored: no expected value)" if n in accepted else "")
        elif abs(d - acc) > tol:
            bad += 1
            marks.append("  <-" + (f" (accepted {_fmt(acc)} no longer matches)" if n in accepted else ""))
        else:
            marks.append(f"  accepted {_fmt(acc)}: {note or 'no note'}" if n in accepted else "")
    n_acc = sum(1 for (n, _, _, d), mk in zip(rows, marks) if mk.startswith("  accepted "))
    out = [f"categories {s}..{e} (tolerance {_fmt(tol)}; sources: {', '.join(sorted(srcs)) if srcs else 'all'};"
           f" excluded categories: {', '.join(sorted(excl)) or 'none'}; excluded rules: {', '.join(sorted(xr)) or 'none'})",
           f"  {'category':<30} {'ledger':>12} {'expected':>12} {'diff':>12}"]
    out += [f"  {n:<30} {_fmt(led):>12} {_fmt(exp):>12} {_fmt(d):>12}{mk}" for (n, led, exp, d), mk in zip(rows, marks)]
    out.append(f"categories: {(str(bad) + ' over tolerance') if bad else 'ok'}"
               + (f" ({n_acc} accepted)" if n_acc else ""))
    return {"text": "\n".join(out), "bad": bool(bad)}


# ------------------------------------------------------------------ text reports
def _plus(c) -> str:
    return M.fmt_usd(c, plus=True) if c is not None else "—"


def _t_summary(d: dict) -> list[str]:
    nw, ck, cd, mo, ff = (d.get(k) or {} for k in ("networth", "checking", "card", "month", "fun_fund"))
    out = [f"Finance {d.get('as_of')}: {d.get('policy_note') or DEFAULT_NOTE}",
           f"Net worth (yours) {_fmt(nw.get('yours_cents'))} ({_plus(nw.get('delta_1d_cents'))} 1d); commingled "
           f"{_fmt(nw.get('commingled_cents'))}; unknown owner {_fmt(nw.get('unknown_cents'))}"]
    if ck:
        out.append(f"Checking {_fmt(ck.get('cents'))} (floor {_fmt(ck.get('floor_cents'))}"
                   f"{', below the floor' if ck.get('below_floor') else ''})")
    if cd:
        out.append(f"Card statement {_fmt(cd.get('statement_cents'))} due {cd.get('due_date')}; utilization "
                   f"{_pct(cd.get('utilization'))}; paid since closing {_fmt(cd.get('paid_since_close_cents'))}")
    if mo:
        out.append(f"{mo.get('month')}: spent {_fmt(mo.get('spent_cents'))} of {_fmt(mo.get('budget_cents'))} "
                   f"(day {mo.get('days_elapsed')}/{mo.get('days_in_month')}); income {_fmt(mo.get('income_cents'))}")
    out.append(f"Fun fund {_fmt(ff.get('balance_cents'))}" if ff.get("active") else f"Fun fund starts {ff.get('start') or '—'}")
    nxt = next((s for s in d.get("next_dollar") or [] if s.get("status") in ("todo", "blocked")), None)
    if nxt:
        out.append(f"Next dollar: step {nxt['step']} {nxt['title']} ({nxt['status']}"
                   f"{', ' + _fmt(nxt['amount_cents']) if nxt.get('amount_cents') else ''})")
    al = d.get("alerts") or []
    out.append(f"Alerts: {len(al)}")
    out += [f"  [{a['severity']}] {a['title']}: {a['detail']}" for a in al if a.get("severity") in ("crit", "warn")]
    return out + [f"warning: {w}" for w in d.get("warnings") or []]


def _t_contrib(d: dict) -> list[str]:
    co = d.get("contributions") or {}
    if co.get("out_of_scope"):
        return ["Contributions: this tax year is out of scope"]
    out = [f"Contributions {co.get('year')}"]
    for i in co.get("items") or []:
        out.append(f"  {i['label']:<20} {_fmt(i['ytd_cents']):>12} of {_fmt(i['target_cents']):>12} (limit "
                   f"{_fmt(i['limit_cents'])}) by {i['deadline']}: {i['pace']}{' - ' + i['note'] if i.get('note') else ''}")
    return out


def _t_529(d: dict) -> list[str]:
    f = d.get("five29") or {}
    if f.get("out_of_scope"):
        return ["529: this tax year is out of scope"]
    return [f"529 {f.get('year')}: {f.get('status')}",
            f"  withdrawals {_fmt(f.get('withdrawals_cents'))}; qualified {_fmt(f.get('qualified_cents'))}; pending "
            f"{_fmt(f.get('pending_cents'))}; 529-or-credit {_fmt(f.get('credit_candidate_cents'))}",
            f"  balance {_fmt(f.get('balance_cents'))} (owner: {f.get('owner') or '—'})"] + (
        [f"  {f['note']}"] if f.get("note") else [])


def _t_tax(d: dict) -> list[str]:
    t = d.get("taxes") if "taxes" in d else d
    t = t or {}
    if t.get("out_of_scope"):  # the refusal only: no figures for a year without [tax.<year>]
        return [str(n) for n in t.get("notes") or []] or ["This tax year is out of scope."]
    out = [f"Estimated taxes {t.get('year')}: {t.get('assumption') or '—'}",
           f"  total {_fmt(t.get('total_cents'))} = federal {_fmt(t.get('federal_cents'))} + SE "
           f"{_fmt(t.get('se_cents'))} + state/local {_fmt(t.get('state_local_cents'))}",
           f"  on income received to date: {_fmt(t.get('to_date_total_cents'))}",
           f"  reserve {_fmt(t.get('reserve_cents')) if t.get('reserve_cents') is not None else 'not opened'}; "
           f"still to reserve {_fmt(t.get('reserve_target_cents'))}"]
    if t.get("next_due"):
        out.append(f"  next installment {t['next_due']['date']}: {_fmt(t['next_due']['amount_cents'])}")
    out += [f"  due {q['due']}: {_fmt(q['amount_cents'])} (paid {_fmt(q['paid_cents'])})" for q in t.get("quarters") or []]
    if t.get("marginal_rate") is not None:
        out.append(f"  each $100 of deductible business expense lowers the estimate by about "
                   f"{_fmt(_mul(10000, t['marginal_rate']))}")
    out += [f"  {k:<24} {_fmt(v):>12}" for k, v in (t.get("lines") or {}).items()]
    return out + [f"  note: {n}" for n in t.get("notes") or []]


def _t_networth(d: dict) -> list[str]:
    nw = d.get("networth") or {}
    out = [f"Net worth (yours) {_fmt(nw.get('yours_cents'))} ({_plus(nw.get('delta_1d_cents'))} 1d); commingled "
           f"{_fmt(nw.get('commingled_cents'))}; unknown owner {_fmt(nw.get('unknown_cents'))}"]
    out += [f"  {a['label']:<30} {a['owner']:<10} {_fmt(a['cents']):>14} {a['date'] or '—'} {a['anchor_kind'] or ''}"
            for a in d.get("accounts") or []]
    out += [f"  {day} {_fmt(c)}" for day, c in (nw.get("series") or [])[-7:]]
    return out


def _t_next(d: dict) -> list[str]:
    out = ["Next dollar (the order chosen in budget.toml; tracking, not advice)"]
    for s in d.get("next_dollar") or []:
        amt = f" {_fmt(s['amount_cents'])}" if s.get("amount_cents") is not None else ""
        out.append(f"  {s['step']}. [{s['status']}] {s['title']}{amt}: {s['detail']}")
    return out


def _t_investments(d: dict) -> list[str]:
    out = ["Investments"]
    for a in d.get("investments") or []:
        out.append(f"  {a['label']} ({a['owner']}): {_fmt(a['value_cents'])} on {a['date'] or '—'}; 1d "
                   f"{_plus(a['delta_1d_cents'])}, MTD {_plus(a['delta_mtd_cents'])}, YTD {_plus(a['delta_ytd_cents'])}; "
                   f"net flows YTD {_plus(a['net_flows_ytd_cents'])}")
        out += [f"    {h['symbol']:<8} {_fmt(h['value_cents']):>14} {_pct(h['weight']):>7} {h['description']}"
                for h in a.get("holdings") or []]
    st = d.get("individual_stocks") or {}
    out.append(f"Individual stocks {_fmt(st.get('value_cents'))} = {_pct(st.get('share'))} of self-owned investments "
               f"(cap {_pct(st.get('cap_low'))}–{_pct(st.get('cap_high'))}){'; over the cap' if st.get('over_cap') else ''}")
    return out


def _t_alerts(d: dict) -> list[str]:
    al = d.get("alerts") or []
    return [f"Alerts ({len(al)})"] + [f"  [{a['severity']}] {a['title']} ({a['kind']}, {a['key']}): {a['detail']}" for a in al]


def _t_fun(d: dict) -> list[str]:
    f = d.get("fun_fund") or {}
    if not f.get("active"):
        return [f"Fun fund: not active (starts {f.get('start') or '—'})"]
    return [f"Fun fund since {f['start']}: {_fmt(f['monthly_cents'])}/month",
            f"  accrued {_fmt(f['accrued_cents'])}; spent {_fmt(f['spent_cents'])}; balance {_fmt(f['balance_cents'])}"]


def _t_month(d: dict) -> list[str]:
    if "surplus" not in d:  # the report model: the current month
        mo = d.get("month") or {}
        out = [f"Month {mo.get('month')} (day {mo.get('days_elapsed')}/{mo.get('days_in_month')})",
               f"  {'category':<30} {'spent':>12} {'budget':>12} {'business':>12}"]
        out += [f"  {r['category']:<30} {_fmt(r['spent_cents']):>12} {_fmt(r['budget_cents']):>12} {_fmt(r['biz_cents']):>12}"
                for r in mo.get("by_category") or []]
        out.append(f"  {'cash budget total':<30} {_fmt(mo.get('spent_cents')):>12} {_fmt(mo.get('budget_cents')):>12}"
                   f" {_fmt(mo.get('biz_cents')):>12}")
        return out + [f"Income {_fmt(mo.get('income_cents'))}"]
    out = [f"Month {d.get('month')}{'' if d.get('complete') else ' (incomplete)'}",
           f"  {'category':<30} {'spent':>12} {'budget':>12}  3 prior months"]
    out += [f"  {r['category']:<30} {_fmt(r['spent_cents']):>12} {_fmt(r['budget_cents']):>12}  "
            + " ".join(_fmt(x) for x in r.get("trend") or []) for r in d.get("by_category") or []]
    out.append(f"Spent {_fmt(d.get('spent_cents'))} of {_fmt(d.get('budget_cents'))}; business {_fmt(d.get('biz_cents'))};"
               f" personal {_fmt(d.get('personal_cents'))}")
    inc = ", ".join(f"{i['label']} {_fmt(i['cents'])}" for i in d.get("income") or [])
    out.append(f"Income {_fmt(d.get('income_cents'))}: {inc or 'none'}; gifts {_fmt(d.get('gifts_cents'))}; "
               f"529 withdrawals {_fmt(d.get('withdrawals_529_cents'))}")
    sp = d.get("surplus") or {}
    out.append(f"Surplus {_fmt(sp.get('cents'))} (plan {_fmt(sp.get('target_cents'))}): {sp.get('note') or ''}")
    out += [f"Recurring {r['change']}: {r['merchant']} {_fmt(r['cents'])}"
            + (f" (was {_fmt(r['prev_cents'])})" if r.get("prev_cents") is not None else "") for r in d.get("recurring_changes") or []]
    out += [f"Amortized: {a['name']} {_fmt(a['cents'])}" for a in d.get("amortized") or []]
    return out + [f"note: {n}" for n in d.get("notes") or []]


def _t_ytd(d: dict) -> list[str]:
    t = d.get("taxes") or {}
    ln = t.get("lines") or {}
    inc = ", ".join(f"{k} {_fmt(ln[k])}" for k in ("schedule_c_gross", "fellowship", "w2", "interest", "dividends") if ln.get(k))
    out = [f"Year to date {t.get('year')} (as of {d.get('as_of')})"]
    if t.get("out_of_scope"):
        out += [f"  {n}" for n in t.get("notes") or []]
    else:
        out += [f"  income: {inc or 'none'}",
                f"  business expenses {_fmt(ln.get('biz_expenses'))}; Schedule C net {_fmt(ln.get('schedule_c_net'))}",
                f"  estimated tax {_fmt(t.get('total_cents'))}; still to reserve {_fmt(t.get('reserve_target_cents'))}"]
    out += ["  " + x for x in _t_contrib(d)]
    f = d.get("five29") or {}
    if not f.get("out_of_scope"):
        out.append(f"  529: withdrawals {_fmt(f.get('withdrawals_cents'))}, qualified {_fmt(f.get('qualified_cents'))}"
                   f" ({f.get('status')})")
    out += [f"  {a['label']}: YTD {_plus(a['delta_ytd_cents'])}, net flows {_plus(a['net_flows_ytd_cents'])}"
            for a in d.get("investments") or []]
    return out + [f"  receivables open {_fmt((d.get('receivables') or {}).get('open_cents'))}"]


_TEXT = {"summary": _t_summary, "ytd": _t_ytd, "month": _t_month, "contrib": _t_contrib, "fun": _t_fun, "529": _t_529,
         "tax": _t_tax, "networth": _t_networth, "next": _t_next, "investments": _t_investments, "alerts": _t_alerts}


def report_text(data: dict, section: str) -> str:
    """Plain text for one section of the report model (or of a month model for "month", or of a
    tax_report() dict for "tax")."""
    if section not in _TEXT:
        raise ValueError("unknown report section (expected one of: " + ", ".join(SECTIONS) + ")")
    return "\n".join(str(x) for x in _TEXT[section](data or {})) + "\n"
