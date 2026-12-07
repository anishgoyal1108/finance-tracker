"""policy.py: report/month models, next-dollar order, alerts, invoice matching, verification and
text reports. Synthetic data only (TempEnv); classify/taxes/ingest are the real modules, with
single functions patched where a test needs fixed inputs."""
import copy
import datetime as dt
import json
import re
import unittest
from unittest import mock

from util import TempEnv, add_rows, make_txn, sample_model, sample_month
import classify
import ingest
import ledger
import model as M
import policy
import render
import taxes

TODAY = "2026-10-26"
IRA_LIMIT = 750000      # the 2026 IRA contribution limit (tax law); util's budget targets it for the Roth
FEE = 365000            # util's synthetic monthly contract fee, in cents


def seed(conn, specs, source="bofa-csv", windows=None, balances=None, statement=None):
    """Insert already-categorized rows as one import. spec keys: desc, cents, account, posted, date,
    kind, category, merchant, biz, tags, tax_class, rule_id, imported_at."""
    rows = [make_txn(account=s.get("account", "checking"), posted=s.get("posted") or s.get("date") or "2026-10-20",
                     cents=s["cents"], desc=s["desc"], date=s.get("date"), source=source) for s in specs]
    res = add_rows(conn, rows, source=source, windows=windows, balances=balances, statement=statement)
    for s in specs:
        conn.execute(
            "UPDATE txn SET kind=?, category=?, merchant=?, biz=?, tags=?, tax_class=?, rule_id=?,"
            " imported_at=coalesce(?, imported_at) WHERE import_id=? AND desc_raw=?",
            (s.get("kind", "spend"), s.get("category", "Household & Amazon"), s.get("merchant"), s.get("biz"),
             ",".join(s.get("tags", ())), s.get("tax_class"), s.get("rule_id"), s.get("imported_at"),
             res["import_id"], M.mask_digits(s["desc"])))
    return res


def statement(new_cents=47360, due="2026-11-13", closing="2026-10-19", line=284000, interest=0):
    return M.Statement(account="card", last4="3333", period_start="2026-09-20", period_end=closing,
                       closing_date=closing, due_date=due, prev_cents=0, new_cents=new_cents, payments_cents=0,
                       purchases_cents=new_cents, fees_cents=0, interest_cents=interest, min_due_cents=2735,
                       credit_line_cents=line)


def add_statement(conn, **kw):
    st = statement(**kw)
    add_rows(conn, [], source="bofa-estmt", statement=st,
             balances=[M.Balance("card", st.period_end, -st.new_cents, "stmt_new", "bofa-estmt")])


def checking_balance(conn, cents, day="2026-10-19", account="checking"):
    add_rows(conn, [], balances=[M.Balance(account, day, cents, "csv_end", "bofa-csv")])


def invoice(conn, iid, status="sent", period=("2026-08-07", "2026-09-06"), cents=FEE, sent_on="2026-09-08", **kw):
    inv = {"id": iid, "client": "exampleco", "period_start": period[0], "period_end": period[1], "cents": cents,
           "invoiced_on": kw.get("invoiced_on"), "sent_on": sent_on, "status": status, **kw}
    with ledger.tx(conn):
        ledger.upsert_invoice(conn, inv)


def invoices(conn) -> dict:
    return {r["id"]: dict(r) for r in ledger.invoices(conn)}


def alerts(m) -> dict:
    return {a["key"]: a for a in m["alerts"]}


def line(date, cents, kind="spend", category="Education", tags=(), split=None, merchant=None):
    return {"fp": M.sha1(date, cents, kind, category, tuple(tags), split), "account": "checking", "date": date,
            "posted": date, "cents": cents, "kind": kind, "category": category, "merchant": merchant, "biz": None,
            "tags": list(tags), "tax_class": None, "desc": "x", "recurring_id": None, "rule_id": None,
            "split": split, "amortized": False}


def fake_lines(items):
    def lines(conn, rules, budget, start, end, by="date"):
        lo, hi = M.iso(start), M.iso(end)
        return [dict(x) for x in items if lo <= x[by] <= hi]
    return lines


def build(env, conn, budget=None, today=TODAY, rules=None):
    return policy.build_model(conn, rules or env.rules(), budget or env.budget(), M.to_date(today))


def series(sid, merchant, last_cents, last_date, change=None, prev_cents=None, cadence="monthly", status="active"):
    """One classify.recurring() row."""
    return {"id": sid, "merchant": merchant, "cadence": cadence, "last_cents": last_cents, "last_date": last_date,
            "status": status, "change": change, "prev_cents": prev_cents, "monthly_equiv_cents": last_cents,
            "biz": None, "count": 4}


class Base(unittest.TestCase):
    def setUp(self):
        self.env = TempEnv(today=TODAY).__enter__()
        self.addCleanup(self.env.__exit__, None, None, None)
        self.conn = self.env.conn()
        self.addCleanup(self.conn.close)

    def budget(self, **sections):
        b = self.env.budget()
        for k, v in sections.items():
            b[k] = v
        return b


class ModelShapeTests(Base):
    EXTRA = {"five29": {"credit_candidate_cents"},
             "taxes": {"to_date_total_cents", "to_date_lines", "required_cents"}}
    FREE = {"data_through", "taxes.lines"}

    def shape(self, got, want, path=""):
        if got is None or want is None:
            return
        if isinstance(want, dict):
            self.assertIsInstance(got, dict, path)
            if path in self.FREE:   # name -> value maps
                return
            self.assertEqual(set(want) - set(got), set(), f"missing in {path}")
            self.assertEqual(set(got) - set(want) - self.EXTRA.get(path, set()), set(), f"extra in {path}")
            for k in want:
                self.shape(got[k], want[k], f"{path}.{k}" if path else k)
        elif isinstance(want, list) and want and isinstance(want[0], (dict, list)):
            self.assertIsInstance(got, list, path)
            for x in got:
                self.shape(x, want[0], path + "[]")

    def populate(self):
        c = self.conn
        checking_balance(c, 117350)
        seed(c, [{"desc": "GROCERY 1", "cents": -1563, "posted": "2026-10-20"},
                 {"desc": "TACO PLACE 10/25", "cents": -2437, "posted": "2026-10-25", "category": "Dining & delivery",
                  "merchant": "Taco Place"},
                 {"desc": "WIRE IN ORIG:EXAMPLE CLIENT", "cents": FEE, "posted": "2026-10-15", "kind": "income",
                  "category": "Contract income", "merchant": "Example client", "tax_class": "se", "rule_id": "contract"},
                 {"desc": "EXAMPLEAI* SUB", "cents": -19400, "posted": "2026-10-09", "category": "AI & software subs",
                  "merchant": "ExampleAI", "biz": "biz", "rule_id": "ai-sub"}],
             windows={"checking": ("2026-09-20", "2026-10-26")})
        add_statement(c)
        add_rows(c, [], source="simplefin", balances=[
            M.Balance("broker", "2025-12-31", 1003400, "simplefin", "simplefin"),
            M.Balance("broker", "2026-10-25", 1229813, "simplefin", "simplefin"),
            M.Balance("broker", "2026-10-26", 1234500, "simplefin", "simplefin"),
            M.Balance("roth", "2026-10-20", 516300, "holdings_total", "fidelity-positions")])
        for acct, sym, kind, cents in (("broker", "IDX1", "fund", 1003400), ("broker", "STK1", "stock", 231100),
                                       ("roth", "IDX2", "etf", 464670), ("roth", "STK2", "stock", 51630)):
            c.execute("INSERT INTO holdings(account, as_of, symbol, description, value_cents, kind, source)"
                      " VALUES(?,?,?,?,?,?,?)", (acct, "2026-10-26" if acct == "broker" else "2026-10-20", sym,
                                                 "Synthetic holding", cents, kind, "test"))
        invoice(c, "exampleco-2026-09", period=("2026-09-07", "2026-10-06"), sent_on="2026-10-08")

    def test_model_keys_shape_json_and_readonly(self):
        self.populate()
        m = build(self.env, self.conn)
        self.assertEqual(list(m), list(policy.MODEL_KEYS))
        self.assertEqual(set(m), set(sample_model()))
        self.shape(m, sample_model())
        self.assertEqual(json.loads(json.dumps(m)), m)
        self.assertEqual([w for w in m["warnings"] if "not computed" in w], [])
        nw = m["networth"]
        self.assertEqual(nw["series"][-1], [TODAY, nw["yours_cents"]])
        inv = {i["account"]: i for i in m["investments"]}
        self.assertEqual((inv["broker"]["delta_1d_cents"], inv["broker"]["delta_ytd_cents"]), (4687, 231100))
        self.assertEqual(m["individual_stocks"]["share"], 0.1)        # self-owned (roth) only
        self.assertEqual(m["month"]["biz_cents"], 19400)
        self.assertEqual(m["receivables"]["open_cents"], FEE)
        mo = policy.build_month(self.conn, self.env.rules(), self.env.budget(), "2026-10")
        self.assertEqual(set(mo), set(sample_month()))
        self.shape(mo, sample_month())
        json.dumps(mo)
        ro = ledger.connect(self.env.paths.db, readonly=True)
        self.addCleanup(ro.close)
        rules, budget = self.env.rules(), self.env.budget()
        self.assertEqual(policy.build_model(ro, rules, budget, M.to_date(TODAY)), m)
        policy.build_month(ro, rules, budget, "2026-09")
        policy.months_to_render(ro, M.to_date(TODAY), all_months=True)
        policy.tax_report(ro, rules, budget, 2026, M.to_date(TODAY))
        policy.verify_balances(ro, rules, budget)
        policy.transfer_report(ro, rules)
        policy.verify_categories(ro, rules, budget)

    def test_empty_ledger(self):
        m = build(self.env, self.conn)
        self.assertEqual(set(m), set(sample_model()))
        self.assertIsNone(m["card"])
        self.assertEqual([w for w in m["warnings"] if "not computed" in w], [])
        json.dumps(m)


