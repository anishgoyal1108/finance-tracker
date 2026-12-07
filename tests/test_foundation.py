"""Smoke tests for the shared contract (model.py) and the ledger core (ledger.py)."""
import os
import stat
import unittest
from pathlib import Path
from unittest import mock

from util import TempEnv, add_rows, make_txn
import finance
import ledger
import model as M


class MoneyTests(unittest.TestCase):
    def test_to_cents(self):
        cases = {"1,234.56": 123456, "-1,234.56": -123456, "$1,234.56": 123456, "-$1,234.56": -123456,
                 "(13.00)": -1300, "+12.3": 1230, "0.01": 1, "$-17.00": -1700, "-12.3400": -1234, ".8": 80}
        for s, want in cases.items():
            self.assertEqual(M.to_cents(s), want, s)
        for bad in ("", "abc", "1.234", "12.345", "1,2,3.4.5"):
            with self.assertRaises(M.ParseError, msg=bad):
                M.to_cents(bad)

    def test_fmt(self):
        self.assertEqual(M.fmt_usd(123456), "$1,234.56")
        self.assertEqual(M.fmt_usd(-1700), "-$17.00")
        self.assertEqual(M.fmt_usd(5, plus=True), "+$0.05")
        self.assertEqual(M.fmt_usd(None), "—")


class MaskTests(unittest.TestCase):
    def test_mask(self):
        self.assertEqual(M.mask_digits("Account# 1234 5678 9012 3333 x"), "Account# …3333 x")
        self.assertEqual(M.mask_digits("Confirmation# 1234567890"), "Confirmation# …7890")
        self.assertEqual(M.mask_digits("CRD 3333 ref 123456"), "CRD 3333 ref 123456")

    def test_desc_key_frozen(self):
        self.assertEqual(M.desc_key_v1("Online Banking payment to CRD 3333 Confirmation# …7890"),
                         "ONLINE BANKING PAYMENT TO CRD 3333 CONF#")
        self.assertEqual(M.desc_key_v1("SPOTIFY  P1234567 …4567"), "SPOTIFY P# #")


