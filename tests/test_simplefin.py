"""SimpleFIN client: parsing, the pull into a temp ledger, account listing, claim, and secret hygiene.

Network: only a fake bridge (http.server in a thread on 127.0.0.1); a module-level guard refuses
connections to any other address. Synthetic data and fake credentials only."""
import base64
import contextlib
import copy
import datetime as dt
import hashlib
import http.server
import io
import json
import os
import socket
import threading
import tomllib
import traceback
import unittest
import urllib.parse
from contextlib import closing
from http import HTTPStatus
from unittest import mock
from zoneinfo import ZoneInfo

from util import SAMPLE_RULES, TempEnv
import ledger
import model as M
import simplefin

NY = ZoneInfo("America/New_York")
USER, PASS = "USERfake7q", "PASSfake9z"
RULES = SAMPLE_RULES.replace('csv_name = "^Checking account"\n',
                             'csv_name = "^Checking account"\nsimplefin = ["ACT-test-1111"]\n', 1)
assert "ACT-test-1111" in RULES

_real_create_connection = socket.create_connection
_original_timezone = simplefin.TZ


def _loopback_only(address, *args, **kwargs):
    if address[0] != "127.0.0.1":
        raise OSError("test guard: only 127.0.0.1 may be contacted")
    return _real_create_connection(address, *args, **kwargs)


def setUpModule():
    socket.create_connection = _loopback_only
    simplefin.TZ = NY


def tearDownModule():
    socket.create_connection = _real_create_connection
    simplefin.TZ = _original_timezone


def ts(local: str) -> int:
    """'2026-10-20 12:00' in New York -> unix seconds."""
    return int(dt.datetime.fromisoformat(local).replace(tzinfo=NY).timestamp())


def bridge_data() -> dict:
    day = ts("2026-10-26 06:00")
    return {
        "errors": ["Example Credit Union needs attention: https://bridge.example.invalid/connections/fix-me"],
        "accounts": [
            {"org": {"domain": "bank.example", "name": "Example Bank", "sfin-url": "https://bridge.example.invalid/simplefin",
                     "url": "https://bank.example", "id": "ORG-bank"},
             "id": "ACT-test-1111", "name": "Everyday Checking", "currency": "USD",
             "balance": "1500.25", "available-balance": "1450.25", "balance-date": day,
             "transactions": [
                 {"id": "TRN-c1", "posted": ts("2026-10-20 12:00"), "amount": "-12.34",
                  "description": "TACO PLACE 10/19 PURCHASE", "payee": "Taco Place", "transacted_at": ts("2026-10-19 19:30")},
                 {"id": "TRN-c2", "posted": ts("2026-10-20 21:30"), "amount": "263.17",
                  "description": "Zelle payment from FAMILY CO Conf# 9876543210"},
                 {"id": "TRN-c3", "posted": ts("2026-10-22 09:00"), "amount": "-103.47",
                  "description": "Online Banking payment to CRD 3333", "memo": "ref 1234567890123"},
                 {"id": "TRN-pend", "posted": ts("2026-10-25 09:00"), "amount": "-5.00", "description": "PENDING ROW",
                  "pending": True},
                 {"id": "TRN-zero", "posted": 0, "amount": "-6.00", "description": "NOT POSTED YET"},
             ]},
            {"org": {"domain": "broker.example", "name": "Example Brokerage"},
             "id": "ACT-test-5555", "name": "Brokerage 5555", "currency": "USD", "balance": "2345.75", "balance-date": day,
             "transactions": [{"id": "TRN-b1", "posted": ts("2026-10-15 12:00"), "amount": "10.5",
                               "description": "DIVIDEND RECEIVED"}],
             "holdings": [
                 {"id": "HOL-1", "created": day, "currency": "USD", "cost_basis": "1047.29", "description": "EXAMPLE INDEX FUND",
                  "market_value": "1200.1250", "purchase_price": "11.14", "shares": "94", "symbol": "TSTFX"},
                 {"id": "HOL-2", "created": day, "currency": "USD", "cost_basis": "573.18",
                  "description": "EXAMPLE TOTAL MARKET ETF", "market_value": "613.91", "purchase_price": "208.43",
                  "shares": "2.75", "symbol": "TSTE"},
                 {"id": "HOL-3", "created": day, "currency": "USD", "cost_basis": "",
                  "description": "EXAMPLE GOVT MONEY MARKET", "market_value": "286.09", "purchase_price": "1.00",
                  "shares": "282", "symbol": "TSTXX"},
                 {"id": "HOL-4", "created": day, "currency": "USD", "cost_basis": "213.86", "description": "EXAMPLE HOLDINGS INC",
                  "market_value": "245.50", "purchase_price": "42.77", "shares": "5", "symbol": "TSTS"},
             ]},
            {"org": {"domain": "cu.example", "name": "Example Credit Union"},
             "id": "ACT-test-unmapped", "name": "Share Savings 1234567890", "currency": "USD", "balance": "57.31",
             "balance-date": day,
             "transactions": [{"id": "TRN-u1", "posted": ts("2026-10-21 12:00"), "amount": "-1.00",
                               "description": "UNMAPPED ROW"}]},
        ],
    }


