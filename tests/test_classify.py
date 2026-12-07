"""classify.py: rule order and filters, sign-aware kinds, overrides, 529q windows, splurge,
fallback merchants, split/amortized report lines, recurring-series detection, idempotency.
Synthetic data only (SAMPLE_RULES / SAMPLE_BUDGET plus fake extras)."""
import copy
import tomllib
import unittest

from util import SAMPLE_RULES, TempEnv, add_rows, make_txn
import classify
import ledger
import model as M

TODAY = "2026-10-26"


def rules_with(prepend: str = "", extra: str = "") -> dict:
    """SAMPLE_RULES with the [[rule]]s of `prepend` placed first (rule order matters) and the
    tables of `extra` ([[override]], [[split]], [recurring.*]) appended."""
    rules = tomllib.loads(SAMPLE_RULES + "\n" + extra)
    if prepend:
        rules["rule"] = tomllib.loads(prepend)["rule"] + rules["rule"]
    return rules


def charges(desc: str, dates: list[str], cents=-1487) -> list:
    amounts = cents if isinstance(cents, list) else [cents] * len(dates)
    return [make_txn(posted=d, cents=c, desc=desc) for d, c in zip(dates, amounts)]


class Case(unittest.TestCase):
    def setUp(self):
        self.env = TempEnv(today=TODAY)
        self.env.__enter__()
        self.addCleanup(self.env.__exit__, None, None, None)
        self.conn = self.env.conn()
        self.addCleanup(self.conn.close)
        self.rules, self.budget = self.env.rules(), self.env.budget()

    def load(self, txns, rules=None, budget=None, **kw) -> dict:
        """Import txns as one file, categorize, return {desc_raw: row}."""
        add_rows(self.conn, txns, **kw)
        self.res = classify.categorize(self.conn, rules or self.rules, budget or self.budget)
        return self.rows()

    def rows(self) -> dict:
        return {r["desc_raw"]: dict(r) for r in self.conn.execute("SELECT * FROM txn ORDER BY id")}


FILTER_RULES = """
[[rule]]
id = "acct"
match = 'ACCTTEST'
account = "card"
kind = "spend"
category = "Acct"

[[rule]]
id = "acct-list"
match = 'ACCTTEST'
account = ["savings", "broker"]
kind = "spend"
category = "AcctList"

[[rule]]
id = "in"
match = 'SIGNTEST'
sign = "in"
kind = "income"
category = "SignIn"
tax_class = "none"

[[rule]]
id = "out"
match = 'SIGNTEST'
sign = "out"
kind = "spend"
category = "SignOut"

[[rule]]
id = "small"
match = 'SIZETEST'
max = 12.37
kind = "spend"
category = "Small"

[[rule]]
id = "big"
match = 'SIZETEST'
min = 143
kind = "spend"
category = "Big"

[[rule]]
id = "march"
match = 'DATETEST'
from = 2026-03-01
to = 2026-03-31
kind = "spend"
category = "March"
"""


