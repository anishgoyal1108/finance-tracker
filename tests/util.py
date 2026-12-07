"""Test harness: a throwaway environment with fake accounts, rules and budget (synthetic data
only; fake last-4s 1111-6666) in a temp vault's shared store, plus a sample report model for
render tests.

    from util import TempEnv, make_txn, add_rows, sample_model
    with TempEnv() as env:
        conn = env.conn()
        add_rows(conn, [make_txn(cents=-1234, desc="GROCERY STORE 10/01")])
"""
from __future__ import annotations

import copy
import itertools
import os
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import model as M  # noqa: E402
import ledger  # noqa: E402

SAMPLE_RULES = r'''
version = 1

[accounts.checking]
label = "Test checking"
institution = "bofa"
kind = "checking"
owner = "self"
last4 = "1111"
csv_name = "^Checking account"

[accounts.savings]
label = "Test savings"
institution = "bofa"
kind = "savings"
owner = "self"
last4 = "2222"
csv_name = "^Savings account"

[accounts.card]
label = "Test card"
institution = "bofa"
kind = "credit"
owner = "self"
last4 = "3333"
aliases = ["4444"]
credit_line = 2400

[accounts.broker]
label = "Test brokerage"
institution = "examplebroker"
kind = "brokerage"
owner = "commingled"
last4 = "5555"
investment = true
simplefin = ["ACT-test-5555"]

[accounts.roth]
label = "Test Roth IRA"
institution = "fidelity"
kind = "ira-roth"
owner = "self"
last4 = "6666"
investment = true

[accounts.plan529]
label = "Test 529"
kind = "529"
owner = "unknown"
manual_balance = 50000
manual_as_of = 2026-10-01

[[rule]]
id = "card-payment-bank"
match = 'payment to CRD (3333|4444)'
kind = "transfer"
category = "Internal transfer"
merchant = "Card payment"
tags = ["internal"]

[[rule]]
id = "card-payment-card"
match = 'PAYMENT FROM (CHK|SAV)'
account = ["card"]
kind = "transfer"
category = "Internal transfer"
merchant = "Card payment"
tags = ["internal"]

[[rule]]
id = "bank-transfer"
match = 'transfer (to|from) (SAV 2222|CHK 1111)'
kind = "transfer"
category = "Internal transfer"
merchant = "Bank transfer"
tags = ["internal"]

[[rule]]
id = "external-transfer"
match = 'transfer (to|from) CHK 9999'
kind = "transfer"
category = "External transfer"
tags = ["external"]

[[rule]]
id = "wages"
match = 'ACME PAYROLL'
sign = "in"
kind = "income"
category = "Wages"
merchant = "Old job"
tax_class = "w2"

[[rule]]
id = "stipend"
match = 'STATE UNIV STIPEND'
sign = "in"
kind = "income"
category = "Fellowship stipend"
merchant = "Stipend"
tax_class = "fellowship"

[[rule]]
id = "contract"
match = 'WIRE IN.*ORIG:EXAMPLE CLIENT'
sign = "in"
kind = "income"
category = "Contract income"
merchant = "Example client"
tax_class = "se"
client = "exampleco"

[[rule]]
id = "wire-fee"
match = 'Wire Transfer Fee'
kind = "fee"
category = "Interest, BNPL, fees"
merchant = "Wire fee"
biz = "biz?"

[[rule]]
id = "gift"
match = 'Zelle payment from FAMILY CO'
sign = "in"
kind = "gift"
category = "Gift"
merchant = "Family"

[[rule]]
id = "529-withdrawal"
match = 'STATE 529 DEPOSIT'
sign = "in"
kind = "transfer"
category = "529 withdrawal"
merchant = "529 plan"
tags = ["external"]

[[rule]]
id = "rewards"
match = 'CASH REWARDS'
kind = "income"
category = "Card rewards"
merchant = "Card rewards"
tax_class = "none"

[[rule]]
id = "interest-earned"
match = '^Interest Earned'
kind = "interest"
category = "Interest earned"
merchant = "Interest"
tax_class = "interest"

[[rule]]
id = "interest-charged"
match = 'INTEREST CHARGED'
kind = "interest"
category = "Interest, BNPL, fees"
merchant = "Card interest"

[[rule]]
id = "airline"
match = 'SKYHOP AI|BLUEJET AI'
kind = "spend"
category = "Car & travel"
merchant = "Airline"

[[rule]]
id = "ai-sub"
match = 'EXAMPLEAI\* SUB'
kind = "spend"
category = "AI & software subs"
merchant = "ExampleAI"
biz = "biz"
recurring = "monthly"

[[rule]]
id = "games"
match = 'STEAMGAMES|GAMEBAZAAR'
kind = "spend"
category = "Gaming"
merchant = "Game store"
tags = ["gamestore"]

[[rule]]
id = "streaming"
match = 'STREAMCO'
kind = "spend"
category = "Streaming & events"
merchant = "StreamCo"
recurring = "monthly"

[[rule]]
id = "rent"
match = 'EXAMPLE RENT'
kind = "spend"
category = "Housing"
merchant = "Rent"
tags = ["529q-window"]

[[rule]]
id = "grocery"
match = 'GROCERY'
kind = "spend"
category = "Household & Amazon"
merchant = "Grocery"

[[rule]]
id = "dining"
match = 'TACO PLACE'
kind = "spend"
category = "Dining & delivery"
merchant = "Taco Place"

[[rule]]
id = "tuition"
match = 'STATE UNIV PYMNT'
kind = "spend"
category = "Education"
merchant = "University bill"

[[override]]
account = "checking"
date = 2025-06-16
cents = -87340
match = 'Zelle to Parent'
set = { kind = "spend", category = "Tech & gadgets", merchant = "PC" }

[[split]]
account = "checking"
date = 2026-09-14
cents = -183410
match = 'STATE UNIV PYMNT'
status = "final"
pending_category = "Education"

[[split.part]]
name = "Dining plan"
category = "Food: dining plan"
cents = -107160
tags = ["529q"]
amortize = { start = 2026-09-01, months = 4 }

[[split.part]]
name = "Parking"
category = "Car & travel"
cents = -28650

[[split.part]]
name = "Tuition"
category = "Education"
cents = -47600
tags = ["529q-or-credit"]

[recurring."StreamCo"]
known_prices = [5.49, 10.49]

[recurring."OldSub"]
status = "ended"
ended = 2026-09-30

[fidelity]
contribution = [{ match = 'CONTRIBUTION', kind = "roth-ira", account = "roth" }]

[privacy]
denylist = ["ZZTOPSECRETZZ"]
'''

