"""Ledger internals (W6): dup_seq across overlapping imports, edge shadowing, transfer pairing,
balance continuity, backup and rebuild. Synthetic data only, inside TempEnv's temp dirs."""
import hashlib
import json
import re
import sqlite3
import stat
import unittest
from pathlib import Path
from unittest import mock

from util import TempEnv, add_rows, make_txn
import ingest
import ledger
import model as M


def sf(posted, cents, desc, ext, account="card", date=None):
    """A SimpleFIN row (its ext_id makes the fingerprint source-specific)."""
    return make_txn(account=account, posted=posted, cents=cents, desc=desc, source="simplefin", ext_id=ext, date=date)


def est(posted, cents, desc, date=None, account="card"):
    return make_txn(account=account, posted=posted, cents=cents, desc=desc, source="bofa-estmt", date=date)


def by_desc(conn, desc):
    rows = conn.execute("SELECT * FROM txn WHERE desc_raw=?", (desc,)).fetchall()
    assert len(rows) == 1, (desc, len(rows))
    return rows[0]


def shadow_map(conn):
    """{lower desc: higher desc} for every shadowed row."""
    fps = {r["fp"]: r["desc_raw"] for r in conn.execute("SELECT fp, desc_raw FROM txn")}
    return {r["desc_raw"]: fps[r["shadowed_by"]]
            for r in conn.execute("SELECT desc_raw, shadowed_by FROM txn WHERE shadowed_by IS NOT NULL")}


def count(db: Path, table: str) -> int:
    c = sqlite3.connect(db)
    try:
        return c.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    finally:
        c.close()


class DupSeqTests(unittest.TestCase):
    SAME = dict(posted="2026-10-02", cents=-457, desc="COFFEE BAR 10/02")

    def test_two_then_three_identical_rows(self):
        with TempEnv() as env:
            conn = env.conn()
            r1 = add_rows(conn, [make_txn(**self.SAME), make_txn(**self.SAME)],
                          windows={"checking": ("2026-10-01", "2026-10-15")})
            r2 = add_rows(conn, [make_txn(**self.SAME) for _ in range(3)]
                          + [make_txn(posted="2026-10-16", cents=-117, desc="LATER")],
                          windows={"checking": ("2026-10-01", "2026-10-20")})
            self.assertEqual((r1["new"], r1["dup"]), (2, 0))
            self.assertEqual((r2["new"], r2["dup"]), (2, 2))  # the third copy and LATER are new
            self.assertEqual(sorted(r[0] for r in conn.execute("SELECT dup_seq FROM txn WHERE cents=-457")), [0, 1, 2])
            self.assertEqual(len(ledger.visible(conn, account="checking")), 4)

    def test_three_then_two_identical_rows(self):
        with TempEnv() as env:
            conn = env.conn()
            r1 = add_rows(conn, [make_txn(**self.SAME) for _ in range(3)])
            r2 = add_rows(conn, [make_txn(**self.SAME) for _ in range(2)])
            self.assertEqual(((r1["new"], r1["dup"]), (r2["new"], r2["dup"])), ((3, 0), (0, 2)))
            self.assertEqual(conn.execute("SELECT count(*) FROM txn").fetchone()[0], 3)


