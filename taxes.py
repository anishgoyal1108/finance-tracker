"""Estimated-tax math for the finance tracker (pure functions, stdlib only).

Estimates one year's federal income tax, self-employment tax and state + local income tax from
aggregated income figures and the budget.toml [tax.<year>] parameters, so estimated payments go out
on time and the tracker can show what a deduction, credit or deferral saves. Planning arithmetic,
not tax advice: a single filer on the standard deduction with a Schedule C business (sole
proprietor or disregarded LLC).

Modeled: Schedule C net (the home office deduction cannot create a loss), SE tax with the Social
Security wage base and the $400 floor, the 1/2-SE-tax and pretax-retirement adjustments, the QBI
deduction capped by taxable income less net capital gain, ordinary brackets with 0%/15% rates on
qualified dividends and long-term gains, state brackets plus a flat local rate (a county or city tax) on state
taxable income, an optional caller-supplied total of nonrefundable federal credits, the
90%-or-prior-year safe harbor, and quarterly installments (optionally a simplified annualized split).
Not modeled: itemized deductions, AMT, NIIT and Additional Medicare Tax, the 20% capital-gain rate,
QBI's SSTB/W-2-wage limits, state additions/subtractions and part-year allocation, S-corp returns.

Money is integer cents. Rates and dollar parameters become Decimal; each line is rounded half-up to
the cent once and later lines use the rounded value, as the forms do. Parameters are never
defaulted: a year missing from budget.toml (or missing keys) gives total_cents=None and a note.
"""
from __future__ import annotations

import datetime as dt
from decimal import ROUND_HALF_UP, Decimal

import model as M

_ONE = Decimal(1)
_MEDICARE = Decimal("0.029")       # statutory; the Social Security share is se_rate - 2.9%
_SE_FLOOR = 400 * 100              # no SE tax when net earnings from self-employment are under $400
_PREF_RATE = Decimal("0.15")       # preferential rate above ltcg_zero_max (the 20% rate is not modeled)
_EMPLOYER = Decimal("0.20")        # Solo 401(k) employer share: 25% of pay net of the contribution itself
_CURRENT_SHARE = Decimal("0.90")   # safe harbor: 90% of this year's tax
_CAP_LOSS_MAX = 3_000 * 100        # net capital loss deductible against other income per year
_PENALTY_FLOOR = 1_000 * 100       # no federal underpayment penalty when owed after withholding is under this
_SURTAX_AGI = 200_000 * 100        # NIIT / Additional Medicare Tax thresholds (single; not modeled)
_BUMP = 100 * 100                  # marginal_rate probe: $100 more deductible business expense
_PERIOD_ENDS = ((3, 31), (5, 31), (8, 31), (12, 31))   # installment periods 1-4 (Form 2210)
_REQUIRED = ("std_deduction", "brackets", "se_rate", "se_base", "ss_wage_base", "qbi_rate",
             "state_std_deduction", "state_exemption", "state_brackets", "local_rate", "ltcg_zero_max")
_ASSUMPTION = {
    "disregarded": "disregarded LLC: Schedule C + SE tax",
    "pending": "assumes no S-corp election (unconfirmed)",
    "s-corp": "S corporation (not modeled)",
}
_SCHEDULE_AI = ("income began after this period: 0 under the annualized method "
                "(attach Form 2210 Schedule AI)")


# -------------------------------------------------------------------- helpers
def _D(x) -> Decimal:
    return x if isinstance(x, Decimal) else Decimal(str(x))


def _round(d) -> int:
    """Half-up to a whole number of cents."""
    return int(_D(d).quantize(_ONE, rounding=ROUND_HALF_UP))


def _dollars(x) -> int:
    return _round(_D(x) * 100)


def _amt(d: dict, key: str) -> int:
    v = d.get(key)
    if v is None:
        return 0
    return v if isinstance(v, int) else _round(_D(v))


def _params(budget: dict, year: int) -> dict | None:
    """[tax.<year>] as one flat table, or None without one. The state figures may be flat keys
    (state_std_deduction, state_exemption, state_brackets, local_rate) or a [tax.<year>.state]
    sub-table (std_deduction, exemption, brackets, local_rate), which wins over the flat keys."""
    params = ((budget or {}).get("tax") or {}).get(str(year))
    if params is None:
        return None
    params = dict(params)
    state = params.pop("state", None)
    if isinstance(state, dict):
        for key, value in state.items():
            params["local_rate" if key == "local_rate" else "state_" + key] = value
    return params