class FakeBridge:
    """A SimpleFIN Bridge stand-in on 127.0.0.1: checks Basic auth, records every request."""

    def __init__(self):
        self.auth = "Basic " + base64.b64encode(f"{USER}:{PASS}".encode()).decode()
        self.payload = bridge_data()
        self.status = HTTPStatus.OK
        self.claim = (HTTPStatus.OK, b"")
        self.requests: list[dict] = []
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, body=b"", ctype="text/plain", headers=()):
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                for k, v in headers:
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def record(self, **kw):
                u = urllib.parse.urlsplit(self.path)
                fake.requests.append({"method": self.command, "target": self.path, "path": u.path,
                                      "query": dict(urllib.parse.parse_qsl(u.query)),
                                      "headers": {k.lower(): v for k, v in self.headers.items()}, **kw})
                return u

            def do_GET(self):
                u = self.record()
                if u.path != "/simplefin/accounts":
                    return self.reply(404)
                if self.headers.get("Authorization") != fake.auth:
                    return self.reply(403, b"forbidden")
                if fake.status in (301, 302, 307):
                    return self.reply(fake.status, headers=[("Location", f"http://127.0.0.1:{fake.port}/steal")])
                if fake.status != HTTPStatus.OK:
                    return self.reply(fake.status, b"bridge error")
                self.reply(HTTPStatus.OK, json.dumps(fake.payload).encode(), "application/json")

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                self.record(body=self.rfile.read(n) if n else b"")
                self.reply(*fake.claim)

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(5)

    def access_url(self, user=USER, password=PASS) -> str:
        return f"http://{user}:{password}@127.0.0.1:{self.port}/simplefin"


def set_access_url(env, url: str) -> None:
    p = env.paths.env_file
    assert str(p).startswith(str(env.root))          # never the real ~/.config/finance/env
    p.write_text(f"{simplefin.ENV_KEY}={url}\n", encoding="utf-8")
    p.chmod(0o600)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def mode(p) -> str:
    return oct(p.stat().st_mode & 0o777)


class DataFree:
    def assertDataFree(self, exc, *needles):
        for text in (str(exc), repr(exc), "".join(traceback.format_exception(exc))):
            for n in needles:
                self.assertNotIn(n, text)