class EdgeShadowingTests(unittest.TestCase):
    def card_statement_and_simplefin(self, conn):
        add_rows(conn, [est("2026-01-11", -2483, "COFFEE ROASTERS ANYTOWN ST", date="2026-01-08"),
                        est("2026-01-12", -1763, "BOOK SHOP ANYTOWN ST"),
                        est("2026-01-10", -4987, "MOBILE PURCHASE XYZQ"),
                        est("2026-01-11", -7700, "GADGET STORE ONLINE", date="2026-01-10"),
                        est("2026-02-09", -4200, "STREAMCO MONTHLY", date="2026-02-08")],
                 source="bofa-estmt", windows={"card": ("2026-01-10", "2026-02-09")})
        add_rows(conn, [sf("2026-01-08", -2483, "COFFEE ROASTERS", "s1"),         # 2 days before the start
                        sf("2026-01-09", -2600, "COFFEE ROASTERS TIP", "s2"),     # different cents
                        sf("2026-01-12", -1763, "BOOK SHOP", "s3"),               # inside: hidden by the window
                        sf("2026-01-07", -1763, "UNRELATED THING", "s4"),         # no shared token
                        sf("2026-01-08", -4987, "MOBILE PURCHASE ABCD", "s7"),    # only stopwords shared
                        sf("2026-01-08", -7700, "GADGET STORE", "s8"),            # one-to-one: s9 is nearer
                        sf("2026-01-09", -7700, "GADGET STORE APP", "s9"),
                        sf("2026-01-02", -2483, "COFFEE ROASTERS EARLY", "s6", date="2026-01-04"),  # too far out
                        sf("2026-02-11", -4200, "STREAMCO", "s5", date="2026-02-08")],              # after the end
                 source="simplefin", windows={"card": ("2025-12-15", "2026-02-15")})

    def test_near_edge_duplicates(self):
        with TempEnv() as env:
            conn = env.conn()
            self.card_statement_and_simplefin(conn)
            n = ledger.apply_edge_shadowing(conn)
            want = {"COFFEE ROASTERS": "COFFEE ROASTERS ANYTOWN ST", "GADGET STORE APP": "GADGET STORE ONLINE",
                    "STREAMCO": "STREAMCO MONTHLY"}
            self.assertEqual(shadow_map(conn), want)
            self.assertEqual(n, 3)
            self.assertIsNone(by_desc(conn, "BOOK SHOP")["shadowed_by"])  # window-hidden rows are untouched
            vis = {r["desc_raw"] for r in ledger.visible(conn, account="card")}
            self.assertTrue(vis.isdisjoint(want) and "BOOK SHOP" not in vis)
            self.assertTrue({"COFFEE ROASTERS TIP", "UNRELATED THING", "MOBILE PURCHASE ABCD", "GADGET STORE",
                             "COFFEE ROASTERS EARLY"} <= vis)

    def test_idempotent(self):
        with TempEnv() as env:
            conn = env.conn()
            self.card_statement_and_simplefin(conn)
            first = (ledger.apply_edge_shadowing(conn), shadow_map(conn))
            conn.execute("UPDATE txn SET shadowed_by='bogus' WHERE desc_raw='UNRELATED THING'")
            self.assertEqual((ledger.apply_edge_shadowing(conn), shadow_map(conn)), first)
            self.assertEqual(ledger.apply_edge_shadowing(conn), first[0])

    def test_read_only_connection_computes_without_storing(self):
        with TempEnv() as env:
            conn = env.conn()
            self.card_statement_and_simplefin(conn)
            ro = ledger.connect(env.paths.db, readonly=True)
            self.assertEqual((ledger.apply_edge_shadowing(ro), shadow_map(conn)), (3, {}))
            self.assertEqual(ledger.apply_edge_shadowing(conn), 3)
            self.assertEqual(ledger.apply_edge_shadowing(ro), 3)  # window visibility ignores stored shadows
            ro.close()

    def test_year_end_summary_row_before_first_statement(self):
        with TempEnv() as env:
            conn = env.conn()
            add_rows(conn, [make_txn(account="card", posted="2025-12-18", cents=-3089, desc="SHOP A", source="bofa-yes"),
                            make_txn(account="card", posted="2025-06-01", cents=-999, desc="SHOP B", source="bofa-yes")],
                     source="bofa-yes", windows={"card": ("2025-01-01", "2025-12-31")})
            add_rows(conn, [est("2025-12-21", -3089, "SHOP A CITY ST", date="2025-12-18")],
                     source="bofa-estmt", windows={"card": ("2025-12-20", "2026-01-19")})
            self.assertEqual(ledger.apply_edge_shadowing(conn), 1)
            self.assertEqual(shadow_map(conn), {"SHOP A": "SHOP A CITY ST"})

    def test_window_hidden_twins_claim_first(self):
        """A genuinely new same-amount purchase right after an export ends stays visible: the
        export's rows are already matched by their own (window-hidden) SimpleFIN copies."""
        for lagged, want in ((False, {}), (True, {"COFFEE SHOP B": "COFFEE SHOP 10/20"})):
            with self.subTest(lagged=lagged), TempEnv() as env:
                conn = env.conn()
                add_rows(conn, [make_txn(posted="2026-10-19", cents=-457, desc="COFFEE SHOP 10/19"),
                                make_txn(posted="2026-10-20", cents=-457, desc="COFFEE SHOP 10/20")],
                         windows={"checking": ("2026-10-01", "2026-10-20")})
                add_rows(conn, [sf("2026-10-19", -457, "COFFEE SHOP A", "a", account="checking"),
                                sf("2026-10-21" if lagged else "2026-10-20", -457, "COFFEE SHOP B", "b",
                                   account="checking", date="2026-10-20"),
                                sf("2026-10-22", -457, "COFFEE SHOP C", "c", account="checking")],
                         source="simplefin", windows={"checking": ("2026-10-01", "2026-10-25")})
                self.assertEqual(ledger.apply_edge_shadowing(conn), len(want))
                self.assertEqual(shadow_map(conn), want)

    def test_three_sources_one_transaction(self):
        """Statement row E, its SimpleFIN copy S and its year-end copy Y are one purchase: S and Y
        are hidden (Y may match E although S already took it, or match S); a second year-end row
        with the same amount stays visible either way."""
        for s_desc, y_target in (("SHOP ANYTOWN", "CAMERA SHOP ANYTOWN"), ("CAMERA SHOP", "CAMERA SHOP")):
            with self.subTest(s_desc=s_desc), TempEnv() as env:
                conn = env.conn()
                add_rows(conn, [est("2026-01-11", -6127, "CAMERA SHOP ANYTOWN", date="2026-01-08")],
                         source="bofa-estmt", windows={"card": ("2026-01-10", "2026-02-09")})
                add_rows(conn, [sf("2026-01-08", -6127, s_desc, "e1")],
                         source="simplefin", windows={"card": ("2026-01-08", "2026-01-31")})
                add_rows(conn, [make_txn(account="card", posted="2026-01-07", cents=-6127, desc="CAMERA", source="bofa-yes"),
                                make_txn(account="card", posted="2026-01-06", cents=-6127, desc="CAMERA 2ND", source="bofa-yes")],
                         source="bofa-yes", windows={"card": ("2026-01-01", "2026-12-31")})
                self.assertEqual(ledger.apply_edge_shadowing(conn), 2)
                self.assertEqual(shadow_map(conn), {s_desc: "CAMERA SHOP ANYTOWN", "CAMERA": y_target})