def _budget_notes(p: dict | None) -> list[str]:
    v = (p or {}).get("notes") or []
    return [v] if isinstance(v, str) else [str(x) for x in v]


def _split(total: int, live: list[bool]) -> list[int]:
    """`total` cents evenly over the live slots (extra cents on the earliest); 0 elsewhere."""
    n = sum(live)
    if not n:
        return [0] * len(live)
    base, extra = divmod(total, n)
    out, k = [], 0
    for flag in live:
        out.append(base + (1 if k < extra else 0) if flag else 0)
        k += bool(flag)
    return out


def bracket_tax(cents: int, brackets) -> int:
    """Tax on `cents` of income through marginal brackets [[floor_dollars, rate], ...]."""
    rows = sorted((_dollars(f), _D(r)) for f, r in brackets)
    tax = Decimal(0)
    for i, (floor, rate) in enumerate(rows):
        if cents <= floor:
            break
        top = rows[i + 1][0] if i + 1 < len(rows) else cents
        tax += rate * (min(cents, top) - floor)
    return _round(tax)


def _se_tax(net: int, w2: int, p: dict) -> tuple[int, int]:
    """(net earnings from self-employment, SE tax) for a Schedule C net (Schedule SE)."""
    nese = _round(_D(p["se_base"]) * max(0, net))
    if nese < _SE_FLOOR:
        return nese, 0
    ss_room = max(0, _dollars(p["ss_wage_base"]) - max(0, w2))
    ss = _round((_D(p["se_rate"]) - _MEDICARE) * min(nese, ss_room))
    return nese, ss + _round(_MEDICARE * nese)


def _compute(inc: dict, p: dict, budget: dict) -> tuple[dict, list[str]]:
    a = lambda k: _amt(inc, k)  # noqa: E731
    notes: list[str] = []
    gross, expenses, office = a("se_gross_cents"), a("biz_expense_cents"), a("home_office_cents")
    room = max(0, gross - expenses)
    if office > room:
        notes.append("home office deduction limited to the business income left after other expenses")
        office = room
    if office > 0 and (budget.get("home_office") or {}).get("exclusive") is not True:
        notes.append("home office deduction needs regular and exclusive business use "
                     "([home_office] exclusive is not true)")
    net = gross - expenses - office
    w2 = a("w2_cents")
    nese, se = _se_tax(net, w2, p)
    half_se = _round(Decimal(se) / 2)

    ltcg = a("ltcg_cents")
    if ltcg < -_CAP_LOSS_MAX:
        notes.append("net capital loss over $3,000: $3,000 deducted, the rest carries forward")
    dividends = a("dividends_cents")
    qualified = max(0, min(a("qualified_dividends_cents"), dividends))
    pref_income = qualified + max(0, ltcg)
    agi = (w2 + a("fellowship_cents") + a("interest_cents") + dividends + max(ltcg, -_CAP_LOSS_MAX)
           + net - half_se - a("retirement_pretax_cents"))
    std = _dollars(p["std_deduction"])
    before_qbi = max(0, agi - std)
    qbi_rate = _D(p["qbi_rate"])
    qbi_full = qbi_rate * max(0, net - half_se - a("solo401k_pretax_cents"))
    qbi_cap = qbi_rate * max(0, before_qbi - pref_income)
    if qbi_cap < qbi_full:
        notes.append("QBI deduction limited by taxable income (the cap binds)")
    qbi = _round(min(qbi_full, qbi_cap))
    taxable = before_qbi - qbi
    pref = min(taxable, pref_income)
    ordinary = taxable - pref
    ordinary_tax = bracket_tax(ordinary, p["brackets"])
    zero_room = max(0, _dollars(p["ltcg_zero_max"]) - ordinary)
    pref_tax = _round(_PREF_RATE * max(0, pref - zero_room))
    credits = min(max(0, a("credits_cents")), ordinary_tax + pref_tax)
    federal = ordinary_tax + pref_tax - credits

    state_taxable = max(0, agi - _dollars(p["state_std_deduction"]) - _dollars(p["state_exemption"]))
    state_tax = bracket_tax(state_taxable, p["state_brackets"])
    local = _round(_D(p["local_rate"]) * state_taxable)
    if agi > _SURTAX_AGI:
        notes.append("AGI over $200,000: NIIT and Additional Medicare Tax are not modeled")

    lines = {
        "schedule_c_gross": gross, "biz_expenses": expenses, "home_office": office, "schedule_c_net": net,
        "nese": nese, "se_tax": se, "half_se": half_se, "agi": agi, "std_deduction": std,
        "taxable_before_qbi": before_qbi, "qbi_deduction": qbi, "taxable_income": taxable,
        "federal_ordinary_tax": ordinary_tax, "federal_pref_tax": pref_tax,
        "state_taxable": state_taxable, "state_tax": state_tax, "local_tax": local,
    }
    if credits:
        lines["federal_credits"] = credits
    out = {"lines": lines, "federal": federal, "se": se, "state_local": state_tax + local,
           "total": federal + se + state_tax + local}
    return out, notes