class FunFundTests(Base):
    def test_union_counts_each_line_once(self):
        b = self.env.budget()
        b["fun_fund"]["start"] = dt.date(2026, 10, 1)
        seed(self.conn, [
            {"desc": "GAME A", "cents": -4730, "category": "Gaming", "tags": ["splurge", "gamestore"]},
            {"desc": "DINNER FUN", "cents": -1870, "category": "Dining & delivery", "tags": ["fun"]},
            {"desc": "GAME B", "cents": -1130, "category": "Gaming"},
            {"desc": "GAME REFUND", "cents": 463, "category": "Gaming", "kind": "refund"},
            {"desc": "DINNER PLAIN", "cents": -2890, "category": "Dining & delivery"},
            {"desc": "GAME OLD", "cents": -8740, "category": "Gaming", "posted": "2026-09-28"}])
        ff = build(self.env, self.conn, b)["fun_fund"]
        self.assertEqual(ff, {"active": True, "start": "2026-10-01", "monthly_cents": 22500, "accrued_cents": 22500,
                              "spent_cents": 4730 + 1870 + 1130 - 463, "balance_cents": 22500 - 7267})

    def test_inactive_before_start(self):
        ff = build(self.env, self.conn)["fun_fund"]
        self.assertEqual((ff["active"], ff["accrued_cents"], ff["start"]), (False, 0, "2026-11-01"))


class NextDollarTests(Base):
    EST = {"year": 2026, "assumption": "test", "lines": {}, "federal_cents": 62340, "se_cents": 39410,
           "state_local_cents": 0, "total_cents": 101750, "paid_cents": 0, "balance_due_cents": 101750,
           "required_cents": 91575, "marginal_rate": 0.25, "notes": [], "quarters": []}

    def model(self, budget=None, today=TODAY):
        with mock.patch.object(taxes, "estimate", return_value=copy.deepcopy(self.EST)):
            return build(self.env, self.conn, budget, today)

    def test_order_and_statuses(self):
        checking_balance(self.conn, 117350)
        add_statement(self.conn)
        b = self.env.budget()
        b["todo"].append({"id": "solo401k-open", "title": "Open the plan", "status": "todo"})
        nd = self.model(b)["next_dollar"]
        self.assertEqual([s["id"] for s in nd], ["floor", "card", "tax-reserve", "emergency", "debt", "roth",
                                                 "solo401k", "taxable", "fun"])
        self.assertEqual([s["step"] for s in nd], list(range(1, 10)))
        st = {s["id"]: (s["status"], s["amount_cents"]) for s in nd}
        self.assertEqual(st["floor"], ("todo", 135000 - 117350))     # util's floor
        self.assertEqual(st["card"], ("todo", 47360))
        self.assertEqual(st["tax-reserve"], ("todo", 101750))
        self.assertIn("not opened", nd[2]["detail"])
        self.assertEqual(st["emergency"], ("todo", 920000))
        self.assertEqual(st["debt"], ("done", None))
        self.assertEqual(st["roth"], ("todo", None))                 # 529-funded: never a call on cash
        self.assertIn("529→Roth rollover", nd[5]["detail"])
        self.assertIn("no cash", nd[5]["detail"])
        self.assertEqual(st["solo401k"][0], "blocked")
        self.assertEqual(st["taxable"][0], "n/a")
        self.assertEqual(st["fun"][0], "n/a")
        for s in nd:
            self.assertIn(s["status"], ("done", "todo", "blocked", "n/a"))
        b["contrib"]["2026"]["roth_via_529_rollover"] = False        # a cash-funded Roth asks for the money
        cash = {s["id"]: (s["status"], s["amount_cents"]) for s in self.model(b)["next_dollar"]}
        self.assertEqual(cash["roth"], ("todo", IRA_LIMIT))

    def test_paid_card_floor_ok_and_carried_balance(self):
        checking_balance(self.conn, 187320)
        add_statement(self.conn)
        seed(self.conn, [{"desc": "PAYMENT FROM CHK", "cents": 47360, "account": "card", "posted": "2026-10-22",
                          "kind": "transfer", "category": "Internal transfer", "tags": ["internal"]}])
        st = {s["id"]: s["status"] for s in self.model()["next_dollar"]}
        self.assertEqual((st["floor"], st["card"], st["debt"]), ("done", "done", "done"))
        with TempEnv(today="2026-11-20") as env:
            conn = env.conn()
            add_statement(conn)
            with mock.patch.object(taxes, "estimate", return_value=copy.deepcopy(self.EST)):
                m = build(env, conn, today="2026-11-20")
            conn.close()
        st = {s["id"]: (s["status"], s["amount_cents"]) for s in m["next_dollar"]}
        self.assertEqual(st["debt"], ("todo", 47360))
        self.assertIs(m["card"]["paid_in_full"], False)


class TitleChecks:
    MERCHANTS = ("StreamCo", "Game store", "Taco Place", "Example client", "ExampleAI", "NewSub", "Cheaper")

    def assertCleanTitles(self, m, today=TODAY):
        for a in m["alerts"]:
            title = a["title"].replace("529", "")      # the plan's name, not an amount
            self.assertIsNone(re.search(r"\$|\d{2,}|\d[.,]\d", title), a["key"])   # no amounts
            for name in self.MERCHANTS:
                self.assertNotIn(name, a["title"])
            self.assertIn(a["severity"], ("info", "warn", "crit"))
            self.assertEqual(a["notify"], a["kind"] == "event" or a["severity"] in ("warn", "crit"))
            self.assertEqual(a["since"], today)