class RuleTests(Case):
    def test_first_match_wins(self):
        rows = self.load([make_txn(cents=-1471, desc="TACO PLACE GROCERY AISLE")])
        self.assertEqual(rows["TACO PLACE GROCERY AISLE"]["rule_id"], "grocery")     # 'grocery' precedes 'dining'
        rules = rules_with(prepend="""
[[rule]]
id = "first"
match = 'taco place'
kind = "spend"
category = "Dining & delivery"
merchant = "First"
""")
        res = classify.categorize(self.conn, rules, self.budget)
        r = self.rows()["TACO PLACE GROCERY AISLE"]
        self.assertEqual((r["rule_id"], r["category"], r["merchant"]), ("first", "Dining & delivery", "First"))
        self.assertEqual(res["changed"], 1)

    def test_filters(self):
        rows = self.load([
            make_txn(account="card", desc="ACCTTEST A"),
            make_txn(account="savings", desc="ACCTTEST B"),
            make_txn(account="checking", desc="ACCTTEST C"),
            make_txn(cents=641, desc="SIGNTEST A"),
            make_txn(cents=-641, desc="SIGNTEST B"),
            make_txn(cents=-1237, desc="SIZETEST A"),
            make_txn(cents=-1238, desc="SIZETEST B"),
            make_txn(cents=-14299, desc="SIZETEST C"),
            make_txn(cents=-14300, desc="SIZETEST D"),
            make_txn(cents=26843, desc="SIZETEST E"),
            make_txn(posted="2026-03-03", date="2026-03-01", desc="DATETEST A"),
            make_txn(posted="2026-04-02", date="2026-03-31", desc="DATETEST B"),
            make_txn(posted="2026-03-01", date="2026-02-28", desc="DATETEST C"),
            make_txn(posted="2026-04-01", desc="DATETEST D"),
        ], rules=rules_with(prepend=FILTER_RULES))
        self.assertEqual({d: r["rule_id"] for d, r in rows.items()}, {
            "ACCTTEST A": "acct", "ACCTTEST B": "acct-list", "ACCTTEST C": None,
            "SIGNTEST A": "in", "SIGNTEST B": "out",
            "SIZETEST A": "small", "SIZETEST B": None, "SIZETEST C": None, "SIZETEST D": "big", "SIZETEST E": "big",
            "DATETEST A": "march", "DATETEST B": "march", "DATETEST C": None, "DATETEST D": None})
        self.assertEqual((rows["SIGNTEST A"]["kind"], rows["SIGNTEST A"]["tax_class"]), ("income", "none"))
        self.assertEqual(rows["SIZETEST E"]["kind"], "refund")         # spend rule, money in
        self.assertEqual(rows["ACCTTEST C"]["category"], "Uncategorized")

    def test_sign_aware_kinds(self):
        rules = rules_with(prepend="""
[[rule]]
id = "returns"
match = 'RETURNCO'
kind = "refund"
category = "Household & Amazon"
merchant = "ReturnCo"
""")
        rows = self.load([make_txn(cents=-1382, desc="TACO PLACE 10/24"), make_txn(cents=1382, desc="TACO PLACE REFUND"),
                          make_txn(cents=2137, desc="RETURNCO CREDIT"), make_txn(cents=-2137, desc="RETURNCO CHARGE")],
                         rules=rules)
        self.assertEqual({d: (r["kind"], r["category"], r["merchant"]) for d, r in rows.items()}, {
            "TACO PLACE 10/24": ("spend", "Dining & delivery", "Taco Place"),
            "TACO PLACE REFUND": ("refund", "Dining & delivery", "Taco Place"),
            "RETURNCO CREDIT": ("refund", "Household & Amazon", "ReturnCo"),
            "RETURNCO CHARGE": ("spend", "Household & Amazon", "ReturnCo")})

    def test_rule_fields_and_rule_by_id(self):
        rules = rules_with(prepend="""
[[rule]]
id = "no-merchant"
match = 'WIDGET WORLD'
kind = "spend"
category = "Household & Amazon"
""")
        rows = self.load([
            make_txn(account="savings", cents=341773, desc="WIRE IN REF ORIG:EXAMPLE CLIENT"),
            make_txn(cents=-19687, desc="EXAMPLEAI* SUB 10/09"),
            make_txn(cents=-5161, desc="Online Banking transfer to CHK 9999 Conf A"),
            make_txn(cents=-2647, desc="WIDGET WORLD #123 SPRINGFIELD IL"),
        ], rules=rules)
        w = rows["WIRE IN REF ORIG:EXAMPLE CLIENT"]
        self.assertEqual((w["kind"], w["category"], w["merchant"], w["tax_class"], w["rule_id"]),
                         ("income", "Contract income", "Example client", "se", "contract"))
        self.assertEqual(classify.rule_by_id(rules, w["rule_id"])["client"], "exampleco")
        ai = rows["EXAMPLEAI* SUB 10/09"]
        self.assertEqual((ai["biz"], ai["recurring_id"], ai["tags"]), ("biz", "exampleai", ""))
        self.assertEqual(classify.rule_by_id(rules, ai["rule_id"])["recurring"], "monthly")
        ext = rows["Online Banking transfer to CHK 9999 Conf A"]
        self.assertEqual((ext["kind"], ext["category"], ext["tags"]), ("transfer", "External transfer", "external"))
        self.assertEqual(rows["WIDGET WORLD #123 SPRINGFIELD IL"]["merchant"], "Widget World")   # rule without merchant
        for rid in (None, "", "override:0", "no-such-rule"):
            self.assertIsNone(classify.rule_by_id(rules, rid))


