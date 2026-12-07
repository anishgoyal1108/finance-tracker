"""Cross-device store and ledger handoff: the deterministic dump, publish, sync_in (restore,
still-syncing, read-only), a two-host handoff, the host gate and single-machine mode, standby inbox forwarding, migrate-store
and the privacy-check scope. Synthetic data only, inside TempEnv's temp dirs (never the real store, data
dir or Downloads); amounts are the ones the other tests already use."""
import contextlib
import hashlib
import io
import json
import os
import sqlite3
import stat
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from util import SAMPLE_BUDGET, SAMPLE_RULES, TempEnv, add_rows, make_txn
import finance
import ingest
import ledger
import model as M
import test_ingest as ti

OLD = time.time() - 3600  # an mtime that counts as settled at once


def mode(p) -> int:
    return stat.S_IMODE(Path(p).stat().st_mode)


def tree(d: Path) -> dict:
    """{relative path: (size, mtime_ns, mode)} of everything under d ('nothing changed' checks)."""
    out = {}
    if Path(d).exists():
        for q in sorted(Path(d).rglob("*")):
            st = q.lstat()
            out[str(q.relative_to(d))] = (st.st_size, st.st_mtime_ns, stat.S_IMODE(st.st_mode))
    return out


def run_cli(*argv) -> tuple[int, str]:
    """finance.main(argv) with stdout captured; the umask main() sets is put back afterwards."""
    old = os.umask(0o022)
    os.umask(old)
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            rc = finance.main(list(argv))
    finally:
        os.umask(old)
    return rc, out.getvalue()


def logged(log) -> str:
    return "\n".join(" ".join(map(str, c.args)) for c in log.call_args_list)


def seed(conn) -> None:
    """A little of everything: rows with awkward text, a window, an anchor, holdings with floats,
    an invoice, alert state, meta (including the local-only generation)."""
    add_rows(conn, [make_txn(cents=-1234, desc="GROCERY STORE 10/01"),
                    make_txn(posted="2026-10-02", cents=-583, desc="O'Brien \"quoted\" café ☕\nsecond line\r\nend\x00nul"),
                    make_txn(account="card", posted="2026-10-03", cents=4200, desc="PAYMENT FROM CHK 1111", source="bofa-estmt")],
             windows={"checking": ("2026-10-01", "2026-10-20")},
             balances=[M.Balance("checking", "2026-10-20", 104871, "csv_end", "bofa-csv")])
    with ledger.tx(conn):
        for sym, qty in (("TSTE", 2.75), ("TSTF", 0.1 + 0.2), ("TSTG", 1e-7), ("TSTH", 123456789.12345679)):
            conn.execute("INSERT INTO holdings(account, as_of, symbol, description, value_cents, quantity) VALUES(?,?,?,?,?,?)",
                         ("broker", "2026-10-26", sym, "EXAMPLE FUND", 61391, qty))
        ledger.upsert_invoice(conn, {"id": "exampleco-2026-09", "client": "exampleco", "cents": 287413, "status": "sent",
                                     "sent_on": "2026-10-01", "note": "it's\nfine"})
        ledger.set_meta(conn, "simplefin_errors", json.dumps({"count": 0, "errors": []}))
        ledger.set_meta(conn, "generation", "7")
    ledger.alert_touch(conn, "checking-floor", "2026-10-20")


class Hosts:
    """Two machines sharing TempEnv's store: each has its own data dir, Downloads, host gate,
    machine id and label."""

    def __init__(self, env):
        self.env, self.info = env, {}
        for name in ("a", "b"):
            root = env.root / f"host-{name}"
            (root / "data").mkdir(parents=True, mode=0o700)
            (root / "downloads").mkdir()
            self.info[name] = {"FINANCE_DATA": str(root / "data"), "FINANCE_DOWNLOADS": str(root / "downloads"),
                               "FINANCE_HOST_GATE": str(root / "gate.sh"), "FINANCE_MACHINE_ID": f"machine-{name}",
                               "FINANCE_HOST_LABEL": f"host-{name}"}
            self.set_active(name, True)

    def set_active(self, name: str, active: bool) -> None:
        gate = Path(self.info[name]["FINANCE_HOST_GATE"])
        gate.write_text(f"#!/bin/sh\nexit {0 if active else 1}\n")
        gate.chmod(0o755)

    @contextlib.contextmanager
    def on(self, name: str):
        with mock.patch.dict(os.environ, self.info[name]):
            yield M.paths()


# ------------------------------------------------------------------ the dump
class DumpTests(unittest.TestCase):
    def test_same_bytes_twice_and_after_a_round_trip(self):
        with TempEnv() as env:
            conn = env.conn()
            seed(conn)
            conn.execute("CREATE TABLE zz_extra (a, b BLOB, c REAL, d TEXT)")  # types the ledger schema doesn't use
            conn.executemany("INSERT INTO zz_extra VALUES(?,?,?,?)",
                             [(1, b"\x00\xff\x10", -0.0, "x"), (None, None, float("inf"), ""), (2 ** 62, b"", 0.1, "a\nb")])
            first = ledger.dump_text(conn)
            self.assertEqual(ledger.dump_text(conn), first)
            other = sqlite3.connect(":memory:")
            other.executescript(first)
            self.assertEqual(ledger.dump_text(other), first)  # dump -> load -> dump
            other.close()
            ledger.set_meta(conn, "generation", "41")          # local-only: never in the dump
            self.assertEqual(ledger.dump_text(conn), first)
            self.assertNotIn("'generation'", first)
            self.assertIn("'simplefin_errors'", first)
            lines = first.splitlines()
            self.assertEqual(lines[:4], [ledger.DUMP_HEADER, "PRAGMA foreign_keys=OFF;", "BEGIN TRANSACTION;",
                                         f"PRAGMA user_version={ledger.SCHEMA_VERSION};"])
            self.assertEqual(lines[-1], "COMMIT;")
            tables = [ln.split()[2] for ln in lines if ln.startswith("CREATE TABLE")]
            self.assertEqual(tables, sorted(tables))
            self.assertIn("zz_extra", tables)
            self.assertLess(first.index("CREATE TABLE zz_extra"), first.index("CREATE INDEX txn_acct_posted"))
            self.assertTrue(all(ln.endswith(");") for ln in lines if ln.startswith("INSERT")))
            self.assertIn("'O''Brien \"quoted\" café ☕'||char(10)||'second line'||char(13)||char(10)||'end'||char(0)||'nul'", first)

    def test_rows_follow_rowid_order(self):
        with TempEnv() as env:
            conn = env.conn()
            for key in ("b", "a", "c"):
                ledger.alert_touch(conn, key, "2026-10-20")
            conn.execute("DELETE FROM alert_log WHERE key='a'")
            ledger.alert_touch(conn, "a", "2026-10-21")  # re-inserted: now the newest rowid
            keys = [ln.split("'")[1] for ln in ledger.dump_text(conn).splitlines() if ln.startswith('INSERT INTO "alert_log"')]
            self.assertEqual(keys, ["b", "c", "a"])