class AlertTests(TitleChecks, Base):
    def test_checking_floor_and_card_utilization(self):
        checking_balance(self.conn, 117350)
        add_statement(self.conn, new_cents=124108)                  # 43.7% of the line
        a = alerts(build(self.env, self.conn))
        self.assertEqual((a["checking-floor"]["severity"], a["checking-floor"]["kind"]), ("warn", "state"))
        self.assertIn("43.7%", a["card-utilization"]["detail"])
        self.assertEqual(a["card-autopay"]["severity"], "info")
        self.assertFalse(a["card-autopay"]["notify"])
        with TempEnv(today=TODAY) as env:
            conn = env.conn()
            checking_balance(conn, -437)
            add_statement(conn)
            a = alerts(build(env, conn))
            conn.close()
        self.assertEqual(a["checking-floor"]["severity"], "crit")
        self.assertNotIn("card-utilization", a)

    def test_income_late_vs_cant_verify(self):
        seed(self.conn, [{"account": "savings", "desc": "TRANSFER FROM CHK 1111", "cents": 1170, "posted": "2026-10-20",
                          "kind": "transfer", "category": "Internal transfer", "tags": ["internal"]}])
        a = alerts(build(self.env, self.conn))
        self.assertIn("income-late:stipend:2026-10:unverified", a)
        self.assertEqual(a["income-late:stipend:2026-10:unverified"]["severity"], "info")
        self.assertIn("data ends 2026-10-20", a["income-late:stipend:2026-10:unverified"]["detail"])
        self.assertNotIn("income-late:stipend:2026-10", a)
        add_rows(self.conn, [], windows={"savings": ("2026-10-01", TODAY)})
        a = alerts(build(self.env, self.conn))
        self.assertEqual(a["income-late:stipend:2026-10"]["severity"], "warn")
        self.assertNotIn("income-late:stipend:2026-10:unverified", a)
        seed(self.conn, [{"account": "savings", "desc": "STATE UNIV STIPEND", "cents": 291117, "posted": "2026-10-01",
                          "kind": "income", "category": "Fellowship stipend", "tax_class": "fellowship",
                          "rule_id": "stipend"}])
        m = build(self.env, self.conn)
        self.assertFalse([k for k in alerts(m) if k.startswith("income-late")])
        early = build(self.env, self.conn, today="2026-10-05")   # day 1 + 5 grace days not over yet
        self.assertFalse([k for k in alerts(early) if k.startswith("income-late")])
        self.assertCleanTitles(m)

    def test_invoice_unsent_and_unpaid(self):
        invoice(self.conn, "exampleco-2026-08", sent_on="2026-09-08")
        a = alerts(build(self.env, self.conn))
        self.assertIn("invoice-unsent:exampleco:2026-09-07", a)
        self.assertNotIn("invoice-unsent:exampleco:2026-08-07", a)
        self.assertIn("invoice-unpaid:exampleco-2026-08", a)
        invoice(self.conn, "exampleco-2026-09", status="draft", period=("2026-09-07", "2026-10-06"), sent_on=None)
        self.assertIn("invoice-unsent:exampleco:2026-09-07", alerts(build(self.env, self.conn)))
        invoice(self.conn, "exampleco-2026-09", status="sent", period=("2026-09-07", "2026-10-06"), sent_on="2026-10-24")
        invoice(self.conn, "exampleco-2026-08", status="paid", sent_on="2026-09-08", paid_on="2026-10-01",
                paid_cents=FEE)
        m = build(self.env, self.conn)
        self.assertFalse([k for k in alerts(m) if k.startswith("invoice-")])
        self.assertCleanTitles(m)

    def test_event_alerts_need_recent_rows_and_imports(self):
        old = "2026-09-01T08:00:00"
        seed(self.conn, [
            {"desc": "BIG SHOP NEW", "cents": -31270, "posted": "2026-10-24", "category": "Tech & gadgets", "tags": ["splurge"]},
            {"desc": "BIG SHOP OLDIMPORT", "cents": -32180, "posted": "2026-10-24", "category": "Tech & gadgets",
             "tags": ["splurge"], "imported_at": old},
            {"desc": "BIG SHOP OLDROW", "cents": -33090, "posted": "2026-10-10", "category": "Tech & gadgets", "tags": ["splurge"]},
            {"desc": "STREAMCO 1024", "cents": -1049, "posted": "2026-10-24", "category": "Streaming & events",
             "merchant": "StreamCo"},
            {"desc": "STEAMGAMES 1", "cents": -5870, "posted": "2026-10-22", "category": "Gaming", "merchant": "Game store",
             "tags": ["gamestore"]},
            {"desc": "STEAMGAMES 2", "cents": -4730, "posted": "2026-10-25", "category": "Gaming", "merchant": "Game store",
             "tags": ["gamestore"]}])
        rows = [series("streamco", "StreamCo", -1049, "2026-10-24", change="price", prev_cents=-549)]
        with mock.patch.object(classify, "recurring", return_value=copy.deepcopy(rows)):
            m = build(self.env, self.conn)
        a = alerts(m)
        splurges = [k for k in a if k.startswith("splurge:")]
        self.assertEqual(len(splurges), 1)
        self.assertIn("$312.70", a[splurges[0]]["detail"])
        price = [v for k, v in a.items() if k.startswith("recurring-price:")]
        self.assertEqual([(p["kind"], p["severity"], p["notify"]) for p in price], [("event", "warn", True)])
        self.assertEqual(a["game-stores-7d:2026-10-25"]["kind"], "event")      # together over util's 7-day limit
        self.assertEqual(m["recurring"]["monthly_total_cents"], 1049)
        self.assertCleanTitles(m)
        self.conn.execute("UPDATE txn SET imported_at=?", (old,))
        with mock.patch.object(classify, "recurring", return_value=copy.deepcopy(rows)):
            a = alerts(build(self.env, self.conn))
        self.assertFalse([k for k in a if k.startswith(("splurge:", "recurring-"))])

    def test_recurring_new_and_price_change(self):
        seed(self.conn, [
            {"desc": "NEWSUB 1021", "cents": -1387, "posted": "2026-10-21", "category": "AI & software subs",
             "merchant": "NewSub"},
            {"desc": "STREAMCO 1023", "cents": -1049, "posted": "2026-10-23", "category": "Streaming & events",
             "merchant": "StreamCo"},
            {"desc": "CHEAPER CO 1022", "cents": -463, "posted": "2026-10-22", "category": "Streaming & events"},
            {"desc": "STEADY 1020", "cents": -742, "posted": "2026-10-20", "category": "Streaming & events",
             "merchant": "Steady"}])
        rows = [series("newsub", "NewSub", -1387, "2026-10-21", change="new"),
                series("streamco", "StreamCo", -1049, "2026-10-23", change="price", prev_cents=-549),
                # merchant not on the row: the alert finds it by date and amount
                series("cheaper", "Cheaper", -463, "2026-10-22", change="price", prev_cents=-571),
                series("steady", "Steady", -742, "2026-10-20"),                       # no change: nothing
                series("gone", "Gone", -742, "2026-08-20", change="removed", status="ended"),
                series("ghost", "Ghost", -1387, "2026-10-19", change="new")]          # no ledger row: nothing
        with mock.patch.object(classify, "recurring", return_value=copy.deepcopy(rows)):
            m = build(self.env, self.conn)
        a = alerts(m)

        def one(prefix, day):
            hit = [v for k, v in a.items() if k.startswith(prefix) and k.endswith(":" + day)]
            self.assertEqual(len(hit), 1, (prefix, day, sorted(a)))
            return hit[0]
        new = one("recurring-new:", "2026-10-21")
        self.assertEqual((new["severity"], new["kind"], new["notify"]), ("info", "event", True))
        self.assertEqual(new["detail"], "NewSub: $13.87 monthly, last 2026-10-21")
        up = one("recurring-price:", "2026-10-23")
        self.assertEqual((up["severity"], up["kind"], up["notify"]), ("warn", "event", True))   # a price increase
        self.assertEqual(up["detail"], "StreamCo: $5.49 → $10.49 on 2026-10-23")
        down = one("recurring-price:", "2026-10-22")
        self.assertEqual((down["severity"], down["kind"], down["notify"]), ("info", "event", True))  # cheaper
        self.assertEqual(down["detail"], "Cheaper: $5.71 → $4.63 on 2026-10-22")
        self.assertEqual(len([k for k in a if k.startswith("recurring-")]), 3)
        self.assertCleanTitles(m)

    def tax_model(self, quarters, reserve=None, today=TODAY):
        """build() with taxes.estimate fixed to `quarters`; reserve: the tax reserve account's balance."""
        est = {"year": 2026, "assumption": "test", "lines": {}, "federal_cents": 41900, "se_cents": 0,
               "state_local_cents": 0, "total_cents": 41900, "paid_cents": 0, "required_cents": 41900,
               "marginal_rate": 0.22, "notes": [], "quarters": quarters}
        b = self.env.budget()
        if reserve is not None:
            b["reserves"]["tax"]["account"] = "savings"
            with TempEnv(today=TODAY) as env:   # a fresh ledger per reserve balance
                conn = env.conn()
                checking_balance(conn, reserve, day="2026-10-20", account="savings")
                with mock.patch.object(taxes, "estimate", return_value=copy.deepcopy(est)):
                    m = build(env, conn, b, today)
                conn.close()
            return m
        with mock.patch.object(taxes, "estimate", return_value=copy.deepcopy(est)):
            return build(self.env, self.conn, b, today)

    def test_estimated_tax_due_within_14_days_vs_reserve(self):
        q = [{"due": "2026-09-15", "amount_cents": 10430, "paid_cents": 10430},
             {"due": "2026-11-05", "amount_cents": 31470, "paid_cents": 0}]          # due in 10 days
        covered = self.tax_model(q, reserve=35610)
        t = alerts(covered)["tax-deadline:2026-11-05"]
        self.assertEqual((t["severity"], t["kind"], t["notify"]), ("info", "state", False))   # the reserve covers it
        self.assertEqual(t["detail"], "due 2026-11-05: $314.70; reserve $356.10")
        short = alerts(self.tax_model(q, reserve=21870))["tax-deadline:2026-11-05"]
        self.assertEqual((short["severity"], short["notify"]), ("warn", True))              # the reserve is short
        self.assertEqual(short["detail"], "due 2026-11-05: $314.70; reserve $218.70")
        none = alerts(self.tax_model(q))["tax-deadline:2026-11-05"]
        self.assertEqual(none["severity"], "warn")                                          # no reserve account
        self.assertIn("reserve not opened", none["detail"])
        self.assertCleanTitles(covered)
        far = [{"due": "2026-11-20", "amount_cents": 31470, "paid_cents": 0}]               # 25 days out
        self.assertFalse([k for k in alerts(self.tax_model(far, reserve=21870)) if k.startswith("tax-deadline")])
        paid = [{"due": "2026-11-05", "amount_cents": 31470, "paid_cents": 31470}]          # already paid
        self.assertFalse([k for k in alerts(self.tax_model(paid)) if k.startswith("tax-deadline")])
        edge = [{"due": "2026-11-09", "amount_cents": 31470, "paid_cents": 0}]              # exactly 14 days
        self.assertIn("tax-deadline:2026-11-09", alerts(self.tax_model(edge)))

    def test_housekeeping_alerts(self):
        seed(self.conn, [{"desc": "MYSTERY 1", "cents": -730, "category": "Uncategorized"},
                         {"desc": "ODD ONE", "cents": -870, "tags": ["review"]},
                         {"account": "savings", "desc": "OLD SAVINGS ROW", "cents": -130, "posted": "2026-10-10"}])
        with self.conn:
            ledger.set_meta(self.conn, "simplefin_unmapped", json.dumps(["ACT-x", "ACT-y"]))
        with mock.patch.object(ingest, "failed_files", return_value=[{"name": "x.csv", "date": "2026-10-25"}]):
            m = build(self.env, self.conn)
        a = alerts(m)
        self.assertIn("1 row", a["uncategorized"]["detail"])
        self.assertIn("1 row", a["review"]["detail"])
        self.assertIn("2 account", a["simplefin-unmapped"]["detail"])
        self.assertEqual(a["failed-files"]["severity"], "warn")
        self.assertEqual(a["stale-data:savings"]["severity"], "warn")    # 16 days > stale_days 7
        self.assertNotIn("stale-data:checking", a)                       # 6 days
        self.assertCleanTitles(m)

    def test_simplefin_errors(self):
        self.assertNotIn("simplefin-errors", alerts(build(self.env, self.conn)))     # never pulled: no meta
        for v in (json.dumps({"count": 0, "errors": []}), "not json", json.dumps({"count": "x"})):
            with self.conn:
                ledger.set_meta(self.conn, "simplefin_errors", v)
            self.assertNotIn("simplefin-errors", alerts(build(self.env, self.conn)), v)
        with self.conn:
            ledger.set_meta(self.conn, "simplefin_errors", json.dumps(
                {"count": 2, "errors": ["Connection to Example Bank may need attention", "Example Broker: login needed"]}))
        m = build(self.env, self.conn)
        e = alerts(m)["simplefin-errors"]
        self.assertEqual((e["severity"], e["kind"], e["notify"]), ("warn", "state", True))
        self.assertEqual(e["title"], "SimpleFIN reported connection errors")
        self.assertIn("2 error(s)", e["detail"])
        self.assertIn("open SimpleFIN Bridge to fix the connection", e["detail"])
        self.assertNotIn("Example Bank", e["detail"])                     # bridge text stays out of the note
        self.assertCleanTitles(m)
        with self.conn:   # count missing: the errors list counts
            ledger.set_meta(self.conn, "simplefin_errors", json.dumps({"errors": ["x"]}))
        self.assertIn("1 error(s)", alerts(build(self.env, self.conn))["simplefin-errors"]["detail"])

    def test_simplefin_failing(self):
        def pull(stamp):   # each successful pull records one imports row with source 'simplefin'
            res = add_rows(self.conn, [], source="simplefin")
            self.conn.execute("UPDATE imports SET imported_at=? WHERE id=?", (stamp, res["import_id"]))

        m = build(self.env, self.conn)                     # util maps a SimpleFIN id on the brokerage account
        f = alerts(m)["simplefin-failing"]
        self.assertEqual((f["severity"], f["kind"], f["notify"]), ("warn", "state", True))
        self.assertEqual(f["detail"], "no successful pull recorded; check `journalctl --user -u finance-daily`")
        self.assertCleanTitles(m)
        pull("2026-10-23T06:00:04")                        # 3 days before the model's day: stale
        self.assertEqual(alerts(build(self.env, self.conn))["simplefin-failing"]["detail"],
                         "last successful pull 2026-10-23 (3 days ago); check `journalctl --user -u finance-daily`")
        pull("2026-10-27T06:00:02")                        # after the model's day: ignored
        self.assertIn("2026-10-23", alerts(build(self.env, self.conn))["simplefin-failing"]["detail"])
        pull("2026-10-24T18:00:03")                        # 2 days: within simplefin_stale_days (default 2)
        self.assertNotIn("simplefin-failing", alerts(build(self.env, self.conn)))
        b = self.env.budget()
        b["policy"]["simplefin_stale_days"] = 1
        self.assertIn("simplefin-failing", alerts(build(self.env, self.conn, b)))
        b["policy"]["simplefin_stale_days"] = 0
        self.assertNotIn("simplefin-failing", alerts(build(self.env, self.conn, b, today="2026-10-24")))
        rules = self.env.rules()                           # no SimpleFIN ids anywhere: never raised
        for key in rules["accounts"]:
            rules["accounts"][key]["simplefin"] = [] if key == "broker" else ""
        with TempEnv(today=TODAY) as env:
            conn = env.conn()
            self.assertNotIn("simplefin-failing", alerts(build(env, conn, rules=rules)))
            conn.close()