def _unestimated(year: int, assumption: str, paid_cents: int, notes: list[str]) -> dict:
    return {"year": year, "assumption": assumption, "lines": {}, "federal_cents": None, "se_cents": None,
            "state_local_cents": None, "total_cents": None, "paid_cents": paid_cents,
            "balance_due_cents": None, "required_cents": None, "marginal_rate": None, "notes": notes,
            "quarters": []}


# ----------------------------------------------------------------------- API
def estimate(year: int, inc: dict, budget: dict, *, paid: list[dict] | None = None,
             income_start=None) -> dict:
    """Estimated liability for `year` (see the module docstring for what is modeled).

    inc (int cents, missing = 0): se_gross_cents (cash basis), biz_expense_cents, home_office_cents,
    fellowship_cents, w2_cents, w2_withheld_cents (federal), interest_cents, dividends_cents
    (ordinary, includes qualified), qualified_dividends_cents, ltcg_cents, retirement_pretax_cents
    (traditional IRA/401(k) deductions), solo401k_pretax_cents (the Solo 401(k) part of it),
    estimated_paid_cents (federal estimates for the year), state_paid_cents (state/local estimates
    and withholding), prior_year_total_cents (optional; enables the prior-year safe harbor),
    credits_cents (optional nonrefundable federal credits, e.g. an education credit).

    paid: optional dated payments [{date, cents}] (federal and state estimates) used instead of
    estimated_paid_cents + state_paid_cents. W-2 withholding is always deemed paid in equal parts on
    the four due dates (the Form 2210 default). income_start: ISO date the income began, for the
    simplified annualized installments (see quarterly)."""
    year, inc, budget = int(year), inc or {}, budget or {}
    p = _params(budget, year)
    status = str((budget.get("entity") or {}).get("status") or "")
    assumption = _ASSUMPTION.get(status, "Schedule C + SE tax ([entity] status not set)")
    withheld = _amt(inc, "w2_withheld_cents")
    if paid is not None:
        others = [{"date": x.get("date"), "cents": _amt(x, "cents")} for x in paid]
    else:
        others = [{"date": None, "cents": _amt(inc, "estimated_paid_cents") + _amt(inc, "state_paid_cents")}]
    paid_cents = withheld + sum(x["cents"] for x in others)

    if p is None:
        return _unestimated(year, assumption, paid_cents,
                            [f"no [tax.{year}] parameters in budget.toml: not estimated"])
    missing = [k for k in _REQUIRED if k not in p]
    if missing:
        return _unestimated(year, assumption, paid_cents,
                            [f"[tax.{year}] lacks {', '.join(missing)}: not estimated"] + _budget_notes(p))
    if status == "s-corp":
        return _unestimated(year, assumption, paid_cents,
                            ["S-corp: Form 1120-S with a reasonable salary is not modeled"] + _budget_notes(p))

    base, notes = _compute(inc, p, budget)
    bumped, _ = _compute({**inc, "biz_expense_cents": _amt(inc, "biz_expense_cents") + _BUMP}, p, budget)
    total = base["total"]
    marginal = float((Decimal(total - bumped["total"]) / _BUMP).quantize(Decimal("0.001"), ROUND_HALF_UP))

    current = _round(_CURRENT_SHARE * max(0, total))
    if inc.get("prior_year_total_cents") is None:
        required = current
        py = p.get("prior_year")
        notes.append(f"prior-year{f' ({py})' if py else ''} safe harbor not used (no prior-year total given): "
                     "required = 90% of this year's estimate")
    else:
        prior = max(0, _amt(inc, "prior_year_total_cents"))
        required = min(current, prior)
        if prior == 0:
            notes.append("no prior-year tax: no federal underpayment penalty if that was a full 12-month "
                         "year as a US citizen or resident")
        notes.append("safe harbor: the smaller of 90% of this year's and 100% of the prior year's total "
                     "(110% if prior-year AGI was over $150,000)")
    if base["federal"] + base["se"] - withheld < _PENALTY_FLOOR:
        notes.append("federal tax after withholding is under $1,000: no federal underpayment penalty")

    dues = list(p.get("estimates_due") or [])
    pays = [{"date": d, "cents": c} for d, c in zip(dues, _split(max(0, withheld), [True] * len(dues)))]
    quarters = quarterly(year, budget, total, pays + others, required_cents=required, income_start=income_start)
    if len(dues) != 4:
        notes.append(f"[tax.{year}] estimates_due needs 4 dates: no installments")
    if any(q["note"] == _SCHEDULE_AI for q in quarters):
        notes.append("income began mid-year: the early installments are 0 only if you file Form 2210 "
                     "Schedule AI (annualized income); under the regular method they count as underpaid")

    return {"year": year, "assumption": assumption, "lines": base["lines"],
            "federal_cents": base["federal"], "se_cents": base["se"], "state_local_cents": base["state_local"],
            "total_cents": total, "paid_cents": paid_cents, "balance_due_cents": total - paid_cents,
            "required_cents": required, "marginal_rate": marginal, "notes": notes + _budget_notes(p),
            "quarters": quarters}


