"""Tests for taxes.py: synthetic figures only, parameters from the SAMPLE_BUDGET [tax.<year>] tables.
Expected values are worked by hand (cents; each line rounded half-up)."""
import copy
import json
import tomllib
import unittest

from util import SAMPLE_BUDGET
import taxes as T

BUDGET = tomllib.loads(SAMPLE_BUDGET)
KEYS = {"year", "assumption", "lines", "federal_cents", "se_cents", "state_local_cents", "total_cents", "paid_cents",
        "balance_due_cents", "required_cents", "marginal_rate", "notes", "quarters"}
LINES = {"schedule_c_gross", "biz_expenses", "home_office", "schedule_c_net", "nese", "se_tax", "half_se", "agi",
         "std_deduction", "taxable_before_qbi", "qbi_deduction", "taxable_income", "federal_ordinary_tax",
         "federal_pref_tax", "state_taxable", "state_tax", "local_tax"}


def est(year=2026, budget=None, **inc):
    return T.estimate(year, inc, budget or BUDGET)


def with_entity(status):
    b = copy.deepcopy(BUDGET)
    b["entity"]["status"] = status
    return b


def has_note(r, text):
    return any(text in n for n in r["notes"])


class BracketTests(unittest.TestCase):
    def test_boundaries(self):
        br = BUDGET["tax"]["2026"]["brackets"]
        cases = {0: 0, 1: 0, 5: 1,                              # 0.5 cent rounds up
                 1_240_000: 124_000, 1_240_001: 124_000, 1_240_100: 124_012,   # $12,400 | +$1 at 12%
                 5_040_000: 580_000, 5_040_100: 580_022,        # $50,400 | +$1 at 22%
                 70_000_000: 21_495_725}                        # $700,000 reaches 37%
        for cents, want in cases.items():
            self.assertEqual(T.bracket_tax(cents, br), want, cents)

    def test_federal_through_estimate(self):
        r = est(w2_cents=2_850_000)                             # wages - $16,100 = $12,400 taxable
        self.assertEqual((r["lines"]["taxable_income"], r["federal_cents"], r["se_cents"]), (1_240_000, 124_000, 0))
        self.assertEqual(est(w2_cents=2_850_100)["federal_cents"], 124_012)
        self.assertEqual(est(w2_cents=1_610_000)["federal_cents"], 0)   # wages at the standard deduction


class SelfEmploymentTests(unittest.TestCase):
    def test_se_tax_below_wage_base(self):
        r = est(se_gross_cents=2_247_380)
        L = r["lines"]
        self.assertEqual(L["schedule_c_net"], 2_247_380)
        self.assertEqual(L["nese"], 2_075_455)                  # x 0.9235
        self.assertEqual(r["se_cents"], 317_544)                # 257,356 (12.4%) + 60,188 (2.9%): about $3,175
        self.assertEqual(L["half_se"], 158_772)

    def test_400_threshold(self):
        below = est(se_gross_cents=43_300)                      # NESE $399.88
        self.assertEqual((below["lines"]["nese"], below["se_cents"]), (39_988, 0))
        self.assertEqual(est(se_gross_cents=43_400)["se_cents"], 6_132)   # NESE $400.80: 12.4% + 2.9%, each rounded

    def test_wage_base(self):
        self.assertEqual(est(se_gross_cents=2_247_380, w2_cents=18_400_000)["se_cents"], 6_200 + 60_188)
        self.assertEqual(est(se_gross_cents=2_247_380, w2_cents=20_000_000)["se_cents"], 60_188)

    def test_loss_offsets_other_income(self):
        r = est(se_gross_cents=108_235, biz_expense_cents=316_420, w2_cents=3_000_000)
        L = r["lines"]
        self.assertEqual((L["schedule_c_net"], r["se_cents"], L["agi"], L["qbi_deduction"]), (-208_185, 0, 2_791_815, 0))

    def test_home_office_cannot_create_loss(self):
        r = est(se_gross_cents=512_806, biz_expense_cents=400_000, home_office_cents=163_492)
        self.assertEqual((r["lines"]["home_office"], r["lines"]["schedule_c_net"]), (112_806, 0))
        self.assertTrue(has_note(r, "home office deduction limited"))
        self.assertTrue(has_note(r, "exclusive"))               # sample [home_office] exclusive = false