class InvoiceMatchTests(Base):
    def setUp(self):
        super().setUp()
        invoice(self.conn, "exampleco-2026-05", status="unknown", period=("2026-05-07", "2026-06-06"), sent_on=None)
        invoice(self.conn, "exampleco-2026-06", status="void", period=("2026-06-07", "2026-07-06"), sent_on="2026-07-08")
        invoice(self.conn, "exampleco-2026-07", status="draft", period=("2026-07-07", "2026-08-06"), sent_on=None)
        invoice(self.conn, "exampleco-2026-08", period=("2026-08-07", "2026-09-06"), sent_on="2026-09-08")
        invoice(self.conn, "exampleco-2026-09", period=("2026-09-07", "2026-10-06"), sent_on="2026-10-08")

    def pay(self, cents, day, desc="WIRE IN ORIG:EXAMPLE CLIENT", rule_id="contract"):
        res = seed(self.conn, [{"desc": f"{desc} {day}", "cents": cents, "posted": day, "kind": "income",
                                "category": "Contract income", "tax_class": "se", "rule_id": rule_id}])
        return self.conn.execute("SELECT fp FROM txn WHERE import_id=?", (res["import_id"],)).fetchone()[0]

    def match(self):
        return policy.match_invoices(self.conn, self.env.rules(), self.env.budget())

    def test_oldest_sent_first_and_untouched_void_unknown(self):
        before = invoices(self.conn)
        fp = self.pay(FEE, "2026-10-12")
        self.assertEqual(self.match(), {"matched": 1, "unallocated_cents": 0})
        inv = invoices(self.conn)
        self.assertEqual((inv["exampleco-2026-08"]["status"], inv["exampleco-2026-08"]["paid_on"],
                          inv["exampleco-2026-08"]["paid_cents"], inv["exampleco-2026-08"]["txn_fp"]),
                         ("paid", "2026-10-12", FEE, fp))
        for k in ("exampleco-2026-05", "exampleco-2026-06", "exampleco-2026-07", "exampleco-2026-09"):
            self.assertEqual(inv[k], before[k], k)

    def test_multi_invoice_wire_and_idempotency(self):
        fp = self.pay(2 * FEE, "2026-10-20")
        self.assertEqual(self.match()["matched"], 2)
        inv = invoices(self.conn)
        for k in ("exampleco-2026-08", "exampleco-2026-09"):
            self.assertEqual((inv[k]["status"], inv[k]["txn_fp"]), ("paid", fp))
        self.assertEqual(inv["exampleco-2026-07"]["status"], "draft")
        self.assertEqual(self.match(), {"matched": 0, "unallocated_cents": 0})
        self.assertEqual(invoices(self.conn), inv)

    def test_partial_then_completed_and_draft_after_sent(self):
        self.pay(207350, "2026-10-01")
        self.match()
        inv = invoices(self.conn)["exampleco-2026-08"]
        self.assertEqual((inv["status"], inv["paid_cents"], inv["paid_on"]), ("partial", 207350, None))
        # the rest of 08 + 09 + 07 (draft) + 213460 left over
        fp2 = self.pay((FEE - 207350) + FEE + FEE + 213460, "2026-10-22")
        res = self.match()
        inv = invoices(self.conn)
        self.assertEqual((inv["exampleco-2026-08"]["status"], inv["exampleco-2026-08"]["txn_fp"]), ("paid", fp2))
        self.assertEqual(inv["exampleco-2026-09"]["status"], "paid")
        self.assertEqual(inv["exampleco-2026-07"]["status"], "paid")
        self.assertEqual(res["unallocated_cents"], 213460)
        self.assertEqual((inv["exampleco-2026-05"]["status"], inv["exampleco-2026-06"]["status"]), ("unknown", "void"))
        self.assertEqual(self.match()["matched"], 0)
        self.assertEqual(invoices(self.conn), inv)

    def test_overridden_row_and_manual_paid(self):
        invoice(self.conn, "exampleco-2026-08", status="paid", sent_on="2026-09-08", paid_on="2026-09-30",
                paid_cents=FEE)                      # marked paid by hand, no txn_fp
        self.pay(FEE, "2026-10-02", desc="WIRE FROM CLIENT", rule_id="override:0")
        self.pay(FEE, "2026-10-25")
        self.match()
        inv = invoices(self.conn)
        self.assertEqual((inv["exampleco-2026-08"]["status"], inv["exampleco-2026-08"]["txn_fp"]), ("paid", None))
        self.assertEqual(inv["exampleco-2026-09"]["status"], "paid")
        self.assertEqual(inv["exampleco-2026-07"]["status"], "draft")