class TransferPairingTests(unittest.TestCase):
    def setup_rows(self, conn):
        add_rows(conn, [
            make_txn(posted="2026-10-05", cents=-48613, desc="Online Banking payment to CRD 3333 Confirmation# 1234567890"),
            make_txn(posted="2026-10-10", cents=-70000, desc="Online Banking payment to CRD 3333 ref A"),  # no counterpart
            make_txn(posted="2026-08-15", cents=-81937, desc="Online Banking payment to CRD 3333 ref B"),  # before card data
            make_txn(posted="2026-10-03", cents=-12300, desc="Online Banking payment to CRD 3333 ref C"),  # 9 days apart
            make_txn(posted="2026-10-07", cents=1873, desc="Online Banking transfer from SAV 2222 ref D"),  # same account
            make_txn(posted="2026-10-07", cents=-1873, desc="Online Banking transfer to SAV 2222 ref E"),
            make_txn(posted="2026-10-08", cents=-3317, desc="Online Banking transfer to CHK 9999"),        # external
        ], windows={"checking": ("2026-08-01", "2026-10-20")})
        add_rows(conn, [est("2026-10-06", 48613, "PAYMENT FROM CHK 1111 A", date="2026-10-05"),
                        est("2026-10-08", 48613, "PAYMENT FROM CHK 1111 B"),
                        est("2026-10-12", 12300, "PAYMENT FROM CHK 1111 C", date="2026-10-11"),
                        est("2026-10-05", 48613, "REFUND STORE")],
                 source="bofa-estmt", windows={"card": ("2026-09-20", "2026-10-19")})
        conn.execute("UPDATE txn SET kind='transfer', tags='internal' WHERE desc_raw LIKE 'Online Banking payment%'"
                     " OR desc_raw LIKE 'PAYMENT FROM%' OR desc_raw LIKE '%SAV 2222%'")
        conn.execute("UPDATE txn SET tags='review,internal' WHERE desc_raw LIKE '%ref A'")
        conn.execute("UPDATE txn SET kind='transfer', tags='external' WHERE desc_raw LIKE '%CHK 9999'")
        conn.execute("UPDATE txn SET kind='refund' WHERE desc_raw='REFUND STORE'")

    def test_pairs_and_unpaired(self):
        with TempEnv() as env:
            conn = env.conn()
            self.setup_rows(conn)
            res = ledger.pair_transfers(conn)
            self.assertEqual(res["paired"], 1)
            out, card = by_desc(conn, "Online Banking payment to CRD 3333 Confirmation# …7890"), by_desc(conn, "PAYMENT FROM CHK 1111 A")
            self.assertEqual((out["pair_fp"], card["pair_fp"]), (card["fp"], out["fp"]))
            self.assertEqual(conn.execute("SELECT count(*) FROM txn WHERE pair_fp IS NOT NULL").fetchone()[0], 2)
            fps = {conn.execute("SELECT fp FROM txn WHERE desc_raw LIKE ?", (f"%{k}",)).fetchone()[0]: k
                   for k in ("ref A", "ref C", "ref D", "ref E", "1111 B", "1111 C")}
            self.assertEqual(sorted(fps[u["fp"]] for u in res["unpaired"]), sorted(fps.values()))  # ref B: outside
            self.assertTrue(all(set(u) == {"account", "date", "cents", "fp"} for u in res["unpaired"]))
            c = next(u for u in res["unpaired"] if fps[u["fp"]] == "1111 C")
            self.assertEqual((c["account"], c["date"], c["cents"]), ("card", "2026-10-11", 12300))

    def test_idempotent_and_repairs(self):
        with TempEnv() as env:
            conn = env.conn()
            self.setup_rows(conn)
            first = ledger.pair_transfers(conn)
            self.assertEqual(ledger.pair_transfers(conn), first)
            conn.execute("UPDATE txn SET kind='spend' WHERE desc_raw='PAYMENT FROM CHK 1111 A'")
            self.assertEqual(ledger.pair_transfers(conn)["paired"], 1)  # now the next-nearest card row
            self.assertIsNone(by_desc(conn, "PAYMENT FROM CHK 1111 A")["pair_fp"])
            self.assertEqual(by_desc(conn, "PAYMENT FROM CHK 1111 B")["pair_fp"],
                             by_desc(conn, "Online Banking payment to CRD 3333 Confirmation# …7890")["fp"])

    def test_read_only_connection(self):
        with TempEnv() as env:
            conn = env.conn()
            self.setup_rows(conn)
            ro = ledger.connect(env.paths.db, readonly=True)
            res = ledger.pair_transfers(ro)  # `finance check` opens the ledger read-only
            self.assertEqual(conn.execute("SELECT count(*) FROM txn WHERE pair_fp IS NOT NULL").fetchone()[0], 0)
            self.assertEqual(ledger.pair_transfers(conn), res)
            ro.close()