# ------------------------------------------------------------------ parsing
class ParseTests(unittest.TestCase):
    def setUp(self):
        self.rules = tomllib.loads(RULES)
        self.data = bridge_data()
        self.fetched = "2026-10-26T06:00:05-04:00"
        self.data["_request"] = {"start": "2026-08-27", "fetched_at": self.fetched}

    def test_parse_pull(self):
        pf = simplefin.parse_pull(self.data, self.rules, self.fetched)
        self.assertEqual((pf.source, pf.rank, pf.accounts), ("simplefin", 2, ["broker", "checking"]))
        self.assertEqual(pf.windows, {"broker": ("2026-08-27", "2026-10-26"), "checking": ("2026-08-27", "2026-10-26")})
        t = {x.ext_id: x for x in pf.txns}
        self.assertEqual(set(t), {"TRN-c1", "TRN-c2", "TRN-c3", "TRN-b1"})      # pending and posted=0 skipped
        self.assertEqual((t["TRN-c1"].cents, t["TRN-c1"].posted, t["TRN-c1"].date, t["TRN-c1"].payee),
                         (-1234, "2026-10-20", "2026-10-19", "Taco Place"))       # owner sign, not flipped
        self.assertEqual(t["TRN-c2"].posted, "2026-10-20")                         # 21:30 New York is the next day in UTC
        self.assertEqual(t["TRN-c2"].desc_raw, "Zelle payment from FAMILY CO Conf# …3210")
        self.assertEqual((t["TRN-c3"].cents, t["TRN-c3"].payee), (-10347, "ref …0123"))
        self.assertEqual((t["TRN-b1"].account, t["TRN-b1"].cents), ("broker", 1050))
        self.assertTrue(all(x.source == "simplefin" and not x.pending for x in pf.txns))
        bal = {(b.account, b.kind): (b.date, b.cents) for b in pf.balances}
        self.assertEqual(bal, {("checking", "simplefin"): ("2026-10-26", 150025),
                               ("checking", "simplefin_available"): ("2026-10-26", 145025),
                               ("broker", "simplefin"): ("2026-10-26", 234575)})
        h = {x.symbol: (x.kind, x.value_cents, x.quantity, x.price_cents, x.cost_basis_cents, x.as_of) for x in pf.holdings}
        self.assertEqual(h, {"TSTFX": ("fund", 120013, 94.0, 1277, 104729, "2026-10-26"),
                             "TSTE": ("etf", 61391, 2.75, 22324, 57318, "2026-10-26"),
                             "TSTXX": ("cash", 28609, 282.0, 101, None, "2026-10-26"),
                             "TSTS": ("stock", 24550, 5.0, 4910, 21386, "2026-10-26")})
        self.assertEqual(len(pf.warnings), 1)
        for w in pf.warnings:   # data-free: no id, institution, name or digits of the unmapped account
            for needle in ("ACT-test-unmapped", "Credit Union", "Share Savings", "7890", "1234567890"):
                self.assertNotIn(needle, w)

    def test_unmapped(self):
        self.assertEqual(simplefin.unmapped(self.data, self.rules),
                         [{"id": "ACT-test-unmapped", "org": "Example Credit Union", "name": "Share Savings …7890",
                           "currency": "USD"}])
        rules = copy.deepcopy(self.rules)
        rules["accounts"]["savings"]["simplefin"] = ["ACT-test-unmapped"]
        self.assertEqual(simplefin.unmapped(self.data, rules), [])
        pf = simplefin.parse_pull(self.data, rules, self.fetched)
        self.assertEqual((pf.accounts, pf.warnings), (["broker", "checking", "savings"], []))

    def test_amounts(self):
        self.data["accounts"][0]["transactions"][0]["amount"] = "-12.345"
        pf = simplefin.parse_pull(self.data, self.rules, self.fetched)
        self.assertEqual(next(t.cents for t in pf.txns if t.ext_id == "TRN-c1"), -1235)
        self.assertTrue(any("fractions of a cent" in w for w in pf.warnings))
        self.data["accounts"][0]["transactions"][0]["amount"] = "twelve 9876543210"
        with self.assertRaises(M.ParseError) as cm:
            simplefin.parse_pull(self.data, self.rules, self.fetched)
        self.assertNotIn("twelve", str(cm.exception))
        self.assertNotIn("9876543210", str(cm.exception))

    def test_stale_balance_date_claims_no_window(self):
        self.data["accounts"][0]["balance-date"] = ts("2026-08-01 06:00")
        pf = simplefin.parse_pull(self.data, self.rules, self.fetched)
        self.assertNotIn("checking", pf.windows)
        self.assertEqual(pf.windows["broker"], ("2026-08-27", "2026-10-26"))

    def test_protocol_v2_shapes(self):
        data = {"errlist": [{"code": "con.auth", "msg": "Reconnect at https://bridge.example.invalid/x", "conn_id": "CON-1"}],
                "connections": [{"conn_id": "CON-1", "name": "Example Bank", "org_id": "ORG-1"}],
                "accounts": [{"conn_id": "CON-1", "id": "ACT-v2", "name": "Checking 1234567890", "currency": "USD",
                              "balance": "1.00", "balance-date": ts("2026-10-26 06:00"), "transactions": []}]}
        self.assertEqual(simplefin.unmapped(data, self.rules),
                         [{"id": "ACT-v2", "org": "Example Bank", "name": "Checking …7890", "currency": "USD"}])
        self.assertEqual(simplefin._bridge_errors(data), ["Reconnect at [link removed]"])

    def test_split_access_url(self):
        base, auth = simplefin._split_access_url("https://USERx1:PASS%2Fy2@bridge.example.invalid/simplefin/")
        self.assertEqual(base, "https://bridge.example.invalid/simplefin")
        self.assertEqual(auth, "Basic " + base64.b64encode(b"USERx1:PASS/y2").decode())