# ------------------------------------------------------------------- publish
class PublishTests(unittest.TestCase):
    def test_publish_once_then_quiet_then_bump(self):
        with TempEnv() as env:
            conn = env.conn()
            seed(conn)
            conn.execute("DELETE FROM meta WHERE key='generation'")
            r1 = ledger.publish(conn)
            self.assertEqual((r1["published"], r1["generation"], r1["reason"]), (True, 1, None))
            dump, side = env.paths.dump, env.paths.dump_meta
            meta = json.loads(side.read_text(encoding="utf-8"))
            self.assertEqual(set(meta), {"generation", "sha256", "bytes", "machine_id", "label", "published_at", "schema"})
            self.assertEqual((meta["generation"], meta["machine_id"], meta["label"], meta["schema"]),
                             (1, "test-machine-0", "test-host", ledger.SCHEMA_VERSION))
            self.assertEqual((meta["sha256"], meta["bytes"]), (M.sha256_file(dump), dump.stat().st_size))
            self.assertEqual(dump.read_text(encoding="utf-8"), ledger.dump_text(conn))
            self.assertEqual((mode(dump), mode(side), mode(env.store)), (0o644, 0o644, 0o755))
            self.assertEqual(len(side.read_text(encoding="utf-8").splitlines()), 1)  # one line: git can't half-merge it
            self.assertEqual(ledger.get_meta(conn, "generation"), "1")
            self.assertEqual([q.name for q in env.store.iterdir() if q.name.startswith(".")], [])
            before = tree(env.store)
            r2 = ledger.publish(conn)
            self.assertEqual((r2["published"], r2["reason"], r2["generation"]), (False, "unchanged", 1))
            self.assertEqual(tree(env.store), before)  # git and Sync see nothing
            add_rows(conn, [make_txn(posted="2026-10-05", cents=-117, desc="LATER")])
            r3 = ledger.publish(conn)
            self.assertEqual((r3["published"], r3["generation"]), (True, 2))
            self.assertEqual(json.loads(side.read_text(encoding="utf-8"))["generation"], 2)

    def test_a_newer_store_generation_is_never_overwritten(self):
        with TempEnv() as env:
            conn = env.conn()
            seed(conn)
            side = env.paths.dump_meta
            side.write_text(json.dumps({"generation": 5, "sha256": "0" * 64, "label": "elsewhere"}))
            ledger.set_meta(conn, "generation", "2")  # generation 5 was never restored here
            before = tree(env.store)
            r = ledger.publish(conn)
            self.assertEqual((r["published"], r["reason"], r["generation"]), (False, "behind", 5))
            self.assertEqual((tree(env.store), ledger.local_generation(conn)), (before, 2))  # refused: nothing written
            ledger.set_meta(conn, "generation", "9")  # ahead of the store (its sidecar went back, say)
            self.assertEqual(ledger.publish(conn)["generation"], 10)  # max(local, sidecar) + 1
            self.assertEqual(json.loads(side.read_text())["generation"], 10)

    def test_an_identical_newer_generation_is_adopted(self):
        with TempEnv() as env:
            conn = env.conn()
            seed(conn)
            self.assertEqual(ledger.publish(conn)["generation"], 8)  # seed's local generation 7, + 1
            side = json.loads(env.paths.dump_meta.read_text())
            side["generation"] = 12  # another machine published the very same content again
            env.paths.dump_meta.write_text(json.dumps(side))
            r = ledger.publish(conn)
            self.assertEqual((r["published"], r["reason"], ledger.local_generation(conn)), (False, "unchanged", 12))

    def test_empty_ledger_is_never_published(self):
        with TempEnv() as env:
            conn = env.conn()
            ledger.alert_touch(conn, "stale-data:checking", "2026-10-26")
            self.assertEqual(ledger.publish(conn)["reason"], "empty")
            self.assertFalse(env.paths.dump.exists() or env.paths.dump_meta.exists())
            with ledger.tx(conn):
                ledger.upsert_invoice(conn, {"id": "x-1", "client": "exampleco", "cents": 287413, "status": "draft"})
            self.assertTrue(ledger.publish(conn)["published"])  # an invoice alone is worth handing over

    def test_a_lost_dump_is_written_again(self):
        with TempEnv() as env:
            conn = env.conn()
            seed(conn)
            ledger.publish(conn)
            env.paths.dump.unlink()
            r = ledger.publish(conn)
            self.assertEqual((r["published"], r["generation"]), (True, 9))  # seed's local generation 7, +1, +1
            self.assertEqual(M.sha256_file(env.paths.dump), json.loads(env.paths.dump_meta.read_text())["sha256"])