class OverrideTests(Case):
    def test_override_applies_and_is_idempotent(self):
        rows = self.load([
            make_txn(posted="2025-06-17", date="2025-06-16", cents=-87340, desc="Zelle to Parent for PC"),
            make_txn(posted="2025-06-16", date="2025-06-14", cents=-87340, desc="Zelle to Parent again"),
            make_txn(posted="2025-06-16", cents=-87339, desc="Zelle to Parent other"),
            make_txn(account="savings", posted="2025-06-16", cents=-87340, desc="Zelle to Parent sav"),
        ])
        for d in ("Zelle to Parent for PC", "Zelle to Parent again"):          # by date, by posted
            r = rows[d]
            self.assertEqual((r["kind"], r["category"], r["merchant"], r["rule_id"], r["tags"]),
                             ("spend", "Tech & gadgets", "PC", "override:0", "splurge"))
        for d in ("Zelle to Parent other", "Zelle to Parent sav"):             # cents, account differ
            self.assertEqual((rows[d]["category"], rows[d]["rule_id"]), ("Uncategorized", None))
        again = classify.categorize(self.conn, self.rules, self.budget)
        self.assertEqual((again["changed"], again["by_rule"]), (0, {"override:0": 2}))
        self.assertEqual(self.rows(), rows)

    def test_override_rule_id_only_when_it_changes_something(self):
        rules = rules_with(extra="""
[[override]]
account = "checking"
match = 'GROCERY STORE'
set = { category = "Household & Amazon", note = "same as the rule" }

[[override]]
cents = -4321
match = 'GROCERY'
set = { tags = ["review"], biz = "biz?" }
""")
        rows = self.load([make_txn(cents=-1234, desc="GROCERY STORE 10/01"),
                          make_txn(cents=-4321, desc="GROCERY OUTLET 10/02")], rules=rules)
        self.assertEqual(rows["GROCERY STORE 10/01"]["rule_id"], "grocery")
        r = rows["GROCERY OUTLET 10/02"]
        self.assertEqual((r["rule_id"], r["tags"], r["biz"], r["category"], r["merchant"]),
                         ("override:2", "review", "biz?", "Household & Amazon", "Grocery"))


class TagTests(Case):
    def test_529q_window(self):
        dates = {"EXAMPLE RENT A": ("2026-01-01", "2026-01-01"), "EXAMPLE RENT B": ("2026-05-31", "2026-06-01"),
                 "EXAMPLE RENT C": ("2026-06-01", "2026-06-01"), "EXAMPLE RENT D": ("2026-08-19", "2026-08-20"),
                 "EXAMPLE RENT E": ("2026-08-20", "2026-08-21"), "EXAMPLE RENT F": ("2025-12-31", "2026-01-02")}
        rows = self.load([make_txn(date=d, posted=p, cents=-142867, desc=k) for k, (d, p) in dates.items()])
        self.assertEqual({k: r["tags"] for k, r in rows.items()}, {
            "EXAMPLE RENT A": "529q", "EXAMPLE RENT B": "529q", "EXAMPLE RENT C": "",
            "EXAMPLE RENT D": "", "EXAMPLE RENT E": "529q", "EXAMPLE RENT F": ""})   # the transaction date decides
        no_windows = copy.deepcopy(self.budget)
        del no_windows["enrollment"]
        self.assertEqual(classify.categorize(self.conn, self.rules, no_windows)["changed"], 3)
        self.assertEqual({r["tags"] for r in self.rows().values()}, {""})

    def test_splurge_and_exclusions(self):
        rules = rules_with(prepend="""
[[rule]]
id = "gadget-biz"
match = 'BIZGADGET'
kind = "spend"
category = "Tech & gadgets"
merchant = "Gadget shop"
biz = "biz?"

[[rule]]
id = "gadget-exempt"
match = 'EXEMPTGADGET'
kind = "spend"
category = "Tech & gadgets"
merchant = "Gadget shop"
tags = ["splurge-exempt"]
""")
        budget = copy.deepcopy(self.budget)
        budget["policy"]["discretionary"].append("Housing")         # the exclude list still wins
        rows = self.load([
            make_txn(cents=-23149, desc="STEAMGAMES BIG"),
            make_txn(cents=-17500, desc="STEAMGAMES EXACT"),        # not above the threshold
            make_txn(cents=-17501, desc="TACO PLACE FEAST"),
            make_txn(cents=23149, desc="STEAMGAMES REFUND"),        # refund, not spend
            make_txn(cents=-23149, desc="STREAMCO BUNDLE"),         # monthly recurring hint
            make_txn(cents=-41873, desc="BIZGADGET"),               # biz set
            make_txn(cents=-41873, desc="EXEMPTGADGET"),            # splurge-exempt
            make_txn(cents=-138462, posted="2026-09-01", desc="EXAMPLE RENT BIG"),   # excluded category
            make_txn(cents=-41873, desc="MYSTERY SHOP"),            # Uncategorized is not discretionary
        ], rules=rules, budget=budget)
        self.assertEqual({k: r["tags"] for k, r in rows.items()}, {
            "STEAMGAMES BIG": "gamestore,splurge", "STEAMGAMES EXACT": "gamestore", "TACO PLACE FEAST": "splurge",
            "STEAMGAMES REFUND": "gamestore", "STREAMCO BUNDLE": "", "BIZGADGET": "",
            "EXEMPTGADGET": "splurge-exempt", "EXAMPLE RENT BIG": "529q", "MYSTERY SHOP": ""})