# --------------------------------------------------------------------- pull
class PullTests(DataFree, unittest.TestCase):
    def test_pull_end_to_end_then_idempotent(self):
        with TempEnv(rules=RULES) as env, closing(env.conn()) as conn, FakeBridge() as bridge:
            set_access_url(env, bridge.access_url())
            rules = env.rules()
            res = simplefin.pull(conn, rules)
            self.assertEqual(res, {"accounts": 3, "mapped": 2, "unmapped": 1, "new": 4, "dup": 0, "errors": 1})
            (req,) = bridge.requests
            self.assertEqual(req["path"], "/simplefin/accounts")
            self.assertEqual(req["query"], {"start-date": str(ts("2026-08-27 00:00")),
                                            "end-date": str(ts("2026-10-27 00:00")), "pending": "0"})
            self.assertEqual(req["headers"]["authorization"], bridge.auth)        # checked by the server too
            self.assertEqual(req["headers"]["user-agent"], "finance-tracker/1.0 (read-only)")
            self.assertNotIn(USER, req["target"])
            self.assertNotIn(PASS, req["target"])

            rows = {r["ext_id"]: r for r in conn.execute("SELECT * FROM txn")}
            self.assertEqual(set(rows), {"TRN-c1", "TRN-c2", "TRN-c3", "TRN-b1"})  # pending dropped, unmapped not imported
            c1 = rows["TRN-c1"]
            self.assertEqual((c1["account"], c1["posted"], c1["date"], c1["cents"], c1["payee"], c1["source"], c1["rank"]),
                             ("checking", "2026-10-20", "2026-10-19", -1234, "Taco Place", "simplefin", 2))
            win = {r["account"]: (r["start"], r["end"], r["rank"]) for r in conn.execute("SELECT * FROM windows")}
            self.assertEqual(win, {"checking": ("2026-08-27", "2026-10-26", 2), "broker": ("2026-08-27", "2026-10-26", 2)})
            self.assertEqual(conn.execute("SELECT count(*) FROM holdings WHERE account='broker'").fetchone()[0], 4)
            self.assertEqual(ledger.latest_balance(conn, "checking")["cents"], 150025)

            self.assertEqual(json.loads(ledger.get_meta(conn, "simplefin_unmapped")),
                             [{"currency": "USD", "id": "ACT-test-unmapped", "name": "Share Savings …7890",
                               "org": "Example Credit Union"}])
            errs = json.loads(ledger.get_meta(conn, "simplefin_errors"))
            self.assertEqual(errs["count"], 1)
            self.assertIn("Example Credit Union", errs["errors"][0])
            self.assertNotIn("://", errs["errors"][0])

            imp = conn.execute("SELECT * FROM imports").fetchone()
            self.assertRegex(imp["archived"], r"^simplefin/\d{8}_\d{6}\.json$")
            arch = env.paths.raw / imp["archived"]
            self.assertEqual((imp["file_name"], imp["source"], imp["rank"]), (arch.name, "simplefin", 2))
            self.assertEqual((mode(arch), mode(arch.parent)), ("0o644", "0o755"))  # the shared store
            blob = arch.read_bytes()
            self.assertEqual(imp["sha256"], hashlib.sha256(blob).hexdigest())
            for s in (USER, PASS, "USER", "PASS"):
                self.assertNotIn(s.encode(), blob)
            stored = json.loads(blob)
            self.assertEqual(stored["_request"]["start"], "2026-08-27")
            self.assertEqual(len(simplefin.parse_pull(stored, rules, stored["_request"]["fetched_at"]).txns), 4)  # rebuildable
            self.assertFalse(any(USER in v or PASS in v for v in os.environ.values()))

            res2 = simplefin.pull(conn, rules)                                    # identical data again
            self.assertEqual((res2["new"], res2["dup"]), (0, 4))
            self.assertEqual(conn.execute("SELECT count(*) FROM txn").fetchone()[0], 4)
            self.assertEqual(len(list((env.paths.raw / "simplefin").glob("*.json"))), 2)
            self.assertEqual(list((env.paths.raw / "simplefin").glob(".*")), [])  # no temp files left

    def test_dry_run_writes_nothing(self):
        with TempEnv(rules=RULES) as env, closing(env.conn()) as conn, FakeBridge() as bridge:
            set_access_url(env, bridge.access_url())
            rules = env.rules()
            res = simplefin.pull(conn, rules, dry=True)
            self.assertEqual(res, {"accounts": 3, "mapped": 2, "unmapped": 1, "new": 4, "dup": 0, "errors": 1})
            for table in ("txn", "imports", "balance", "holdings", "windows", "meta"):
                self.assertEqual(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0, table)
            self.assertFalse(env.paths.raw.exists())
            simplefin.pull(conn, rules)
            res = simplefin.pull(conn, rules, dry=True)
            self.assertEqual((res["new"], res["dup"]), (0, 4))
            self.assertEqual(len(list((env.paths.raw / "simplefin").glob("*.json"))), 1)

    def test_echoed_credentials_are_scrubbed(self):
        with TempEnv(rules=RULES) as env, closing(env.conn()) as conn, FakeBridge() as bridge:
            url = bridge.access_url()
            set_access_url(env, url)
            bridge.payload["errors"].append(f"debug echo {url}")                  # a misbehaving bridge
            bridge.payload["accounts"][0]["transactions"][0]["description"] += f" {PASS}"
            self.assertEqual(simplefin.pull(conn, env.rules())["errors"], 2)
            blob = next((env.paths.raw / "simplefin").glob("*.json")).read_bytes()
            meta = ledger.get_meta(conn, "simplefin_errors")
            descs = " ".join(r[0] for r in conn.execute("SELECT desc_raw FROM txn"))
            for s in (USER, PASS):
                self.assertNotIn(s.encode(), blob)
                self.assertNotIn(s, meta)
                self.assertNotIn(s, descs)

    def test_list_accounts(self):
        with TempEnv(rules=RULES) as env, FakeBridge() as bridge:
            set_access_url(env, bridge.access_url())
            lines = simplefin.list_accounts(env.rules())
            self.assertEqual(lines, ["ACT-test-1111  Example Bank  Everyday Checking  USD  mapped=checking",
                                     "ACT-test-5555  Example Brokerage  Brokerage 5555  USD  mapped=broker",
                                     "ACT-test-unmapped  Example Credit Union  Share Savings …7890  USD  mapped=-"])
            (req,) = bridge.requests
            self.assertEqual((req["query"].get("balances-only"), req["query"].get("pending")), ("1", "0"))
            for amount in ("1500.25", "1450.25", "2345.75", "57.31"):
                self.assertNotIn(amount, "\n".join(lines))

    def test_http_errors_are_data_free(self):
        for status in (HTTPStatus.FORBIDDEN, HTTPStatus.INTERNAL_SERVER_ERROR):
            with self.subTest(status=status), TempEnv(rules=RULES) as env, closing(env.conn()) as conn, \
                    FakeBridge() as bridge:
                url = bridge.access_url()
                set_access_url(env, url)
                bridge.status = status
                with self.assertRaises(simplefin.BridgeHTTPError) as cm:
                    simplefin.pull(conn, env.rules())
                self.assertEqual(cm.exception.code, status)
                self.assertDataFree(cm.exception, USER, PASS, url, f"127.0.0.1:{bridge.port}")
                with self.assertRaises(simplefin.BridgeHTTPError) as cm2:
                    simplefin.list_accounts(env.rules())
                self.assertDataFree(cm2.exception, USER, PASS, url)
                self.assertEqual(conn.execute("SELECT count(*) FROM imports").fetchone()[0], 0)
                self.assertFalse(env.paths.raw.exists())
                with contextlib.redirect_stdout(io.StringIO()) as out:   # what `finance daily` logs on failure
                    M.log_exc("simplefin pull", cm.exception)
                logged = out.getvalue() + "".join(p.read_text() for p in env.paths.logs.glob("*.log"))
                self.assertIn("BridgeHTTPError", logged)
                for n in (USER, PASS, url):
                    self.assertNotIn(n, logged)

    def test_wrong_credentials_are_data_free(self):
        with TempEnv(rules=RULES) as env, closing(env.conn()) as conn, FakeBridge() as bridge:
            url = bridge.access_url(user="USERwrong1", password="PASSwrong2")
            set_access_url(env, url)
            with self.assertRaises(simplefin.BridgeHTTPError) as cm:
                simplefin.pull(conn, env.rules())
            self.assertEqual(cm.exception.code, 403)
            self.assertDataFree(cm.exception, "USERwrong1", "PASSwrong2", url)

    def test_connection_refused_is_data_free(self):
        with TempEnv(rules=RULES) as env, closing(env.conn()) as conn:
            port = free_port()
            url = f"http://{USER}:{PASS}@127.0.0.1:{port}/simplefin"
            set_access_url(env, url)
            with self.assertRaises(simplefin.BridgeUnreachable) as cm:
                simplefin.pull(conn, env.rules())
            self.assertIn("ConnectionRefusedError", str(cm.exception))
            self.assertDataFree(cm.exception, USER, PASS, url, f"127.0.0.1:{port}")
            with self.assertRaises(simplefin.BridgeUnreachable) as cm:
                simplefin.list_accounts(env.rules())
            self.assertDataFree(cm.exception, USER, PASS, url)

    def test_redirect_not_followed(self):
        with TempEnv(rules=RULES) as env, closing(env.conn()) as conn, FakeBridge() as bridge:
            set_access_url(env, bridge.access_url())
            bridge.status = 302
            with self.assertRaises(simplefin.BridgeHTTPError) as cm:
                simplefin.pull(conn, env.rules())
            self.assertEqual(cm.exception.code, 302)
            self.assertEqual([r["path"] for r in bridge.requests], ["/simplefin/accounts"])

    def test_access_url_rules(self):
        with TempEnv(rules=RULES) as env, closing(env.conn()) as conn:
            for url in ("http://USERx1:PASSy2@bridge.example.invalid/simplefin",      # plain http only for 127.0.0.1
                        "ftp://USERx1:PASSy2@bridge.example.invalid/simplefin",
                        "file:///etc/passwd",
                        "https://bridge.example.invalid/simplefin",                    # no credentials
                        "https://USERx1@bridge.example.invalid/simplefin",             # no password
                        "https://USERx1:PASSy2@bridge.example.invalid/sim plefin",     # not one token
                        "https://USERx1:PASSy2@bridge.example.invalid:99999/simplefin"):
                with self.subTest(url=url):
                    set_access_url(env, url)
                    with self.assertRaises(simplefin.BadAccessURL) as cm:
                        simplefin.pull(conn, env.rules())
                    self.assertDataFree(cm.exception, "USERx1", "PASSy2", url)

    def test_not_configured(self):
        with TempEnv(rules=RULES) as env, closing(env.conn()) as conn:
            self.assertFalse(env.paths.env_file.exists())
            with self.assertRaises(simplefin.NotConfigured):
                simplefin.pull(conn, env.rules())
            with self.assertRaises(simplefin.NotConfigured):
                simplefin.list_accounts(env.rules())