class ContinuityTests(unittest.TestCase):
    def test_csv_anchors_and_tampering(self):
        with TempEnv() as env:
            conn = env.conn()
            # an earlier export's last row: already inside the begin balance (end of 09-30)
            add_rows(conn, [make_txn(posted="2026-09-30", cents=-999, desc="A0")], windows={"checking": ("2026-09-01", "2026-09-30")})
            add_rows(conn, [make_txn(posted="2026-10-01", cents=-1234, desc="A1"), make_txn(posted="2026-10-05", cents=5304, desc="A2"),
                            make_txn(posted="2026-10-10", cents=-2091, desc="A3"), make_txn(posted="2026-10-20", cents=-766, desc="A4")],
                     windows={"checking": ("2026-10-01", "2026-10-20")},
                     balances=[M.Balance("checking", "2026-09-30", 103869, "csv_begin", "bofa-csv"),
                               M.Balance("checking", "2026-10-20", 105082, "csv_end", "bofa-csv")])
            add_rows(conn, [make_txn(posted="2026-10-22", cents=-1093, desc="B1")], windows={"checking": ("2026-10-21", "2026-10-25")},
                     balances=[M.Balance("checking", "2026-10-20", 105082, "csv_begin", "bofa-csv"),
                               M.Balance("checking", "2026-10-25", 103989, "csv_end", "bofa-csv")])
            add_rows(conn, [sf("2026-10-26", -613, "C1", "x1", account="checking")], source="simplefin",
                     balances=[M.Balance("checking", "2026-10-26", 12345, "simplefin", "simplefin")])
            res = ledger.check_continuity(conn)
            self.assertTrue(all(set(r) == {"account", "date", "kind", "expected", "actual", "ok"} for r in res))
            got = [(r["date"], r["kind"], r["expected"], r["actual"], r["ok"]) for r in res]
            self.assertEqual(got, [("2026-10-20", "csv_begin", 105082, 105082, True),
                                   ("2026-10-20", "csv_end", 105082, 105082, True),
                                   ("2026-10-25", "csv_end", 103989, 103989, True),
                                   ("2026-10-26", "simplefin", 12345, 103376, None)])  # a warning, not a failure
            conn.execute("UPDATE txn SET cents=-2191 WHERE desc_raw='A3'")
            got = [(r["kind"], r["actual"], r["ok"]) for r in ledger.check_continuity(conn)]
            self.assertEqual(got, [("csv_begin", 104982, False), ("csv_end", 104982, False),
                                   ("csv_end", 103889, False), ("simplefin", 103276, None)])

    def test_card_statement_chain(self):
        with TempEnv() as env:
            conn = env.conn()

            def statement(prev_day, prev, new_day, new, rows, window):
                add_rows(conn, rows, source="bofa-estmt", windows={"card": window},
                         balances=[M.Balance("card", prev_day, prev, "stmt_prev", "bofa-estmt"),
                                   M.Balance("card", new_day, new, "stmt_new", "bofa-estmt")])

            statement("2026-08-19", -10437, "2026-09-19", -2041,
                      [est("2026-08-25", -2041, "SHOP X"), est("2026-09-01", 10437, "PAYMENT FROM CHK")],
                      ("2026-08-20", "2026-09-19"))
            statement("2026-09-19", -2041, "2026-10-19", -5127, [est("2026-09-25", -3086, "SHOP Y")],
                      ("2026-09-20", "2026-10-19"))
            self.assertEqual([(r["date"], r["kind"], r["ok"]) for r in ledger.check_continuity(conn)],
                             [("2026-09-19", "stmt_prev", True), ("2026-09-19", "stmt_new", True),
                              ("2026-10-19", "stmt_new", True)])
            statement("2026-10-19", -4163, "2026-11-19", -4163, [], ("2026-10-20", "2026-11-19"))  # breaks the chain
            bad = [(r["date"], r["kind"], r["expected"], r["actual"]) for r in ledger.check_continuity(conn) if r["ok"] is False]
            self.assertEqual(bad, [("2026-10-19", "stmt_prev", -4163, -5127), ("2026-11-19", "stmt_new", -4163, -5127)])

    def test_soft_anchors_are_warnings(self):
        with TempEnv() as env:
            conn = env.conn()
            add_rows(conn, [sf("2026-10-02", 137, "DIVIDEND", "d1", account="broker")], source="simplefin",
                     balances=[M.Balance("broker", "2026-10-01", 1043719, "simplefin", "simplefin"),
                               M.Balance("broker", "2026-10-01", 1033719, "simplefin_available", "simplefin"),
                               M.Balance("broker", "2026-10-02", 1044219, "simplefin", "simplefin"),
                               M.Balance("broker", "2026-10-03", 1044319, "holdings_total", "simplefin")])
            res = ledger.check_continuity(conn)
            self.assertEqual([(r["date"], r["kind"], r["expected"], r["actual"], r["ok"]) for r in res],
                             [("2026-10-01", "simplefin_available", 1033719, 1043719, None),
                              ("2026-10-02", "simplefin", 1044219, 1043856, None),
                              ("2026-10-03", "holdings_total", 1044319, 1043856, None)])