class Five29Tests(TitleChecks, Base):
    def five29(self, items, today=TODAY):
        with mock.patch.object(classify, "lines", fake_lines(items)):
            m = build(self.env, self.conn, today=today)
        return m["five29"], alerts(m)

    W = [line("2026-09-01", 103750, kind="transfer", category="529 withdrawal")]

    def test_statuses(self):
        q = [line("2026-09-05", -61870, tags=["529q"])]
        f, _ = self.five29(self.W + q + [line("2026-09-06", -52340, tags=["529q-or-credit"])])
        self.assertEqual((f["status"], f["withdrawals_cents"], f["qualified_cents"], f["credit_candidate_cents"]),
                         ("ok", 103750, 61870, 52340))
        self.assertIn("$104.60 left for the education credit", f["note"])     # 52340 - (103750 - 61870)
        f, _ = self.five29(self.W + q + [line("2026-09-07", -52340, split="pending")])
        self.assertEqual((f["status"], f["pending_cents"]), ("pending", 52340))
        f, _ = self.five29(self.W + q + [line("2026-09-07", -9870, split="pending")])
        self.assertEqual(f["status"], "short")
        self.assertEqual(f["balance_cents"], 5000000)

    def test_excess_alert_from_december(self):
        items = self.W + [line("2026-09-05", -61870, tags=["529q"])]
        self.assertNotIn("five29-excess:2026", self.five29(items, today="2026-11-30")[1])
        a = self.five29(items, today="2026-12-02")[1]
        self.assertEqual(a["five29-excess:2026"]["severity"], "warn")
        self.assertCleanTitles({"alerts": list(a.values())}, today="2026-12-02")


class ContributionTests(Base):
    def contrib(self, cents, kind="roth-ira", day="2026-03-01", year=2026):
        self.conn.execute("INSERT INTO contrib(fp, account, date, cents, tax_year, kind, source) VALUES(?,?,?,?,?,?,?)",
                          (M.sha1("c", cents, kind, day, year), "roth", day, cents, year, kind, "fidelity-history"))

    def item(self, m, kind):
        return next(i for i in m["contributions"]["items"] if i["kind"] == kind)

    def test_pace(self):
        m = build(self.env, self.conn)
        roth = self.item(m, "roth-ira")
        self.assertEqual((roth["pace"], roth["target_cents"], roth["deadline"], roth["limit_cents"]),
                         ("behind", IRA_LIMIT, "2027-04-15", IRA_LIMIT))
        a = alerts(m)
        self.assertNotIn("contribution-pace:roth-ira:2026", a)       # 529-funded: a rollover reminder, no cash pace
        self.assertEqual(a["roth-rollover:2026"]["severity"], "info")
        self.assertEqual(self.item(m, "solo401k")["pace"], "n/a")
        self.contrib(468730)                          # ~98.4% of the elapsed-time pace
        self.contrib(98437, year=2025)                # another tax year
        self.assertEqual(self.item(build(self.env, self.conn), "roth-ira")["pace"], "on")
        self.contrib(131840, kind="rollover-529-roth", day="2026-10-01")
        roth = self.item(build(self.env, self.conn), "roth-ira")
        self.assertEqual((roth["ytd_cents"], roth["pace"]), (468730 + 131840, "ahead"))

    def test_manual_entries_dated_today_or_earlier(self):
        b = self.env.budget()
        b["contribution"] = [{"date": dt.date(2026, 10, 1), "account": "roth", "cents": 468730, "tax_year": 2026,
                              "kind": "roth-ira"},
                             {"date": dt.date(2026, 11, 1), "account": "roth", "cents": 276310, "tax_year": 2026,
                              "kind": "roth-ira"}]
        roth = self.item(build(self.env, self.conn, b), "roth-ira")
        self.assertEqual((roth["ytd_cents"], roth["pace"]), (468730, "on"))


class MonthsAndRecurringTests(Base):
    def test_months_to_render(self):
        seed(self.conn, [{"desc": "OLD JUNE", "cents": -137, "posted": "2026-06-01", "imported_at": "2026-06-02T08:00:00"},
                         {"desc": "OLD SEPT", "cents": -142, "posted": "2026-09-10", "imported_at": "2026-09-11T08:00:00"},
                         {"desc": "NEW JULY", "cents": -151, "posted": "2026-07-15", "imported_at": "2026-10-26T06:00:00"}])
        self.assertEqual(policy.months_to_render(self.conn, M.to_date(TODAY)), ["2026-07", "2026-10"])
        self.conn.execute("UPDATE txn SET imported_at='2026-06-02T08:00:00'")
        self.assertEqual(policy.months_to_render(self.conn, M.to_date("2026-10-05")), ["2026-09", "2026-10"])
        self.assertEqual(policy.months_to_render(self.conn, M.to_date(TODAY), all_months=True),
                         ["2026-06", "2026-07", "2026-08", "2026-09", "2026-10"])

    def test_recurring_drops_dead_series_and_counts_active_only(self):
        rows = [{"id": "a", "merchant": "A", "cadence": "monthly", "last_cents": -1130, "last_date": "2026-10-10",
                 "status": "active", "change": None, "prev_cents": None, "monthly_equiv_cents": -1130, "biz": None, "count": 5},
                {"id": "b", "merchant": "B", "cadence": "annual", "last_cents": -13560, "last_date": "2026-03-01",
                 "status": "active", "change": None, "prev_cents": None, "monthly_equiv_cents": -1130, "biz": None, "count": 2},
                {"id": "c", "merchant": "C", "cadence": "monthly", "last_cents": -470, "last_date": "2026-08-01",
                 "status": "overdue", "change": None, "prev_cents": None, "monthly_equiv_cents": -470, "biz": None, "count": 4},
                {"id": "d", "merchant": "D", "cadence": "monthly", "last_cents": -730, "last_date": "2026-10-01",
                 "status": "variable", "change": None, "prev_cents": None, "monthly_equiv_cents": -730, "biz": None, "count": 6},
                {"id": "e", "merchant": "E", "cadence": "monthly", "last_cents": -940, "last_date": "2025-01-01",
                 "status": "overdue", "change": None, "prev_cents": None, "monthly_equiv_cents": -940, "biz": None, "count": 9}]
        with mock.patch.object(classify, "recurring", return_value=rows):
            rec = build(self.env, self.conn)["recurring"]
        self.assertEqual(rec["monthly_total_cents"], 2260)
        self.assertEqual([r["merchant"] for r in rec["items"]], ["A", "B", "D", "C"])