# -------------------------------------------------------------------- claim
def token_for(url: str) -> str:
    return base64.b64encode(url.encode()).decode()


def _local_claims(u) -> bool:
    return u.scheme == "http" and u.hostname == "127.0.0.1"


class ClaimTests(unittest.TestCase):
    ACCESS = "https://USERclaim3:PASSclaim4@bridge.example.invalid/simplefin"

    def claim(self, token: str) -> str:
        with mock.patch.object(simplefin.sys, "stdin", io.StringIO(token + "\n")):
            return simplefin.claim_from_stdin()

    def test_happy_path_preserves_env(self):
        with TempEnv() as env, FakeBridge() as bridge, mock.patch.object(simplefin, "_CLAIM_HOST_OK", _local_claims):
            bridge.claim = (HTTPStatus.OK, (self.ACCESS + "\n").encode())
            envf = env.paths.env_file
            envf.write_text("# finance env\nVAULT=/tmp/example-vault\n"
                            "SIMPLEFIN_ACCESS_URL=https://USERold5:PASSold6@old.example.invalid/simplefin\nOTHER_KEY=1\n")
            envf.chmod(0o644)
            status = self.claim(token_for(f"http://127.0.0.1:{bridge.port}/simplefin/claim/TESTTOKEN"))
            self.assertEqual(status, "claimed")
            (req,) = bridge.requests
            self.assertEqual((req["method"], req["path"], req["body"]), ("POST", "/simplefin/claim/TESTTOKEN", b""))
            self.assertEqual(req["headers"].get("content-length"), "0")
            self.assertNotIn("authorization", req["headers"])
            self.assertEqual(envf.read_text().splitlines(), ["# finance env", "VAULT=/tmp/example-vault",
                                                             f"SIMPLEFIN_ACCESS_URL={self.ACCESS}", "OTHER_KEY=1"])
            self.assertEqual(mode(envf), "0o600")
            self.assertEqual(M.load_env()["SIMPLEFIN_ACCESS_URL"], self.ACCESS)
            self.assertEqual([p.name for p in envf.parent.iterdir()], ["env"])   # no temp files left

    def test_creates_env_file(self):
        with TempEnv() as env, FakeBridge() as bridge, mock.patch.object(simplefin, "_CLAIM_HOST_OK", _local_claims):
            env.conf.rmdir()
            bridge.claim = (HTTPStatus.OK, self.ACCESS.encode())
            self.assertEqual(self.claim(token_for(f"http://127.0.0.1:{bridge.port}/simplefin/claim/T2")), "claimed")
            self.assertEqual(env.paths.env_file.read_text(), f"SIMPLEFIN_ACCESS_URL={self.ACCESS}\n")
            self.assertEqual((mode(env.paths.env_file), mode(env.conf)), ("0o600", "0o700"))

    def test_rejects_foreign_claim_urls(self):
        with TempEnv() as env:
            env.paths.env_file.write_text("OTHER_KEY=1\n")
            for url in ("https://simplefin.org.example.invalid/simplefin/claim/x",
                        "https://example.invalid/simplefin/claim/x",
                        "http://bridge.simplefin.org/simplefin/claim/x",
                        "https://bridge.simplefin.org:8443/simplefin/claim/x",
                        "https://someone@bridge.simplefin.org/simplefin/claim/x",
                        "https://bridge.simplefin.org/simplefin/accounts",
                        "http://127.0.0.1:9/simplefin/claim/x"):        # the test fake needs the injected predicate
                with self.subTest(url=url):
                    self.assertEqual(self.claim(token_for(url)), "error: BadClaimURL")
            self.assertEqual(env.paths.env_file.read_text(), "OTHER_KEY=1\n")

    def test_default_claim_predicate(self):
        ok, split = simplefin._claim_host_ok, urllib.parse.urlsplit
        for good in ("https://bridge.simplefin.org/simplefin/claim/x", "https://simplefin.org/claim/x",
                     "https://beta-bridge.simplefin.org:443/simplefin/claim/x"):
            self.assertTrue(ok(split(good)), good)
        for bad in ("https://simplefin.org.evil.example/claim/x", "https://evilsimplefin.org/claim/x",
                    "http://simplefin.org/claim/x", "https://bridge.simplefin.org:8443/claim/x"):
            self.assertFalse(ok(split(bad)), bad)

    def test_http_error(self):
        with TempEnv() as env, FakeBridge() as bridge, mock.patch.object(simplefin, "_CLAIM_HOST_OK", _local_claims):
            bridge.claim = (403, b"already claimed")
            env.paths.env_file.write_text("OTHER_KEY=1\n")
            self.assertEqual(self.claim(token_for(f"http://127.0.0.1:{bridge.port}/simplefin/claim/T3")),
                             "error: BridgeHTTPError 403")
            self.assertEqual(env.paths.env_file.read_text(), "OTHER_KEY=1\n")

    def test_bad_access_url_responses(self):
        for body in (b"http://USERa1:PASSb2@bridge.example.invalid/simplefin",
                     b"https://bridge.example.invalid/simplefin",
                     b"https://USERa1@bridge.example.invalid/simplefin",
                     b"https://USERa1:PASSb2@bridge.example.invalid/simplefin\nEVIL=1",
                     b"<html>oops</html>",
                     "https://USERa1:PASSb2@bridge.example.invalid/café".encode()):
            with self.subTest(body=body[:12]), TempEnv() as env, FakeBridge() as bridge, \
                    mock.patch.object(simplefin, "_CLAIM_HOST_OK", _local_claims):
                bridge.claim = (HTTPStatus.OK, body)
                env.paths.env_file.write_text("OTHER_KEY=1\n")
                self.assertEqual(self.claim(token_for(f"http://127.0.0.1:{bridge.port}/simplefin/claim/T4")),
                                 "error: BadAccessURL")
                self.assertEqual(env.paths.env_file.read_text(), "OTHER_KEY=1\n")

    def test_bad_tokens(self):
        with TempEnv() as env:
            for tok in ("", "%%%%", base64.b64encode(b"\xff\xfe\xfd").decode(), base64.b64encode(b"not a url").decode()):
                with self.subTest(tok=tok):
                    self.assertEqual(self.claim(tok), "error: BadToken")
            self.assertFalse(env.paths.env_file.exists())


if __name__ == "__main__":
    unittest.main()