class QBITests(unittest.TestCase):
    def test_cap_binds_at_low_income(self):
        r = est(se_gross_cents=2_000_000)
        L = r["lines"]
        self.assertEqual((L["se_tax"], L["half_se"], L["agi"]), (282_591, 141_296, 1_858_704))
        self.assertEqual(L["taxable_before_qbi"], 248_704)
        self.assertEqual(L["qbi_deduction"], 49_741)            # 20% of taxable income, not 20% of QBI (371,741)
        self.assertEqual(L["taxable_income"], 198_963)
        self.assertEqual(r["federal_cents"], 19_896)
        self.assertTrue(has_note(r, "cap binds"))

    def test_uncapped_and_retirement(self):
        r = est(se_gross_cents=2_000_000, w2_cents=5_000_000)
        self.assertEqual((r["lines"]["qbi_deduction"], r["federal_cents"]), (371_741, 560_436))
        self.assertFalse(has_note(r, "cap binds"))
        r = est(se_gross_cents=2_000_000, w2_cents=5_000_000, retirement_pretax_cents=463_718,
                solo401k_pretax_cents=463_718)
        self.assertEqual((r["lines"]["agi"], r["lines"]["qbi_deduction"]), (6_394_986, 278_997))
        r = est(se_gross_cents=2_000_000, w2_cents=5_000_000, retirement_pretax_cents=463_718)   # IRA only
        self.assertEqual((r["lines"]["agi"], r["lines"]["qbi_deduction"]), (6_394_986, 371_741))


class PreferentialTests(unittest.TestCase):
    def test_all_at_zero_percent(self):
        L = est(w2_cents=4_000_000, ltcg_cents=2_000_000)["lines"]
        self.assertEqual((L["taxable_income"], L["federal_ordinary_tax"], L["federal_pref_tax"]), (4_390_000, 262_000, 0))

    def test_straddles_zero_max(self):
        r = est(w2_cents=6_000_000, ltcg_cents=1_500_000, dividends_cents=487_215, qualified_dividends_cents=487_215)
        L = r["lines"]
        self.assertEqual(L["taxable_income"], 6_377_215)
        self.assertEqual(L["federal_ordinary_tax"], 502_000)    # on $43,900
        self.assertEqual(L["federal_pref_tax"], 214_832)        # $5,550 at 0%, $14,322.15 at 15%
        self.assertEqual(r["federal_cents"], 716_832)

    def test_nonqualified_dividends_are_ordinary(self):
        self.assertEqual(est(w2_cents=6_000_000, dividends_cents=487_215)["federal_cents"],
                         est(w2_cents=6_487_215)["federal_cents"])

    def test_capital_loss_limited(self):
        r = est(w2_cents=3_926_450, ltcg_cents=-1_183_627)
        self.assertEqual((r["lines"]["agi"], r["lines"]["federal_pref_tax"]), (3_626_450, 0))
        self.assertTrue(has_note(r, "capital loss"))


class StateTests(unittest.TestCase):
    def test_state_and_local(self):
        r = est(w2_cents=3_002_000)
        L = r["lines"]
        self.assertEqual(L["state_taxable"], 2_347_000)            # AGI - $3,350 - $3,200
        self.assertEqual(L["state_tax"], 106_233)                  # lower brackets + 4.75% x 2,047,000 = 106,232.5, half-up
        self.assertEqual(L["local_tax"], 75_104)                   # 3.2%
        self.assertEqual(r["state_local_cents"], 181_337)
        self.assertEqual(r["federal_cents"], 142_240)
        self.assertEqual(r["total_cents"], 323_577)

    def test_state_table_is_the_same_as_the_flat_keys(self):
        b = copy.deepcopy(BUDGET)
        t = b["tax"]["2026"]
        t["state"] = {"std_deduction": t.pop("state_std_deduction"), "exemption": t.pop("state_exemption"),
                      "brackets": t.pop("state_brackets"), "local_rate": t.pop("local_rate")}
        self.assertEqual(est(budget=b, w2_cents=3_002_000), est(w2_cents=3_002_000))
        t["state"]["local_rate"] = 0                                # the sub-table wins over a flat key
        t["local_rate"] = 0.032
        r = est(budget=b, w2_cents=3_002_000)
        self.assertEqual((r["lines"]["local_tax"], r["state_local_cents"]), (0, 106_233))
        del t["state"]["brackets"]                                  # a missing figure is named, not guessed
        r = est(budget=b, w2_cents=3_002_000)
        self.assertIsNone(r["total_cents"])
        self.assertTrue(has_note(r, "state_brackets"))
        b["tax"]["2026"]["state"] = "ZZ"                            # not a table: ignored
        self.assertIsNone(est(budget=b, w2_cents=3_002_000)["total_cents"])

    def test_floor_and_budget_notes(self):
        r = est(w2_cents=487_163)
        self.assertEqual((r["lines"]["state_taxable"], r["state_local_cents"], r["total_cents"]), (0, 0, 0))
        self.assertIn("sample", r["notes"])                     # [tax.2026] notes pass through