# ------------------------------------------------------------------- sync_in
class SyncInTests(unittest.TestCase):
    def setUp(self):
        cm = TempEnv()
        self.env = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        p = mock.patch.object(M, "log")
        self.log = p.start()
        self.addCleanup(p.stop)
        self.hosts = Hosts(self.env)
        with self.hosts.on("a"):
            conn = ledger.sync_in()
            seed(conn)
            conn.execute("DELETE FROM meta WHERE key='generation'")
            self.assertEqual(ledger.publish(conn)["generation"], 1)
            self.dump_a = ledger.dump_text(conn)
            conn.close()

    def own_ledger(self, p, desc="ONLY ON B"):
        conn = ledger.connect(p.db)
        add_rows(conn, [make_txn(desc=desc)])
        conn.close()

    def test_restore_when_the_store_is_newer(self):
        with self.hosts.on("b") as p:
            self.own_ledger(p)
            conn = ledger.sync_in()
            self.assertEqual(ledger.dump_text(conn), self.dump_a)  # A's ledger, byte for byte
            self.assertEqual((ledger.local_generation(conn), mode(p.db)), (1, 0o600))
            saved = p.backups / "ledger-20261026-before-g1.sqlite"
            self.assertEqual(mode(saved), 0o600)
            old = sqlite3.connect(saved)
            self.assertEqual(old.execute("SELECT desc_raw FROM txn").fetchall(), [("ONLY ON B",)])
            old.close()
            self.assertEqual([q.name for q in p.data.iterdir() if q.name.startswith(".")], [])  # no temp DB left
            self.assertIn("restored ledger generation 1 from host-a", logged(self.log))
            conn.close()
            again = ledger.sync_in()  # the same generation now: nothing to do
            self.assertEqual(ledger.local_generation(again), 1)
            self.assertEqual([q.name for q in p.backups.iterdir()], [saved.name])
            again.close()

    def test_restore_without_a_local_copy(self):
        with self.hosts.on("b") as p:
            conn = ledger.sync_in()
            self.assertEqual(ledger.dump_text(conn), self.dump_a)
            self.assertFalse(p.backups.exists())
            conn.close()

    def test_checksum_mismatch_stops_writes_and_reads_the_local_copy(self):
        dump = self.env.paths.dump
        dump.write_bytes(dump.read_bytes()[:-20])  # half-synced
        self.log.reset_mock()
        with self.hosts.on("b") as p:
            with self.assertRaises(ledger.StoreBehind) as cm:  # and no empty copy is started either
                ledger.sync_in()
            self.assertEqual(str(cm.exception), "ledger dump from host-a g1 still syncing; skipped")
            with self.assertRaises(ledger.NoLedger):  # nothing local to read
                ledger.sync_in(readonly=True)
            self.assertFalse(p.db.exists())
            self.own_ledger(p)
            before = tree(p.data)
            with self.assertRaises(ledger.StoreBehind):  # a write run never starts on the older copy
                ledger.sync_in()
            self.assertEqual(tree(p.data), before)
            with contextlib.redirect_stderr(io.StringIO()) as err:  # reads use it; the note stays off stdout
                ro = ledger.sync_in(readonly=True)
            self.assertEqual([r[0] for r in ro.execute("SELECT desc_raw FROM txn")], ["ONLY ON B"])
            self.assertIn("ledger dump from host-a g1 still syncing; using the local copy (generation 0)", err.getvalue())
            ro.close()
            self.assertEqual(self.log.call_count, 0)  # the one log line is finance's (StoreBehindTests)

    def test_a_half_arrived_store_never_starts_an_empty_ledger(self):
        dump, side = self.env.paths.dump, self.env.paths.dump_meta
        whole = side.read_bytes()
        dump.unlink()  # the sidecar arrived first
        with self.hosts.on("b") as p:
            with self.assertRaises(ledger.StoreBehind):
                ledger.sync_in()
            side.write_bytes(whole[:10])  # or ledger.sql first, with its sidecar still partial
            dump.write_text("-- partial\n", encoding="utf-8")
            with self.assertRaises(ledger.StoreBehind) as cm:
                ledger.sync_in()
            self.assertIn("no readable ledger.json yet", str(cm.exception))
            with self.assertRaises(ledger.NoLedger):
                ledger.sync_in(readonly=True)
            self.assertFalse(p.db.exists())

    def test_read_only_restore_touches_nothing(self):
        with self.hosts.on("b") as p:
            self.own_ledger(p)
            before = (tree(p.data), tree(self.env.store))
            conn = ledger.sync_in(readonly=True)
            self.assertEqual(ledger.dump_text(conn), self.dump_a)
            self.assertEqual(conn.execute("PRAGMA database_list").fetchone()[2], "")  # in memory
            self.assertEqual(ledger.local_generation(conn), 1)
            conn.close()
            self.assertEqual((tree(p.data), tree(self.env.store)), before)
            p.db.unlink()
            conn = ledger.sync_in(readonly=True)  # no local copy at all
            self.assertEqual(ledger.dump_text(conn), self.dump_a)
            conn.close()
            self.assertEqual(list(p.data.iterdir()), [])

    def test_waits_for_a_dump_that_is_still_arriving(self):
        dump = self.env.paths.dump
        good = dump.read_bytes()
        dump.write_bytes(good[:100])
        timer = threading.Timer(0.3, dump.write_bytes, args=(good,))
        with self.hosts.on("b"), mock.patch.object(ledger, "SYNC_POLL", 0.05):
            timer.start()
            try:
                conn = ledger.sync_in(wait=10)
            finally:
                timer.join()
            self.assertEqual(ledger.dump_text(conn), self.dump_a)
            conn.close()

    def test_a_dump_from_newer_code_is_left_alone(self):
        side = json.loads(self.env.paths.dump_meta.read_text())
        side["schema"] = ledger.SCHEMA_VERSION + 1
        self.env.paths.dump_meta.write_text(json.dumps(side))
        with self.hosts.on("b") as p:
            self.own_ledger(p)
            with self.assertRaises(ledger.StoreBehind) as cm:
                ledger.sync_in()
            self.assertEqual(str(cm.exception), f"ledger dump from host-a g1 needs newer code "
                                                f"(schema {ledger.SCHEMA_VERSION + 1} > {ledger.SCHEMA_VERSION}); skipped")
            with contextlib.redirect_stderr(io.StringIO()):
                ro = ledger.sync_in(readonly=True)
            self.assertEqual([r[0] for r in ro.execute("SELECT desc_raw FROM txn")], ["ONLY ON B"])
            ro.close()

    def test_a_dump_that_tries_to_reach_other_files_is_refused(self):
        target = self.env.root / "planted.sqlite"
        evil = f"ATTACH DATABASE '{target}' AS x;\nCREATE TABLE x.t(a);\n".encode()
        self.env.paths.dump.write_bytes(evil)
        side = json.loads(self.env.paths.dump_meta.read_text())
        side.update(sha256=hashlib.sha256(evil).hexdigest(), generation=5)
        self.env.paths.dump_meta.write_text(json.dumps(side))
        with self.hosts.on("b") as p:
            self.own_ledger(p)
            with self.assertRaises(ledger.StoreBehind) as cm:
                ledger.sync_in()
            self.assertEqual(str(cm.exception), "ledger dump from host-a g5 could not be restored; skipped")
            self.assertEqual([q.name for q in p.data.iterdir() if q.name.startswith(".")], [])  # temp DB removed
            before = tree(p.data)
            with contextlib.redirect_stderr(io.StringIO()) as err:
                ro = ledger.sync_in(readonly=True)
            self.assertEqual([r[0] for r in ro.execute("SELECT desc_raw FROM txn")], ["ONLY ON B"])  # local copy intact
            ro.close()
            self.assertIn("could not be loaded (OperationalError)", err.getvalue())
            self.assertEqual(tree(p.data), before)
        self.assertFalse(target.exists())

    def test_writes_after_the_lock_go_out_with_the_next_publish(self):
        with self.hosts.on("a"):
            conn = ledger.sync_in()
            ledger.alert_touch(conn, "after-the-lock", "2026-10-26")  # e.g. render.notify after a run
            conn.close()
            conn = ledger.sync_in()  # same generation as the store: the local copy, with that write
            self.assertEqual(conn.execute("SELECT count(*) FROM alert_log WHERE key='after-the-lock'").fetchone()[0], 1)
            self.assertEqual(ledger.publish(conn)["generation"], 2)
            conn.close()