class BackupTests(unittest.TestCase):
    def test_mode_same_day_replace_and_prune(self):
        with TempEnv() as env:
            conn = env.conn()
            add_rows(conn, [make_txn()])
            bdir = env.paths.backups
            p = ledger.backup(conn, bdir)
            self.assertEqual(p, bdir / "ledger-20261026.sqlite")
            self.assertEqual((stat.S_IMODE(p.stat().st_mode), stat.S_IMODE(bdir.stat().st_mode)), (0o600, 0o700))
            self.assertEqual(count(p, "txn"), 1)
            add_rows(conn, [make_txn(desc="SECOND")])
            self.assertEqual(ledger.backup(conn, bdir), p)  # same day: replaced in place
            self.assertEqual(count(p, "txn"), 2)
            for day in ("20261020", "20261021", "20261022", "20261023", "20261025"):
                (bdir / f"ledger-{day}.sqlite").write_bytes(b"")
            (bdir / "notes.txt").write_text("unrelated")
            ledger.backup(conn, bdir, keep=3)
            self.assertEqual(sorted(x.name for x in bdir.iterdir()),
                             ["ledger-20261023.sqlite", "ledger-20261025.sqlite", "ledger-20261026.sqlite", "notes.txt"])
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)

    def test_labeled_backups_are_kept_apart(self):
        """sync_in keeps the copy a restore replaces as before-g<N>; the daily backup never replaces it."""
        with TempEnv() as env:
            conn = env.conn()
            add_rows(conn, [make_txn()])
            bdir = env.paths.backups
            daily = ledger.backup(conn, bdir)
            tagged = ledger.backup(conn, bdir, label="before-g3")
            self.assertEqual((tagged, stat.S_IMODE(tagged.stat().st_mode)), (bdir / "ledger-20261026-before-g3.sqlite", 0o600))
            self.assertEqual(ledger.backup(conn, bdir), daily)
            self.assertTrue(tagged.is_file())
            for n in (4, 5, 6, 7):
                ledger.backup(conn, bdir, keep=2, label=f"before-g{n}")
            self.assertEqual(sorted(x.name for x in bdir.iterdir()),
                             ["ledger-20261026-before-g6.sqlite", "ledger-20261026-before-g7.sqlite", "ledger-20261026.sqlite"])
            self.assertEqual(ledger.backup(conn, bdir, label="../x y").name, "ledger-20261026-xy.sqlite")  # label sanitized