class EntityAndYearTests(unittest.TestCase):
    def test_s_corp_not_modeled(self):
        r = est(budget=with_entity("s-corp"), se_gross_cents=2_247_380)
        self.assertEqual(set(r), KEYS)
        self.assertIsNone(r["total_cents"])
        self.assertIsNone(r["se_cents"])
        self.assertEqual(r["quarters"], [])
        self.assertTrue(has_note(r, "1120-S"))

    def test_pending_computes_like_disregarded(self):
        a = est(se_gross_cents=2_247_380)
        b = est(budget=with_entity("pending"), se_gross_cents=2_247_380)
        self.assertEqual(a["assumption"], "disregarded LLC: Schedule C + SE tax")
        self.assertEqual(b["assumption"], "assumes no S-corp election (unconfirmed)")
        self.assertEqual((a["lines"], a["total_cents"]), (b["lines"], b["total_cents"]))

    def test_missing_year(self):
        r = est(year=2025, se_gross_cents=2_247_380, w2_withheld_cents=13_874)
        self.assertEqual(set(r), KEYS)
        self.assertIsNone(r["total_cents"])
        self.assertIsNone(r["required_cents"])
        self.assertEqual((r["paid_cents"], r["lines"], r["quarters"]), (13_874, {}, []))
        self.assertTrue(has_note(r, "2025"))
        self.assertEqual(T.quarterly(2025, BUDGET, 117_455), [])
        self.assertIsNone(T.solo401k_ceiling(2_247_380, 2025, BUDGET)["total_cents"])

    def test_missing_key(self):
        b = copy.deepcopy(BUDGET)
        del b["tax"]["2026"]["state_brackets"]
        r = est(budget=b, w2_cents=3_000_000)
        self.assertIsNone(r["total_cents"])
        self.assertTrue(has_note(r, "state_brackets"))

    def test_shape(self):
        r = est(se_gross_cents=2_247_380, fellowship_cents=1_073_915)
        self.assertEqual(set(r), KEYS)
        self.assertEqual(set(r["lines"]), LINES)
        self.assertTrue(all(isinstance(v, int) for v in r["lines"].values()))
        self.assertEqual(r["total_cents"], r["federal_cents"] + r["se_cents"] + r["state_local_cents"])
        self.assertEqual(len(r["quarters"]), 4)
        json.dumps(r)


class Solo401kTests(unittest.TestCase):
    def test_deferral_not_capped(self):
        c = T.solo401k_ceiling(2_247_380, 2026, BUDGET)
        self.assertEqual(c, {"net_se_cents": 2_247_380, "half_se_cents": 158_772, "plan_comp_cents": 2_088_608,
                             "employer_max_cents": 417_722, "employee_max_cents": 1_670_886,
                             "total_cents": 2_088_608})        # about $20,886

    def test_deferral_capped(self):
        c = T.solo401k_ceiling(4_316_270, 2026, BUDGET)
        self.assertEqual(c["half_se_cents"], 304_935)
        self.assertEqual(c["employee_max_cents"], 2_450_000)    # k401_deferral
        self.assertEqual(c["employer_max_cents"], 802_267)      # 20% of 4,011,335
        self.assertEqual(c["total_cents"], 3_252_267)           # $32,522.67

    def test_no_profit(self):
        for net in (0, -48_317):
            self.assertEqual(T.solo401k_ceiling(net, 2026, BUDGET)["total_cents"], 0)


class SafeHarborTests(unittest.TestCase):
    INC = {"se_gross_cents": 4_316_270}                         # 2027 total 1,077,176; 90% = 969,458

    def test_prior_year_wins(self):
        r = T.estimate(2027, dict(self.INC, prior_year_total_cents=512_734), BUDGET)
        self.assertEqual(r["total_cents"], 1_077_176)
        self.assertEqual(r["required_cents"], 512_734)
        self.assertEqual(sum(q["amount_cents"] for q in r["quarters"]), 512_734)
        self.assertEqual(r["quarters"][-1]["due"], "2028-01-18")

    def test_current_year_wins(self):
        r = T.estimate(2027, dict(self.INC, prior_year_total_cents=1_200_000), BUDGET)
        self.assertEqual(r["required_cents"], 969_458)

    def test_no_prior_given(self):
        r = T.estimate(2027, dict(self.INC), BUDGET)
        self.assertEqual(r["required_cents"], 969_458)
        self.assertTrue(has_note(r, "prior-year (2026) safe harbor not used"))

    def test_zero_prior_year_tax(self):
        r = T.estimate(2027, dict(self.INC, prior_year_total_cents=0), BUDGET)
        self.assertEqual(r["required_cents"], 0)
        self.assertTrue(has_note(r, "no prior-year tax"))