# ----------------------------------------------------------- two-host handoff
class TwoHostHandoffTests(unittest.TestCase):
    def test_a_ingests_b_adds_an_invoice_a_gets_it(self):
        parser = ti.FakeParser("bofa-csv")
        with TempEnv() as env, mock.patch.object(M, "log"), mock.patch.dict(ingest.PARSERS, {"bofa-csv": parser}), \
                mock.patch.dict(ingest.SNIFFERS, ti.fake_sniffers()):
            hosts = Hosts(env)
            with hosts.on("a") as p:
                f = ti.put(p.downloads / "Checking account.csv", ti.CSV_DOC)
                conn = ledger.sync_in()
                self.assertEqual(ingest.run([f], env.rules(), conn, dry=False)["new"], 2)
                self.assertEqual(ledger.publish(conn)["generation"], 1)
                conn.close()
            st = ledger.store_status()
            self.assertEqual((st["generation"], st["label"], st["machine_id"], st["verified"]), (1, "host-a", "machine-a", True))
            with hosts.on("b") as p:
                conn = ledger.sync_in()
                self.assertEqual(sorted(r[0] for r in conn.execute("SELECT desc_raw FROM txn")), ["GROCERY STORE", "TACO PLACE"])
                archived = conn.execute("SELECT archived FROM imports").fetchone()[0]
                self.assertTrue((p.raw / archived).is_file())  # the statement itself is in the shared store
                with ledger.tx(conn):
                    ledger.upsert_invoice(conn, {"id": "exampleco-2026-09", "client": "exampleco", "cents": 287413,
                                                 "status": "sent", "sent_on": "2026-10-01"})
                self.assertEqual(ledger.publish(conn)["generation"], 2)
                dump_b = ledger.dump_text(conn)
                conn.close()
            st = ledger.store_status()
            self.assertEqual((st["generation"], st["label"], st["machine_id"]), (2, "host-b", "machine-b"))
            with hosts.on("a") as p:
                conn = ledger.sync_in()
                self.assertEqual(ledger.dump_text(conn), dump_b)
                self.assertEqual([r["id"] for r in ledger.invoices(conn)], ["exampleco-2026-09"])
                self.assertEqual(conn.execute("SELECT count(*) FROM txn").fetchone()[0], 2)
                self.assertEqual(ledger.local_generation(conn), 2)
                self.assertTrue((p.backups / "ledger-20261026-before-g2.sqlite").is_file())
                self.assertEqual(ledger.publish(conn)["reason"], "unchanged")
                conn.close()

    def test_cli_publishes_after_writes_and_status_reports_it(self):
        parser = ti.FakeParser("bofa-csv")
        with TempEnv() as env, mock.patch.object(M, "log"), mock.patch.dict(ingest.PARSERS, {"bofa-csv": parser}), \
                mock.patch.dict(ingest.SNIFFERS, ti.fake_sniffers()):
            hosts = Hosts(env)
            hosts.set_active("b", False)
            with hosts.on("a") as p:
                f = ti.put(p.downloads / "Checking account.csv", ti.CSV_DOC)
                rc, _ = run_cli("ingest", "--no-render", "--no-alerts", str(f))
                self.assertEqual(rc, 0)
                self.assertEqual(ledger.store_status()["generation"], 1)
            with hosts.on("b") as p:
                rc, out = run_cli("invoice", "add", "exampleco-2026-09", "--client", "exampleco", "--amount", "2874.13")
                self.assertEqual((rc, out.strip()), (0, "ok exampleco-2026-09 draft"))
                st = ledger.store_status()
                self.assertEqual((st["generation"], st["label"]), (2, "host-b"))
                rc, out = run_cli("status")
            self.assertEqual(rc, 0)
            self.assertIn("host: host-b is on standby", out)
            self.assertIn("store: generation 2, published by host-b at", out)
            self.assertIn("local: generation 2", out)
            self.assertIn("inbox: 0 file(s)", out)
            with hosts.on("a"):
                rc, out = run_cli("status")
            self.assertIn("host: host-a is the active host", out)
            self.assertIn("local: generation 1", out)  # behind until its next run syncs in
            self.assertIn("rows: 2", out)               # status itself reads generation 2, in memory

    def test_no_ledger_anywhere_says_what_to_do(self):
        with TempEnv() as env:
            with self.assertRaises(SystemExit) as cm:
                run_cli("report")
            self.assertIn("finance migrate-store", str(cm.exception.code))
            self.assertIn("finance ingest", str(cm.exception.code))
            self.assertFalse(env.paths.db.exists())