class VerifyTests(Base):
    def test_verify_categories_exclude_rules_and_split_parts(self):
        seed(self.conn, [
            {"desc": "STEAMGAMES X", "cents": -2970, "posted": "2026-10-03", "category": "Gaming", "rule_id": "games"},
            {"desc": "EXAMPLEAI* SUB", "cents": -19400, "posted": "2026-10-09", "category": "AI & software subs",
             "rule_id": "ai-sub", "biz": "biz"},
            {"desc": "EXAMPLE RENT", "cents": -97350, "posted": "2026-10-01", "category": "Housing", "rule_id": "rent"},
            {"desc": "STATE UNIV PYMNT 0914", "cents": -183410, "posted": "2026-09-14", "category": "Education",
             "rule_id": "tuition"}])                     # util's [[split]] row
        b = self.env.budget()
        b["verify"] = {"start": dt.date(2026, 9, 1), "end": dt.date(2026, 12, 31), "exclude": ["Housing"],
                       "exclude_rules": ["ai-sub", "tuition"], "tolerance": 1,
                       "categories": {"Gaming": 29.70, "AI & software subs": 0}}
        r = policy.verify_categories(self.conn, self.env.rules(), b)
        self.assertFalse(r["bad"], r["text"])
        self.assertNotIn("Car & travel", r["text"])           # the tuition split's parking part is excluded too
        self.assertNotIn("Housing  ", r["text"])
        b["verify"]["exclude_rules"] = ["tuition"]
        r = policy.verify_categories(self.conn, self.env.rules(), b)
        self.assertTrue(r["bad"])
        self.assertIn("$194.00", r["text"])
        b["verify"]["exclude_rules"] = ["ai-sub"]
        self.assertIn("Car & travel", policy.verify_categories(self.conn, self.env.rules(), b)["text"])

    def test_verify_categories_sources_and_accepted(self):
        seed(self.conn, [{"desc": "TACO PLACE S1", "cents": -2437, "posted": "2026-10-03", "category": "Dining & delivery"},
                         {"desc": "SKYHOP AI S1", "cents": -18645, "posted": "2026-10-04", "category": "Car & travel"}])
        seed(self.conn, [{"desc": "TACO PLACE SF", "cents": -1868, "posted": "2026-10-24", "category": "Dining & delivery"}],
             source="simplefin")                         # pulled after the last statement
        b = self.env.budget()
        b["verify"] = {"start": dt.date(2026, 10, 1), "end": dt.date(2026, 10, 31), "tolerance": 1,
                       "categories": {"Dining & delivery": 24.37, "Car & travel": 186.45}}
        verify = lambda: policy.verify_categories(self.conn, self.env.rules(), b)   # noqa: E731
        r = verify()
        self.assertTrue(r["bad"])                        # all sources: the SimpleFIN row counts too
        self.assertIn("sources: all", r["text"])
        self.assertIn("$43.05", r["text"])
        b["verify"]["sources"] = ["bofa-csv", "bofa-estmt", "bofa-yes"]
        r = verify()
        self.assertFalse(r["bad"], r["text"])
        self.assertIn("sources: bofa-csv, bofa-estmt, bofa-yes", r["text"])
        self.assertTrue(r["text"].endswith("categories: ok"), r["text"])
        b["verify"]["sources"] = "simplefin"             # a single source as a string
        self.assertIn("$18.68", verify()["text"])
        b["verify"]["sources"] = ["bofa-csv"]
        # explained residuals: ledger - expected - accepted within the tolerance passes, marked "accepted"
        b["verify"]["categories"] = {"Dining & delivery": 21.86, "Car & travel": 189.36}    # +2.51 and -2.91
        self.assertTrue(verify()["bad"])
        b["verify"]["accepted"] = {"Dining & delivery": {"amount": 2.51, "note": "a P2P dinner kept in Dining"},
                                   "Car & travel": {"amount": -2.91, "note": "unexplained; accepted"}}
        r = verify()
        self.assertFalse(r["bad"], r["text"])
        rows = {ln.split("  ")[1].strip(): ln for ln in r["text"].splitlines() if ln.startswith("  ") and "$" in ln}
        self.assertTrue(rows["Dining & delivery"].endswith("accepted $2.51: a P2P dinner kept in Dining"), rows)
        self.assertTrue(rows["Car & travel"].endswith("accepted -$2.91: unexplained; accepted"), rows)
        self.assertTrue(r["text"].endswith("categories: ok (2 accepted)"), r["text"])
        b["verify"]["accepted"]["Car & travel"] = -2.91   # a bare number: dollars without a note
        self.assertIn("accepted -$2.91: no note", verify()["text"])
        b["verify"]["accepted"]["Dining & delivery"]["amount"] = 7.42   # stale: no longer matches the ledger
        r = verify()
        self.assertTrue(r["bad"])
        self.assertIn("<- (accepted $7.42 no longer matches)", r["text"])
        self.assertTrue(r["text"].endswith("categories: 1 over tolerance (1 accepted)"), r["text"])

    def test_verify_balances_and_transfers(self):
        checking_balance(self.conn, 117350)
        seed(self.conn, [{"desc": "GROCERY V", "cents": -1563, "posted": "2026-10-20"},
                         {"desc": "Online payment to CRD 3333", "cents": -47360, "posted": "2026-10-21",
                          "kind": "spend", "category": "Household & Amazon"}])
        seed(self.conn, [{"account": "card", "desc": "PAYMENT FROM CHK", "cents": 47360, "posted": "2026-10-22",
                          "kind": "transfer", "category": "Internal transfer", "tags": ["internal"]}], source="bofa-estmt")
        add_statement(self.conn)
        b = self.env.budget()
        b["verify"]["balances"] = {"checking": {"date": dt.date(2026, 10, 20), "amount": 1157.87},
                                   "savings": {"date": dt.date(2026, 10, 20), "amount": 5},
                                   "card_statement": {"date": dt.date(2026, 10, 19), "amount": 473.60,
                                                      "due": dt.date(2026, 11, 13)}}
        out = policy.verify_balances(self.conn, self.env.rules(), b)
        self.assertTrue(out[0].endswith("ok"), out)
        self.assertTrue(out[1].endswith("MISMATCH"), out)
        self.assertTrue(out[2].endswith("ok"), out)
        tr = policy.transfer_report(self.conn, self.env.rules())
        self.assertTrue(tr["bad"])
        self.assertIn("1 card-payment row(s) classified as spend", tr["text"])
        self.assertIn("1 unpaired", tr["text"])


class ProjectionTests(Base):
    """The current tax year is projected to Dec 31: remaining scheduled payments plus open
    invoices; the cash-basis estimate stays as to_date_*."""

    def setUp(self):
        super().setUp()
        seed(self.conn, [
            {"account": "savings", "desc": "STATE UNIV STIPEND OCT", "cents": 291117, "posted": "2026-10-01",
             "kind": "income", "category": "Fellowship stipend", "tax_class": "fellowship", "rule_id": "stipend"},
            {"desc": "WIRE IN ORIG:EXAMPLE CLIENT AUG", "cents": FEE, "posted": "2026-10-12", "kind": "income",
             "category": "Contract income", "tax_class": "se", "rule_id": "contract"},
            {"desc": "EXAMPLEAI* SUB", "cents": -19400, "posted": "2026-10-09", "category": "AI & software subs",
             "merchant": "ExampleAI", "biz": "biz", "rule_id": "ai-sub"}])
        invoice(self.conn, "exampleco-2026-08", status="paid", paid_on="2026-10-12", paid_cents=FEE)
        invoice(self.conn, "exampleco-2026-09", period=("2026-09-07", "2026-10-06"), sent_on="2026-10-08")
        invoice(self.conn, "exampleco-2026-10", status="partial", period=("2026-10-07", "2026-11-06"), sent_on=None,
                paid_cents=103750)
        invoice(self.conn, "exampleco-2026-11", status="draft", period=("2026-11-07", "2026-12-06"), sent_on=None)
        invoice(self.conn, "exampleco-2026-12", status="draft", period=("2026-12-07", "2027-01-06"), sent_on=None)
        invoice(self.conn, "exampleco-2026-06", status="void", period=("2026-06-07", "2026-07-06"))
        invoice(self.conn, "exampleco-2026-05", status="unknown", period=("2026-05-07", "2026-06-06"), sent_on=None)

    def test_projected_headline_and_to_date(self):
        calls, real = [], taxes.estimate

        def spy(year, inc, budget, **kw):
            calls.append((int(year), dict(inc)))
            return real(year, inc, budget, **kw)
        with mock.patch.object(taxes, "estimate", side_effect=spy):
            m = build(self.env, self.conn)
        self.assertEqual({y for y, _ in calls}, {2026})             # current year only, nothing for 2025
        cash = min((i for _, i in calls), key=lambda i: i["se_gross_cents"])
        proj = max((i for _, i in calls), key=lambda i: i["se_gross_cents"])
        self.assertEqual((cash["fellowship_cents"], cash["se_gross_cents"]), (291117, FEE))
        self.assertEqual(proj["fellowship_cents"], 3 * 291117)      # + Nov 1 and Dec 1
        self.assertEqual(proj["se_gross_cents"], FEE + FEE + (FEE - 103750) + FEE)   # sent + partial + draft
        self.assertEqual(proj["biz_expense_cents"], cash["biz_expense_cents"])
        t, b = m["taxes"], self.env.budget()
        self.assertEqual(t["to_date_total_cents"], real(2026, cash, b)["total_cents"])
        self.assertEqual(t["total_cents"], real(2026, proj, b)["total_cents"])
        self.assertGreater(t["total_cents"], t["to_date_total_cents"])
        self.assertEqual(t["lines"]["schedule_c_gross"], proj["se_gross_cents"])
        self.assertEqual(t["to_date_lines"]["schedule_c_gross"], FEE)
        self.assertTrue(t["assumption"].endswith(
            "; projected: remaining Stipend payments and open invoices assumed received by Dec 31"), t["assumption"])
        self.assertEqual(t["reserve_target_cents"], t["total_cents"])   # no estimated payments made
        steps = {s["id"]: s for s in m["next_dollar"]}
        self.assertEqual(steps["tax-reserve"]["amount_cents"], t["total_cents"])
        net = proj["se_gross_cents"] - proj["biz_expense_cents"]
        solo = next(i for i in m["contributions"]["items"] if i["kind"] == "solo401k")
        self.assertEqual(solo["limit_cents"], taxes.solo401k_ceiling(net, 2026, b)["total_cents"])
        to_date = taxes.solo401k_ceiling(FEE - cash["biz_expense_cents"], 2026, b)["total_cents"]
        self.assertIn(f"({M.fmt_usd(to_date)} on income to date)", steps["solo401k"]["detail"])
        other = policy.tax_report(self.conn, self.env.rules(), b, 2027, M.to_date(TODAY))
        self.assertNotIn("projected", other["assumption"])
        self.assertEqual(other["total_cents"], other["to_date_total_cents"])

    def test_payment_due_later_this_month_unless_received_early(self):
        b = self.env.budget()
        b["income"][0]["day"] = 28                                   # the stipend stream, due 10-28
        notes = policy.tax_report(self.conn, self.env.rules(), b, 2026, M.to_date(TODAY))["notes"]
        self.assertIn("projected: Stipend, 2 more payment(s) of $2,911.17", notes)   # Oct's arrived 10-01
        self.conn.execute("UPDATE txn SET shadowed_by='hidden' WHERE desc_raw LIKE 'STATE UNIV STIPEND%'")
        notes = policy.tax_report(self.conn, self.env.rules(), b, 2026, M.to_date(TODAY))["notes"]
        self.assertIn("projected: Stipend, 3 more payment(s) of $2,911.17", notes)
        late = policy.tax_report(self.conn, self.env.rules(), b, 2026, M.to_date("2026-12-29"))
        self.assertTrue(late["assumption"].endswith("; projected: open invoices assumed received by Dec 31"))