SAMPLE_BUDGET = r'''
version = 1
policy_note = "Policy: the r/personalfinance order in budget.toml; tracking, not advice."

[policy]
checking_account = "checking"
checking_floor = 1350
card_account = "card"
card_utilization_max = 0.30
card_autopay = "none"
splurge_threshold = 175
splurge_exclude_categories = ["Housing", "Education", "AI & software subs", "Insurance & personal", "Interest, BNPL, fees", "Food: dining plan"]
discretionary = ["Gaming", "Tech & gadgets", "Streaming & events", "Dining & delivery", "Household & Amazon", "Car & travel", "P2P"]
game_store_7d_max = 95
stale_days = 7

[fun_fund]
start = 2026-11-01
monthly = 225
opening = 0
categories = ["Gaming", "Tech & gadgets"]
tags = ["fun", "splurge"]

[reserves.tax]
account = ""
pct_of = { contract = 0.30 }
monthly_from = { stipend = 385 }

[reserves.emergency]
account = ""
target = 9200

[budget.monthly]
"Dining & delivery" = 243
"AI & software subs" = 268
"Household & Amazon" = 131
"Car & travel" = 92
"Streaming & events" = 57
"Insurance & personal" = 47
"P2P" = 36

[budget.covered]
categories = ["Housing", "Food: dining plan"]

[[income]]
id = "stipend"
label = "Stipend"
account = "savings"
rule = "stipend"
monthly = 2911.17
day = 1
grace_days = 5
start = 2026-10-01
end = 2029-08-31
tax_class = "fellowship"

[[income]]
id = "contract"
label = "Contract client"
client = "exampleco"
monthly = 3650
tax_class = "se"

[[income]]
id = "wages"
label = "Old job"
rule = "wages"
tax_class = "w2"
end = 2026-05-31

[clients.exampleco]
label = "Example client"
bill_to = "Example Client Holdings, LLC"
ap_email = "ap@example.com"
terms_days = 30
monthly_fee = 3650
cadence = "monthly"
period_anchor_day = 7
send_grace_days = 3
note = ""

[entity]
status = "disregarded"
state = ""
w9_needs_correction = true

[five29]
account = "plan529"
balance = 50000
as_of = 2026-10-01
owner = "parent (transfer pending)"
withdrawal_category = "529 withdrawal"
qualified_tags = ["529q"]
roth_rollover_lifetime_cap = 35000

[[enrollment]]
school = "Old U"
start = 2026-01-01
end = 2026-05-31

[[enrollment]]
school = "New U"
start = 2026-08-20
end = 2031-05-31

[contrib.2026]
roth_ira = 7500
roth_deadline = 2027-04-15
roth_via_529_rollover = true
solo401k = 0
taxable = 0

[contrib.2027]
roth_ira = 7500
solo401k = 30500
taxable = 3900

[tax.2026]
std_deduction = 16100
brackets = [[0, 0.10], [12400, 0.12], [50400, 0.22], [105700, 0.24], [201775, 0.32], [256225, 0.35], [640600, 0.37]]
se_rate = 0.153
se_base = 0.9235
ss_wage_base = 184500
qbi_rate = 0.20
ira_limit = 7500
k401_deferral = 24500
state_std_deduction = 3350
state_exemption = 3200
state_brackets = [[0, 0.02], [1000, 0.03], [2000, 0.04], [3000, 0.0475], [100000, 0.05], [125000, 0.0525], [150000, 0.055], [250000, 0.0575], [500000, 0.0625], [1000000, 0.065]]
local_rate = 0.032
ltcg_zero_max = 49450
estimates_due = [2026-04-15, 2026-06-15, 2026-09-15, 2027-01-15]
notes = ["sample"]

[tax.2027]
std_deduction = 16100
brackets = [[0, 0.10], [12400, 0.12], [50400, 0.22], [105700, 0.24], [201775, 0.32], [256225, 0.35], [640600, 0.37]]
se_rate = 0.153
se_base = 0.9235
ss_wage_base = 184500
qbi_rate = 0.20
ira_limit = 7500
k401_deferral = 24500
state_std_deduction = 3350
state_exemption = 3200
state_brackets = [[0, 0.02], [1000, 0.03], [2000, 0.04], [3000, 0.0475], [100000, 0.05], [125000, 0.0525], [150000, 0.055], [250000, 0.0575], [500000, 0.0625], [1000000, 0.065]]
local_rate = 0.032
ltcg_zero_max = 49450
estimates_due = [2027-04-15, 2027-06-15, 2027-09-15, 2028-01-18]
prior_year = 2026
notes = ["2026 figures reused"]

[biz_use]
"ExampleAI" = 1.0
"CloudCo" = "?"

[home_office]
sqft = 0
exclusive = false

[[lever]]
id = "sched-c"
title = "Schedule C business expenses"
status = "in-progress"
detail = "sample"

[[todo]]
id = "w9"
title = "Correct the W-9"
status = "todo"

[[question]]
id = "q1"
text = "Sample open question?"
status = "open"

[verify]
start = 2026-01-01
end = 2026-10-21
exclude = ["Housing", "Education"]
categories = { "Gaming" = 0 }
'''