# ------------------------------------------------ store ahead, dump not here yet
class StoreBehindTests(unittest.TestCase):
    """While the store holds a newer generation whose dump hasn't fully arrived, write runs don't
    run at all (one log line, exit 0: no ingest, pull, render or publish); reads use the local copy."""

    def setUp(self):
        cm = TempEnv()
        self.env = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        p = mock.patch.object(M, "log")
        self.log = p.start()
        self.addCleanup(p.stop)
        self.hosts = Hosts(self.env)
        with self.hosts.on("a"):
            conn = ledger.sync_in()
            seed(conn)
            conn.execute("DELETE FROM meta WHERE key='generation'")
            ledger.publish(conn)  # g1
        with self.hosts.on("b"):
            ledger.sync_in().close()  # b restores g1
        with self.hosts.on("a"):
            add_rows(conn, [make_txn(posted="2026-10-05", cents=-117, desc="LATER")])
            self.assertEqual(ledger.publish(conn)["generation"], 2)
            conn.close()
        dump = self.env.paths.dump
        dump.write_bytes(dump.read_bytes()[:-20])  # g2's dump is still syncing on b

    def test_write_runs_are_skipped_with_one_line(self):
        with self.hosts.on("b") as p, mock.patch.dict(ingest.SNIFFERS, ti.fake_sniffers()):
            f = ti.put(p.downloads / "Checking account.csv", ti.CSV_DOC, mtime=OLD)
            p.lock.touch()
            before = (tree(p.data), tree(self.env.store), tree(p.downloads))
            for argv in (["daily"], ["ingest"], ["ingest", "--watch"], ["ingest", str(f)], ["categorize"], ["render"],
                         ["rebuild"], ["simplefin", "pull"], ["backup"], ["migrate-store"],
                         ["invoice", "add", "x-2", "--client", "exampleco", "--amount", "2874.13"],
                         ["invoice", "sent", "exampleco-2026-09"]):
                self.log.reset_mock()
                self.assertEqual(run_cli(*argv), (0, ""), argv)
                self.assertEqual(self.log.call_args_list, [mock.call("ledger dump from host-a g2 still syncing; skipped")], argv)
            self.assertEqual((tree(p.data), tree(self.env.store), tree(p.downloads)), before)
            self.assertFalse((self.env.vault / "Finance" / "_Daily").exists())  # nothing rendered

    def test_reads_use_the_local_copy(self):
        with self.hosts.on("b"):
            with contextlib.redirect_stderr(io.StringIO()) as err:
                rc, out = run_cli("report", "--json")
            self.assertEqual(rc, 0)
            self.assertIsInstance(json.loads(out), dict)  # stdout stays clean JSON
            self.assertIn("ledger dump from host-a g2 still syncing; using the local copy (generation 1)", err.getvalue())
            with contextlib.redirect_stderr(io.StringIO()):
                rc, out = run_cli("status")
            self.assertIn("store: generation 2, published by host-a at", out)
            self.assertIn("(ledger.sql still syncing)", out)
            self.assertIn("local: generation 1", out)
            self.assertIn("rows: 3 ", out)  # g1: seed's three rows


class RenderStepTests(unittest.TestCase):
    def test_daily_note_keys_join_a_compact_summary(self):
        with TempEnv() as env, mock.patch.object(M, "log"):
            conn = env.conn()
            seed(conn)
            out = finance.render_step(conn, env.rules(), env.budget(), M.today(), dry=True)
            self.assertEqual(sorted(out["render"]), ["skipped", "unchanged", "written"])  # opt-in: no pattern, no daily notes
            os.environ["FINANCE_DAILY_PATTERN"] = "Daily/%Y-%m-%d.md"   # TempEnv puts the environment back
            self.addCleanup(os.environ.pop, "FINANCE_DAILY_PATTERN", None)
            out = finance.render_step(conn, env.rules(), env.budget(), M.today(), dry=True)
            days = [f"2026-10-{d}" for d in range(20, 27)]  # the last 7 days, oldest first; no notes in the temp vault
            self.assertEqual(out["render"]["daily_notes"], {"updated": [], "unchanged": 0, "missing": days})
            line = finance.summarize(out["render"])
            self.assertEqual(json.loads(line)["daily_notes"]["missing"], days)
            self.assertNotIn("\n", line)
            with mock.patch.object(M, "log_exc") as exc, mock.patch("policy.day_metrics", side_effect=RuntimeError("synthetic")):
                out = finance.render_step(conn, env.rules(), env.budget(), M.today(), dry=True)
            self.assertNotIn("daily_notes", out["render"])  # never fails a render
            self.assertEqual(exc.call_args.args[0], "daily notes")
            self.assertEqual(sorted(out["render"]), ["skipped", "unchanged", "written"])
            conn.close()


