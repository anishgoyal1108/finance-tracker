"""Notes, dashboard JSON and desktop notifications (everything under the output folder,
FINANCE_OUTPUT, default <vault>/Finance), plus optional money_* keys in the daily notes' frontmatter.

render_all() writes the daily `## 💰 Money` embed (_Daily/<date>.md), the monthly reviews
(Monthly/<YYYY-MM>.md), the static 💰 Finance dashboard note and _data/finance.json, which
dv/finance.js draws (a Dataview view: copy it to <output>/_view/finance.js, or name another place
with FINANCE_VIEW). Output is deterministic (no run timestamps: the same model gives
the same bytes, and unchanged files are not rewritten), atomic, 644 in 755 directories, and only
replaces files this module generated (`generator: finance`) or empty ones.

update_daily_notes() merges policy.day_metrics() figures (dollars, no text) into the vault's
existing daily notes as money_* frontmatter keys, so Dataview can chart them. Opt-in: it needs
FINANCE_DAILY_PATTERN to know where the daily notes are. It never creates a note and changes no
other key and no body.

Bank text is untrusted: every dynamic string that lands in a note goes through md_safe(), which
neutralizes Templater `<% %>`, inline dataviewjs, wikilinks/embeds, HTML, math, comments and
table-breaking pipes. The JSON carries aggregates only (no transaction descriptions, no yesterday
rows). notify() sends one notify-send per alert with the title only (amounts stripped).

Read-only toward money. Stdlib only.
"""
from __future__ import annotations

import contextlib
import json
import math
import os
import re
import stat
import subprocess
import tempfile
import time
from pathlib import Path

import ledger
import model as M

# ------------------------------------------------------------------ md_safe
_MD_CHARS = "`<>[]#|$%\\*_={}^~"
_MD_TABLE = {ord(c): f"&#{ord(c)};" for c in _MD_CHARS}
_INVISIBLE = re.compile("[\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]")
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_WS = re.compile(r"\s+")


def md_safe(s, limit: int = 80) -> str:
    """Untrusted text -> one inert line of Markdown: whitespace collapsed, truncated to `limit`
    characters (with …), and every character Obsidian, Templater or Dataview could act on
    (`` ` < > [ ] # | $ % \\ * _ = { } ^ ~ ``) replaced with a numeric entity. `::` (a Dataview
    inline field) is broken up the same way. None -> ''."""
    if s is None:
        return ""
    s = _WS.sub(" ", _CONTROL.sub(" ", _INVISIBLE.sub("", str(s)))).strip()
    if limit and len(s) > limit:
        s = s[:max(limit - 1, 0)].rstrip() + "…"
    return s.translate(_MD_TABLE).replace("::", "&#58;&#58;")


# ------------------------------------------------------------------- helpers
OUT_DAILY, OUT_MONTHLY, OUT_DASHBOARD, OUT_JSON = "_Daily", "Monthly", "💰 Finance.md", "_data/finance.json"
CASH_KINDS = ("checking", "savings", "cash")
_CALLOUT = {"crit": "danger", "warn": "warning", "info": "info"}
_SEV_ORDER = {"crit": 0, "warn": 1, "info": 2}
_STEP_ICON = {"done": "✅", "todo": "⬜", "blocked": "⛔", "n/a": "➖"}
_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September",
           "October", "November", "December")
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTH_KEY = re.compile(r"\d{4}-(0[1-9]|1[0-2])")
_LAST4_SUFFIX = re.compile(r"\s*…\d{1,4}$")


def _usd(cents, plus: bool = False) -> str:
    """M.fmt_usd with the dollar sign escaped, so two amounts on one line never open inline math."""
    return M.fmt_usd(cents, plus=plus).replace("$", "\\$")


def _whole(cents) -> str:
    """Whole dollars for compact trend cells: 12345 -> \\$123."""
    if cents is None:
        return "—"
    d = (abs(int(cents)) + 50) // 100
    return f"{'-' if cents < 0 and d else ''}\\${d:,}"


def _pct(x) -> str:
    return "—" if x is None else f"{math.floor(float(x) * 100 + 0.5)}%"


def _int(x) -> str:
    try:
        return str(int(x))
    except (TypeError, ValueError):
        return "—"


def _date(v):
    try:
        return M.to_date(v)
    except (TypeError, ValueError):
        return None


def _short(v, year: int | None = None, weekday: bool = False) -> str:
    """'2026-11-16' -> 'Nov 16' (or 'Nov 16, 2027' outside `year`); unparsable -> md_safe text."""
    d = _date(v)
    if d is None:
        return md_safe(v, 20) or "—"
    s = f"{_MONTHS[d.month - 1][:3]} {d.day}" + ("" if d.year == year else f", {d.year}")
    return f"{_WEEKDAYS[d.weekday()]} {s}" if weekday else s


def _bar(spent, budget, width: int = 80) -> str:
    """A small <progress> bar with the percentage next to it; '' without a budget."""
    if not budget or budget <= 0 or spent is None:
        return ""
    pct = math.floor(spent / budget * 100 + 0.5)
    over = " ⚠" if spent > budget else ""
    return f'<progress value="{max(0, min(pct, 100))}" max="100" style="width:{width}px"></progress> {pct}%{over}'