_ENV_KEYS = ("FINANCE_DATA", "FINANCE_CONF", "VAULT", "FINANCE_STORE", "FINANCE_DOWNLOADS", "FINANCE_HOST_GATE",
             "FINANCE_TODAY", "FINANCE_NO_NOTIFY", "FINANCE_MACHINE_ID", "FINANCE_HOST_LABEL", "FINANCE_SYNC_WAIT")
# settings of the person running the tests that must not leak into a temp environment
_ENV_UNSET = ("FINANCE_OUTPUT", "FINANCE_VIEW", "FINANCE_DAILY_PATTERN", "FINANCE_DAILY_LOCK", "FINANCE_SOURCE")
_seq = itertools.count()


class TempEnv:
    """Context manager: temp data/conf/downloads dirs and a temp vault whose `Finance/_store`
    (the shared store, FINANCE_STORE) holds the sample TOMLs; a host gate that exits `gate_exit`
    (0: this is the active machine; None: no FINANCE_HOST_GATE at all, single-machine mode), a fixed
    machine id and label (FINANCE_MACHINE_ID, FINANCE_HOST_LABEL), no waiting for a dump that is
    still syncing, FINANCE_TODAY pinned. Restores the environment afterwards."""

    def __init__(self, today: str = "2026-10-26", rules: str = SAMPLE_RULES, budget: str = SAMPLE_BUDGET,
                 gate_exit: int | None = 0):
        self.today, self.rules_text, self.budget_text, self.gate_exit = today, rules, budget, gate_exit

    def __enter__(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="fin-test-")
        root = Path(self._tmp.name)
        self.root = root
        self.data, self.conf, self.vault, self.downloads = root / "data", root / "conf", root / "vault", root / "downloads"
        for d in (self.data, self.conf):
            d.mkdir(mode=0o700)
        self.vault.mkdir()
        self.downloads.mkdir()
        self.store = self.vault / "Finance" / "_store"
        self.store.mkdir(parents=True)
        for d in (self.store.parent, self.store):
            d.chmod(0o755)
        for name, text in (("rules.toml", self.rules_text), ("budget.toml", self.budget_text)):
            (self.store / name).write_text(text, encoding="utf-8")
            (self.store / name).chmod(0o644)
        gate = root / "gate.sh"
        if self.gate_exit is not None:
            gate.write_text(f"#!/bin/sh\nexit {self.gate_exit}\n")
            gate.chmod(0o755)
        self._old = {k: os.environ.get(k) for k in _ENV_KEYS + _ENV_UNSET}
        for k in _ENV_UNSET:
            os.environ.pop(k, None)
        os.environ.update(FINANCE_DATA=str(self.data), FINANCE_CONF=str(self.conf), VAULT=str(self.vault),
                          FINANCE_STORE=str(self.store), FINANCE_DOWNLOADS=str(self.downloads),
                          FINANCE_HOST_GATE=str(gate), FINANCE_TODAY=self.today, FINANCE_MACHINE_ID="test-machine-0",
                          FINANCE_HOST_LABEL="test-host", FINANCE_SYNC_WAIT="0",
                          FINANCE_NO_NOTIFY="1")  # never a real desktop notification from a test
        if self.gate_exit is None:
            del os.environ["FINANCE_HOST_GATE"]
        self.paths = M.paths()
        return self

    def __exit__(self, *exc):
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def conn(self):
        return ledger.connect(self.paths.db)

    def rules(self) -> dict:
        return M.load_rules(self.paths)

    def budget(self) -> dict:
        return M.load_budget(self.paths)