# -------------------------------------------------------------- standby inbox
class StandbyInboxTests(unittest.TestCase):
    def setUp(self):
        cm = TempEnv()
        self.env = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.parser = ti.FakeParser("bofa-csv")
        for p in (mock.patch.object(M, "log"), mock.patch.dict(ingest.PARSERS, {"bofa-csv": self.parser}),
                  mock.patch.dict(ingest.SNIFFERS, ti.fake_sniffers()), mock.patch.dict(os.environ, {"FINANCE_SETTLE_MAX": "2"})):
            p.start()
            self.addCleanup(p.stop)
        self.hosts = Hosts(self.env)
        self.hosts.set_active("b", False)

    def test_standby_forwards_and_the_active_host_imports(self):
        with self.hosts.on("b") as p:
            csv = ti.put(p.downloads / "Checking account.csv", ti.CSV_DOC, mtime=OLD)
            other = ti.put(p.downloads / "Savings account.csv", "a,b\n1,2\n", mtime=OLD)  # a candidate nobody claims
            sha = M.sha256_file(csv)
            rc, _ = run_cli("ingest", "--watch")
            self.assertEqual(rc, 0)
            fwd = p.inbox / f"20261026_{sha[:8]}_Checking account.csv"
            self.assertEqual((fwd.is_file(), mode(fwd), mode(p.inbox)), (True, 0o644, 0o755))
            self.assertFalse(csv.exists())
            self.assertTrue(other.exists())  # unrecognized: left alone
            self.assertFalse(p.db.exists() or p.dump.exists() or p.raw.exists())  # the ledger is never touched
            again = ti.put(p.downloads / "Checking account.csv", ti.CSV_DOC, mtime=OLD)
            res = ingest.forward([again])
            self.assertEqual((res["duplicate"], res["forwarded"]), (1, 0))  # an identical copy is already waiting
            self.assertFalse(again.exists())
            self.assertEqual([q.name for q in p.inbox.iterdir()], [fwd.name])
        with self.hosts.on("a") as p:
            conn = ledger.sync_in()
            res = ingest.run(None, self.env.rules(), conn, dry=False)
            self.assertEqual([(x["name"], x["status"], x["new"]) for x in res["files"]], [("Checking account.csv", "imported", 2)])
            self.assertEqual(list(p.inbox.iterdir()), [])  # archived, then removed
            arch = p.raw / "bofa-csv" / f"20261026_{sha[:8]}_Checking account.csv"
            self.assertEqual((M.sha256_file(arch), mode(arch)), (sha, 0o644))
            self.assertEqual(self.parser.names, ["Checking account.csv"])  # parsed under its download name
            conn.close()

    def test_daily_on_standby_forwards_and_does_nothing_else(self):
        with self.hosts.on("b") as p:
            ti.put(p.downloads / "Checking account.csv", ti.CSV_DOC, mtime=OLD)
            self.assertEqual(run_cli("daily")[0], 0)
            self.assertEqual(len(list(p.inbox.iterdir())), 1)
            self.assertFalse(p.db.exists() or p.dump.exists())
            self.assertEqual(run_cli("daily")[0], 0)  # nothing left to forward

    def test_dry_run_forwards_nothing(self):
        with self.hosts.on("b") as p:
            csv = ti.put(p.downloads / "Checking account.csv", ti.CSV_DOC, mtime=OLD)
            res = ingest.forward(None, dry=True)
            self.assertEqual([(x["name"], x["status"]) for x in res["files"]], [("Checking account.csv", "dry-ok")])
            self.assertTrue(csv.exists())
            self.assertFalse(p.inbox.exists())

    def test_a_forwarded_file_still_syncing_waits(self):
        with self.hosts.on("a") as p:
            M.shared_dir(p.inbox)
            body = json.dumps(ti.CSV_DOC, sort_keys=True).encode()
            f = p.inbox / f"20261026_{hashlib.sha256(body).hexdigest()[:8]}_Checking account.csv"
            f.write_bytes(body[:10])
            os.utime(f, (OLD, OLD))
            self.assertEqual(ingest.inbox_files(), [])
            f.write_bytes(body)
            os.utime(f, (OLD, OLD))
            self.assertEqual(ingest.inbox_files(), [f])
            (p.inbox / ".hidden.part").write_bytes(b"x")
            self.assertEqual(ingest.inbox_files(), [f])