class LedgerTests(unittest.TestCase):
    def test_insert_dupseq_and_idempotency(self):
        with TempEnv() as env:
            conn = env.conn()
            rows = [make_txn(cents=-743, desc="SNACK SHOP 10/01"), make_txn(cents=-743, desc="SNACK SHOP 10/01"),
                    make_txn(cents=-117, desc="OTHER")]
            r1 = add_rows(conn, rows)
            self.assertEqual((r1["new"], r1["dup"]), (3, 0))
            again = [make_txn(cents=-743, desc="SNACK SHOP 10/01"), make_txn(cents=-743, desc="SNACK SHOP 10/01"),
                     make_txn(cents=-117, desc="OTHER"), make_txn(cents=-743, desc="SNACK SHOP 10/01")]
            r2 = add_rows(conn, again)
            self.assertEqual((r2["new"], r2["dup"]), (1, 3))
            self.assertEqual(conn.execute("SELECT count(*) FROM txn").fetchone()[0], 4)

    def test_already_imported(self):
        with TempEnv() as env:
            conn = env.conn()
            add_rows(conn, [make_txn()], sha="abc")
            with self.assertRaises(M.AlreadyImported):
                add_rows(conn, [make_txn()], sha="abc")

    def test_rank_window_hides_lower(self):
        with TempEnv() as env:
            conn = env.conn()
            add_rows(conn, [make_txn(account="card", posted="2025-12-22", cents=-613, desc="SHOP A", source="bofa-yes")],
                     source="bofa-yes", windows={"card": ("2025-01-01", "2025-12-31")})
            add_rows(conn, [make_txn(account="card", posted="2025-12-22", cents=-613, desc="SHOP A CITY ST", source="bofa-estmt")],
                     source="bofa-estmt", windows={"card": ("2025-12-20", "2026-01-19")})
            vis = ledger.visible(conn, account="card")
            self.assertEqual([r["source"] for r in vis], ["bofa-estmt"])
            self.assertEqual(conn.execute("SELECT count(*) FROM txn").fetchone()[0], 2)

    def test_higher_rank_takes_over_same_fingerprint(self):
        with TempEnv() as env:
            conn = env.conn()
            low = make_txn(account="card", posted="2025-12-22", cents=-613, desc="SHOP A", source="bofa-yes")
            add_rows(conn, [low], source="bofa-yes", windows={"card": ("2025-01-01", "2025-12-31")})
            high = make_txn(account="card", posted="2025-12-22", cents=-613, desc="SHOP A", source="bofa-estmt")
            r = add_rows(conn, [high], source="bofa-estmt", windows={"card": ("2025-12-20", "2026-01-19")})
            self.assertEqual((r["new"], r["dup"]), (0, 1))
            vis = ledger.visible(conn, account="card")
            self.assertEqual([(v["source"], v["rank"]) for v in vis], [("bofa-estmt", 3)])

    def test_latest_balance(self):
        with TempEnv() as env:
            conn = env.conn()
            add_rows(conn, [make_txn(posted="2026-10-20", cents=-1093), make_txn(posted="2026-10-27", cents=-613, desc="LATER")],
                     balances=[M.Balance("checking", "2026-10-26", 104871, "csv_end", "bofa-csv")])
            b = ledger.latest_balance(conn, "checking")
            self.assertEqual((b["cents"], b["date"], b["anchor_kind"]), (104258, "2026-10-27", "csv_end"))

    def test_invoice_and_alert_helpers(self):
        with TempEnv() as env:
            conn = env.conn()
            with ledger.tx(conn):
                ledger.upsert_invoice(conn, {"id": "x-1", "client": "exampleco", "cents": 287413, "status": "draft"})
                ledger.upsert_invoice(conn, {"id": "x-1", "client": "exampleco", "cents": 287413, "status": "sent",
                                             "sent_on": "2026-10-01"})
            inv = ledger.invoices(conn)
            self.assertEqual((len(inv), inv[0]["status"]), (1, "sent"))
            st = ledger.alert_touch(conn, "k", "2026-10-26")
            self.assertEqual(st, {"first_seen": "2026-10-26", "last_notified": None})
            ledger.alert_notified(conn, "k", "2026-10-26")
            self.assertEqual(ledger.alert_touch(conn, "k", "2026-10-27")["last_notified"], "2026-10-26")

    def test_db_mode(self):
        import os
        with TempEnv() as env:
            env.conn()
            self.assertEqual(oct(os.stat(env.paths.db).st_mode)[-3:], "600")


