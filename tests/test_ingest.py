"""ingest (W6): candidates/settle, sniff dispatch, and run() with injected sniffers and parsers.
Synthetic files only, all inside TempEnv's temp dirs (never the real Downloads or data dir)."""
import errno
import json
import os
import re
import stat
import time
import unittest
from pathlib import Path
from unittest import mock

from util import TempEnv
import ingest
import ledger
import model as M


def put(path, data, mtime=None) -> Path:
    path = Path(path)
    path.write_text(data if isinstance(data, str) else json.dumps(data, sort_keys=True), encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def mode(p) -> int:
    return stat.S_IMODE(Path(p).stat().st_mode)


class FakeParser:
    """Parses JSON test files {'account'?, 'rows': [[posted, cents, desc]], 'window'}; bofa-csv
    takes the account from the file name (rules csv_name), like the real parser."""

    def __init__(self, source):
        self.source, self.names = source, []

    def __call__(self, path, rules):
        path = Path(path)
        self.names.append(path.name)
        d = json.loads(path.read_text(encoding="utf-8"))
        if d.get("bad"):
            raise M.ParseError("synthetic validation failure")
        acct = d.get("account")
        if self.source == "bofa-csv":
            acct = next(k for k, a in M.accounts(rules).items() if a.get("csv_name") and re.search(a["csv_name"], path.name))
        txns = [M.RawTxn(account=acct, posted=p, date=p, cents=c, desc_raw=s, source=self.source) for p, c, s in d["rows"]]
        return M.ParsedFile(source=self.source, rank=M.RANK[self.source], accounts=[acct],
                            windows={acct: tuple(d["window"])}, txns=txns)


def fake_sniffers() -> dict:
    def csv(p):
        return re.search(r"(Checking|Bad) account", Path(p).name) is not None

    def fidelity(p):
        return "fidelity-positions" if Path(p).name.startswith("Portfolio_Positions_") else None

    def pdf(p):
        n = Path(p).name
        if n.startswith("eStmt_deposit"):
            return ingest.DEPOSIT
        if n.startswith("eStmt_"):
            return "bofa-estmt"
        return "bofa-yes" if n.startswith("YearEndSummary_") else None

    return {"csv": csv, "fidelity": fidelity, "pdf": pdf}


CSV_DOC = {"rows": [["2026-10-01", -1234, "GROCERY STORE"], ["2026-10-02", -583, "TACO PLACE"]],
           "window": ["2026-10-01", "2026-10-20"]}


class EnvCase(unittest.TestCase):
    def setUp(self):
        cm = TempEnv()
        self.env = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.log = self.patch(mock.patch.object(M, "log"))
        self.dl, self.raw = self.env.downloads, self.env.paths.raw

    def patch(self, p):
        value = p.start()
        self.addCleanup(p.stop)
        return value


class CandidatesSettleTests(EnvCase):
    def setUp(self):
        super().setUp()
        self.patch(mock.patch.object(ingest, "SETTLE_SECONDS", 0.3))
        self.patch(mock.patch.object(ingest, "POLL_SECONDS", 0.05))

    def test_candidates(self):
        names = ["eStmt_2026-10-19.pdf", "YearEndSummary_2025.pdf", "Checking account.csv",
                 "Portfolio_Positions_Oct-26-2026.csv", "History_for_Account_X1.csv", "Accounts_History.csv"]
        for i, n in enumerate(reversed(names)):  # the last name gets the oldest mtime
            put(self.dl / n, "x", mtime=1_700_000_000 + 180 * i)
        put(self.dl / "notes.txt", "x")
        put(self.dl / "photo.pdf", "x")
        (self.dl / "sub").mkdir()
        put(self.dl / "sub" / "eStmt_2026-09-19.pdf", "x")  # not recursive
        (self.dl / "dir_account_.csv").mkdir()              # not a file
        os.symlink(self.dl / "notes.txt", self.dl / "eStmt_link.pdf")  # not a regular file
        self.assertEqual([p.name for p in ingest.candidates(self.dl)], list(reversed(names)))
        self.assertEqual(ingest.candidates(self.dl / "missing"), [])

    def test_candidates_skip_partial_names(self):
        for n in ("eStmt_a.pdf", "eStmt_a.pdf.part", "eStmt_b.pdf.crdownload", "eStmt_c.download", "eStmt_d.tmp"):
            put(self.dl / n, "x")
        with mock.patch.object(ingest, "GLOBS", ("eStmt_*",)):
            self.assertEqual([p.name for p in ingest.candidates(self.dl)], ["eStmt_a.pdf"])

    def test_settle_skips_empty_partial_and_missing(self):
        good = put(self.dl / "eStmt_a.pdf", "x")
        empty = self.dl / "eStmt_b.pdf"
        empty.touch()
        part = put(self.dl / "eStmt_c.pdf", "x")
        put(self.dl / "eStmt_c.pdf.part", "x")
        t0 = time.monotonic()
        got = ingest.settle([good, empty, part, self.dl / "eStmt_gone.pdf"], max_wait=1.0)
        elapsed = time.monotonic() - t0
        self.assertEqual(got, [good])
        self.assertTrue(0.9 <= elapsed < 3, elapsed)  # waited for the others until max_wait
        self.assertIn("2 file(s)", " ".join(map(str, self.log.call_args.args)))  # the missing one is dropped

    def test_settle_stops_waiting_for_missing_files(self):
        gone = put(self.dl / "eStmt_a.pdf", "")
        gone.unlink()  # a cancelled download: no file, no .part sibling
        t0 = time.monotonic()
        self.assertEqual(ingest.settle([gone], max_wait=30), [])
        self.assertLess(time.monotonic() - t0, 1.0)

    def test_settle_waits_for_a_quiet_period(self):
        fresh = put(self.dl / "eStmt_a.pdf", "x")
        t0 = time.monotonic()
        self.assertEqual(ingest.settle([fresh], max_wait=5), [fresh])
        self.assertTrue(0.25 <= time.monotonic() - t0 < 2.4)

    def test_settle_old_file_is_immediate(self):
        old = put(self.dl / "eStmt_a.pdf", "x", mtime=time.time() - 3600)
        t0 = time.monotonic()
        self.assertEqual(ingest.settle([old, old], max_wait=5), [old])
        self.assertLess(time.monotonic() - t0, 0.25)
        self.assertEqual(ingest.settle([], max_wait=5), [])


class SniffTests(EnvCase):
    def test_dispatch(self):
        fid = {"Portfolio_Positions_X.csv": "fidelity-positions", "History_for_Account_X.csv": "fidelity-history",
               "Accounts_History.csv": "something-else"}
        pdf = {"eStmt_a.pdf": "bofa-estmt", "eStmt_d.pdf": ingest.DEPOSIT, "YearEndSummary_2025.pdf": "bofa-yes",
               "eStmt_weird.pdf": "weird"}
        table = {"csv": lambda p: p.name.startswith("Checking account"), "fidelity": lambda p: fid.get(p.name),
                 "pdf": lambda p: pdf.get(p.name)}
        want = {"Checking account.csv": "bofa-csv", "Checking account.CSV": "bofa-csv",
                "Portfolio_Positions_X.csv": "fidelity-positions", "History_for_Account_X.csv": "fidelity-history",
                "Accounts_History.csv": None, "other.csv": None, "eStmt_a.pdf": "bofa-estmt", "eStmt_d.pdf": ingest.DEPOSIT,
                "YearEndSummary_2025.pdf": "bofa-yes", "eStmt_weird.pdf": None, "notes.txt": None}
        with mock.patch.dict(ingest.SNIFFERS, table):
            for name, source in want.items():
                self.assertEqual(ingest.sniff(self.dl / name), source, name)

    def test_missing_module_or_failing_sniffer_is_not_mine(self):
        def boom(p):
            raise RuntimeError("synthetic")
        with mock.patch.dict(ingest.SNIFFERS, {"csv": ("no_such_finance_module_w6", "sniff_csv"),
                                               "fidelity": ("no_such_finance_module_w6", "sniff"), "pdf": boom}):
            self.assertIsNone(ingest.sniff(self.dl / "Checking account.csv"))
            self.assertIsNone(ingest.sniff(self.dl / "eStmt_a.pdf"))


class RunTests(EnvCase):
    def setUp(self):
        super().setUp()
        self.parsers = {s: FakeParser(s) for s in ("bofa-csv", "bofa-estmt", "bofa-yes", "fidelity-positions")}
        self.patch(mock.patch.dict(ingest.PARSERS, self.parsers))
        self.patch(mock.patch.dict(ingest.SNIFFERS, fake_sniffers()))
        self.conn = self.env.conn()
        self.addCleanup(self.conn.close)
        self.rules = self.env.rules()

    def run_files(self, files, dry=False, conn="default"):
        return ingest.run(files, self.rules, self.conn if conn == "default" else conn, dry=dry)

    def count(self, table):
        return self.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def test_import_archives_and_duplicates_are_removed(self):
        f = put(self.dl / "Checking account.csv", CSV_DOC)
        sha = M.sha256_file(f)
        res = self.run_files([f])
        self.assertEqual(res, {"new": 2, "dup": 0, "failed": 0, "rejected": 0, "files": [
            {"name": "Checking account.csv", "status": "imported", "source": "bofa-csv", "rows": 2, "new": 2, "dup": 0}]})
        arch = self.raw / "bofa-csv" / f"20261026_{sha[:8]}_Checking account.csv"
        self.assertFalse(f.exists())
        self.assertEqual((mode(arch), mode(arch.parent), mode(self.raw)), (0o644, 0o755, 0o755))  # shared store
        imp = self.conn.execute("SELECT archived, file_name, sha256 FROM imports").fetchone()
        self.assertEqual(tuple(imp), (f"bofa-csv/{arch.name}", "Checking account.csv", sha))
        for today in ("2026-10-26", "2026-10-28"):  # the same bytes again, also on a later day
            with mock.patch.dict(os.environ, {"FINANCE_TODAY": today}):
                put(f, CSV_DOC)
                res = self.run_files([f])
            self.assertEqual([(x["status"], x["new"]) for x in res["files"]], [("duplicate", 0)])
            self.assertFalse(f.exists())
            self.assertEqual(list(arch.parent.iterdir()), [arch])
        self.assertEqual((self.count("txn"), self.count("imports")), (2, 1))

    def test_unrecognized_files_stay_put(self):
        a = put(self.dl / "notes.csv", "a,b\n1,2\n")
        b = put(self.dl / "History_for_Account_Z12345678.csv", "x")
        res = self.run_files([a, b])
        self.assertEqual([(x["name"], x["status"], x["source"]) for x in res["files"]],
                         [("notes.csv", "not-mine", None), ("History_for_Account_Z…5678.csv", "not-mine", None)])
        self.assertEqual((res["rejected"], res["failed"]), (2, 0))
        self.assertTrue(a.exists() and b.exists())
        self.assertFalse(self.raw.exists())

    def test_parse_error_moves_to_failed(self):
        f = put(self.dl / "Bad account.csv", {"bad": True})
        sha = M.sha256_file(f)
        res = self.run_files([f])
        self.assertEqual(([x["status"] for x in res["files"]], res["failed"]), (["failed"], 1))
        moved = self.raw / "_failed" / f"20261026_{sha[:8]}_Bad account.csv"
        self.assertFalse(f.exists())
        self.assertEqual((mode(moved), mode(moved.parent)), (0o644, 0o755))
        self.assertEqual(ingest.failed_files(), [{"name": "Bad account.csv", "date": "2026-10-26"}])
        self.assertEqual(self.count("imports"), 0)
        put(f, {"bad": True})  # the same broken file again: still one copy in _failed
        self.run_files([f])
        self.assertEqual((f.exists(), len(list(moved.parent.iterdir()))), (False, 1))

    def test_missing_parser_module_leaves_the_file(self):
        f = put(self.dl / "Checking account.csv", CSV_DOC)
        with mock.patch.dict(ingest.PARSERS, {"bofa-csv": ("no_such_finance_module_w6", "parse_csv")}):
            res = self.run_files([f])
        self.assertEqual([x["status"] for x in res["files"]], ["failed"])
        self.assertTrue(f.exists())
        self.assertFalse((self.raw / "_failed").exists())

    def test_dry_run_moves_nothing_and_writes_nothing(self):
        files = [put(self.dl / "Checking account.csv", CSV_DOC), put(self.dl / "Bad account.csv", {"bad": True}),
                 put(self.dl / "notes.pdf", "x"), put(self.dl / "eStmt_deposit_2026-10-19.pdf", "x")]
        for conn in (self.conn, None):
            res = self.run_files(files, dry=True, conn=conn)
            self.assertEqual(sorted((x["name"], x["status"], x["rows"]) for x in res["files"]),
                             [("Bad account.csv", "dry-fail", 0), ("Checking account.csv", "dry-ok", 2),
                              ("eStmt_deposit_2026-10-19.pdf", "dry-ok", 0), ("notes.pdf", "not-mine", 0)])
            self.assertEqual((res["new"], res["failed"], res["rejected"]), (0, 1, 1))
        self.assertTrue(all(f.exists() for f in files))
        self.assertFalse(self.raw.exists())
        self.assertEqual((self.count("txn"), self.count("imports")), (0, 0))
        with self.assertRaises(ValueError):
            ingest.run(files, self.rules, None, dry=False)

    def test_higher_rank_first_and_deposit_archived(self):
        shared = ["2025-12-22", -613, "SHOP A"]
        dep = put(self.dl / "eStmt_deposit_2026-01-19.pdf", "deposit", mtime=1_700_000_000)
        yes = put(self.dl / "YearEndSummary_2025.pdf", {"account": "card", "rows": [shared, ["2025-06-01", -117, "SHOP B"]],
                                                        "window": ["2025-01-01", "2025-12-31"]}, mtime=1_700_000_100)
        stm = put(self.dl / "eStmt_2026-01-19.pdf", {"account": "card", "rows": [shared],
                                                     "window": ["2025-12-20", "2026-01-19"]}, mtime=1_700_000_200)
        res = self.run_files([dep, yes, stm])
        self.assertEqual([(x["source"], x["status"], x["new"], x["dup"]) for x in res["files"]],
                         [("bofa-estmt", "imported", 1, 0), ("bofa-yes", "imported", 1, 1), (ingest.DEPOSIT, "archived", 0, 0)])
        self.assertEqual([p.name.split("_", 2)[2] for p in (self.raw / ingest.DEPOSIT).iterdir()], ["eStmt_deposit_2026-01-19.pdf"])
        self.assertFalse(dep.exists() or yes.exists() or stm.exists())
        self.assertEqual([(r["posted"], r["source"]) for r in ledger.visible(self.conn, account="card", by="posted")],
                         [("2025-06-01", "bofa-yes"), ("2025-12-22", "bofa-estmt")])

    def test_sweep_of_downloads_when_files_is_none(self):
        put(self.dl / "Checking account.csv", CSV_DOC, mtime=time.time() - 3600)
        put(self.dl / "unrelated.txt", "x")
        with mock.patch.dict(os.environ, {"FINANCE_SETTLE_MAX": "2"}):
            res = ingest.run(None, self.rules, self.conn, dry=False)
        self.assertEqual([(x["name"], x["status"]) for x in res["files"]], [("Checking account.csv", "imported")])
        self.assertTrue((self.dl / "unrelated.txt").exists())

    def test_archive_never_overwrites(self):
        f = put(self.dl / "Checking account.csv", CSV_DOC)
        sha = M.sha256_file(f)
        d = self.raw / "bofa-csv"
        d.mkdir(parents=True)
        squatter = put(d / f"20261026_{sha[:8]}_Checking account.csv", "different bytes")
        self.assertEqual(self.run_files([f])["files"][0]["status"], "imported")
        self.assertEqual(squatter.read_text(), "different bytes")
        moved = d / f"20261026_{sha[:8]}-1_Checking account.csv"
        self.assertEqual((M.sha256_file(moved), mode(moved)), (sha, 0o644))
        self.assertEqual(self.conn.execute("SELECT archived FROM imports").fetchone()[0], f"bofa-csv/{moved.name}")

    def test_cross_device_move_copies(self):
        f = put(self.dl / "Checking account.csv", CSV_DOC)
        sha, real_link = M.sha256_file(f), os.link

        def link(src, dst, *a, **kw):
            if Path(src).parent == self.dl:
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return real_link(src, dst, *a, **kw)

        with mock.patch("os.link", side_effect=link):
            self.assertEqual(self.run_files([f])["files"][0]["status"], "imported")
        self.assertFalse(f.exists())
        files = list((self.raw / "bofa-csv").iterdir())
        self.assertEqual([p.name for p in files], [f"20261026_{sha[:8]}_Checking account.csv"])  # no temp left
        self.assertEqual((M.sha256_file(files[0]), mode(files[0])), (sha, 0o644))

    def test_reingest_from_failed_parses_under_the_original_name(self):
        f = put(self.dl / "Checking account.csv", CSV_DOC)
        sha = M.sha256_file(f)

        def broken(path, rules):
            raise M.ParseError("synthetic parser bug")

        with mock.patch.dict(ingest.PARSERS, {"bofa-csv": broken}):
            self.assertEqual(self.run_files([f])["files"][0]["status"], "failed")
        failed = self.raw / "_failed" / f"20261026_{sha[:8]}_Checking account.csv"
        res = self.run_files([failed])
        self.assertEqual([(x["name"], x["status"], x["new"]) for x in res["files"]], [("Checking account.csv", "imported", 2)])
        self.assertEqual(self.parsers["bofa-csv"].names, ["Checking account.csv"])
        self.assertFalse(failed.exists())
        self.assertTrue((self.raw / "bofa-csv" / f"20261026_{sha[:8]}_Checking account.csv").is_file())
        self.assertEqual(ingest.failed_files(), [])
        self.assertEqual([p.name for p in self.env.data.iterdir() if p.name.startswith(".")], [])
        self.assertEqual(self.run_files([self.raw / "bofa-csv" / f"20261026_{sha[:8]}_Checking account.csv"])["files"][0]["status"],
                         "duplicate")  # an archived file given again is left where it is
        self.assertTrue((self.raw / "bofa-csv" / f"20261026_{sha[:8]}_Checking account.csv").is_file())


if __name__ == "__main__":
    unittest.main()
