"""Tests for bofa.py: BofA CSV, card eStmt and year-end summary parsers.

Synthetic data only: the fake accounts of util.SAMPLE_RULES (checking 1111, savings 2222, card
3333 with alias 4444) and made-up names, merchants and amounts in tests/fixtures/bofa_*.
"""
import json
import re
import shutil
import tempfile
import tomllib
import unittest
from pathlib import Path

import util
import bofa
import model as M

FIX = Path(__file__).resolve().parent / "fixtures"
RULES = tomllib.loads(util.SAMPLE_RULES)


def fixture(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


def tiny_pdf(text: str, per_page: int = 88) -> bytes:
    """A minimal PDF drawing each line of `text` in 6pt Courier, so `pdftotext -layout` returns
    the same columns (end-to-end test of the subprocess path without binary fixtures)."""
    lines = text.split("\n")
    objs = {1: b"<< /Type /Catalog /Pages 2 0 R >>", 3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>"}
    kids, n = [], 4
    for i in range(0, len(lines), per_page):
        esc = [s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") for s in lines[i:i + per_page]]
        data = ("BT /F1 6 Tf 8 TL 20 770 Td " + " ".join(f"({s}) Tj T*" for s in esc) + " ET").encode("latin-1")
        objs[n] = (b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >>"
                   b" /Contents %d 0 R >>" % (n + 1))
        objs[n + 1] = b"<< /Length %d >>\nstream\n" % len(data) + data + b"\nendstream"
        kids.append(n)
        n += 2
    objs[2] = b"<< /Type /Pages /Kids [" + b" ".join(b"%d 0 R" % k for k in kids) + b"] /Count %d >>" % len(kids)
    out, offsets = bytearray(b"%PDF-1.4\n"), {}
    for k in sorted(objs):
        offsets[k] = len(out)
        out += b"%d 0 obj\n" % k + objs[k] + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % n + b"".join(b"%010d 00000 n \n" % offsets[k] for k in range(1, n))
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (n, xref)
    return bytes(out)


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="fin-bofa-")
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def write(self, name: str, data) -> Path:
        p = self.tmp / name
        p.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
        return p

    def assertRejects(self, fn, *args, exc=M.ParseError):
        """fn(*args) raises `exc` and its message carries no digits (no amounts, dates, last-4s)."""
        with self.assertRaises(exc) as cm:
            fn(*args)
        self.assertNotRegex(str(cm.exception), r"\d")
        return cm.exception


# ------------------------------------------------------------------------- CSV
DEC_JAN_CSV = '''Description,,Summary Amt.
Beginning balance as of 01/01/2031,,"612.48"
Total credits,,"0.00"
Total debits,,"-30.29"
Ending balance as of 01/05/2031,,"582.19"

Date,Description,Amount,Running Bal.
01/01/2031,Beginning balance as of 01/01/2031,,"612.48"
01/02/2031,"SAMPLE CAFE 12/31 PURCHASE SPRINGFIELD ZZ","-11.37","601.11"
01/03/2031,"SAMPLE SHOP 01/02 MOBILE PURCHASE SPRINGFIELD ZZ","-18.92","582.19"
'''


class CsvTests(Base):
    def setUp(self):
        super().setUp()
        self.text = fixture("bofa_checking.csv")

    def parse(self, text=None, name="Checking account.csv"):
        return bofa.parse_csv_text(self.text if text is None else text, RULES, name)

    def test_happy_path(self):
        p = self.write("Checking account.csv", self.text.replace("\n", "\r\n"))  # the export uses CRLF
        pf = bofa.parse_csv(p, RULES)
        self.assertEqual((pf.source, pf.rank, pf.accounts, pf.file_name, pf.sha256),
                         ("bofa-csv", 3, ["checking"], "Checking account.csv", ""))
        self.assertEqual(pf.windows, {"checking": ("2031-03-01", "2031-03-31")})
        self.assertEqual([t.cents for t in pf.txns], [-4839, 231647, -2376, -43715, -47500, 6139])
        self.assertEqual([t.posted for t in pf.txns],
                         ["2031-03-02", "2031-03-05", "2031-03-10", "2031-03-15", "2031-03-20", "2031-03-25"])
        self.assertEqual([t.extra["running_cents"] for t in pf.txns], [108919, 340566, 338190, 294475, 246975, 253114])
        self.assertTrue(all(t.account == "checking" and t.source == "bofa-csv" and not t.pending for t in pf.txns))
        self.assertEqual(pf.txns[1].desc_raw, "ACME PAYROLL DES:PAYROLL ID:…6789 INDN:ALEX EXAMPLE CO ID:…0001 PPD")
        self.assertEqual(pf.txns[3].desc_raw, "Online Banking transfer to SAV 2222 Confirmation# …7890")
        self.assertEqual((pf.statement, pf.warnings), (None, []))

    def test_bom_and_mixed_line_endings(self):
        head, _, rows = self.text.partition("Date,Description")
        mixed = head.replace("\n", "\r\n") + "Date,Description" + rows   # CRLF head, LF rows
        for data in (b"\xef\xbb\xbf" + self.text.encode(), mixed.encode()):
            self.assertEqual(len(bofa.parse_csv(self.write("Checking account.csv", data), RULES).txns), 6)

    def test_balance_anchors(self):
        pf = self.parse()
        self.assertEqual(pf.balances, [M.Balance("checking", "2031-02-28", 113758, "csv_begin", "bofa-csv"),
                                       M.Balance("checking", "2031-03-31", 253114, "csv_end", "bofa-csv")])

    def test_tampered_amount_rejected(self):
        self.assertRejects(self.parse, self.text.replace('"-48.39"', '"-48.40"'))

    def test_running_balance_chain(self):
        self.assertRejects(self.parse, self.text.replace('"1,089.19"', '"1,089.20"'))
        begin_row = '\n03/01/2031,Beginning balance as of 03/01/2031,,"1,137.58"'
        self.assertRejects(self.parse, self.text.replace(begin_row, begin_row.replace("1,137.58", "1,137.59")))
        self.assertRejects(self.parse, self.text.replace(',"1,089.19"', ","))      # missing running balance

    def test_summary_totals(self):
        self.assertRejects(self.parse, self.text.replace('Total credits,,"2,377.86"', 'Total credits,,"2,377.87"'))
        self.assertRejects(self.parse, self.text.replace('Total debits,,"-984.30"', 'Total debits,,"-984.29"'))
        self.assertRejects(self.parse, self.text.replace('03/31/2031,,"2,531.14"', '03/31/2031,,"2,531.15"'))
        self.assertRejects(self.parse, self.text.replace("03/25/2031,", "04/01/2031,"))   # after the ending date
        self.assertRejects(self.parse, self.text.replace("Total credits,,", "Pending credits,,"))
        self.assertEqual(len(self.parse(self.text.replace('"-984.30"', '"984.30"')).txns), 6)  # unsigned debits

    def test_transaction_date_from_description(self):
        self.assertEqual([t.date for t in self.parse().txns],
                         ["2031-02-28", "2031-03-05", "2031-03-08", "2031-03-15", "2031-03-20", "2031-03-24"])

    def test_transaction_date_dec_jan(self):
        pf = self.parse(DEC_JAN_CSV)
        self.assertEqual([(t.posted, t.date) for t in pf.txns], [("2031-01-02", "2030-12-31"), ("2031-01-03", "2031-01-02")])
        self.assertEqual((pf.balances[0].date, pf.windows["checking"]), ("2030-12-31", ("2031-01-01", "2031-01-05")))

    def test_account_from_file_name(self):
        for name, key in (("Checking account.csv", "checking"), ("Checking account (1).csv", "checking"),
                          ("Savings account.csv", "savings")):
            self.assertEqual(self.parse(name=name).accounts, [key], name)
        self.assertRejects(self.parse, None, "export.csv")

    def test_archived_names(self):
        # ingest archives as raw/<source>/<YYYYMMDD>_<sha8>_<basename>, -N before .csv on collisions
        for name, key, original in (("20311026_1a2b3c4d_Checking account.csv", "checking", "Checking account.csv"),
                                    ("20311026_1a2b3c4d_Savings account-2.csv", "savings", "Savings account.csv"),
                                    ("20311026_1a2b3c4d_Checking account (1).csv", "checking", "Checking account (1).csv"),
                                    ("Checking account-1.csv", "checking", "Checking account-1.csv")):  # not archived
            pf = self.parse(name=name)
            self.assertEqual((pf.accounts, pf.file_name), ([key], original), name)
        pf = bofa.parse_csv(self.write("20311026_0f9e8d7c_Checking account-1.csv", self.text), RULES)
        self.assertEqual((pf.accounts, pf.file_name, len(pf.txns)), (["checking"], "Checking account.csv", 6))
        self.assertRejects(self.parse, None, "20311026_1a2b3c4d_export.csv")

    def test_not_mine(self):
        with self.assertRaises(M.NotMine):
            self.parse("Date,Description,Amount\n01/02/2031,SOMETHING,1.00\n")

    def test_sniff_csv(self):
        self.assertTrue(bofa.sniff_csv(self.write("a.csv", self.text)))
        self.assertTrue(bofa.sniff_csv(self.write("b.csv", b"\xef\xbb\xbf" + self.text.replace("\n", "\r\n").encode())))
        self.assertFalse(bofa.sniff_csv(self.write("c.csv", "Date,Description,Amount,Running Bal.\n")))
        self.assertFalse(bofa.sniff_csv(self.write("d.csv", b"")))
        self.assertFalse(bofa.sniff_csv(self.write("e.csv", b"\xff\xfe\x00\x01garbage\n")))
        self.assertFalse(bofa.sniff_csv(self.tmp / "missing.csv"))


# ---------------------------------------------------------------- card eStmt
class EstmtTests(Base):
    def setUp(self):
        super().setUp()
        self.text = fixture("bofa_estmt_card.txt")

    def parse(self, text=None, name="eStmt_2031-01-10.pdf"):
        return bofa.parse_estmt_text(self.text if text is None else text, RULES, name)

    def test_all_four_sections(self):
        pf = self.parse()
        self.assertEqual((pf.source, pf.rank, pf.accounts, pf.file_name, pf.warnings),
                         ("bofa-estmt", 3, ["card"], "eStmt_2031-01-10.pdf", []))
        self.assertEqual(pf.windows, {"card": ("2030-12-11", "2031-01-10")})
        self.assertEqual([t.extra["section"] for t in pf.txns],
                         ["payments"] * 2 + ["purchases"] * 4 + ["fees", "interest"])   # zero interest rows skipped
        # owner sign: payments/credits in, charges out
        self.assertEqual([t.cents for t in pf.txns], [125000, 3817, -5283, -31746, -1987, -4667, -60, -321])
        self.assertEqual([t.posted for t in pf.txns], ["2030-12-15", "2030-12-28", "2030-12-12", "2030-12-21",
                                                       "2031-01-06", "2031-01-09", "2031-01-06", "2031-01-10"])
        self.assertEqual([t.date for t in pf.txns], ["2030-12-15", "2030-12-27", "2030-12-09", "2030-12-20",
                                                     "2031-01-05", "2031-01-08", "2031-01-06", "2031-01-10"])
        self.assertEqual((pf.txns[0].extra.get("ref4"), pf.txns[-1].extra.get("ref4")), ("5555", None))
        self.assertEqual([t.desc_raw for t in pf.txns[:3]],
                         ["PAYMENT FROM CHK 1111 CONF#ab12cd34e", "SAMPLE STORE REFUND SPRINGFIELD ZZ",
                          "SAMPLE GROCERY SPRINGFIELD ZZ"])
        self.assertTrue(all(t.account == "card" and t.source == "bofa-estmt" for t in pf.txns))
        for t in pf.txns:
            json.dumps(t.extra)

    def test_statement_and_balances(self):
        pf = self.parse()
        self.assertEqual(pf.statement, M.Statement(
            account="card", last4="3333", period_start="2030-12-11", period_end="2031-01-10",
            closing_date="2031-01-10", due_date="2031-02-07", prev_cents=125000, new_cents=40247,
            payments_cents=-128817, purchases_cents=43683, fees_cents=60, interest_cents=321, min_due_cents=2647,
            credit_line_cents=485000, promo_end="2031-06-10", mail_city="SPRINGFIELD ZZ"))
        self.assertEqual(pf.balances, [M.Balance("card", "2030-12-10", -125000, "stmt_prev", "bofa-estmt"),
                                       M.Balance("card", "2031-01-10", -40247, "stmt_new", "bofa-estmt")])
        # the balance anchors chain through the rows: -prev + sum(rows) == -new
        self.assertEqual(-125000 + sum(t.cents for t in pf.txns), -40247)

    def test_section_total_mismatch(self):
        self.assertRejects(self.parse, self.text.replace("52.83", "52.84"))

    def test_summary_must_match_sections(self):
        self.assertRejects(self.parse, self.text.replace("Fees Charged                                 $0.60",
                                                         "Fees Charged                                 $0.61"))
        no_total = "\n".join(s for s in self.text.split("\n") if "TOTAL FEES" not in s)
        self.assertRejects(self.parse, no_total)
        unknown = self.text.replace("\n\n                        Fees\n",
                                    "\n    TOTAL CASH ADVANCES FOR THIS PERIOD      $0.00\n                        Fees\n")
        self.assertRejects(self.parse, unknown)

    def test_prev_new_identity(self):
        self.assertRejects(self.parse, self.text.replace("$1,250.00", "$1,250.01"))
        self.assertRejects(self.parse, self.text.replace("$402.47", "$402.48"))
        self.assertRejects(self.parse, self.text.replace("$402.47", "$402.48", 1))   # conflicting copies

    def test_dec_jan_year_inference(self):
        dec = [t for t in self.parse().txns if t.posted[5:7] == "12"]
        self.assertTrue(dec and all(t.posted.startswith("2030-") and t.date.startswith("2030-") for t in dec))
        explicit = self.text.replace("December 11 - January 10, 2031", "December 11, 2030 - January 10, 2031")
        self.assertEqual(self.parse(explicit).windows, {"card": ("2030-12-11", "2031-01-10")})
        # rows that cannot lie in the printed period are rejected
        self.assertRejects(self.parse, self.text.replace("December 11 - January 10, 2031", "January 11 - February 10, 2031"))

    def test_alias_last4(self):
        pf = self.parse(self.text.replace("5678 3333", "5678 4444"))    # replaced card in the header
        self.assertEqual((pf.accounts, pf.statement.last4), (["card"], "4444"))
        self.assertEqual(len(pf.txns), 8)                               # rows on 3333 and 4444 both map to card

    def test_unknown_last4(self):
        self.assertRejects(self.parse, self.text.replace("5678 3333", "5678 9999"))
        self.assertRejects(self.parse, self.text.replace("5678 3333", "5678 9999", 1))        # conflicting header
        self.assertRejects(self.parse, self.text.replace("1212         3333", "1212         9999"))  # row account

    def test_section_continued_across_pages(self):
        split = self.text.replace(
            "                         18.37 EUR\n",
            "                         18.37 EUR\n\fALEX EXAMPLE      ! Account # 4000 1234 5678 3333 ! December 11 - "
            "January 10, 2031\nTransaction    Posting    Description    Reference    Account\n"
            "                        Purchases and Adjustments (continued)\n")
        self.assertNotEqual(split, self.text)
        self.assertEqual([(t.cents, t.extra) for t in self.parse(split).txns], [(t.cents, t.extra) for t in self.parse().txns])

    def test_continuation_lines_ignored(self):
        pf = self.parse()
        self.assertEqual(sum(t.extra["section"] == "purchases" for t in pf.txns), 4)
        joined = " | ".join(t.desc_raw for t in pf.txns)
        for s in ("EUR", "ONEWAY", "AAA/BBB", "Total", "Promotional"):
            self.assertNotIn(s, joined)

    def test_long_numbers_masked(self):
        by_ref = {t.extra.get("ref4"): t.desc_raw for t in self.parse().txns}
        self.assertEqual(by_ref["3434"], "FOREIGN SHOP …9012 PARIS")            # spaced 16-digit number
        self.assertEqual(by_ref["4545"], "EXAMPLEAI* SUB …3456")                 # unspaced 16-digit number
        self.assertEqual(by_ref["2323"], "EXAMPLE AIRLINE …9012 SPRINGFIELD ZZ")
        self.assertFalse(any(re.search(r"\d{7,}|\d{4} \d{4} \d{4}", d) for d in by_ref.values()))

    def test_mail_city_best_effort(self):
        self.assertIsNone(self.parse(self.text.replace("SPRINGFIELD ZZ 99999-0001", "")).statement.mail_city)
        later = self.text.replace("   SPRINGFIELD ZZ 99999-0001", "", 1).replace("ALEX EXAMPLE                         !",
                                                                                 "\fALEX EXAMPLE                         !")
        self.assertEqual(self.parse(later).statement.mail_city, "SPRINGFIELD ZZ")   # coupon copy, still page 1

    def test_archived_name(self):
        # prefix only: a statement's own name ends in -DD, so no collision-suffix stripping here
        self.assertEqual(self.parse(name="20311026_1a2b3c4d_eStmt_2031-01-10.pdf").file_name, "eStmt_2031-01-10.pdf")

    def test_deposit_statement_not_mine(self):
        with self.assertRaises(M.NotMine):
            self.parse(fixture("bofa_estmt_deposit.txt"))
        with self.assertRaises(M.NotMine):
            self.parse(fixture("bofa_yes.txt"))


# --------------------------------------------------------- year-end summary
class YesTests(Base):
    def setUp(self):
        super().setUp()
        self.text = fixture("bofa_yes.txt")

    def parse(self, text=None, name="YearEndSummary_2031.pdf"):
        return bofa.parse_yes_text(self.text if text is None else text, RULES, name)

    def test_rows_credits_and_categories(self):
        pf = self.parse()
        self.assertEqual((pf.source, pf.rank, pf.accounts, pf.file_name),
                         ("bofa-yes", 1, ["card"], "YearEndSummary_2031.pdf"))
        self.assertEqual(pf.windows, {"card": ("2030-01-01", "2030-12-31")})   # year from the text, not the name
        self.assertEqual([t.cents for t in pf.txns], [-11743, -9988, 2307, -3871, -6318, -4127, -37980, -21364, 4719, -14257])
        self.assertTrue(all(t.posted == t.date and t.account == "card" and t.source == "bofa-yes" for t in pf.txns))
        self.assertEqual(pf.txns[0].posted, "2029-12-30")
        self.assertEqual([t.extra["yes_category"] for t in pf.txns],
                         ["Clothing"] * 4 + ["Department Stores"] * 2 + ["Airlines", "Hotels", "Hotels", "Laundry"])
        self.assertEqual(pf.txns[3].desc_raw, "EXAMPLE SHOES …0123 SPRINGFIELD, ZZ")
        self.assertEqual(pf.txns[6].desc_raw, "EXAMPLE AIR …3456 SAMPLETOWN, ZZ")
        self.assertEqual((pf.balances, pf.statement), ([], None))

    def test_total_check(self):
        self.assertRejects(self.parse, self.text.replace("99.88", "99.89"))
        self.assertRejects(self.parse, self.text.replace("47.19CR", "47.19"))
        self.assertRejects(self.parse, self.text.replace("Total spent", "Total sp."))
        same_line = self.text.replace("Total spent               Total interest", "Total spent $1,026.22     Total interest")
        self.assertEqual(len(self.parse(same_line).txns), 10)

    def test_account_number(self):
        self.assertEqual(self.parse(self.text.replace("3333", "4444")).accounts, ["card"])
        self.assertRejects(self.parse, self.text.replace("3333", "9999"))
        self.assertRejects(self.parse, self.text.replace("ending in 3333", "ending in 9999"))

    def test_archived_name(self):
        self.assertEqual(self.parse(name="20311026_1a2b3c4d_YearEndSummary_2031.pdf").file_name, "YearEndSummary_2031.pdf")

    def test_not_mine(self):
        with self.assertRaises(M.NotMine):
            self.parse(fixture("bofa_estmt_card.txt"))


# -------------------------------------------------------------------- sniff
class SniffTests(Base):
    def test_sniff_pdf_text(self):
        self.assertEqual(bofa.sniff_pdf_text(fixture("bofa_estmt_card.txt")), "bofa-estmt")
        self.assertEqual(bofa.sniff_pdf_text(fixture("bofa_estmt_deposit.txt")), "bofa-estmt-deposit")
        self.assertEqual(bofa.sniff_pdf_text(fixture("bofa_yes.txt")), "bofa-yes")
        self.assertIsNone(bofa.sniff_pdf_text("Quarterly newsletter\nNothing to see here\n"))
        other_bank = re.sub(r"(?i)bank ?of ?america", "Example Bank", fixture("bofa_estmt_card.txt"))
        self.assertIsNone(bofa.sniff_pdf_text(other_bank))

    def test_sniff_pdf_non_pdf(self):
        self.assertIsNone(bofa.sniff_pdf(self.write("notes.pdf", "not a pdf")))
        self.assertIsNone(bofa.sniff_pdf(self.tmp / "missing.pdf"))


@unittest.skipUnless(shutil.which("pdftotext"), "pdftotext (poppler) is not installed")
class PdfToTextTests(Base):
    """The real subprocess path, on PDFs generated from the synthetic fixtures."""

    def pdf(self, name: str, fixture_name: str) -> Path:
        return self.write(name, tiny_pdf(fixture(fixture_name)))

    def test_estmt_pdf(self):
        p = self.pdf("eStmt_2031-01-10.pdf", "bofa_estmt_card.txt")
        self.assertEqual(bofa.sniff_pdf(p), "bofa-estmt")
        pf = bofa.parse_estmt(p, RULES)
        self.assertEqual((len(pf.txns), pf.statement.new_cents, pf.statement.mail_city, pf.file_name),
                         (8, 40247, "SPRINGFIELD ZZ", "eStmt_2031-01-10.pdf"))

    def test_yes_pdf(self):
        p = self.pdf("YearEndSummary_2031.pdf", "bofa_yes.txt")
        self.assertEqual(bofa.sniff_pdf(p), "bofa-yes")
        pf = bofa.parse_yes(p, RULES)
        self.assertEqual((len(pf.txns), pf.windows), (10, {"card": ("2030-01-01", "2030-12-31")}))

    def test_deposit_pdf_not_mine(self):
        p = self.pdf("eStmt_2031-01-10.pdf", "bofa_estmt_deposit.txt")
        self.assertEqual(bofa.sniff_pdf(p), "bofa-estmt-deposit")
        with self.assertRaises(M.NotMine):
            bofa.parse_estmt(p, RULES)

    def test_broken_pdf(self):
        p = self.write("broken.pdf", b"%PDF-1.4\nthis is not a pdf body\n")
        self.assertIsNone(bofa.sniff_pdf(p))
        with self.assertRaises((M.ParseError, M.NotMine)):
            bofa.parse_estmt(p, RULES)


if __name__ == "__main__":
    unittest.main()