class FallbackTests(Case):
    def test_uncategorized_fallback(self):
        rows = self.load([make_txn(cents=-817, desc="SNACK SHOP 10/01"), make_txn(cents=389, desc="MYSTERY CREDIT"),
                          make_txn(cents=-1234, desc="GROCERY STORE 10/01")])
        r = rows["SNACK SHOP 10/01"]
        self.assertEqual({k: r[k] for k in classify.DERIVED}, {
            "kind": "spend", "category": "Uncategorized", "merchant": "Snack Shop", "biz": None, "tags": "",
            "recurring_id": None, "tax_class": None, "rule_id": None})
        self.assertEqual((rows["MYSTERY CREDIT"]["kind"], rows["MYSTERY CREDIT"]["merchant"]), ("refund", "Mystery Credit"))
        self.assertEqual((self.res["rows"], self.res["uncategorized"], self.res["by_rule"]), (3, 2, {"grocery": 1}))

    def test_clean_merchant(self):
        cases = {
            # digits are the fake ones of util.py: `finance check --privacy` substring-matches real last-4s
            "CHECKCARD 1111 SNACK SHOP SPRINGFIELD IL 99999999999999999999999": "Snack Shop",
            "TACO PLACE 10/24 PURCHASE": "Taco Place",
            "MOBILE PURCHASE 1111 SQ *COFFEE BAR #12 SPRINGFIELD IL": "Coffee Bar",
            "TST* NOODLE BAR 123 SPRINGFIELD IL": "Noodle Bar",
            "ONLINE POS CORNER BOOKS AND MORE": "Corner Books And",
            "EXAMPLESTORE MKTPL*AB1CD2EF3 Examplestore.com/bill WA": "Examplestore Mktpl",
            "WIDGETCO DES:DIRECT DEP ID:ABC123 INDN:TEST PERSON CO ID:XYZ PPD": "Widgetco",
            "VIDEOCO.COM 800-555-5555 CA": "Videoco.com",
            "99999999": "Unknown",
        }
        for raw, want in cases.items():
            self.assertEqual(classify.clean_merchant(M.mask_digits(raw)), want, raw)

    def test_shadowed_rows_are_categorized_but_not_counted(self):
        add_rows(self.conn, [make_txn(posted="2026-10-05", cents=-683, desc="SNACK SHOP YES", source="bofa-yes")],
                 source="bofa-yes", windows={"checking": ("2026-01-01", "2026-12-31")})
        rows = self.load([make_txn(posted="2026-10-05", cents=-683, desc="SNACK SHOP CSV")],
                         windows={"checking": ("2026-10-01", "2026-10-31")})
        self.assertEqual([r["desc_raw"] for r in ledger.visible(self.conn)], ["SNACK SHOP CSV"])
        self.assertEqual({r["category"] for r in rows.values()}, {"Uncategorized"})     # the hidden row too
        self.assertEqual((self.res["rows"], self.res["uncategorized"]), (2, 1))