def make_txn(account: str = "checking", posted: str = "2026-10-01", cents: int = -1234,
             desc: str = "GROCERY STORE 10/01", source: str = "bofa-csv", date: str | None = None,
             ext_id: str | None = None, **extra) -> M.RawTxn:
    return M.RawTxn(account=account, posted=posted, date=date or posted, cents=cents,
                    desc_raw=M.mask_digits(desc), source=source, ext_id=ext_id, extra=dict(extra))


def add_rows(conn, rows: list[M.RawTxn], source: str = "bofa-csv", windows: dict | None = None,
             balances: list[M.Balance] | None = None, name: str | None = None, sha: str | None = None,
             statement: M.Statement | None = None) -> dict:
    """Insert rows as one import (a fresh fake sha each call unless given)."""
    n = next(_seq)
    pf = M.ParsedFile(source=source, rank=M.RANK[source], accounts=sorted({r.account for r in rows}),
                      windows=windows or {}, txns=rows, balances=balances or [], statement=statement,
                      file_name=name or f"test-{n}.csv", sha256=sha or M.sha1("test-file", n, id(rows)))
    return ledger.insert_parsed(conn, pf)


_SAMPLE_MODEL = {
    "as_of": "2026-10-26",
    "policy_note": "Policy: the r/personalfinance order in budget.toml; tracking, not advice.",
    "data_through": {"checking": "2026-10-26", "savings": "2026-10-26", "card": "2026-10-19"},
    "stale": [],
    "accounts": [
        {"key": "checking", "label": "Test checking …1111", "last4": "1111", "kind": "checking", "owner": "self",
         "institution": "bofa", "investment": False, "cents": 128415, "date": "2026-10-26", "anchor_kind": "csv_end"},
        {"key": "savings", "label": "Test savings …2222", "last4": "2222", "kind": "savings", "owner": "self",
         "institution": "bofa", "investment": False, "cents": 386021, "date": "2026-10-26", "anchor_kind": "csv_end"},
        {"key": "card", "label": "Test card …3333", "last4": "3333", "kind": "credit", "owner": "self",
         "institution": "bofa", "investment": False, "cents": -61288, "date": "2026-10-19", "anchor_kind": "stmt_new"},
        {"key": "broker", "label": "Test brokerage …5555", "last4": "5555", "kind": "brokerage", "owner": "commingled",
         "institution": "examplebroker", "investment": True, "cents": 1234500, "date": "2026-10-26", "anchor_kind": "simplefin"},
    ],
    "networth": {"yours_cents": 453148, "commingled_cents": 1234500, "unknown_cents": 0, "delta_1d_cents": -1287,
                 "series": [["2026-10-24", 454435], ["2026-10-25", 454435], ["2026-10-26", 453148]]},
    "checking": {"account": "checking", "label": "Test checking …1111", "cents": 128415, "date": "2026-10-26",
                 "floor_cents": 135000, "below_floor": True},
    "card": {"account": "card", "label": "Test card …3333", "statement_cents": 61288, "closing_date": "2026-10-19",
             "due_date": "2026-11-13", "credit_line_cents": 240000, "utilization": 0.2554, "autopay": "none",
             "paid_since_close_cents": 0, "paid_in_full": None},
    "fun_fund": {"active": False, "start": "2026-11-01", "monthly_cents": 22500, "accrued_cents": 0, "spent_cents": 0,
                 "balance_cents": 0},
    "yesterday": {"date": "2026-10-25", "complete": True, "rows": [
        {"account": "checking", "label": "Test checking …1111", "merchant": "Taco Place", "category": "Dining & delivery",
         "cents": -1287, "desc": "TACO PLACE 10/24 PURCHASE"},
        {"account": "savings", "label": "Test savings …2222", "merchant": "Zelle", "category": "P2P", "cents": -1630,
         "desc": "Zelle memo `$= app.vault.adapter` <%* tR %> [[Secret]] | #tag $x$ %% \\ end"},
    ]},
    "month": {"month": "2026-10", "days_elapsed": 26, "days_in_month": 31, "spent_cents": 98765, "budget_cents": 131400,
              "income_cents": 291117, "biz_cents": 19400, "by_category": [
                  {"category": "AI & software subs", "spent_cents": 23495, "budget_cents": 26800, "biz_cents": 19400},
                  {"category": "Dining & delivery", "spent_cents": 9120, "budget_cents": 24300, "biz_cents": 0},
                  {"category": "Gaming", "spent_cents": 0, "budget_cents": None, "biz_cents": 0}]},
    "investments": [
        {"account": "broker", "label": "Test brokerage …5555", "owner": "commingled", "value_cents": 1234500,
         "date": "2026-10-26", "delta_1d_cents": 4200, "delta_mtd_cents": 14600, "delta_ytd_cents": None,
         "net_flows_ytd_cents": 0, "holdings": [
             {"symbol": "IDX1", "description": "Index fund", "value_cents": 1003400, "weight": 0.81},
             {"symbol": "STK1", "description": "Single stock", "value_cents": 231100, "weight": 0.19}]}],
    "individual_stocks": {"value_cents": 231100, "share": 0.19, "cap_low": 0.05, "cap_high": 0.10, "over_cap": True},
    "next_dollar": [
        {"step": 1, "id": "floor", "title": "Keep checking at the $1,350 floor", "status": "todo", "amount_cents": 6585,
         "detail": "checking is below the floor"},
        {"step": 2, "id": "card", "title": "Pay the card statement in full", "status": "todo", "amount_cents": 61288,
         "detail": "due 2026-11-13"},
        {"step": 5, "id": "roth", "title": "Roth IRA 2026", "status": "todo", "amount_cents": 640000,
         "detail": "529→Roth rollover before Dec 31"}],
    "alerts": [
        {"key": "checking-floor", "severity": "warn", "title": "Checking below the $1,350 floor", "detail": "short $65.85",
         "kind": "state", "since": "2026-10-26", "notify": True},
        {"key": "autopay", "severity": "info", "title": "Card statement not on autopay", "detail": "policy step 1",
         "kind": "state", "since": "2026-10-26", "notify": False}],
    "contributions": {"year": 2026, "items": [
        {"kind": "roth-ira", "label": "Roth IRA", "ytd_cents": 0, "target_cents": 640000, "limit_cents": 750000,
         "deadline": "2027-04-15", "pace": "behind", "note": "via 529→Roth rollover"},
        {"kind": "solo401k", "label": "Solo 401(k)", "ytd_cents": 0, "target_cents": None, "limit_cents": 1684000,
         "deadline": "2026-12-31", "pace": "n/a", "note": "plan not opened"}]},
    "receivables": {"open_cents": 1095000, "items": [
        {"id": "exampleco-2026-08", "client": "exampleco", "period": "2026-08-07..2026-09-06", "cents": 365000,
         "status": "draft", "invoiced_on": None, "sent_on": None, "days_outstanding": None}]},
    "five29": {"year": 2026, "withdrawals_cents": 1488000, "qualified_cents": 1302500, "pending_cents": 443500,
               "balance_cents": 5000000, "owner": "parent (transfer pending)", "status": "pending", "note": "split pending"},
    "taxes": {"year": 2026, "assumption": "disregarded LLC (Schedule C)", "total_cents": 573400, "federal_cents": 98600,
              "se_cents": 281300, "state_local_cents": 193500, "reserve_cents": None, "reserve_target_cents": 573400,
              "next_due": {"date": "2027-01-15", "amount_cents": 573400},
              "quarters": [{"due": "2027-01-15", "amount_cents": 573400, "paid_cents": 0}],
              "marginal_rate": 0.32, "lines": {"schedule_c_net": 1876500}, "notes": ["sample"]},
    "capacity": {"basis": "2027 full-year (budget.toml)", "gross_cents": 656117, "tax_reserve_cents": 148000,
                 "after_tax_reserve_cents": 508117, "spending_cents": 87400, "investable_cents": 420717,
                 "split": [{"bucket": "Roth IRA", "cents": 62500}, {"bucket": "Solo 401(k)", "cents": 254167},
                           {"bucket": "Taxable", "cents": 104050}], "note": "receipts, not invoices"},
    "recurring": {"monthly_total_cents": 20449, "items": [
        {"merchant": "ExampleAI", "cadence": "monthly", "last_cents": -19400, "last_date": "2026-10-09",
         "status": "active", "change": None, "prev_cents": None},
        {"merchant": "StreamCo", "cadence": "monthly", "last_cents": -1049, "last_date": "2026-10-13",
         "status": "active", "change": "price", "prev_cents": -549}]},
    "levers": [{"id": "sched-c", "title": "Schedule C business expenses", "status": "in-progress",
                "est_savings_cents": 68250, "detail": "sample"}],
    "todos": [{"id": "w9", "title": "Correct the W-9", "status": "todo", "due": None}],
    "questions": [{"id": "q1", "text": "Sample open question?", "status": "open"}],
    "warnings": [],
}

_SAMPLE_MONTH = {
    "month": "2026-10", "complete": False, "data_through": {"checking": "2026-10-26"},
    "by_category": [{"category": "Dining & delivery", "spent_cents": 9120, "budget_cents": 24300, "biz_cents": 0,
                     "trend": [8000, 12600, 14200]}],
    "income": [{"label": "Stipend", "cents": 291117, "tax_class": "fellowship"}], "income_cents": 291117,
    "gifts_cents": 0, "withdrawals_529_cents": 0, "spent_cents": 98765, "budget_cents": 131400, "biz_cents": 19400,
    "personal_cents": 79365, "surplus": {"cents": 173452, "target_cents": 420717, "note": "sample"},
    "recurring_changes": [{"merchant": "StreamCo", "change": "price", "cents": -1049, "prev_cents": -549}],
    "capacity": copy.deepcopy(_SAMPLE_MODEL["capacity"]),
    "amortized": [{"name": "Dining plan", "cents": -26790}], "notes": ["sample"],
}


def sample_model() -> dict:
    return copy.deepcopy(_SAMPLE_MODEL)


def sample_month() -> dict:
    return copy.deepcopy(_SAMPLE_MONTH)