class TaxScopeTests(TitleChecks, Base):
    """Tax items exist only for years with a [tax.<year>] table (util has 2026 and 2027): any other
    year is refused with a figure-free text and emits nothing anywhere."""
    REFUSAL_2025 = "Tax year 2025 is already handled and out of scope here (budget.toml has no [tax.2025] table)."

    def spies(self):
        calls, est, ceil = [], taxes.estimate, taxes.solo401k_ceiling

        def e(year, *a, **kw):
            calls.append(("estimate", int(year)))
            return est(year, *a, **kw)

        def s(net, year, *a, **kw):
            calls.append(("solo401k_ceiling", int(year)))
            return ceil(net, year, *a, **kw)
        return calls, mock.patch.object(taxes, "estimate", side_effect=e), mock.patch.object(taxes, "solo401k_ceiling", side_effect=s)

    def test_tax_report_refuses_a_year_without_a_table(self):
        seed(self.conn, [{"desc": "WIRE IN ORIG:EXAMPLE CLIENT 2025", "cents": FEE, "posted": "2025-11-14", "kind": "income",
                          "category": "Contract income", "tax_class": "se", "rule_id": "contract"}])
        calls, p1, p2 = self.spies()
        rules, b = self.env.rules(), self.env.budget()
        with p1, p2:
            t = policy.tax_report(self.conn, rules, b, 2025, M.to_date(TODAY))
        self.assertEqual(calls, [])                                   # nothing computed for 2025
        self.assertIs(t["out_of_scope"], True)
        self.assertEqual((t["year"], t["total_cents"], t["lines"], t["quarters"], t["next_due"]), (2025, None, {}, [], None))
        self.assertEqual(policy.report_text(t, "tax"), self.REFUSAL_2025 + "\n")   # the refusal only
        later = policy.report_text(policy.tax_report(self.conn, rules, b, 2028, M.to_date(TODAY)), "tax")
        self.assertEqual(later, "Tax year 2028 is out of scope: budget.toml has no [tax.2028] table.\n")
        for text in (policy.report_text(t, "tax"), later):
            self.assertIsNone(re.search(r"\$|\d[.,]\d", text))      # no figures
        with self.assertRaises(ValueError):
            policy.tax_inputs(self.conn, rules, b, 2025)
        self.assertIsInstance(policy.tax_inputs(self.conn, rules, b, 2026), dict)
        self.assertIn("Estimated taxes 2026", policy.report_text(policy.tax_report(self.conn, rules, b, 2026,
                                                                                    M.to_date(TODAY)), "tax"))
        b["tax"]["2027"]["prior_year"] = 2025                         # an out-of-scope prior year is never estimated
        calls, p1, p2 = self.spies()
        with p1, p2:
            policy.tax_report(self.conn, rules, b, 2027, M.to_date(TODAY))
        self.assertEqual({y for _, y in calls}, {2027})

    def test_model_for_an_unconfigured_year_emits_no_tax_items(self):
        seed(self.conn, [{"desc": "WIRE IN ORIG:EXAMPLE CLIENT 2025", "cents": FEE, "posted": "2025-11-14", "kind": "income",
                          "category": "Contract income", "tax_class": "se", "rule_id": "contract"}])
        self.conn.execute("INSERT INTO contrib(fp, account, date, cents, tax_year, kind, source) VALUES(?,?,?,?,?,?,?)",
                          ("c2025", "roth", "2025-06-02", 98437, 2025, "roth-ira", "fidelity-history"))
        b = self.env.budget()
        b["contrib"]["2025"] = {"roth_ira": 7500}
        calls, p1, p2 = self.spies()
        with p1, p2:
            m = build(self.env, self.conn, b, today="2025-12-15")
        self.assertEqual(calls, [])                                   # no estimate, no ceiling for 2025
        t = m["taxes"]
        self.assertIs(t["out_of_scope"], True)
        self.assertEqual((t["total_cents"], t["next_due"], t["quarters"], t["lines"]), (None, None, [], {}))
        self.assertEqual(t["notes"], [self.REFUSAL_2025])
        self.assertEqual((m["contributions"]["items"], m["contributions"]["out_of_scope"]), ([], True))
        f = m["five29"]
        self.assertEqual((f["status"], f["withdrawals_cents"], f["qualified_cents"], f["out_of_scope"]), ("n/a", None, None, True))
        self.assertFalse([k for k in alerts(m) if k.startswith(("tax-deadline", "contribution-pace", "five29-excess"))])
        steps = {s["id"]: s for s in m["next_dollar"]}
        for sid in ("tax-reserve", "roth", "solo401k"):
            self.assertEqual((steps[sid]["status"], steps[sid]["amount_cents"]), ("n/a", None), sid)
            self.assertNotIn("2025", steps[sid]["title"] + steps[sid]["detail"], sid)
        self.assertIsNone(next(lv for lv in m["levers"] if lv["id"] == "sched-c")["est_savings_cents"])
        for section, text in (("tax", self.REFUSAL_2025), ("contrib", "Contributions: this tax year is out of scope"),
                              ("529", "529: this tax year is out of scope")):
            self.assertEqual(policy.report_text(m, section), text + "\n", section)
        ytd = policy.report_text(m, "ytd")
        self.assertIn(self.REFUSAL_2025, ytd)
        self.assertNotIn("estimated tax", ytd)
        self.assertNotIn("529: withdrawals", ytd)
        js = render.json_payload(m, [])                               # the dashboard's data
        self.assertEqual((js["taxes"]["total_cents"], js["taxes"]["next_due"], js["taxes"]["quarters"]), (None, None, []))
        self.assertEqual(js["contributions"]["items"], [])
        self.assertIsNone(js["five29"]["withdrawals_cents"])
        daily = render.daily_text(m)                                  # the daily note renders, with no tax-year items
        self.assertNotIn("Roth IRA 2025", daily)
        self.assertNotIn("2025 estimated taxes", daily)
        json.dumps(m)
        self.assertCleanTitles(m, today="2025-12-15")

    def test_january_never_reaches_back_to_an_unconfigured_year(self):
        calls, p1, p2 = self.spies()
        with p1, p2:
            m = build(self.env, self.conn, today="2026-01-09")
        self.assertEqual({y for _, y in calls}, {2026})               # 2025 has no table: never estimated
        self.assertFalse(m["taxes"].get("out_of_scope"))
        self.assertEqual(m["taxes"]["year"], 2026)


class ReportTextTests(Base):
    def test_every_section_returns_text(self):
        checking_balance(self.conn, 117350)
        add_statement(self.conn)
        m = build(self.env, self.conn)
        mo = policy.build_month(self.conn, self.env.rules(), self.env.budget(), "2026-10")
        for section in policy.SECTIONS:
            for data in (m, sample_model()):
                self.assertIsInstance(policy.report_text(data, section), str, section)
        self.assertIn("Surplus", policy.report_text(mo, "month"))
        self.assertIn("Surplus", policy.report_text(sample_month(), "month"))
        tax = policy.tax_report(self.conn, self.env.rules(), self.env.budget(), 2027, M.to_date(TODAY))
        self.assertIn("Estimated taxes 2027", policy.report_text(tax, "tax"))
        self.assertIn("tracking, not advice", policy.report_text(m, "summary"))
        with self.assertRaises(ValueError):
            policy.report_text(m, "nope")