class CategorizeTests(Case):
    TXNS = [("GROCERY STORE 10/01", -1234), ("TACO PLACE 10/02", -1563), ("SNACK SHOP", -999), ("STREAMCO", -549)]

    def add(self):
        add_rows(self.conn, [make_txn(cents=c, desc=d) for d, c in self.TXNS])

    def snapshot(self):
        return [tuple(r) for r in self.conn.execute("SELECT * FROM txn ORDER BY id")]

    def test_dry_run_writes_nothing(self):
        self.add()
        before = self.snapshot()
        res = classify.categorize(self.conn, self.rules, self.budget, dry=True)
        self.assertEqual(res, {"rows": 4, "changed": 4, "uncategorized": 1,
                               "by_rule": {"dining": 1, "grocery": 1, "streaming": 1}})
        self.assertEqual(self.snapshot(), before)
        ro = ledger.connect(self.env.paths.db, readonly=True)         # `finance categorize --dry-run`
        self.addCleanup(ro.close)
        self.assertEqual(classify.categorize(ro, self.rules, self.budget, dry=True), res)

    def test_second_run_changes_nothing(self):
        self.add()
        first = classify.categorize(self.conn, self.rules, self.budget)
        self.assertEqual(first["changed"], 4)
        written = self.snapshot()
        self.assertEqual(classify.categorize(self.conn, self.rules, self.budget), {**first, "changed": 0})
        self.assertEqual(self.snapshot(), written)
        rules = copy.deepcopy(self.rules)
        next(r for r in rules["rule"] if r["id"] == "dining")["category"] = "Food out"
        self.assertEqual(classify.categorize(self.conn, rules, self.budget)["changed"], 1)

    def test_config_errors_are_data_free(self):
        self.add()
        bad = {
            "regex": rules_with(prepend="[[rule]]\nid = \"bad\"\nmatch = '(ZZSECRETPATTERN'\ncategory = \"X\"\n"),
            "kind": rules_with(prepend="[[rule]]\nid = \"bad\"\nmatch = 'ZZSECRETPATTERN'\nkind = \"splurge\"\n"),
            "dup id": rules_with(prepend="[[rule]]\nid = \"grocery\"\nmatch = 'ZZSECRETPATTERN'\n"),
            "override without conditions": rules_with(extra="[[override]]\nset = { category = \"ZZSECRETPATTERN\" }\n"),
            "split without cents": rules_with(extra="[[split]]\naccount = \"checking\"\ndate = 2026-01-01\n"
                                                    "match = 'ZZSECRETPATTERN'\n"),
            "recurring status": rules_with(extra="[recurring.\"ZZSECRETPATTERN\"]\nstatus = \"paused\"\n"),
        }
        before = self.snapshot()
        for name, rules in bad.items():
            with self.assertRaises(ValueError, msg=name) as cm:
                classify.categorize(self.conn, rules, self.budget)
            self.assertNotIn("ZZSECRETPATTERN", str(cm.exception), name)
        self.assertEqual(self.snapshot(), before)


LINE_KEYS = {"fp", "account", "date", "posted", "cents", "kind", "category", "merchant", "biz", "tags", "tax_class",
             "desc", "recurring_id", "rule_id", "split", "amortized"}