# ------------------------------------------------------------- migrate-store
class MigrateStoreTests(unittest.TestCase):
    FILES = {"bofa-csv/20261001_aaaaaaaa_Checking account.csv": "a,b\n",
             "_failed/20261002_bbbbbbbb_Bad account.csv": "x\n",
             "simplefin/20261003_060000.json": "{}\n",
             "bofa-estmt/20261004_cccccccc_eStmt_2026-10-04.pdf": "pdf\n"}

    def test_copies_without_overwriting_publishes_and_is_idempotent(self):
        with TempEnv() as env, mock.patch.object(M, "log"):
            p, legacy = env.paths, env.paths.data / "raw"
            (p.data / "rules.toml").write_text("# an older copy\n" + SAMPLE_RULES, encoding="utf-8")  # differs
            (p.data / "budget.toml").write_text(SAMPLE_BUDGET, encoding="utf-8")
            (p.store / "budget.toml").unlink()  # not in the store yet
            for rel, text in self.FILES.items():
                q = legacy / rel
                q.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                q.write_text(text)
                q.chmod(0o600)
            (legacy / ".partial.tmp").write_text("skip me")
            squat = p.raw / "bofa-estmt" / "20261004_cccccccc_eStmt_2026-10-04.pdf"
            squat.parent.mkdir(parents=True)
            squat.write_text("the store's own copy\n")
            conn = env.conn()
            add_rows(conn, [make_txn()])
            conn.close()

            rc, out = run_cli("migrate-store", "--dry-run")
            self.assertEqual(json.loads(out.strip().splitlines()[-1]),
                             {"dry_run": True, "would_copy": 4, "same": 0, "differ": 2, "local_ledger": True})
            self.assertFalse((p.store / "budget.toml").exists() or p.dump.exists() or p.inbox.exists())

            rc, out = run_cli("migrate-store")
            self.assertEqual(rc, 0)
            res = json.loads(out.strip().splitlines()[-1])
            self.assertEqual({k: res[k] for k in ("copied", "same", "differ", "published", "generation")},
                             {"copied": 4, "same": 0, "differ": 2, "published": True, "generation": 1})
            for word in ("Checking", "eStmt", "aaaaaaaa", "toml"):
                self.assertNotIn(word, out)  # counts only
            self.assertEqual((p.store / "rules.toml").read_text(encoding="utf-8"), SAMPLE_RULES)  # never overwritten
            self.assertEqual(squat.read_text(), "the store's own copy\n")
            self.assertEqual(((p.store / "budget.toml").read_text(encoding="utf-8"), mode(p.store / "budget.toml")),
                             (SAMPLE_BUDGET, 0o644))
            for rel, text in self.FILES.items():
                q = p.raw / rel
                if q != squat:
                    self.assertEqual((q.read_text(), mode(q), mode(q.parent)), (text, 0o644, 0o755), rel)
                    self.assertEqual(q.stat().st_mtime_ns, (legacy / rel).stat().st_mtime_ns)
            self.assertFalse((p.raw / ".partial.tmp").exists())
            self.assertEqual((mode(p.store), mode(p.raw), mode(p.inbox), mode(p.dump), mode(squat)),
                             (0o755, 0o755, 0o755, 0o644, 0o644))
            self.assertTrue((p.data / "rules.toml").exists() and (legacy / "simplefin").is_dir())  # copied, not moved

            before = tree(p.store)
            rc, out = run_cli("migrate-store")
            res = json.loads(out.strip().splitlines()[-1])
            self.assertEqual({k: res[k] for k in ("copied", "same", "differ", "published", "modes_fixed")},
                             {"copied": 0, "same": 4, "differ": 2, "published": False, "modes_fixed": 0})
            self.assertEqual(tree(p.store), before)

    def test_needs_the_active_host_or_force(self):
        with TempEnv(gate_exit=1) as env, mock.patch.object(M, "log"):
            (env.paths.data / "budget.toml").write_text(SAMPLE_BUDGET, encoding="utf-8")
            (env.paths.store / "budget.toml").unlink()
            self.assertEqual(run_cli("migrate-store")[0], 0)
            self.assertFalse((env.paths.store / "budget.toml").exists())
            rc, out = run_cli("migrate-store", "--force")
            self.assertEqual(json.loads(out.strip().splitlines()[-1])["copied"], 1)
            self.assertFalse(env.paths.dump.exists())  # no ledger on this machine: nothing to publish