def solo401k_ceiling(net_se_cents: int, year: int, budget: dict, *, w2_cents: int = 0) -> dict:
    """Maximum Solo 401(k) contributions for a Schedule C net: employer 20% of (net - 1/2 SE tax),
    employee deferral up to k401_deferral and the pay left after the employer part. The deferral
    limit is per person (other plans' deferrals count) and the annual-additions cap isn't applied.
    Values are None when the year's parameters are missing."""
    net = int(net_se_cents)
    out = {"net_se_cents": net, "half_se_cents": None, "plan_comp_cents": None,
           "employer_max_cents": None, "employee_max_cents": None, "total_cents": None}
    p = _params(budget, int(year))
    if p is None or any(k not in p for k in ("se_rate", "se_base", "ss_wage_base", "k401_deferral")):
        return out
    _, se = _se_tax(net, int(w2_cents), p)
    half = _round(Decimal(se) / 2)
    comp = max(0, net - half)
    employer = _round(_EMPLOYER * comp)
    employee = max(0, min(_dollars(p["k401_deferral"]), comp - employer))
    out.update(half_se_cents=half, plan_comp_cents=comp, employer_max_cents=employer,
               employee_max_cents=employee, total_cents=employer + employee)
    return out


def quarterly(year: int, budget: dict, total_cents: int | None, paid: list[dict] | None = None, *,
              required_cents: int | None = None, income_start=None) -> list[dict]:
    """The four installments [{due, period_end, amount_cents, paid_cents, note}] for `year`.

    Installments split required_cents (default 90% of total_cents) evenly. With income_start (ISO
    date), installments whose period ends before it are 0 and the later ones share the amount (a
    simplified annualized-income method; the note recommends Form 2210 Schedule AI). Payments
    [{date|None, cents}] are applied to the earliest unpaid installment (Form 2210 order); an
    overpayment stays on the last one. When every payment is dated, an installment covered only after
    its due date says so. Empty when the year has no 4 estimates_due dates or nothing is given."""
    year = int(year)
    dues = [M.iso(d) for d in (_params(budget, year) or {}).get("estimates_due") or []]
    if len(dues) != 4:
        return []
    if required_cents is None:
        if total_cents is None:
            return []
        required_cents = _round(_CURRENT_SHARE * max(0, int(total_cents)))
    ends = [dt.date(year, m, d) for m, d in _PERIOD_ENDS]
    start = M.to_date(income_start) if income_start else None
    skip = [start is not None and start > e for e in ends[:3]] + [False]
    amounts = _split(max(0, int(required_cents)), [not s for s in skip])

    pays = [(M.to_date(x["date"]) if x.get("date") else None, _amt(x, "cents")) for x in paid or []]
    pays = [(d, c) for d, c in pays if c]
    left = sum(c for _, c in pays)
    applied = []
    for amount in amounts:
        take = max(0, min(amount, left))
        applied.append(take)
        left -= take
    applied[-1] += max(0, left)
    dated = all(d is not None for d, _ in pays)

    out, need = [], 0
    for i in range(4):
        need += amounts[i]
        note = ""
        if skip[i]:
            note = _SCHEDULE_AI
        elif dated and amounts[i]:
            due = dt.date.fromisoformat(dues[i])
            on_time = sum(c for d, c in pays if d <= due)
            if on_time < need <= sum(applied[:i + 1]):
                note = "covered after the due date: an underpayment penalty accrues for the days late"
        out.append({"due": dues[i], "period_end": ends[i].isoformat(), "amount_cents": amounts[i],
                    "paid_cents": applied[i], "note": note})
    return out