def _list(v) -> list:
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


def _pick(d, *keys) -> dict | None:
    return {k: d.get(k) for k in keys} if isinstance(d, dict) else None


def _front(kind: str, date: str | None, css: tuple[str, ...], extra: tuple[tuple[str, str], ...] = ()) -> list[str]:
    lines = ["---", f"type: {kind}"] + ([f"date: {date}"] if date else []) + [f"{k}: {v}" for k, v in extra]
    return lines + ["generator: finance", "tags: [finance]", f"cssclasses: [{', '.join(css)}]", "---"]


def _short_labels(model: dict) -> dict[str, str]:
    """account key -> label without the ' …1234' suffix (kept when that would make labels collide)."""
    full = {a.get("key"): str(a.get("label") or a.get("key")) for a in _list(model.get("accounts")) if a.get("key")}
    short = {k: _LAST4_SUFFIX.sub("", v) or v for k, v in full.items()}
    return short if len(set(short.values())) == len(short) else full


def _out_rel() -> str:
    """The output folder as a vault-relative path (what a wikilink or dv.io.load needs); its bare
    name when FINANCE_OUTPUT points outside the vault, where Obsidian cannot follow anyway."""
    p = M.paths()
    try:
        rel = p.out.relative_to(p.vault).as_posix()
    except ValueError:
        rel = "."
    return p.out.name if rel == "." else rel


def _dashboard_link() -> str:
    """Wikilink target of the dashboard note: <output>/💰 Finance, or the bare note name when the
    folder's name has characters a wikilink cannot carry."""
    rel, name = _out_rel(), OUT_DASHBOARD.removesuffix(".md")
    return name if set(rel) & set("[]|#^") else f"{rel}/{name}"


# --------------------------------------------------------------------- daily
def _metrics(model: dict, year: int) -> str:
    parts = []
    nw = model.get("networth") or {}
    if nw.get("yours_cents") is not None:
        s = f"**Net worth** {_usd(nw['yours_cents'])}"
        if nw.get("delta_1d_cents") is not None:
            s += f" ({_usd(nw['delta_1d_cents'], plus=True)} 1d)"
        parts.append(s)
    ck = model.get("checking") or {}
    if ck:
        s = f"**Checking** {_usd(ck.get('cents'))}"
        if ck.get("floor_cents") is not None:
            s += f" (floor {_usd(ck['floor_cents'])} {'⚠ below' if ck.get('below_floor') else '✓'})"
        parts.append(s)
    cd = model.get("card") or {}
    if cd:
        bits = [f"{_usd(cd.get('statement_cents'))} statement"]
        if cd.get("utilization") is not None:
            bits.append(f"{_pct(cd['utilization'])} used")
        if cd.get("due_date"):
            bits.append(f"due {_short(cd['due_date'], year)}")
        if cd.get("paid_in_full") is True:
            bits.append("paid ✓")
        elif cd.get("paid_since_close_cents"):
            bits.append(f"{_usd(cd['paid_since_close_cents'])} paid since close")
        parts.append("**Card** " + ", ".join(bits))
    ff = model.get("fun_fund") or {}
    if ff.get("active"):
        parts.append(f"**Fun fund** {_usd(ff.get('balance_cents'))}")
    elif ff.get("start"):
        parts.append(f"**Fun fund** starts {_short(ff['start'], year)}")
    return " · ".join(parts)


def _through(model: dict, year: int) -> str:
    names = _short_labels(model)
    groups: dict[str, list[str]] = {}
    for acct, d in (model.get("data_through") or {}).items():
        dd = _date(d)
        groups.setdefault(dd.isoformat() if dd else "", []).append(md_safe(names.get(acct) or acct, 40))
    parts = [f"{_short(d, year) if d else '?'}: {', '.join(sorted(v))}" for d, v in sorted(groups.items(), reverse=True)]
    parts += [f"⚠ {md_safe(s.get('label') or s.get('account'), 40)} {_int(s.get('days'))} d stale" for s in _list(model.get("stale"))]
    head = f"*Data through {' · '.join(parts)}*" if parts else "*No data yet*"
    return f"{head} · [[{_dashboard_link()}|💰 Dashboard]]"


def _callout(a: dict) -> list[str]:
    kind = _CALLOUT.get(a.get("severity"), "info")
    lines = [f"> [!{kind}]{'-' if kind == 'info' else ''} {md_safe(a.get('title'), 120) or 'Alert'}"]
    if a.get("detail"):
        lines.append(f"> {md_safe(a.get('detail'), 240)}")
    return lines