# ------------------------------------------------------------------ host gate
class HostGateTests(unittest.TestCase):
    """FINANCE_HOST_GATE unset: one machine, always active. Set: `<gate> is-active` decides, and
    anything but a clean exit 0 means standby."""

    def ingest_one(self, env):
        f = ti.put(env.paths.downloads / "Checking account.csv", ti.CSV_DOC)
        return run_cli("ingest", "--no-render", "--no-alerts", str(f))[0]

    def test_single_machine_mode_is_always_active(self):
        parser = ti.FakeParser("bofa-csv")
        with TempEnv(gate_exit=None) as env, mock.patch.object(M, "log") as log, \
                mock.patch.dict(ingest.PARSERS, {"bofa-csv": parser}), mock.patch.dict(ingest.SNIFFERS, ti.fake_sniffers()):
            self.assertIsNone(env.paths.host_gate)
            self.assertFalse((env.root / "gate.sh").exists())
            with mock.patch.object(finance.subprocess, "run", side_effect=AssertionError("no gate to run")):
                self.assertTrue(finance.gate_ok(False))
                self.assertTrue(finance.gate_ok(True))
            self.assertEqual(self.ingest_one(env), 0)
            self.assertNotIn("not the active host", logged(log))
            self.assertEqual(ledger.store_status()["generation"], 1)            # imported and published here
            self.assertEqual(list(env.paths.inbox.glob("*")) if env.paths.inbox.exists() else [], [])   # nothing forwarded
            for argv in (["render"], ["categorize"], ["rebuild"], ["migrate-store"]):
                self.assertEqual(run_cli(*argv)[0], 0, argv)
            self.assertNotIn("not the active host", logged(log))
            self.assertTrue((env.paths.out / "💰 Finance.md").is_file())
            rc, out = run_cli("status")
            self.assertEqual(rc, 0)
            self.assertIn("host: test-host, single-machine mode (FINANCE_HOST_GATE is not set): always active\n", out)
            self.assertNotIn("standby", out)

    def test_a_set_gate_decides_and_fails_closed(self):
        with TempEnv() as env:
            gate = env.paths.host_gate
            self.assertEqual(gate, env.root / "gate.sh")
            self.assertTrue(finance.gate_ok(False))                              # exits 0
            gate.write_text('#!/bin/sh\n[ "$1" = is-active ] && [ $# -eq 1 ]\n')
            self.assertTrue(finance.gate_ok(False))                              # asked exactly `is-active`
            gate.write_text('#!/bin/sh\n[ "$1" = something-else ]\n')
            self.assertFalse(finance.gate_ok(False))
            for text, why in (("#!/bin/sh\nexit 1\n", "says no"), ("#!/bin/sh\nexit 75\n", "errors"),
                              ("#!/bin/sh\nkill -9 $$\n", "dies"), ("not a script\n", "cannot run")):
                with self.subTest(why=why):
                    gate.write_text(text)
                    self.assertFalse(finance.gate_ok(False))
                    self.assertTrue(finance.gate_ok(True))                       # --force
            gate.write_text("#!/bin/sh\nexit 0\n")
            gate.chmod(0o644)
            self.assertFalse(finance.gate_ok(False))                             # not executable
            gate.unlink()
            self.assertFalse(finance.gate_ok(False))                             # set but missing: closed, not single-machine
            with mock.patch.object(finance.subprocess, "run", side_effect=finance.subprocess.TimeoutExpired("gate", 30)):
                self.assertFalse(finance.gate_ok(False))
            with mock.patch.dict(os.environ, {"FINANCE_HOST_GATE": "true"}):     # any executable on PATH
                self.assertTrue(finance.gate_ok(False))
            with mock.patch.dict(os.environ, {"FINANCE_HOST_GATE": "false"}):
                self.assertFalse(finance.gate_ok(False))

    def test_standby_does_nothing_and_status_says_so(self):
        parser = ti.FakeParser("bofa-csv")
        with TempEnv(gate_exit=1) as env, mock.patch.object(M, "log") as log, \
                mock.patch.dict(ingest.PARSERS, {"bofa-csv": parser}), mock.patch.dict(ingest.SNIFFERS, ti.fake_sniffers()):
            self.assertEqual(self.ingest_one(env), 0)
            self.assertIn("standby: not the active host; forwarded", logged(log))
            self.assertFalse(env.paths.db.exists() or env.paths.dump.exists())  # forwarded, not imported
            self.assertEqual(len(list(env.paths.inbox.glob("*Checking account.csv"))), 1)
            for argv in (["render"], ["rebuild"], ["simplefin", "pull"], ["migrate-store"]):
                self.assertEqual(run_cli(*argv)[0], 0, argv)
            self.assertEqual(logged(log).count("not the active host (the host gate says standby)"), 4)
            self.assertFalse((env.paths.out / "💰 Finance.md").exists())
            rc, out = run_cli("status")
            self.assertIn("host: test-host is on standby (the host gate's is-active fails)\n", out)
            os.chmod(env.paths.host_gate, 0o755)
            env.paths.host_gate.write_text("#!/bin/sh\nexit 0\n")
            self.assertIn("host: test-host is the active host\n", run_cli("status")[1])


# ------------------------------------------------------------- scope and units
class PrivacyScopeTests(unittest.TestCase):
    def test_only_code_is_scanned(self):
        with TempEnv() as env:
            scripts = env.root / "source"
            for rel, text in {"leak.py": "x = 'ZZTOPSECRETZZ'\n", "dv/finance.js": "// card 3333\n",
                              "../other-tool/install.sh": "# 1111\n", "../elsewhere/settings.json": '{"x": "2222"}\n'}.items():
                q = scripts / rel
                q.parent.mkdir(parents=True, exist_ok=True)
                q.write_text(text, encoding="utf-8")
            (env.vault / "Templates").mkdir()
            (env.vault / "Templates" / "Daily Note.md").write_text("1111\n", encoding="utf-8")
            (env.vault / ".gitignore").write_text("# 2222\n", encoding="utf-8")
            (env.store / "notes.md").write_text("4444 ZZTOPSECRETZZ\n", encoding="utf-8")  # tracked on purpose now
            (env.vault / "Finance" / "💰 Finance.md").write_text("…1111\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"FINANCE_SOURCE": str(scripts)}):
                hits = finance.check_privacy(env.rules())
            self.assertEqual(sorted(h.split(":")[0] for h in hits), ["dv/finance.js", "leak.py"])
            self.assertTrue(all("ZZTOPSECRETZZ" not in h and "3333" not in h for h in hits))


class UnitAndStoreTests(unittest.TestCase):
    def test_units_run_on_every_host(self):
        d = Path(finance.__file__).resolve().parent / "systemd"
        for name, cmd in (("finance-daily.service", "finance daily"), ("finance-ingest.service", "finance ingest --watch")):
            text = (d / name).read_text(encoding="utf-8")
            self.assertNotIn("ConditionPathExists", text)
            self.assertIn(f"ExecStart=/usr/bin/python3 -B %h/.local/bin/{cmd}\n", text)

    def test_no_store_yet_is_a_quiet_no_op(self):
        with TempEnv() as env:
            missing = env.root / "not-synced-yet"
            with mock.patch.dict(os.environ, {"FINANCE_STORE": str(missing)}), mock.patch.object(M, "log") as log:
                for argv in (["daily"], ["ingest", "--watch"], ["ingest"], ["render"], ["categorize"], ["rebuild"],
                             ["simplefin", "pull"], ["invoice", "sent", "x-1"]):
                    self.assertEqual(run_cli(*argv)[0], 0, argv)
                self.assertEqual(log.call_count, 8)
                self.assertIn("no finance store at", logged(log))
            self.assertFalse(missing.exists() or env.paths.db.exists())


if __name__ == "__main__":
    unittest.main()