# --------------------------------------------------------------------- rebuild
def put(path: Path, data) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
    return path


def archived(raw: Path, source: str, day: str, name: str, data) -> Path:
    body = json.dumps(data, sort_keys=True).encode()
    return put(raw / source / f"{day}_{hashlib.sha256(body).hexdigest()[:8]}_{name}", data)


class FakeParsers:
    """Parsers over JSON test files {'account', 'rows': [[posted, cents, desc, date?]], 'window',
    'balances': [[date, kind, cents]]}; they record what they were called with."""

    def __init__(self):
        self.seen = []

    def file_parser(self, source):
        def parse(path, rules):
            path = Path(path)
            self.seen.append((source, path.name))
            d = json.loads(path.read_text(encoding="utf-8"))
            if d.get("bad"):
                raise M.ParseError("synthetic validation failure")
            acct = d.get("account")
            if source == "bofa-csv":  # like the real parser: the account comes from the download name
                acct = next(k for k, a in M.accounts(rules).items()
                            if a.get("csv_name") and re.search(a["csv_name"], path.name))
            return self.parsed(source, acct, d)
        return parse

    def pull(self, data, rules, fetched_at):
        self.seen.append(("simplefin", fetched_at))
        return self.parsed("simplefin", data["account"], data)

    @staticmethod
    def parsed(source, acct, d):
        txns = [M.RawTxn(account=acct, posted=r[0], date=r[3] if len(r) > 3 else r[0], cents=r[1], desc_raw=r[2],
                         source=source, ext_id=M.sha1(*r) if source == "simplefin" else None) for r in d["rows"]]
        return M.ParsedFile(source=source, rank=M.RANK[source], accounts=[acct],
                            windows={acct: tuple(d["window"])} if d.get("window") else {}, txns=txns,
                            balances=[M.Balance(acct, b[0], b[2], b[1], source) for b in d.get("balances", [])])

    def table(self):
        return {**{s: self.file_parser(s) for s in ("bofa-csv", "bofa-estmt", "bofa-yes")}, "simplefin": self.pull}


SNAPSHOT = {
    "txn": "SELECT fp, account, posted, date, cents, desc_raw, desc_key, dup_seq, ext_id, source, rank, imported_at FROM txn ORDER BY fp",
    "v_txn": "SELECT fp FROM v_txn ORDER BY fp",
    "imports": "SELECT sha256, source, rank, file_name, archived, imported_at, rows_new, rows_dup FROM imports ORDER BY sha256",
    "windows": "SELECT account, rank, start, end FROM windows ORDER BY account, start",
    "balance": "SELECT account, date, kind, cents, source FROM balance ORDER BY account, date, kind",
    "invoices": "SELECT * FROM invoices ORDER BY id",
    "alert_log": "SELECT * FROM alert_log ORDER BY key",
    "meta": "SELECT * FROM meta ORDER BY key",
}


def snapshot(conn) -> dict:
    return {k: [tuple(r) for r in conn.execute(q)] for k, q in SNAPSHOT.items()}