def _yesterday(y: dict, year: int) -> list[str]:
    out = ["### Yesterday" + (f" · {_short(y['date'], year, weekday=True)}" if y.get("date") else "")]
    rows = _list(y.get("rows"))
    if rows:
        out += ["| Account | Merchant | Category | Amount |", "| --- | --- | --- | ---: |"]
        for r in rows:
            merchant = md_safe(r.get("merchant"), 40) or (f"*{md_safe(r.get('desc'), 40)}*" if md_safe(r.get("desc")) else "—")
            out.append(f"| {md_safe(r.get('label') or r.get('account'), 40) or '—'} | {merchant} | "
                       f"{md_safe(r.get('category'), 40) or 'Uncategorized'} | {_usd(r.get('cents'), plus=True)} |")
    else:
        out.append("*No transactions.*")
    if y.get("complete") is False:
        out += ["", "*Partial: not every account has data for this day yet.*"]  # blank line: text right after a table joins it
    return out


def _mtd(m: dict) -> list[str]:
    days, dim = m.get("days_elapsed"), m.get("days_in_month")
    out = ["### Month to date" + (f" · day {_int(days)} of {_int(dim)}" if days and dim else "")]
    cats = [c for c in _list(m.get("by_category")) if c.get("spent_cents") or c.get("budget_cents")]
    if cats:
        out += ["| Category | Spent | Budget | Used |", "| --- | ---: | ---: | --- |"]
        for c in cats:
            out.append(f"| {md_safe(c.get('category'), 40) or '—'} | {_usd(c.get('spent_cents'))} | "
                       f"{_usd(c.get('budget_cents'))} | {_bar(c.get('spent_cents'), c.get('budget_cents'))} |")
        out.append(f"| **Total** | **{_usd(m.get('spent_cents'))}** | **{_usd(m.get('budget_cents'))}** | "
                   f"{_bar(m.get('spent_cents'), m.get('budget_cents'))} |")
    else:
        out.append("*Nothing spent yet.*")
    extra = []
    if m.get("income_cents") is not None:
        extra.append(f"Income {_usd(m['income_cents'])}")
    if m.get("biz_cents"):
        extra.append(f"business {_usd(m['biz_cents'])}")
    if days and dim:
        extra.append(f"{_pct(days / dim)} of the month gone")
    return out + (["", " · ".join(extra)] if extra else [])


def _owner_note(owner) -> str:
    return {"commingled": " · *commingled*", "unknown": " · *owner unknown*"}.get(owner, "")


def _investments(inv: list[dict], stocks: dict) -> list[str]:
    if not inv:
        return []
    out = ["### Investments", "| Account | Value | 1d | MTD | YTD |", "| --- | ---: | ---: | ---: | ---: |"]
    for i in inv:
        out.append(f"| {md_safe(i.get('label') or i.get('account'), 40) or '—'}{_owner_note(i.get('owner'))} | "
                   f"{_usd(i.get('value_cents'))} | {_usd(i.get('delta_1d_cents'), True)} | "
                   f"{_usd(i.get('delta_mtd_cents'), True)} | {_usd(i.get('delta_ytd_cents'), True)} |")
    if len(inv) > 1:
        out.append(f"| **Total** | **{_usd(sum(int(i.get('value_cents') or 0) for i in inv))}** | | | |")
    if stocks and stocks.get("share") is not None:
        cap = f" (cap {_pct(stocks.get('cap_low'))}–{_pct(stocks.get('cap_high'))})" if stocks.get("cap_high") is not None else ""
        over = " ⚠ over the cap" if stocks.get("over_cap") else ""
        out += ["", f"Individual stocks {_usd(stocks.get('value_cents'))} · {_pct(stocks['share'])} of investments{cap}{over}"]
    return out


def _next_dollar(items: list[dict], note) -> list[str]:
    out = ["### Next dollar"]
    for n, it in enumerate(items, 1):
        s = f"{n}. {_STEP_ICON.get(it.get('status'), '⬜')} **{md_safe(it.get('title'), 100) or md_safe(it.get('id'), 40) or 'Step'}**"
        if it.get("amount_cents") is not None:
            s += f" · {_usd(it['amount_cents'])}"
        if it.get("detail"):
            s += f" · {md_safe(it['detail'], 160)}"
        out.append(s)
    if not items:
        out.append("*Nothing queued.*")
    return out + (["", f"*{md_safe(note, 200)}*"] if md_safe(note) else [])


def daily_text(model: dict) -> str:
    """The note embedded under `## 💰 Money` in the daily note (headings start at ###)."""
    as_of = M.iso(model["as_of"])
    year = int(as_of[:4])
    out = _front("finance-daily", as_of, ("finance",))
    metrics = _metrics(model, year)
    out += ([metrics] if metrics else []) + [_through(model, year)]
    alerts = sorted(_list(model.get("alerts")), key=lambda a: _SEV_ORDER.get(a.get("severity"), 3))
    for a in alerts:
        out += [""] + _callout(a)
    out += [""] + _yesterday(model.get("yesterday") or {}, year)
    out += [""] + _mtd(model.get("month") or {})
    inv = _investments(_list(model.get("investments")), model.get("individual_stocks") or {})
    out += ([""] + inv) if inv else []
    out += [""] + _next_dollar(_list(model.get("next_dollar")), model.get("policy_note"))
    return "\n".join(out) + "\n"


