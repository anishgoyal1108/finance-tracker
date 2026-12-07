"""Fidelity parsers on synthetic exports (fake accounts ending 5555/6666, made-up tickers)."""
import copy
from contextlib import closing
import tempfile
import tomllib
import unittest
from pathlib import Path

from util import SAMPLE_RULES, TempEnv
import fidelity as F
import ledger
import model as M

FIX = Path(__file__).resolve().parent / "fixtures"
POS = FIX / "fidelity_positions.csv"
HIST = FIX / "fidelity_history.csv"
RULES = tomllib.loads(SAMPLE_RULES)


class TmpCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="fin-fid-")
        self.tmp = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def write(self, name: str, text: str, bom: bool = False) -> Path:
        p = self.tmp / name
        p.write_bytes((b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8"))
        return p

    def assertParseError(self, fn, *args, equals: str | None = None, absent=()):
        with self.assertRaises(M.ParseError) as cm:
            fn(*args)
        if equals is not None:
            self.assertEqual(str(cm.exception), equals)
        for s in absent:
            self.assertNotIn(s, str(cm.exception))
        return cm.exception


class KindTests(unittest.TestCase):
    def test_guess_kind(self):
        cases = {("SPAXX**", "HELD IN MONEY MARKET"): "cash", ("TSTXX", "EXAMPLE GOVT MONEY MARKET"): "cash",
                 ("", "Cash"): "cash", ("TSTFX", "EXAMPLE INDEX FUND"): "fund", ("TSTE", "EXAMPLE TOTAL MARKET ETF"): "etf",
                 ("TSTC", "EXAMPLE CASH FLOW ETF"): "etf", ("TSTS", "EXAMPLE HOLDINGS INC COM"): "stock",
                 ("TST.B", "EXAMPLE CLASS B"): "stock", ("000000AA0", "EXAMPLE TREAS BILL"): "bond",
                 ("-TSTS261218C50", "CALL (TSTS) EXAMPLE"): "other"}
        for (sym, desc), want in cases.items():
            self.assertEqual(F.guess_kind(sym, desc), want, (sym, desc))

    def test_merge_holdings(self):
        a = M.Holding("broker", "2026-10-26", "TSTS", "X", 5283, quantity=1.0, price_cents=5283, cost_basis_cents=4486,
                      kind="stock")
        b = M.Holding("broker", "2026-10-26", "TSTS", "X", 10566, quantity=2.0, price_cents=5283, cost_basis_cents=None,
                      kind="stock")
        (m,) = F.merge_holdings([a, b])
        self.assertEqual((m.value_cents, m.quantity, m.cost_basis_cents, m.price_cents), (15849, 3.0, None, 5283))
        self.assertEqual((a.value_cents, a.cost_basis_cents), (5283, 4486))   # inputs untouched


class SniffTests(TmpCase):
    def test_sniff(self):
        self.assertEqual(F.sniff(POS), "fidelity-positions")
        self.assertEqual(F.sniff(HIST), "fidelity-history")
        self.assertEqual(F.sniff(self.write("Portfolio_Positions_Oct-26-2026.csv", POS.read_text(), bom=True)),
                         "fidelity-positions")
        self.assertEqual(F.sniff(self.write("History_for_Account_200006666.csv", HIST.read_text(), bom=True)),
                         "fidelity-history")
        self.assertIsNone(F.sniff(self.write("stmt.csv", "Description,,Summary Amt.\nBeginning balance,,1.00\n")))
        self.assertIsNone(F.sniff(self.write("other.csv", "Date,Action,Symbol,Amount\n10/01/2026,BUY,TSTS,-1.00\n")))
        self.assertIsNone(F.sniff(self.write("short.csv", "Run Date\n")))
        self.assertIsNone(F.sniff(self.write("empty.csv", "")))
        self.assertIsNone(F.sniff(self.write("blank.csv", "\n\n\n")))
        pdf = self.tmp / "x.pdf"
        pdf.write_bytes(b"%PDF-1.7\n\x00\x01\x02")
        self.assertIsNone(F.sniff(pdf))
        self.assertIsNone(F.sniff(self.tmp / "missing.csv"))


REORDERED = (
    "Symbol,Account Name,Account Number,Current Value,Quantity,Description,Cost Basis Total,Last Price,Brand New Column\n"
    "TSTFX,ROTH IRA,200006666,$1908.93,19,EXAMPLE INDEX FUND,$1800.00,$100.47,x\n"
    "SPAXX**,ROTH IRA,200006666,$512.39,512.39,HELD IN MONEY MARKET,--,$1.00,\n"
    "\n"
    "\"Synthetic disclaimer.\"\n"
    "TSTS,ROTH IRA,200006666,$1.00,1,AFTER THE FOOTER,$1.00,$1.00,\n"
)
MINIMAL_POS_HEADER = "Account Number,Account Name,Symbol,Description,Quantity,Last Price,Current Value,Cost Basis Total\n"


class PositionsTests(TmpCase):
    def test_fixture(self):
        pf = F.parse_positions(POS, RULES)
        self.assertEqual((pf.source, pf.rank, pf.accounts, pf.windows), ("fidelity-positions", 3, ["broker", "roth"], {}))
        self.assertEqual((pf.txns, pf.contributions, pf.warnings), ([], [], []))
        self.assertEqual((pf.file_name, pf.sha256), (POS.name, M.sha256_file(POS)))
        h = {(x.account, x.symbol): x for x in pf.holdings}
        self.assertEqual(len(h), len(pf.holdings), "one row per (account, symbol)")
        self.assertEqual({x.as_of for x in pf.holdings}, {"2026-10-26"})           # "Date downloaded" line
        self.assertEqual({x.source for x in pf.holdings}, {"fidelity-positions"})

        def row(acct, sym):
            x = h[(acct, sym)]
            return x.kind, x.value_cents, x.quantity, x.price_cents, x.cost_basis_cents

        self.assertEqual(row("broker", "SPAXX"), ("cash", 125050, None, None, None))      # money market, '**' stripped
        self.assertEqual(row("broker", "TSTFX"), ("fund", 106428, 10.5, 10136, 100347))
        self.assertEqual(row("broker", "TSTS"), ("stock", 42264, 8.0, 5283, 33829))        # Cash + Margin lots merged
        self.assertEqual(row("broker", "TSTE"), ("etf", 42716, 2.0, 21358, None))          # '--' cost basis
        self.assertEqual(row("broker", "PENDING"), ("cash", 4483, None, None, None))       # Pending Activity: value only
        kind, value, qty, price, basis = row("roth", "SPAXX")
        self.assertEqual((kind, value, qty, basis), ("cash", 43786, 437.86, None))
        self.assertEqual(price * qty, value)                    # $1.00 NAV: the price is pinned by quantity × price = value
        self.assertEqual(row("roth", "000000AA0"), ("bond", 599250, 6000.0, 9988, 593683))  # $99.875 rounds half up
        self.assertEqual(row("roth", "PENDING"), ("cash", -8647, None, None, None))
        self.assertEqual(h[("broker", "TSTS")].description, "EXAMPLE HOLDINGS INC COM")
        bal = {(b.account, b.kind, b.date, b.source): b.cents for b in pf.balances}
        self.assertEqual(bal, {("broker", "holdings_total", "2026-10-26", "fidelity-positions"): 320941,
                               ("roth", "holdings_total", "2026-10-26", "fidelity-positions"): 857381})
        for acct in ("broker", "roth"):
            self.assertEqual(sum(x.value_cents for x in pf.holdings if x.account == acct),
                             bal[(acct, "holdings_total", "2026-10-26", "fidelity-positions")])

    def test_downloaded_line_beats_file_name(self):
        p = self.write("Portfolio_Positions_Oct-24-2026.csv", POS.read_text())
        self.assertEqual({x.as_of for x in F.parse_positions(p, RULES).holdings}, {"2026-10-26"})

    def test_reordered_columns_file_name_date_and_footer_stop(self):
        pf = F.parse_positions(self.write("Portfolio_Positions_Oct-25-2026.csv", REORDERED), RULES)
        got = {(x.account, x.symbol, x.as_of, x.kind, x.value_cents, x.cost_basis_cents) for x in pf.holdings}
        self.assertEqual(got, {("roth", "TSTFX", "2026-10-25", "fund", 190893, 180000),
                               ("roth", "SPAXX", "2026-10-25", "cash", 51239, None)})     # nothing after the footer
        self.assertEqual([(b.account, b.cents) for b in pf.balances], [("roth", 242132)])

    def test_no_date_is_an_error(self):
        self.assertParseError(F.parse_positions, self.write("positions.csv", REORDERED), RULES)

    def test_unknown_account(self):
        p = self.write("Portfolio_Positions_Oct-26-2026.csv",
                       MINIMAL_POS_HEADER + "X00009999,Individual,TSTS,EXAMPLE,1,$1.00,$1.00,$1.00\n")
        self.assertParseError(F.parse_positions, p, RULES, absent=("9999", "X0000", "EXAMPLE"))

    def test_unknown_header(self):
        bad = MINIMAL_POS_HEADER.replace("Current Value", "Market Value")
        p = self.write("Portfolio_Positions_Oct-26-2026.csv", bad + "Z00005555,Individual,TSTS,EXAMPLE,1,$1.00,$1.00,$1.00\n")
        self.assertParseError(F.parse_positions, p, RULES, equals="unrecognized Fidelity export")
        self.assertParseError(F.parse_positions, self.write("Portfolio_Positions_Oct-26-2026.csv", "\n\n"), RULES,
                              equals="unrecognized Fidelity export")

    def test_bad_rows(self):
        shifted = MINIMAL_POS_HEADER + "Z00005555,Individual,TSTS,EXAMPLE,1,$1.00,$1.00,$1.00,$9.99\n"
        self.assertParseError(F.parse_positions, self.write("Portfolio_Positions_Oct-26-2026.csv", shifted), RULES,
                              absent=("9.99",))
        junk = MINIMAL_POS_HEADER + "Z00005555,Individual,TSTS,EXAMPLE,1,$1.00,1O0.00,$1.00\n"
        self.assertParseError(F.parse_positions, self.write("Portfolio_Positions_Oct-26-2026.csv", junk), RULES,
                              absent=("1O0", "EXAMPLE"))

    def test_insert_into_ledger(self):
        pf = F.parse_positions(POS, RULES)
        with TempEnv() as env, closing(env.conn()) as conn:
            ledger.insert_parsed(conn, pf)
            self.assertEqual(conn.execute("SELECT count(*) FROM holdings").fetchone()[0], 9)
            b = ledger.latest_balance(conn, "roth")
            self.assertEqual((b["cents"], b["anchor_kind"], b["date"]), (857381, "holdings_total", "2026-10-26"))
            with self.assertRaises(M.AlreadyImported):
                ledger.insert_parsed(conn, F.parse_positions(POS, RULES))


SINGLE = (
    "Brokerage\n"
    "\n"
    "Run Date,Symbol,Action,Amount ($),Description,Price ($),Quantity\n"
    " 01/05/2027,, CONTRIBUTION PRIOR YEAR (Cash),\"7,000.00\",No Description,,0\n"
    " 01/06/2027,, CONTRIBUTION CURRENT YEAR (Cash),484.69,No Description,,0\n"
    " 01/07/2027,TSTFX, YOU BOUGHT EXAMPLE INDEX FUND (TSTFX) (Cash),-7484.69,EXAMPLE INDEX FUND,102.53,73\n"
    "\n"
    "\"Synthetic disclaimer.\"\n"
)
MINIMAL_HIST_HEADER = "Run Date,Action,Symbol,Description,Quantity,Price ($),Amount ($)\n"


class HistoryTests(TmpCase):
    def test_fixture(self):
        pf = F.parse_history(HIST, RULES)
        self.assertEqual((pf.source, pf.rank, pf.accounts, pf.warnings), ("fidelity-history", 3, ["broker", "roth"], []))
        self.assertEqual(pf.windows, {"broker": ("2026-09-20", "2026-09-30"), "roth": ("2026-03-10", "2026-10-24")})
        self.assertEqual((pf.file_name, pf.sha256, pf.holdings, pf.balances), (HIST.name, M.sha256_file(HIST), [], []))
        self.assertEqual(len(pf.txns), 9)                                   # the 0.00 row is not a transaction
        self.assertTrue(all(t.source == "fidelity-history" and t.ext_id is None and not t.pending for t in pf.txns))
        by = {(t.account, t.date, t.cents): t for t in pf.txns}
        buy = by[("roth", "2026-10-24", -50310)]                            # cash out, as printed
        self.assertEqual((buy.posted, buy.desc_raw), ("2026-10-25", "YOU BOUGHT EXAMPLE INDEX FUND (TSTFX) (Cash) TSTFX"))
        self.assertEqual(buy.extra, {"symbol": "TSTFX", "quantity": 5.0, "price": 100.62, "type": "Cash"})
        self.assertEqual(by[("broker", "2026-09-25", 10371)].posted, "2026-09-26")  # settlement date
        self.assertEqual(by[("roth", "2026-10-20", 50310)].posted, "2026-10-20")    # no settlement date: run date
        eft = by[("broker", "2026-09-30", 31852)]
        self.assertEqual(eft.desc_raw, "ELECTRONIC FUNDS TRANSFER RECEIVED REF …7890 (Cash)")
        self.assertNotIn("1234567890", " ".join(t.desc_raw for t in pf.txns))
        got = sorted((c.account, c.date, c.cents, c.tax_year, c.kind, c.source, c.desc) for c in pf.contributions)
        self.assertEqual(got, [  # excess removal (negative) and the broker row (rule limited to roth) are not contributions
            ("roth", "2026-03-10", 134627, 2025, "roth-ira", "fidelity-history", "CONTRIBUTION PRIOR YEAR (Cash)"),
            ("roth", "2026-10-20", 50310, 2026, "roth-ira", "fidelity-history", "CONTRIBUTION CURRENT YEAR (Cash)")])

    def test_single_account_file_name_and_reordered_header(self):
        pf = F.parse_history(self.write("History_for_Account_200006666.csv", SINGLE), RULES)
        self.assertEqual((pf.accounts, pf.windows), (["roth"], {"roth": ("2027-01-05", "2027-01-07")}))
        self.assertEqual(sorted((t.posted, t.cents) for t in pf.txns),
                         [("2027-01-05", 700000), ("2027-01-06", 48469), ("2027-01-07", -748469)])
        self.assertEqual(sorted((c.date, c.cents, c.tax_year) for c in pf.contributions),
                         [("2027-01-05", 700000, 2026), ("2027-01-06", 48469, 2027)])

    def test_account_column_variants(self):
        text = ("Run Date,Account,Action,Symbol,Description,Quantity,Price ($),Amount ($)\n"
                "10/02/2026,ROTH IRA 200006666, DIVIDEND RECEIVED (Cash),TSTFX,EXAMPLE INDEX FUND,0,,1.37\n"
                "10/02/2026,Individual (Z00005555), DIVIDEND RECEIVED (Cash),TSTS,EXAMPLE HOLDINGS INC COM,0,,2.64\n")
        pf = F.parse_history(self.write("Accounts_History.csv", text), RULES)
        self.assertEqual(sorted((t.account, t.cents) for t in pf.txns), [("broker", 264), ("roth", 137)])
        named_only = ("Run Date,Account,Action,Symbol,Description,Quantity,Price ($),Amount ($)\n"
                      "10/02/2026,ROTH IRA, DIVIDEND RECEIVED (Cash),TSTFX,EXAMPLE INDEX FUND,0,,1.00\n")
        pf = F.parse_history(self.write("History_for_Account_200006666.csv", named_only), RULES)
        self.assertEqual(pf.accounts, ["roth"])                             # no number in the column: file name

    def test_unknown_header(self):
        for text in ("Run Date,Action,Symbol,Description,Quantity,Price,Amount\n10/02/2026,X,,,0,,1.00\n",
                     "Date,Action,Symbol,Description,Quantity,Price ($),Amount ($)\n10/02/2026,X,,,0,,1.00\n",
                     ""):
            with self.subTest(text=text[:20]):
                self.assertParseError(F.parse_history, self.write("History_for_Account_200006666.csv", text), RULES,
                                      equals="unrecognized Fidelity export")

    def test_unknown_or_missing_account(self):
        row = "10/02/2026,Individual,X00009999, DIVIDEND RECEIVED (Cash),TSTS,EXAMPLE,0,,1.00\n"
        text = "Run Date,Account,Account Number,Action,Symbol,Description,Quantity,Price ($),Amount ($)\n" + row
        self.assertParseError(F.parse_history, self.write("Accounts_History.csv", text), RULES, absent=("9999", "X0000"))
        plain = MINIMAL_HIST_HEADER + "10/02/2026, DIVIDEND RECEIVED (Cash),TSTS,EXAMPLE,0,,1.00\n"
        self.assertParseError(F.parse_history, self.write("Accounts_History.csv", plain), RULES)
        self.assertParseError(F.parse_history, self.write("History_for_Account_X00009999.csv", plain), RULES,
                              absent=("9999",))

    def test_bad_rows(self):
        after_footer = (MINIMAL_HIST_HEADER + "10/02/2026, DIVIDEND RECEIVED (Cash),TSTS,EXAMPLE,0,,1.00\n"
                        "\"Synthetic disclaimer.\"\n10/03/2026, DIVIDEND RECEIVED (Cash),TSTS,EXAMPLE,0,,1.00\n")
        subcent = MINIMAL_HIST_HEADER + "10/02/2026, DIVIDEND RECEIVED (Cash),TSTS,EXAMPLE,0,,1.005\n"
        shifted = MINIMAL_HIST_HEADER + "10/02/2026, DIVIDEND RECEIVED (Cash),TSTS,EXAMPLE,0,,1.00,7.77\n"
        for text in (after_footer, subcent, shifted):
            with self.subTest(text=text[-30:]):
                self.assertParseError(F.parse_history, self.write("History_for_Account_200006666.csv", text), RULES,
                                      absent=("1.005", "7.77", "DIVIDEND"))

    def test_contribution_rule_errors(self):
        p = self.write("History_for_Account_200006666.csv", SINGLE)
        for rule in ({"match": "CONTRIBUTION", "kind": "bogus"}, {"match": "(", "kind": "roth-ira"}, {"kind": "roth-ira"}):
            rules = copy.deepcopy(RULES)
            rules["fidelity"]["contribution"] = [rule]
            with self.subTest(rule=rule):
                self.assertParseError(F.parse_history, p, rules)
        rules = copy.deepcopy(RULES)
        del rules["fidelity"]
        self.assertEqual(F.parse_history(p, rules).contributions, [])

    def test_insert_and_overlapping_reimport(self):
        with TempEnv() as env, closing(env.conn()) as conn:
            r1 = ledger.insert_parsed(conn, F.parse_history(HIST, RULES))
            self.assertEqual((r1["new"], r1["dup"]), (9, 0))
            self.assertEqual(conn.execute("SELECT count(*) FROM contrib").fetchone()[0], 2)
            more = HIST.read_text().replace(
                "\n\n\n\"The data",
                "\n10/26/2026,ROTH IRA,200006666, DIVIDEND RECEIVED EXAMPLE INDEX FUND (TSTFX) (Cash),TSTFX,"
                "EXAMPLE INDEX FUND,Cash,0.000,,,,,1.11,,\n\n\n\"The data", 1)
            self.assertNotEqual(more, HIST.read_text())
            r2 = ledger.insert_parsed(conn, F.parse_history(self.write("Accounts_History (1).csv", more), RULES))
            self.assertEqual((r2["new"], r2["dup"]), (1, 9))                  # overlap dedupes by fingerprint
            self.assertEqual(conn.execute("SELECT count(*) FROM contrib").fetchone()[0], 2)


if __name__ == "__main__":
    unittest.main()