class PaymentTests(unittest.TestCase):
    def test_paid_and_balance(self):
        r = est(w2_cents=3_002_000, w2_withheld_cents=96_472, estimated_paid_cents=51_309, state_paid_cents=21_836)
        self.assertEqual(r["paid_cents"], 169_617)
        self.assertEqual(r["balance_due_cents"], 323_577 - 169_617)
        self.assertEqual(sum(q["paid_cents"] for q in r["quarters"]), 169_617)
        self.assertTrue(has_note(r, "under $1,000"))            # 142,240 federal - 96,472 withheld

    def test_dated_payments_and_withholding(self):
        r = T.estimate(2026, {"w2_cents": 3_002_000, "w2_withheld_cents": 96_472}, BUDGET,
                       paid=[{"date": "2026-04-01", "cents": 51_309}])
        self.assertEqual(r["paid_cents"], 147_781)
        q1 = r["quarters"][0]                                   # 72,805 due; 24,118 withheld + 51,309 by Apr 15
        self.assertEqual((q1["amount_cents"], q1["paid_cents"], q1["note"]), (72_805, 72_805, ""))

    def test_credits(self):
        r = est(w2_cents=3_002_000, credits_cents=47_315)
        self.assertEqual((r["federal_cents"], r["lines"]["federal_credits"]), (94_925, 47_315))
        self.assertEqual(est(w2_cents=3_002_000, credits_cents=183_917)["federal_cents"], 0)


class QuarterlyTests(unittest.TestCase):
    def amounts(self, **kw):
        return [q["amount_cents"] for q in T.quarterly(2026, BUDGET, 394_840, **kw)]

    def test_even_split(self):
        qs = T.quarterly(2026, BUDGET, 394_840)
        self.assertEqual([q["amount_cents"] for q in qs], [88_839] * 4)    # 90% of the total
        self.assertEqual([q["due"] for q in qs], ["2026-04-15", "2026-06-15", "2026-09-15", "2027-01-15"])
        self.assertEqual([q["period_end"] for q in qs], ["2026-03-31", "2026-05-31", "2026-08-31", "2026-12-31"])
        self.assertEqual([q["paid_cents"] for q in qs], [0] * 4)
        self.assertEqual([q["amount_cents"] for q in T.quarterly(2026, BUDGET, 0, required_cents=93_671)],
                         [23_418, 23_418, 23_418, 23_417])

    def test_income_after_aug_31(self):
        qs = T.quarterly(2026, BUDGET, 394_840, income_start="2026-09-01")
        self.assertEqual([q["amount_cents"] for q in qs], [0, 0, 0, 355_356])
        self.assertTrue(all("Schedule AI" in q["note"] for q in qs[:3]))
        self.assertEqual(qs[3]["note"], "")

    def test_income_mid_year(self):
        self.assertEqual(self.amounts(income_start="2026-07-01"), [0, 0, 177_678, 177_678])
        self.assertEqual(self.amounts(income_start="2026-08-31"), [0, 0, 177_678, 177_678])   # not after Aug 31
        self.assertEqual(self.amounts(income_start="2026-03-31"), [88_839] * 4)

    def test_payments_fill_earliest(self):
        qs = T.quarterly(2026, BUDGET, 394_840, [{"date": "2026-04-10", "cents": 97_412}])
        self.assertEqual([q["paid_cents"] for q in qs], [88_839, 8_573, 0, 0])
        self.assertEqual([q["note"] for q in qs], [""] * 4)
        qs = T.quarterly(2026, BUDGET, 394_840, [{"date": "2026-01-05", "cents": 486_255}])
        self.assertEqual([q["paid_cents"] for q in qs], [88_839, 88_839, 88_839, 219_738])   # overpayment on the last

    def test_late_payment_flagged(self):
        qs = T.quarterly(2026, BUDGET, 394_840, [{"date": "2026-05-01", "cents": 88_839}])
        self.assertEqual(qs[0]["paid_cents"], 88_839)
        self.assertIn("after the due date", qs[0]["note"])

    def test_estimate_passes_income_start(self):
        r = T.estimate(2026, {"se_gross_cents": 2_247_380}, BUDGET, income_start="2026-09-10")
        self.assertEqual([q["amount_cents"] for q in r["quarters"]], [0, 0, 0, r["required_cents"]])
        self.assertTrue(has_note(r, "Schedule AI"))

    def test_nothing_to_split(self):
        self.assertEqual(T.quarterly(2026, BUDGET, None), [])


class MarginalTests(unittest.TestCase):
    def test_mid_case(self):
        inc = {"se_gross_cents": 3_000_000, "fellowship_cents": 1_200_000}
        r = T.estimate(2026, inc, BUDGET)
        self.assertTrue(0.25 <= r["marginal_rate"] <= 0.40, r["marginal_rate"])
        bumped = T.estimate(2026, dict(inc, biz_expense_cents=12_683), BUDGET)
        self.assertAlmostEqual(r["marginal_rate"], (r["total_cents"] - bumped["total_cents"]) / 12_683, delta=0.0006)


if __name__ == "__main__":
    unittest.main()