# ------------------------------------------------------------------- monthly
def _table(head: list[str], align: list[str], rows: list[list[str]]) -> list[str]:
    return ["| " + " | ".join(head) + " |", "| " + " | ".join(align) + " |"] + ["| " + " | ".join(r) + " |" for r in rows]


def monthly_text(m: dict) -> str:
    mk = str(m.get("month") or "")
    if not _MONTH_KEY.fullmatch(mk):
        raise ValueError("month model without a YYYY-MM key")
    year, mon = int(mk[:4]), int(mk[5:])
    out = _front("finance-month", f"{mk}-01", ("wide-page", "finance"), (("month", f'"{mk}"'),))
    status = "complete"
    if not m.get("complete"):
        dates = sorted({d.isoformat() for d in map(_date, (m.get("data_through") or {}).values()) if d})
        status = "in progress" + (f", data through {_short(dates[0], year)}" if dates else "")  # the day every account covers
    out.append(f"*{_MONTHS[mon - 1]} {year} · {status}* · [[{_dashboard_link()}|💰 Dashboard]]")

    out += ["", "## Categories"]
    cats = _list(m.get("by_category"))
    if cats:
        rows = []
        for c in cats:
            spent, trend = c.get("spent_cents"), [int(x) for x in (c.get("trend") or []) if isinstance(x, (int, float))]
            avg = sum(trend) / len(trend) if trend else None
            rows.append([md_safe(c.get("category"), 40) or "—", _usd(spent), _usd(c.get("budget_cents")),
                         _bar(spent, c.get("budget_cents")), _usd(c.get("biz_cents")) if c.get("biz_cents") else "—",
                         " → ".join(_whole(x) for x in trend) or "—",
                         _usd(round(spent - avg), plus=True) if avg is not None and spent is not None else "—"])
        rows.append(["**Total**", f"**{_usd(m.get('spent_cents'))}**", f"**{_usd(m.get('budget_cents'))}**",
                     _bar(m.get("spent_cents"), m.get("budget_cents")), _usd(m.get("biz_cents")), "", ""])
        out += _table(["Category", "Spent", "Budget", "Used", "Business", "3-month trend", "vs 3-mo avg"],
                      ["---", "---:", "---:", "---", "---:", "---", "---:"], rows)
    else:
        out.append("*No spending.*")

    out += ["", "## Income vs spend"]
    rows = [[md_safe(i.get("label"), 40) + (f" ({md_safe(i.get('tax_class'), 20)})" if i.get("tax_class") else ""),
             _usd(i.get("cents"))] for i in _list(m.get("income"))]
    rows += [["**Income**", f"**{_usd(m.get('income_cents'))}**"], ["Gifts", _usd(m.get("gifts_cents"))],
             ["529 withdrawals", _usd(m.get("withdrawals_529_cents"))], ["**Spent**", f"**{_usd(m.get('spent_cents'))}**"]]
    if m.get("income_cents") is not None and m.get("spent_cents") is not None:
        rows.append(["**Income − spent**", f"**{_usd(m['income_cents'] - m['spent_cents'], plus=True)}**"])
    out += _table(["", "Amount"], ["---", "---:"], rows)

    out += ["", "## Surplus vs target"]
    sp = m.get("surplus") or {}
    line = f"**{_usd(sp.get('cents'))}** surplus"
    if sp.get("target_cents"):
        line += f" vs the **{_usd(sp['target_cents'])}** target · {_bar(sp.get('cents'), sp['target_cents'], 120)}"
    out.append(line)
    if md_safe(sp.get("note")):
        out.append(f"*{md_safe(sp.get('note'), 200)}*")

    out += ["", "## Recurring changes"]
    rc = _list(m.get("recurring_changes"))
    out += _table(["Merchant", "Change", "Now", "Before"], ["---", "---", "---:", "---:"],
                  [[md_safe(r.get("merchant"), 40) or "—", md_safe(r.get("change"), 20) or "—", _usd(r.get("cents")),
                    _usd(r.get("prev_cents"))] for r in rc]) if rc else ["*No changes.*"]

    out += ["", "## Capacity"]
    cap = m.get("capacity") or {}
    if cap:
        if md_safe(cap.get("basis")):
            out += [f"*Basis: {md_safe(cap.get('basis'), 120)}*", ""]  # a table needs a blank line after a paragraph
        rows = [["Gross", _usd(cap.get("gross_cents"))], ["Tax reserve", _usd(cap.get("tax_reserve_cents"))],
                ["After the tax reserve", _usd(cap.get("after_tax_reserve_cents"))], ["Spending", _usd(cap.get("spending_cents"))],
                ["**Investable**", f"**{_usd(cap.get('investable_cents'))}**"]]
        rows += [[f"↳ {md_safe(s.get('bucket'), 40)}", _usd(s.get("cents"))] for s in _list(cap.get("split"))]
        out += _table(["", "Monthly"], ["---", "---:"], rows)
        if md_safe(cap.get("note")):
            out += ["", f"*{md_safe(cap.get('note'), 200)}*"]
    else:
        out.append("*No capacity estimate.*")

    out += ["", "## Business vs personal"]
    biz, pers = m.get("biz_cents"), m.get("personal_cents")
    total = (biz or 0) + (pers or 0)
    out.append(f"Business {_usd(biz)} · personal {_usd(pers)}" + (f" · {_pct(biz / total)} business" if biz and total > 0 else ""))

    out += ["", "## Amortized"]
    am = _list(m.get("amortized"))
    out += _table(["Item", "This month"], ["---", "---:"], [[md_safe(a.get("name"), 60) or "—", _usd(a.get("cents"))] for a in am]) \
        if am else ["*None.*"]

    out += ["", "## Notes"]
    notes = [md_safe(n, 240) for n in (m.get("notes") or []) if md_safe(n)]
    out += [f"- {n}" for n in notes] or ["*None.*"]
    return "\n".join(out) + "\n"