class RebuildTests(unittest.TestCase):
    def test_reproduces_rows_and_keeps_state(self):
        with TempEnv() as env, mock.patch.object(M, "log"):
            fake, raw = FakeParsers(), env.paths.raw
            with mock.patch.dict(ingest.PARSERS, fake.table()):
                conn = env.conn()
                csv = put(env.downloads / "Checking account.csv", {
                    "rows": [["2026-10-01", -1234, "GROCERY STORE"], ["2026-10-02", -457, "COFFEE BAR"], ["2026-10-02", -457, "COFFEE BAR"]],
                    "window": ["2026-10-01", "2026-10-20"],
                    "balances": [["2026-09-30", "csv_begin", 103869], ["2026-10-20", "csv_end", 101735]]})
                stm = put(env.downloads / "eStmt_2026-10-19.pdf", {
                    "account": "card", "rows": [["2026-09-25", -3086, "SHOP Y CITY ST", "2026-09-24"]],
                    "window": ["2026-09-20", "2026-10-19"],
                    "balances": [["2026-09-19", "stmt_prev", -2041], ["2026-10-19", "stmt_new", -5127]]})
                sources = {"Checking account.csv": "bofa-csv", "eStmt_2026-10-19.pdf": "bofa-estmt"}
                with mock.patch.object(ingest, "sniff", lambda p: sources.get(Path(p).name)):
                    res = ingest.run([csv, stm], env.rules(), conn, dry=False)
                self.assertEqual([f["status"] for f in res["files"]], ["imported", "imported"])
                pull = put(raw / "simplefin" / "20261025T060000.json", {"account": "checking", "rows": [["2026-10-24", -999, "STREAMCO"]]})
                pf = fake.pull(json.loads(pull.read_text()), env.rules(), "2026-10-25T06:00:00")
                pf.file_name, pf.sha256 = pull.name, M.sha256_file(pull)
                ledger.insert_parsed(conn, pf, archived=f"simplefin/{pull.name}")
                with ledger.tx(conn):
                    ledger.upsert_invoice(conn, {"id": "exampleco-2026-09", "client": "exampleco", "cents": 287413,
                                                 "status": "sent", "sent_on": "2026-10-01"})
                    ledger.set_meta(conn, "test.marker", "kept")
                ledger.alert_touch(conn, "checking-floor", "2026-10-20")
                conn.execute("UPDATE imports SET imported_at='2026-10-21T08:00:00'")
                conn.execute("UPDATE txn SET imported_at='2026-10-21T08:00:00'")
                put(raw / "_failed" / "20261021_deadbeef_Bad account.csv", {"bad": True})
                put(raw / "bofa-estmt-deposit" / "20261019_cafebabe_eStmt_2026-10-18.pdf", {"bad": True})
                before = snapshot(conn)
                conn.close()
                fake.seen.clear()
                out = ledger.rebuild(env.paths.db, raw)
            self.assertEqual(sorted(fake.seen), [("bofa-csv", "Checking account.csv"), ("bofa-estmt", "eStmt_2026-10-19.pdf"),
                                                 ("simplefin", "2026-10-25T06:00:00")])
            self.assertEqual(out["sources"], {"bofa-csv": {"files": 1, "new": 3, "dup": 0},
                                              "bofa-estmt": {"files": 1, "new": 1, "dup": 0},
                                              "simplefin": {"files": 1, "new": 1, "dup": 0}})
            self.assertEqual((out["files"], out["new"], out["dup"], out["skipped"]), (3, 5, 0, 0))
            self.assertEqual(out["kept"], {"invoices": 1, "alert_log": 1, "meta": 1})
            conn = env.conn()
            self.assertEqual(snapshot(conn), before)
            saved = env.paths.backups / "ledger-20261026.sqlite"
            self.assertEqual(out["backup"], str(saved))
            self.assertEqual((count(saved, "txn"), count(saved, "invoices")), (5, 1))
            self.assertEqual(stat.S_IMODE(env.paths.db.stat().st_mode), 0o600)
            self.assertFalse(Path(f"{env.paths.db}.rebuild").exists())
            self.assertEqual([p.name for p in env.data.iterdir() if p.name.startswith(".")], [])

    def test_from_raw_only_keeps_the_statement_row(self):
        """No ledger yet; the year-end summary was archived first, but the statement (higher
        rank) is re-imported first, so their shared row stays visible."""
        with TempEnv() as env, mock.patch.object(M, "log"):
            fake, raw = FakeParsers(), env.paths.raw
            shared = ["2025-12-22", -613, "SHOP A"]
            archived(raw, "bofa-yes", "20261001", "YearEndSummary_2025.pdf",
                     {"account": "card", "rows": [shared, ["2025-06-01", -117, "SHOP B"]], "window": ["2025-01-01", "2025-12-31"]})
            archived(raw, "bofa-estmt", "20261019", "eStmt_2026-01-19.pdf",
                     {"account": "card", "rows": [shared], "window": ["2025-12-20", "2026-01-19"]})
            (raw / "unknown-source").mkdir()
            (raw / "unknown-source" / "x.bin").write_bytes(b"x")
            with mock.patch.dict(ingest.PARSERS, fake.table()):
                out = ledger.rebuild(env.paths.db, raw)
            self.assertEqual([s for s, _ in fake.seen], ["bofa-estmt", "bofa-yes"])
            self.assertEqual((out["backup"], out["skipped"], out["sources"]["bofa-yes"]), (None, 1, {"files": 1, "new": 1, "dup": 1}))
            conn = env.conn()
            self.assertEqual([(r["posted"], r["source"]) for r in ledger.visible(conn, account="card", by="posted")],
                             [("2025-06-01", "bofa-yes"), ("2025-12-22", "bofa-estmt")])

    def test_empty_raw_and_missing_archives(self):
        with TempEnv() as env, mock.patch.object(M, "log"):
            conn = env.conn()
            for i in (1, 2):
                stm = put(env.downloads / f"eStmt_2026-0{i}-19.pdf", {"account": "card", "rows": [[f"2026-0{i}-10", -117 * i, f"SHOP {i}"]],
                                                                       "window": [f"2026-0{i}-01", f"2026-0{i}-19"]})
                with mock.patch.dict(ingest.PARSERS, FakeParsers().table()), \
                        mock.patch.object(ingest, "sniff", lambda p: "bofa-estmt"):
                    self.assertEqual(ingest.run([stm], env.rules(), conn, dry=False)["files"][0]["status"], "imported")
            before = snapshot(conn)
            conn.close()
            with self.assertRaises(RuntimeError):  # raw/ missing entirely: refuse to empty the ledger
                ledger.rebuild(env.paths.db, env.root / "no-raw-here")
            self.assertEqual(snapshot(env.conn()), before)
            gone = sorted((env.paths.raw / "bofa-estmt").iterdir())[0]
            gone.unlink()
            with mock.patch.dict(ingest.PARSERS, FakeParsers().table()):
                out = ledger.rebuild(env.paths.db, env.paths.raw)
            self.assertEqual((out["files"], out["missing"]), (1, 1))
            self.assertEqual(env.conn().execute("SELECT count(*) FROM txn").fetchone()[0], 1)

    def test_simplefin_fetched_at(self):
        with TempEnv() as env:
            p = put(env.root / "20261025_060102.json", {})
            self.assertEqual(ledger._fetched_at(p, {"_request": {"fetched_at": "2026-10-25T06:01:02.5+00:00"}}),
                             "2026-10-25T06:01:02.5+00:00")  # exactly what the original pull used
            self.assertEqual(ledger._fetched_at(p, {"fetched_at": "2026-10-24T01:00:00"}), "2026-10-24T01:00:00")
            self.assertEqual(ledger._fetched_at(p, {}), "2026-10-25T06:01:02")
            q = put(env.root / "pull.json", {})
            self.assertRegex(ledger._fetched_at(q, {}), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$")  # mtime

    def test_parse_failure_leaves_the_ledger_alone(self):
        with TempEnv() as env, mock.patch.object(M, "log"):
            conn = env.conn()
            add_rows(conn, [make_txn()])
            before = snapshot(conn)
            conn.close()
            archived(env.paths.raw, "bofa-estmt", "20261019", "eStmt_2026-10-19.pdf", {"bad": True})
            with mock.patch.dict(ingest.PARSERS, FakeParsers().table()), self.assertRaises(RuntimeError) as cm:
                ledger.rebuild(env.paths.db, env.paths.raw)
            self.assertNotIn("eStmt", str(cm.exception))  # data-free message
            self.assertFalse(Path(f"{env.paths.db}.rebuild").exists())
            self.assertFalse(env.paths.backups.exists())
            self.assertEqual(snapshot(env.conn()), before)


if __name__ == "__main__":
    unittest.main()