class LinesTests(Case):
    def lines(self, start, end, by="date", rules=None):
        return classify.lines(self.conn, rules or self.rules, self.budget, start, end, by=by)

    def test_plain_line_and_window(self):
        self.load([make_txn(posted="2026-10-02", date="2026-09-30", cents=-1234, desc="GROCERY STORE 09/30")])
        (line,) = self.lines("2026-09-01", "2026-09-30")
        self.assertEqual(set(line), LINE_KEYS)
        self.assertEqual((line["category"], line["merchant"], line["tags"], line["desc"], line["split"], line["amortized"]),
                         ("Household & Amazon", "Grocery", [], "GROCERY STORE 09/30", None, False))
        self.assertEqual(self.lines("2026-10-01", "2026-10-31"), [])
        self.assertEqual([x["fp"] for x in self.lines("2026-10-01", "2026-10-31", by="posted")], [line["fp"]])

    def test_split_final_parts_and_amortization(self):
        rows = self.load([make_txn(posted="2026-09-15", date="2026-09-14", cents=-183410, desc="STATE UNIV PYMNT WEB"),
                          make_txn(posted="2026-09-15", date="2026-09-14", cents=-152917, desc="STATE UNIV PYMNT OTHER")])
        fp, other = rows["STATE UNIV PYMNT WEB"]["fp"], rows["STATE UNIV PYMNT OTHER"]["fp"]
        sep_lines = self.lines("2026-09-01", "2026-09-30")
        self.assertEqual([x["date"] for x in sep_lines], sorted(x["date"] for x in sep_lines))
        sep = {x["fp"]: x for x in sep_lines}
        self.assertEqual({k: (x["date"], x["cents"], x["category"], x["merchant"], x["tags"], x["split"], x["amortized"])
                          for k, x in sep.items()}, {
            f"{fp}#0@2026-09": ("2026-09-01", -26790, "Food: dining plan", "Dining plan", ["529q"], "Dining plan", True),
            f"{fp}#1": ("2026-09-14", -28650, "Car & travel", "Parking", [], "Parking", False),
            f"{fp}#2": ("2026-09-14", -47600, "Education", "Tuition", ["529q-or-credit"], "Tuition", False),
            other: ("2026-09-14", -152917, "Education", "University bill", [], None, False)})
        self.assertTrue(all(x["kind"] == "spend" and x["account"] == "checking" for x in sep.values()))
        for m in ("10", "11", "12"):
            (x,) = self.lines(f"2026-{m}-01", f"2026-{m}-28")
            self.assertEqual((x["fp"], x["date"], x["cents"], x["split"], x["amortized"]),
                             (f"{fp}#0@2026-{m}", f"2026-{m}-01", -26790, "Dining plan", True))
        self.assertEqual(self.lines("2026-08-01", "2026-08-31"), [])
        self.assertEqual(self.lines("2027-01-01", "2027-12-31"), [])
        ours = [x for x in self.lines("2026-01-01", "2026-12-31") if x["fp"].startswith(fp)]
        self.assertEqual((len(ours), sum(x["cents"] for x in ours)), (6, -183410))
        self.assertEqual([x["fp"] for x in self.lines("2026-10-01", "2026-10-31", by="posted")], [f"{fp}#0@2026-10"])
        self.assertEqual({x["fp"] for x in self.lines("2026-09-01", "2026-09-30", by="posted")}, set(sep))

    def test_amortization_remainder_and_year_rollover(self):
        rules = rules_with(extra="""
[[split]]
account = "card"
date = 2025-11-15
cents = -100001
status = "final"

[[split.part]]
name = "Laptop"
category = "Tech & gadgets"
cents = -100001
amortize = { start = 2025-11-15, months = 4 }
""")
        rows = self.load([make_txn(account="card", posted="2025-11-17", date="2025-11-15", cents=-100001,
                                   desc="LAPTOP STORE")], rules=rules)
        fp = rows["LAPTOP STORE"]["fp"]
        got = [(x["fp"], x["date"], x["posted"], x["cents"]) for x in self.lines("2025-01-01", "2026-12-31", rules=rules)]
        self.assertEqual(got, [(f"{fp}#0@2025-11", "2025-11-01", "2025-11-01", -25001),
                               (f"{fp}#0@2025-12", "2025-12-01", "2025-12-01", -25001),
                               (f"{fp}#0@2026-01", "2026-01-01", "2026-01-01", -25001),
                               (f"{fp}#0@2026-02", "2026-02-01", "2026-02-01", -24998)])

    def test_split_pending_and_unbalanced(self):
        rules = rules_with(extra="""
[[split]]
account = "checking"
date = 2026-10-02
cents = -78643
match = 'BOOKSTORE'
status = "pending"
pending_category = "Education"

[[split.part]]
name = "Books"
category = "Education"
cents = -78643

[[split]]
account = "checking"
date = 2026-10-03
cents = -61937
status = "final"
pending_category = "Education"

[[split.part]]
name = "Half"
category = "Education"
cents = -20649
""")
        rows = self.load([make_txn(posted="2026-10-02", cents=-78643, desc="UNIV BOOKSTORE"),
                          make_txn(posted="2026-10-03", cents=-61937, desc="CAMPUS STORE"),
                          make_txn(account="savings", posted="2026-10-03", cents=-61937, desc="BOOKSTORE ELSEWHERE")],
                         rules=rules)
        got = {x["desc"]: (x["fp"], x["cents"], x["category"], x["split"], x["amortized"])
               for x in self.lines("2026-10-01", "2026-10-31", rules=rules)}
        self.assertEqual(got, {
            "UNIV BOOKSTORE": (rows["UNIV BOOKSTORE"]["fp"], -78643, "Education", "pending", False),
            "CAMPUS STORE": (rows["CAMPUS STORE"]["fp"], -61937, "Education", "pending", False),     # parts don't sum
            "BOOKSTORE ELSEWHERE": (rows["BOOKSTORE ELSEWHERE"]["fp"], -61937, "Uncategorized", None, False)})

    def test_rows_not_yet_categorized(self):
        add_rows(self.conn, [make_txn(cents=-1234, desc="GROCERY STORE 10/01")])
        (x,) = self.lines("2026-10-01", "2026-10-31")
        self.assertEqual((x["category"], x["rule_id"]), ("Household & Amazon", "grocery"))
        self.assertIsNone(self.conn.execute("SELECT kind FROM txn").fetchone()[0])       # lines() never writes