# ----------------------------------------------------------------- dashboard
def view_path() -> str:
    """Where Dataview finds dv/finance.js, as a vault-relative path without `.js`: FINANCE_VIEW,
    default <output>/_view/finance."""
    return (os.environ.get("FINANCE_VIEW") or "").strip().removesuffix(".js") or f"{_out_rel()}/_view/finance"


def dashboard_text() -> str:
    """Static: the data comes from _data/finance.json through the dv/finance.js view. Both paths
    follow FINANCE_OUTPUT."""
    call = f"await dv.view({json.dumps(view_path(), ensure_ascii=False)}, " \
           f"{{ dataPath: {json.dumps(f'{_out_rel()}/{OUT_JSON}', ensure_ascii=False)} }});"
    return "\n".join(_front("finance-dashboard", None, ("wide-page", "home")) + [
        "```dataviewjs", call, "```",
        "*Read-only tracking from the private ledger, refreshed by `finance render`; the step order is "
        "budget.toml's policy, not advice.*",
    ]) + "\n"


# ---------------------------------------------------------------------- json
def json_payload(model: dict, months: list[dict]) -> dict:
    """Aggregates for the dashboard: never transaction descriptions or yesterday rows."""
    m = model or {}
    accounts = [_pick(a, "key", "label", "kind", "owner", "investment", "cents", "date") for a in _list(m.get("accounts"))]
    inv = [dict(_pick(i, "label", "owner", "value_cents", "date", "delta_1d_cents", "delta_mtd_cents", "delta_ytd_cents",
                      "net_flows_ytd_cents"), holdings=[_pick(h, "symbol", "weight", "value_cents") for h in _list(i.get("holdings"))])
           for i in _list(m.get("investments"))]
    nw = m.get("networth") or {}
    card, mon, rcv, rec = m.get("card") or {}, m.get("month") or {}, m.get("receivables") or {}, m.get("recurring") or {}
    co, tx, cap = m.get("contributions") or {}, m.get("taxes"), m.get("capacity")
    deltas = [int(i["delta_1d_cents"]) for i in inv if i.get("delta_1d_cents") is not None]
    rcv_items = [_pick(r, "id", "client", "period", "cents", "status", "invoiced_on", "sent_on", "days_outstanding")
                 for r in _list(rcv.get("items"))]
    return {
        "generator": "finance",
        "as_of": m.get("as_of"),
        "policy_note": m.get("policy_note"),
        "data_through": dict(m.get("data_through") or {}),
        "stale": [_pick(s, "account", "label", "days") for s in _list(m.get("stale"))],
        "kpi": {
            "networth_yours_cents": nw.get("yours_cents"),
            "networth_delta_1d_cents": nw.get("delta_1d_cents"),
            "networth_commingled_cents": nw.get("commingled_cents"),
            "cash_cents": sum(int(a.get("cents") or 0) for a in accounts if a.get("kind") in CASH_KINDS and a.get("owner") == "self"),
            "card_statement_cents": card.get("statement_cents"),
            "card_utilization": card.get("utilization"),
            "investments_cents": sum(int(i.get("value_cents") or 0) for i in inv),
            "investments_delta_1d_cents": sum(deltas) if deltas else None,
            "investments_commingled_cents": sum(int(i.get("value_cents") or 0) for i in inv if i.get("owner") == "commingled"),
            "receivables_open_cents": rcv.get("open_cents"),
            "receivables_open_count": sum(1 for r in rcv_items if r.get("status") not in ("paid", "void")),
        },
        "networth": {**_pick(nw, "yours_cents", "commingled_cents", "unknown_cents", "delta_1d_cents"),
                     "series": [list(p)[:2] for p in nw.get("series") or [] if isinstance(p, (list, tuple))]},
        "accounts": accounts,
        "checking": _pick(m.get("checking"), "account", "label", "cents", "date", "floor_cents", "below_floor"),
        "card": _pick(m.get("card"), "account", "label", "statement_cents", "closing_date", "due_date", "credit_line_cents",
                      "utilization", "autopay", "paid_since_close_cents", "paid_in_full"),
        "fun_fund": _pick(m.get("fun_fund"), "active", "start", "monthly_cents", "accrued_cents", "spent_cents", "balance_cents"),
        "month": {**_pick(mon, "month", "days_elapsed", "days_in_month", "spent_cents", "budget_cents", "income_cents", "biz_cents"),
                  "by_category": [_pick(c, "category", "spent_cents", "budget_cents", "biz_cents") for c in _list(mon.get("by_category"))]},
        "investments": inv,
        "individual_stocks": _pick(m.get("individual_stocks"), "value_cents", "share", "cap_low", "cap_high", "over_cap"),
        "next_dollar": [_pick(s, "step", "id", "title", "status", "amount_cents", "detail") for s in _list(m.get("next_dollar"))],
        "contributions": {"year": co.get("year"), "items": [
            _pick(c, "kind", "label", "ytd_cents", "target_cents", "limit_cents", "deadline", "pace", "note") for c in _list(co.get("items"))]},
        "receivables": {"open_cents": rcv.get("open_cents"), "items": rcv_items},
        "five29": _pick(m.get("five29"), "year", "withdrawals_cents", "qualified_cents", "pending_cents", "balance_cents", "owner",
                        "status", "note"),
        "taxes": None if not isinstance(tx, dict) else {
            **_pick(tx, "year", "assumption", "total_cents", "federal_cents", "se_cents", "state_local_cents", "reserve_cents",
                    "reserve_target_cents", "marginal_rate"),
            "next_due": _pick(tx.get("next_due"), "date", "amount_cents"),
            "quarters": [_pick(q, "due", "amount_cents", "paid_cents") for q in _list(tx.get("quarters"))],
            "notes": [str(n) for n in tx.get("notes") or [] if n] if isinstance(tx.get("notes"), list) else []},
        "capacity": None if not isinstance(cap, dict) else {
            **_pick(cap, "basis", "gross_cents", "tax_reserve_cents", "after_tax_reserve_cents", "spending_cents", "investable_cents", "note"),
            "split": [_pick(s, "bucket", "cents") for s in _list(cap.get("split"))]},
        "recurring": {"monthly_total_cents": rec.get("monthly_total_cents"), "items": [
            _pick(r, "merchant", "cadence", "last_cents", "last_date", "status", "change", "prev_cents") for r in _list(rec.get("items"))]},
        "levers": [_pick(x, "id", "title", "status", "est_savings_cents", "detail") for x in _list(m.get("levers"))],
        "todos": [_pick(x, "id", "title", "status", "due") for x in _list(m.get("todos"))],
        "questions": [_pick(x, "id", "text", "status") for x in _list(m.get("questions"))],
        "alerts": [_pick(a, "key", "severity", "title", "detail") for a in _list(m.get("alerts"))],
        "months": sorted((_pick(x, "month", "spent_cents", "income_cents", "budget_cents") for x in _list(months)),
                         key=lambda x: str(x.get("month") or "")),
    }