class PathsTests(unittest.TestCase):
    def test_store_and_local_layout(self):
        with TempEnv() as env:
            p = M.paths()
            s = env.vault / "Finance" / "_store"
            self.assertEqual((p.store, p.rules, p.budget, p.raw, p.inbox, p.dump, p.dump_meta),
                             (s, s / "rules.toml", s / "budget.toml", s / "raw", s / "inbox", s / "ledger.sql", s / "ledger.json"))
            self.assertEqual((p.db, p.lock, p.logs, p.backups),
                             (env.data / "ledger.sqlite", env.data / "finance.lock", env.data / "logs", env.data / "backups"))
            with mock.patch.dict(os.environ, {"FINANCE_STORE": ""}):
                self.assertEqual(M.paths().store, s)  # the default: inside the vault
            with mock.patch.dict(os.environ, {"FINANCE_STORE": str(env.root / "elsewhere")}):
                self.assertEqual(M.paths().rules, env.root / "elsewhere" / "rules.toml")
            self.assertEqual(M.load_rules(p)["accounts"]["checking"]["last4"], "1111")

    def test_output_folder_and_host_gate_come_from_the_environment(self):
        with TempEnv() as env:
            p = M.paths()
            self.assertEqual((p.out, p.host_gate), (env.vault / "Finance", env.root / "gate.sh"))
            with mock.patch.dict(os.environ, {"FINANCE_OUTPUT": str(env.vault / "Money"), "FINANCE_STORE": "", "FINANCE_HOST_GATE": ""}):
                p = M.paths()
                self.assertEqual((p.out, p.store, p.rules), (env.vault / "Money", env.vault / "Money" / "_store",
                                                             env.vault / "Money" / "_store" / "rules.toml"))
                self.assertIsNone(p.host_gate)   # empty counts as unset: single-machine mode
        with TempEnv(gate_exit=None):
            self.assertIsNone(M.paths().host_gate)
            self.assertNotIn("FINANCE_HOST_GATE", os.environ)

    def test_env_file_gives_settings_but_never_the_credential(self):
        with TempEnv() as env:
            (env.conf / "env").write_text("# settings\nFINANCE_OUTPUT=/elsewhere/Money\n"
                                          f"FINANCE_DOWNLOADS={env.root}/other\nFINANCE_DAILY_PATTERN='Daily/%Y-%m-%d.md'\n"
                                          "SIMPLEFIN_ACCESS_URL=https://USERx1:PASSx2@bridge.example.invalid/simplefin\n")
            with mock.patch.dict(os.environ, {"FINANCE_STORE": ""}):
                finance.load_plain_env()
                self.assertEqual(os.environ["FINANCE_OUTPUT"], "/elsewhere/Money")
                self.assertEqual(os.environ["FINANCE_DAILY_PATTERN"], "Daily/%Y-%m-%d.md")      # quotes stripped
                self.assertEqual(os.environ["FINANCE_DOWNLOADS"], str(env.downloads))           # the environment wins
                self.assertFalse([k for k in os.environ if k.startswith("SIMPLEFIN_")])
                p = M.paths()
                self.assertEqual((p.out, p.store), (Path("/elsewhere/Money"), Path("/elsewhere/Money/_store")))
            self.assertNotIn("FINANCE_OUTPUT", os.environ)

    def test_machine_id_and_label(self):
        with TempEnv():
            self.assertEqual((M.machine_id(), M.host_label()), ("test-machine-0", "test-host"))
            with mock.patch.dict(os.environ, {"FINANCE_MACHINE_ID": "", "FINANCE_HOST_LABEL": ""}), \
                    mock.patch.dict(M._LABEL, clear=True), \
                    mock.patch.object(M.subprocess, "run", side_effect=OSError("no tailscale here")), \
                    mock.patch.object(M.socket, "gethostname", return_value="box-1"):
                self.assertEqual(M.host_label(), "box-1")  # no tailscale: the hostname
                self.assertTrue(M.machine_id())
            ts = mock.Mock(returncode=0, stdout=b'{"Self": {"DNSName": "laptop-2.tail0000.ts.net."}}')
            with mock.patch.dict(os.environ, {"FINANCE_HOST_LABEL": ""}), mock.patch.dict(M._LABEL, clear=True), \
                    mock.patch.object(M.subprocess, "run", return_value=ts) as run:
                self.assertEqual((M.host_label(), M.host_label()), ("laptop-2", "laptop-2"))
                self.assertEqual(run.call_count, 1)  # cached per process
                self.assertEqual(run.call_args.args[0], ["tailscale", "status", "--self", "--json"])

    def test_shared_dir_is_755_whatever_the_umask(self):
        with TempEnv() as env:
            old = os.umask(0o077)
            try:
                M.shared_dir(env.root / "x" / "y" / "z")
            finally:
                os.umask(old)
            for d in ("x", "x/y", "x/y/z"):
                self.assertEqual(stat.S_IMODE((env.root / d).stat().st_mode), 0o755, d)


if __name__ == "__main__":
    unittest.main()