def seed_day_ledger(conn):
    """A ledger for day_metrics (TODAY = 2026-10-26). Balances: checking 250000 and savings 400000
    (csv_end 2026-09-30), card -47360 (stmt_new 2026-10-19), roth 516300 (holdings_total
    2026-10-20), broker (commingled, simplefin) and the 529 (owner unknown, manual) never count.
    Transaction data covers checking 2026-09-01..10-26, savings ..10-25 and card ..10-24.
    October spending: 10-02 1937 (refund netted), 10-03 2000 (card, before the statement), 10-09
    19400, 10-20 1500 (fee), 10-22 4730, 10-23 312 (interest charged), 10-25 1287; rent (Housing,
    covered) and transfers are not spending. September: the util [[split]] on 09-14 (Parking 28650
    + Tuition 47600; the amortized dining plan is covered) and 1000 on 09-25."""
    seed(conn, [
        {"desc": "STATE UNIV PYMNT", "cents": -183410, "posted": "2026-09-14", "category": "Education"},
        {"desc": "GROCERY A", "cents": -1000, "posted": "2026-09-25"},
        {"desc": "STATE UNIV STIPEND", "cents": 291117, "posted": "2026-10-01", "account": "savings", "kind": "income",
         "category": "Fellowship stipend", "rule_id": "stipend"},
        {"desc": "TACO PLACE 1", "cents": -2437, "posted": "2026-10-02", "category": "Dining & delivery"},
        {"desc": "GROCERY REFUND", "cents": 500, "posted": "2026-10-02", "kind": "refund"},
        {"desc": "GROCERY B", "cents": -2000, "posted": "2026-10-03", "account": "card"},
        {"desc": "EXAMPLE RENT", "cents": -120000, "posted": "2026-10-05", "category": "Housing"},
        {"desc": "EXAMPLEAI* SUB", "cents": -19400, "posted": "2026-10-09", "category": "AI & software subs", "biz": "biz"},
        {"desc": "transfer to SAV 2222", "cents": -50000, "posted": "2026-10-10", "kind": "transfer",
         "category": "Internal transfer", "tags": ["internal"]},
        {"desc": "transfer from CHK 1111", "cents": 50000, "posted": "2026-10-10", "account": "savings",
         "kind": "transfer", "category": "Internal transfer", "tags": ["internal"]},
        {"desc": "Wire Transfer Fee", "cents": -1500, "posted": "2026-10-20", "kind": "fee", "category": "Interest, BNPL, fees"},
        {"desc": "STEAMGAMES", "cents": -4730, "posted": "2026-10-22", "account": "card", "category": "Gaming"},
        {"desc": "INTEREST CHARGED", "cents": -312, "posted": "2026-10-23", "account": "card", "kind": "interest",
         "category": "Interest, BNPL, fees"},
        {"desc": "TACO PLACE 2", "cents": -1287, "posted": "2026-10-25", "category": "Dining & delivery"},
    ], windows={"checking": ("2026-09-01", "2026-10-26"), "savings": ("2026-09-01", "2026-10-25"),
                "card": ("2026-09-01", "2026-10-24")},
        balances=[M.Balance("checking", "2026-09-30", 250000, "csv_end", "bofa-csv"),
                  M.Balance("savings", "2026-09-30", 400000, "csv_end", "bofa-csv")])
    add_statement(conn)
    add_rows(conn, [], source="simplefin", balances=[
        M.Balance("broker", "2026-10-25", 1229813, "simplefin", "simplefin"),
        M.Balance("broker", "2026-10-26", 1234500, "simplefin", "simplefin"),
        M.Balance("roth", "2026-10-20", 516300, "holdings_total", "fidelity-positions")])


DAY_KEYS = ["day", "net_worth_cents", "cash_cents", "card_cents", "invested_cents", "spent_cents", "spent_mtd_cents",
            "complete"]
OCT_SPENT = {"2026-10-02": 1937, "2026-10-03": 2000, "2026-10-09": 19400, "2026-10-20": 1500, "2026-10-22": 4730,
             "2026-10-23": 312, "2026-10-25": 1287}


class DayMetricsTests(Base):
    def setUp(self):
        super().setUp()
        self.rules, self.b = self.env.rules(), self.env.budget()

    def dm(self, day, rules=None, budget=None, conn=None):
        return policy.day_metrics(conn or self.conn, rules or self.rules, budget or self.b, M.to_date(day))

    def test_agrees_with_build_model_on_its_day(self):
        seed_day_ledger(self.conn)
        m = build(self.env, self.conn)
        dm = self.dm(TODAY)
        self.assertEqual(list(dm), DAY_KEYS)
        mine = [a for a in m["accounts"] if a["owner"] == "self" and a["cents"] is not None]
        self.assertEqual(dm["net_worth_cents"], m["networth"]["yours_cents"])
        self.assertEqual(m["networth"]["series"][-1], [TODAY, dm["net_worth_cents"]])
        self.assertEqual(dm["cash_cents"], sum(a["cents"] for a in mine if a["kind"] in ("checking", "savings")))
        self.assertEqual(dm["cash_cents"], render.json_payload(m, [])["kpi"]["cash_cents"])   # the dashboard KPI
        self.assertEqual(dm["card_cents"], -sum(a["cents"] for a in mine if a["kind"] == "credit"))
        self.assertEqual(dm["invested_cents"], sum(i["value_cents"] for i in m["investments"] if i["owner"] == "self"))
        self.assertEqual(dm["spent_mtd_cents"], m["month"]["spent_cents"])                    # the embed's MTD total
        self.assertEqual(dm, {"day": TODAY, "net_worth_cents": 55876 + 741117 - 52402 + 516300, "cash_cents": 796993,
                              "card_cents": 52402, "invested_cents": 516300, "spent_cents": 0,
                              "spent_mtd_cents": sum(OCT_SPENT.values()), "complete": False})
        # a month that is over: the month model and a model rendered on its last day agree too
        sep = self.dm("2026-09-30")["spent_mtd_cents"]
        self.assertEqual(sep, 28650 + 47600 + 1000)
        self.assertEqual(sep, policy.build_month(self.conn, self.rules, self.b, "2026-09")["spent_cents"])
        self.assertEqual(sep, build(self.env, self.conn, today="2026-09-30")["month"]["spent_cents"])

    def test_spent_per_day_sums_to_the_month_to_date(self):
        seed_day_ledger(self.conn)
        running, d = 0, dt.date(2026, 10, 1)
        while d <= M.to_date(TODAY):
            got = self.dm(d)
            self.assertEqual(got["spent_cents"], OCT_SPENT.get(d.isoformat(), 0), d)
            running += got["spent_cents"]
            self.assertEqual(got["spent_mtd_cents"], running, d)
            d += policy.DAY
        self.assertEqual(self.dm("2026-09-14")["spent_cents"], 28650 + 47600)     # the split's parts
        # amortized lines count on the 1st of each month, like the embed (once the category is not covered)
        b = self.budget()
        b["budget"]["covered"]["categories"] = ["Housing"]
        self.assertEqual(self.dm("2026-10-01", budget=b)["spent_cents"], 107160 // 4)
        self.assertEqual(self.dm(TODAY, budget=b)["spent_mtd_cents"],
                         build(self.env, self.conn, budget=b)["month"]["spent_cents"])

    def test_balances_as_of_the_day_and_unknowns(self):
        seed_day_ledger(self.conn)
        # card and roth have no anchor before 10-19 / 10-20 yet: their figures and net worth are unknown
        self.assertEqual(self.dm("2026-10-15"), {
            "day": "2026-10-15", "net_worth_cents": None, "cash_cents": 250000 - 2437 + 500 - 120000 - 19400 - 50000
            + 400000 + 291117 + 50000, "card_cents": None, "invested_cents": None, "spent_cents": 0,
            "spent_mtd_cents": 1937 + 2000 + 19400, "complete": True})
        self.assertEqual(self.dm("2026-10-20"), {
            "day": "2026-10-20", "net_worth_cents": 57163 + 741117 - 47360 + 516300, "cash_cents": 57163 + 741117,
            "card_cents": 47360, "invested_cents": 516300, "spent_cents": 1500, "spent_mtd_cents": 24837,
            "complete": True})
        self.assertTrue(self.dm("2026-10-24")["complete"])
        self.assertFalse(self.dm("2026-10-25")["complete"])            # card data ends 10-24
        # past every account's data: balances carry forward, spending is unknown
        after = self.dm("2026-10-27")
        self.assertEqual((after["spent_cents"], after["spent_mtd_cents"], after["complete"]), (None, None, False))
        self.assertEqual(after["net_worth_cents"], self.dm(TODAY)["net_worth_cents"])
        # yours only: the commingled broker counts once it is marked yours
        rules = self.env.rules()
        rules["accounts"]["broker"]["owner"] = "self"
        got = self.dm(TODAY, rules=rules)
        self.assertEqual(got["invested_cents"], 516300 + 1234500)
        self.assertEqual(got["net_worth_cents"], self.dm(TODAY)["net_worth_cents"] + 1234500)

    def test_a_day_before_any_data(self):
        nones = {"net_worth_cents": None, "cash_cents": None, "card_cents": None, "invested_cents": None,
                 "spent_cents": None, "spent_mtd_cents": None, "complete": False}
        self.assertEqual(self.dm(TODAY), {"day": TODAY, **nones})                 # empty ledger
        seed_day_ledger(self.conn)
        self.assertEqual(self.dm("2026-08-15"), {"day": "2026-08-15", **nones})

    def test_readonly_json_and_day_types(self):
        seed_day_ledger(self.conn)
        ro = ledger.connect(self.env.paths.db, readonly=True)
        self.addCleanup(ro.close)
        got = self.dm("2026-10-20", conn=ro)
        self.assertEqual(got, self.dm("2026-10-20"))
        self.assertEqual(json.loads(json.dumps(got)), got)
        self.assertEqual(policy.day_metrics(ro, self.rules, self.b, "2026-10-20"), got)


if __name__ == "__main__":
    unittest.main()