# -------------------------------------------------------------------- writing
_GEN_LINE = re.compile(r"""generator:\s*(["']?)finance\1\s*(#.*)?""")


def _ours(rel: str, data: bytes) -> bool:
    """May this existing file be replaced? Empty/whitespace-only, or generated by us: frontmatter
    `generator: finance` for notes, a top-level "generator": "finance" for the JSON."""
    text = data.decode("utf-8", "replace").lstrip("\ufeff")
    if not text.strip():
        return True
    if rel.endswith(".json"):
        try:
            obj = json.loads(text)
            return isinstance(obj, dict) and obj.get("generator") == "finance"
        except ValueError:
            return '"generator": "finance"' in text
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return False
    for ln in lines[1:200]:
        if ln.strip() in ("---", "..."):
            return False
        if _GEN_LINE.fullmatch(ln.strip()):
            return True
    return False


def _chmod(path: Path, mode: int) -> None:
    with contextlib.suppress(OSError):
        if stat.S_IMODE(path.stat().st_mode) != mode:
            os.chmod(path, mode)


def _ensure_dir(d: Path) -> None:
    """mkdir (the process umask is 077) and then chmod 755 explicitly."""
    try:
        d.mkdir()
    except FileExistsError:
        pass
    _chmod(d, 0o755)


def _atomic_write(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".finance-", suffix=".tmp")  # hidden: Obsidian ignores it
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    with contextlib.suppress(OSError):
        dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)


def _put(out: Path, rel: str, data: bytes, dry: bool) -> str:
    """-> 'written' | 'unchanged' | 'skipped'."""
    path = out / rel
    try:
        old = path.read_bytes()
    except FileNotFoundError:
        old = None
    except OSError:  # a directory or unreadable: not ours
        return "skipped"
    if old == data:
        if not dry:
            _chmod(path, 0o644)
        return "unchanged"
    if old is not None and not _ours(rel, old):
        return "skipped"
    if not dry:
        M.shared_dir(out)  # FINANCE_OUTPUT may be nested: missing parents too, all 755
        if path.parent != out:
            _ensure_dir(path.parent)
        _atomic_write(path, data)
    return "written"