SERIES_KEYS = {"id", "merchant", "cadence", "last_cents", "last_date", "status", "change", "prev_cents",
               "monthly_equiv_cents", "biz", "count"}


class RecurringTests(Case):
    def series(self, txns, rules=None, today=TODAY) -> dict:
        self.load(txns, rules=rules)
        items = classify.recurring(self.conn, rules or self.rules, self.budget, today)
        self.assertEqual([i["merchant"] for i in items], sorted(i["merchant"] for i in items))
        self.assertTrue(all(set(i) == SERIES_KEYS for i in items))
        return {i["merchant"]: i for i in items}

    def test_monthly_detection(self):
        got = self.series(
            charges("MOVIECLUB", ["2026-07-05", "2026-08-05", "2026-09-05", "2026-10-05"])
            + charges("MOVIECLUB", ["2026-10-06"], 1487)                                   # a refund: not a charge
            + charges("TWICECO", ["2026-09-01", "2026-10-01"])                             # 2 charges: too few
            + charges("COFFEE CART", ["2026-10-01", "2026-10-08", "2026-10-15", "2026-10-22"], -463)   # weekly
            + charges("Online Banking transfer to SAV 2222", ["2026-07-10", "2026-08-10", "2026-09-10"], -10391))
        self.assertEqual(got, {"Movieclub": {
            "id": "movieclub", "merchant": "Movieclub", "cadence": "monthly", "last_cents": -1487,
            "last_date": "2026-10-05", "status": "active", "change": None, "prev_cents": None,
            "monthly_equiv_cents": -1487, "biz": None, "count": 4}})

    def test_annual_detection_and_new(self):
        got = self.series(charges("DOMAINREG", ["2024-10-01", "2025-10-01"], -1956)
                          + charges("PHOTOVAULT", ["2025-10-10", "2026-10-12"], -8751))
        d, p = got["Domainreg"], got["Photovault"]
        self.assertEqual((d["cadence"], d["status"], d["change"], d["monthly_equiv_cents"], d["count"]),
                         ("annual", "active", None, -163, 2))
        self.assertEqual((p["cadence"], p["status"], p["change"], p["monthly_equiv_cents"]), ("annual", "active", "new", -729))

    def test_forced_cadence_and_hint_none(self):
        rules = rules_with(prepend="""
[[rule]]
id = "barber"
match = 'BARBERX'
kind = "spend"
category = "Insurance & personal"
merchant = "Barber"
recurring = "none"
""", extra="""
[recurring."Gymco"]
cadence = "annual"

[recurring."Lunchspot"]
cadence = "none"
""")
        got = self.series(charges("STREAMCO", ["2026-10-13"], -1049)                       # rule hint: monthly
                          + charges("EXAMPLEAI* SUB", ["2026-10-09"], -19687)
                          + charges("GYMCO", ["2026-03-01"], -11532)                       # [recurring] cadence
                          + charges("BARBERX", ["2026-07-02", "2026-08-01", "2026-09-01", "2026-10-01"], -2873)
                          + charges("LUNCHSPOT", ["2026-07-03", "2026-08-03", "2026-09-03", "2026-10-03"], -1163),
                          rules=rules)
        self.assertEqual(sorted(got), ["ExampleAI", "Gymco", "StreamCo"])
        self.assertEqual((got["StreamCo"]["cadence"], got["StreamCo"]["count"], got["StreamCo"]["status"]),
                         ("monthly", 1, "active"))
        self.assertEqual((got["ExampleAI"]["id"], got["ExampleAI"]["biz"]), ("exampleai", "biz"))
        self.assertEqual((got["Gymco"]["cadence"], got["Gymco"]["monthly_equiv_cents"]), ("annual", -961))

    def test_ended_override_and_ignore(self):
        rules = rules_with(extra='[recurring."Movieclub"]\nstatus = "ignore"\n\n'
                                 '[recurring."Cancelco"]\nstatus = "ended"\nended = 2026-10-20\n')
        got = self.series(charges("OLDSUB", ["2026-06-30", "2026-07-30", "2026-08-30", "2026-09-30"], -999)
                          + charges("CANCELCO", ["2026-06-01", "2026-07-01", "2026-08-01"], -2417)
                          + charges("MOVIECLUB", ["2026-07-05", "2026-08-05", "2026-09-05", "2026-10-05"]), rules=rules)
        self.assertEqual(list(got), ["Cancelco", "Oldsub"])           # [recurring."OldSub"] matches by slug
        self.assertEqual((got["Oldsub"]["status"], got["Oldsub"]["change"]), ("ended", "removed"))
        self.assertEqual((got["Cancelco"]["status"], got["Cancelco"]["change"]), ("ended", "removed"))   # by `ended`
        later = {i["merchant"]: i for i in classify.recurring(self.conn, rules, self.budget, "2026-12-15")}
        self.assertEqual((later["Oldsub"]["status"], later["Oldsub"]["change"]), ("ended", None))

    def test_price_changes(self):
        rules = rules_with(extra='[recurring."Musicbox"]\nknown_prices = [9.99]\n')
        days = ["2026-07-20", "2026-08-20", "2026-09-20", "2026-10-20"]
        got = self.series(
            charges("STREAMCO", ["2026-07-13", "2026-08-13", "2026-09-13", "2026-10-13"], [-549, -549, -549, -1049])
            + charges("MUSICBOX", days, [-999, -999, -999, -1187])
            + charges("TINYBUMP", days, [-999, -999, -999, -1049])
            + charges("PCTBUMP", days, [-11300, -11300, -11300, -11639]), rules=rules)
        self.assertEqual((got["StreamCo"]["change"], got["StreamCo"]["prev_cents"]), (None, None))   # both known
        self.assertEqual((got["Musicbox"]["change"], got["Musicbox"]["prev_cents"], got["Musicbox"]["last_cents"]),
                         ("price", -999, -1187))                      # only one of the two is a known price
        self.assertIsNone(got["Tinybump"]["change"])                  # +$0.50 is not more than $0.50
        self.assertIsNone(got["Pctbump"]["change"])                   # +3% is not more than 3%

    def test_overdue_and_removed(self):
        got = self.series(charges("NEWSPAPER", ["2026-06-20", "2026-07-20", "2026-08-20"])
                          + charges("OLDMAG", ["2026-05-01", "2026-06-01", "2026-07-01"])
                          + charges("BACKUPCO", ["2024-09-01", "2025-09-01"], -5843)
                          + charges("EDGECO", ["2026-07-11", "2026-08-11", "2026-09-11"]))
        self.assertEqual({k: (v["status"], v["change"]) for k, v in got.items()}, {
            "Backupco": ("overdue", "removed"),        # annual, 420 days: overdue since day 401
            "Edgeco": ("active", None),                # exactly 45 days: not yet overdue
            "Newspaper": ("overdue", "removed"),       # overdue for 21 days
            "Oldmag": ("overdue", None)})              # overdue for 71 days

    def test_new_series_and_variable(self):
        rules = rules_with(extra='[recurring."Powerco"]\nstatus = "variable"\n')
        got = self.series(
            charges("CLOUDBOX", ["2026-08-25", "2026-09-25", "2026-10-25"], -299)
            + charges("TRIALCO", ["2026-08-24", "2026-09-24", "2026-10-24"], [-1287, -1287, -1599])
            + charges("POWERCO", ["2026-07-03", "2026-08-03", "2026-09-03", "2026-10-03"], [-5137, -6200, -7100, -8000]),
            rules=rules)
        self.assertEqual((got["Cloudbox"]["status"], got["Cloudbox"]["change"]), ("active", "new"))
        self.assertEqual((got["Trialco"]["change"], got["Trialco"]["prev_cents"]), ("new", None))   # new before price
        self.assertEqual((got["Powerco"]["status"], got["Powerco"]["change"]), ("variable", None))


if __name__ == "__main__":
    unittest.main()