def render_all(model: dict, months: list[dict], dry: bool = False, *, dashboard: bool = True) -> dict:
    """Write the daily embed, the monthly reviews, the dashboard note and its JSON under
    M.paths().out. Returns {'written': [rel], 'unchanged': n, 'skipped': [rel]} (dry: what would
    be written; nothing touches the disk). dashboard=False (a past day) leaves the dashboard
    note and its JSON alone, so they keep showing the current day."""
    out = M.paths().out
    months = [x for x in (months or []) if isinstance(x, dict)]
    files = [(f"{OUT_DAILY}/{M.iso(model['as_of'])}.md", daily_text(model))]
    for mm in months:
        if _MONTH_KEY.fullmatch(str(mm.get("month") or "")):
            files.append((f"{OUT_MONTHLY}/{mm['month']}.md", monthly_text(mm)))
        else:
            M.log("render: skipped a month model without a YYYY-MM key")
    if dashboard:
        files.append((OUT_DASHBOARD, dashboard_text()))
        files.append((OUT_JSON, json.dumps(json_payload(model, months), indent=1, sort_keys=True, ensure_ascii=False, default=str) + "\n"))
    res = {"written": [], "unchanged": 0, "skipped": []}
    for rel, text in files:
        status = _put(out, rel, text.encode("utf-8"), dry)
        if status == "unchanged":
            res["unchanged"] += 1
        else:
            res[status].append(rel)
    return res


# --------------------------------------------------------------- daily notes
# money_* frontmatter keys in the vault's own daily notes (policy.day_metrics), written through
# the bundled frontmatter.py. Opt-in: nothing happens until FINANCE_DAILY_PATTERN says where the
# daily notes are.
DAILY_KEYS = (("money_net_worth", "net_worth_cents"), ("money_cash", "cash_cents"), ("money_card", "card_cents"),
              ("money_invested", "invested_cents"), ("money_spent", "spent_cents"),
              ("money_spent_mtd", "spent_mtd_cents"))
DAILY_LOCK_STALE = 1800   # seconds: an older pid file is ignored
DAILY_LOCK_WAIT = 60      # seconds to wait for a live holder before skipping this run
DAILY_LOCK_POLL = 2       # seconds between checks


def daily_pattern() -> str | None:
    """FINANCE_DAILY_PATTERN: where the daily notes are, as a strftime pattern relative to the
    vault (`Daily/%Y-%m-%d.md`, `Journal/%Y/%B/%Y-%m-%d.md`). None when it is not set: the money
    keys are opt-in."""
    return (os.environ.get("FINANCE_DAILY_PATTERN") or "").strip() or None


def daily_note_path(day) -> Path | None:
    """The daily note of `day` under M.paths().vault (resolved on every call), or None without
    FINANCE_DAILY_PATTERN. A pattern that is absolute or climbs out of the vault raises ValueError."""
    pattern = daily_pattern()
    if pattern is None:
        return None
    rel = Path(M.to_date(day).strftime(pattern))
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError("FINANCE_DAILY_PATTERN must stay inside the vault")
    return M.paths().vault / rel


def daily_lock() -> Path | None:
    """FINANCE_DAILY_LOCK: the pid file of another program that rewrites the same daily notes
    (a metrics sync, say). While a live process holds it, the money keys wait. None when unset."""
    v = (os.environ.get("FINANCE_DAILY_LOCK") or "").strip()
    return Path(v) if v else None


def _daily_lock_held() -> bool:
    """A live process holds the FINANCE_DAILY_LOCK pid file and it is not stale yet."""
    lock = daily_lock()
    if lock is None:
        return False
    try:
        if time.time() - lock.stat().st_mtime >= DAILY_LOCK_STALE:
            return False
        text = lock.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return False
    if not text:
        return True  # just created: the holder writes its pid right after
    try:
        pid = int(text)
    except ValueError:
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True  # alive, under another user
    except OSError:
        return False
    return True


def _wait_daily_lock() -> bool:
    """True once the lock is free; False if a live holder kept it for DAILY_LOCK_WAIT seconds."""
    deadline = time.monotonic() + DAILY_LOCK_WAIT
    while _daily_lock_held():
        if time.monotonic() >= deadline:
            return False
        time.sleep(DAILY_LOCK_POLL)
    return True


def _daily_updates(m: dict) -> dict:
    """day_metrics cents -> {money_*: dollars rounded to 2 decimals}; unknown (None) values left out."""
    out = {}
    for key, field in DAILY_KEYS:
        v = m.get(field)
        if isinstance(v, int) and not isinstance(v, bool):
            out[key] = round(v / 100, 2)
    return out


def update_daily_notes(metrics: list[dict], dry: bool = False) -> dict:
    """Merge policy.day_metrics() results into the existing daily notes' frontmatter as money_*
    keys (DAILY_KEYS), in dollars. Does nothing without FINANCE_DAILY_PATTERN. Only those keys
    change: every other line of the frontmatter and the body keep their bytes; a note whose keys
    already match is not rewritten. Never creates a note (missing ones are listed), never raises:
    a note that is unreadable, has frontmatter frontmatter.py cannot edit, or is still empty / raw
    Templater is logged and skipped. With FINANCE_DAILY_LOCK, waits up to DAILY_LOCK_WAIT seconds
    while that pid file has a live holder, then skips the run. dry: what would change, and no lock
    wait. Returns {'updated': [day], 'unchanged': n, 'missing': [day]}."""
    import frontmatter
    res: dict = {"updated": [], "unchanged": 0, "missing": []}
    if daily_pattern() is None:
        return res
    todo = []
    for m in [x for x in metrics or () if isinstance(x, dict)]:
        try:
            day = M.iso(m.get("day"))
        except (TypeError, ValueError):
            M.log("daily notes: a metrics entry without a valid day; skipped")
            continue
        try:
            path = daily_note_path(day)
            exists = path.is_file()
        except (ValueError, OSError):
            M.log("daily notes: FINANCE_DAILY_PATTERN does not give a path inside the vault; nothing written")
            return res
        if exists:
            todo.append((day, path, _daily_updates(m)))
        else:
            res["missing"].append(day)
    if not todo:
        return res
    if not dry and not _wait_daily_lock():
        M.log(f"daily notes: FINANCE_DAILY_LOCK was held for {DAILY_LOCK_WAIT}s; money keys not written this run")
        return res
    for day, path, updates in todo:
        try:
            text = path.read_text(encoding="utf-8")
            head = text.lstrip("\ufeff")
            if not head.strip() or head.startswith("<%"):
                M.log(f"daily notes: {day} is not filled from the template yet; skipped")
                continue
            changed = frontmatter.upsert_frontmatter(path, updates, dry_run=dry)
        except frontmatter.FrontmatterError:
            M.log(f"daily notes: {day} has frontmatter that does not parse; skipped")
            continue
        except Exception as e:  # noqa: BLE001 - one bad note never stops the others
            M.log_exc(f"daily notes: {day}", e)
            continue
        if changed:
            res["updated"].append(day)
        else:
            res["unchanged"] += 1
    return res


# -------------------------------------------------------------------- notify
SESSION_CHECK = ["systemctl", "--user", "is-active", "-q", "graphical-session.target"]
NOTIFY_CMD = ["timeout", "5", "notify-send"]
NOTIFY_BODY = "See today's 💰 Money note"
NOTIFY_EVERY_DAYS = 7
# guard: amounts and anything that looks like a number worth hiding never reach a notification
_NOTIFY_STRIP = re.compile(r"\$[\d,.]+|\d[\d,]*\.\d+|\d{1,3}(?:,\d{3})+|\d{4,}")
_NOTIFY_MD = re.compile(r"[`*_~=#|<>\[\]{}^\\$]")


def _notify_title(title) -> str:
    """The alert title as plain text, with amounts, digit runs of 4+ and markdown removed."""
    s = _CONTROL.sub(" ", _INVISIBLE.sub("", str(title or "")))
    s = _NOTIFY_MD.sub("", _NOTIFY_STRIP.sub("", s))
    s = _WS.sub(" ", s).strip(" -–—:·,;")
    if len(s) > 100:
        s = s[:99].rstrip() + "…"
    return s or "Finance alert"


def _session_ok() -> bool:
    try:
        return subprocess.run(list(SESSION_CHECK), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=15).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _due(last, day) -> bool:
    d = _date(last) if last else None
    return d is None or (day - d).days >= NOTIFY_EVERY_DAYS


def notify(conn, alerts: list[dict], day: str, dry: bool = False) -> int:
    """Touch every alert in alert_log; send one desktop notification per `notify: true` alert not
    notified in the last 7 days (only inside a graphical session). Title only, never amounts or
    merchants. Never raises; dry: no sends, no writes. Returns the number sent."""
    sent = 0
    try:
        today = M.to_date(day)
        due = []
        for a in _list(alerts):
            key = str(a.get("key") or "").strip()
            if not key:
                continue
            if dry:
                r = conn.execute("SELECT last_notified FROM alert_log WHERE key=?", (key,)).fetchone() if conn else None
                last = r[0] if r else None
            else:
                last = ledger.alert_touch(conn, key, today.isoformat()).get("last_notified")
            if a.get("notify") and _due(last, today):
                due.append((key, a))
        if dry:
            M.log(f"notify: dry run, {len(due)} due")
            return 0
        if not due or os.environ.get("FINANCE_NO_NOTIFY") or not _session_ok():
            return 0
        for key, a in due:
            icon = "dialog-warning" if a.get("severity") in ("warn", "crit") else "dialog-information"
            argv = list(NOTIFY_CMD) + ["-a", "Finance", "-i", icon, "--", _notify_title(a.get("title")), NOTIFY_BODY]
            try:
                rc = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    timeout=20).returncode
            except (OSError, subprocess.SubprocessError) as e:
                M.log_exc("notify-send", e)
                continue
            if rc == 0:
                ledger.alert_notified(conn, key, today.isoformat())
                sent += 1
        M.log(f"notify: {len(due)} due, {sent} sent")
    except Exception as e:  # notifications must never fail a run
        M.log_exc("notify", e)
    return sent
