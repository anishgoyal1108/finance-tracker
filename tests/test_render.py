"""render.py: md_safe, deterministic atomic notes + JSON, the ownership rule, and notify()."""
import contextlib
import io
import json
import os
import re
import shlex
import stat
import unittest
from unittest import mock

from util import TempEnv, sample_model, sample_month
import render

INJECTION = sample_model()["yesterday"]["rows"][1]["desc"]
OUTPUTS = ["_Daily/2026-10-26.md", "Monthly/2026-10.md", "💰 Finance.md", "_data/finance.json"]
_SAVED = {}


def setUpModule():
    # whatever a test forgets, nothing in this module can reach a real notify-send
    _SAVED.update(cmd=render.NOTIFY_CMD, check=render.SESSION_CHECK)
    render.NOTIFY_CMD, render.SESSION_CHECK = ["false"], ["false"]


def tearDownModule():
    render.NOTIFY_CMD, render.SESSION_CHECK = _SAVED["cmd"], _SAVED["check"]


def mode(p) -> int:
    return stat.S_IMODE(os.stat(p).st_mode)


@contextlib.contextmanager
def umask(m):
    old = os.umask(m)
    try:
        yield
    finally:
        os.umask(old)


def quiet(fn, *a, **kw):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*a, **kw)


def injected_model() -> dict:
    m = sample_model()
    m["yesterday"]["rows"][1]["merchant"] = None          # falls back to the (untrusted) description
    m["accounts"][0]["label"] = "Evil | label [[x]]"
    m["yesterday"]["rows"][0]["label"] = "Evil | label [[x]]"
    m["alerts"][0]["title"] = INJECTION
    m["alerts"][1]["detail"] = INJECTION
    m["next_dollar"][0]["detail"] = INJECTION
    m["month"]["by_category"][0]["category"] = "Subs | `$= 1` "
    m["policy_note"] = "<%* tR += app.vault.getName() %>"
    return m


class MdSafeTests(unittest.TestCase):
    def test_injection_sample(self):
        s = render.md_safe(INJECTION, 200)
        for raw in ("`", "<%", "%>", "[[", "]]", "$=", "|", "#tag", "%%", "\\", "$x$"):
            self.assertNotIn(raw, s, raw)
        self.assertTrue(s.startswith("Zelle memo "))

    def test_whitespace_limit_none(self):
        self.assertEqual(render.md_safe("a\n\tb   c\r\n"), "a b c")
        s = render.md_safe("x" * 100, 10)
        self.assertEqual((len(s), s[-1]), (10, "…"))
        self.assertEqual(render.md_safe(None), "")
        self.assertEqual(render.md_safe("Taco Place 10/24"), "Taco Place 10/24")

    def test_single_pass_entities(self):
        self.assertEqual(render.md_safe("#"), "&#35;")
        self.assertEqual(render.md_safe("a|b"), "a&#124;b")
        self.assertNotIn("::", render.md_safe("field:: value"))

    def test_notes_neutralize_untrusted_text(self):
        m = injected_model()
        daily = render.daily_text(m)
        month = sample_month()
        month["by_category"][0]["category"] = INJECTION
        month["notes"] = [INJECTION]
        month["recurring_changes"][0]["merchant"] = INJECTION
        monthly = render.monthly_text(month)
        for text in (daily, monthly):
            for raw in ("`", "<%", "$=", "[[Secret", "[[x", "#tag", "%%", "$x$"):
                self.assertNotIn(raw, text, raw)
        rows = [ln for ln in daily.split("### Yesterday")[1].split("###")[0].splitlines() if ln.startswith("|")]
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(r.count("|") == 5 for r in rows), rows)  # no injected column breaks
        self.assertIn("Zelle memo", daily)


class RenderAllTests(unittest.TestCase):
    def test_writes_four_outputs_644_in_755(self):
        with TempEnv() as env, umask(0o077):
            res = render.render_all(sample_model(), [sample_month()])
            self.assertEqual((sorted(res["written"]), res["unchanged"], res["skipped"]), (sorted(OUTPUTS), 0, []))
            out = env.paths.out
            for rel in OUTPUTS:
                self.assertEqual(mode(out / rel), 0o644, rel)
            for d in (out, out / "_Daily", out / "Monthly", out / "_data"):
                self.assertEqual(mode(d), 0o755, d)
            self.assertEqual([p.name for p in out.rglob(".finance-*")], [])

    def test_second_render_writes_nothing(self):
        with TempEnv() as env:
            render.render_all(sample_model(), [sample_month()])
            before = {rel: os.stat(env.paths.out / rel).st_mtime_ns for rel in OUTPUTS}
            res = render.render_all(sample_model(), [sample_month()])
            self.assertEqual((res["written"], res["unchanged"], res["skipped"]), ([], 4, []))
            self.assertEqual(before, {rel: os.stat(env.paths.out / rel).st_mtime_ns for rel in OUTPUTS})

    def test_foreign_files_are_skipped(self):
        with TempEnv() as env:
            out = env.paths.out
            (out / "_data").mkdir(parents=True)
            (out / "💰 Finance.md").write_text("# my own notes\n", encoding="utf-8")
            (out / "_data" / "finance.json").write_text('{"mine": true}\n', encoding="utf-8")
            res = render.render_all(sample_model(), [])
            self.assertEqual(sorted(res["skipped"]), ["_data/finance.json", "💰 Finance.md"])
            self.assertEqual((out / "💰 Finance.md").read_text(encoding="utf-8"), "# my own notes\n")
            (out / "💰 Finance.md").write_text("---\ngenerator: someone-else\n---\nx\n", encoding="utf-8")
            self.assertIn("💰 Finance.md", render.render_all(sample_model(), [])["skipped"])

    def test_empty_and_generated_files_are_replaced(self):
        with TempEnv() as env:
            out = env.paths.out
            (out / "_Daily").mkdir(parents=True)
            (out / "_Daily" / "2026-10-26.md").write_text("", encoding="utf-8")
            (out / "💰 Finance.md").write_text("  \n\n", encoding="utf-8")
            (out / "Monthly").mkdir()
            (out / "Monthly" / "2026-10.md").write_text("---\r\ntype: x\r\ngenerator: finance\r\n---\r\nold\r\n", encoding="utf-8")
            res = render.render_all(sample_model(), [sample_month()])
            self.assertEqual((sorted(res["written"]), res["skipped"]), (sorted(OUTPUTS), []))
            self.assertTrue((out / "_Daily" / "2026-10-26.md").read_text(encoding="utf-8").startswith("---\ntype: finance-daily\n"))
            self.assertEqual(mode(out / "_Daily" / "2026-10-26.md"), 0o644)

    def test_dry_run_writes_nothing(self):
        with TempEnv() as env:
            res = render.render_all(sample_model(), [sample_month()], dry=True)
            self.assertEqual(sorted(res["written"]), sorted(OUTPUTS))
            # Finance/ itself may exist (the shared _store lives in it); nothing rendered may
            self.assertEqual([d for d in ("_Daily", "Monthly", "_data", "💰 Finance.md") if (env.paths.out / d).exists()], [])
            render.render_all(sample_model(), [sample_month()])
            m = sample_model()
            m["networth"]["yours_cents"] += 137
            snap = {rel: (env.paths.out / rel).read_bytes() for rel in OUTPUTS}
            res = render.render_all(m, [sample_month()], dry=True)
            self.assertEqual((sorted(res["written"]), res["unchanged"]), (["_Daily/2026-10-26.md", "_data/finance.json"], 2))
            self.assertEqual(snap, {rel: (env.paths.out / rel).read_bytes() for rel in OUTPUTS})

    def test_past_day_leaves_the_dashboard_alone(self):
        with TempEnv() as env:
            render.render_all(sample_model(), [sample_month()])
            snap = {rel: (env.paths.out / rel).read_bytes() for rel in ("💰 Finance.md", "_data/finance.json")}
            m = sample_model()
            m["networth"]["yours_cents"] += 137
            res = render.render_all(m, [sample_month()], dashboard=False)
            self.assertEqual((res["written"], res["unchanged"]), (["_Daily/2026-10-26.md"], 1))
            self.assertEqual(snap, {rel: (env.paths.out / rel).read_bytes() for rel in snap})

    def test_json_holds_aggregates_only(self):
        with TempEnv() as env:
            m = sample_model()
            render.render_all(m, [sample_month()])
            text = (env.paths.out / "_data" / "finance.json").read_text(encoding="utf-8")
            for row in m["yesterday"]["rows"]:
                self.assertNotIn(row["desc"], text)
            self.assertNotIn("Zelle memo", text)
            self.assertNotIn("Index fund", text)  # holding descriptions stay out too
            data = json.loads(text)
            self.assertNotIn("yesterday", data)
            self.assertEqual(data["generator"], "finance")
            self.assertEqual(data["kpi"]["cash_cents"], 128415 + 386021)
            self.assertEqual(data["months"], [{"month": "2026-10", "spent_cents": 98765, "income_cents": 291117, "budget_cents": 131400}])
            self.assertEqual(data["networth"]["series"][-1], ["2026-10-26", 453148])
            self.assertEqual(text, json.dumps(render.json_payload(m, [sample_month()]), indent=1, sort_keys=True, ensure_ascii=False) + "\n")

    def test_deterministic_and_timestamp_free(self):
        a, b = render.daily_text(sample_model()), render.daily_text(sample_model())
        self.assertEqual(a, b)
        self.assertEqual(render.monthly_text(sample_month()), render.monthly_text(sample_month()))
        for text in (a, render.monthly_text(sample_month()), render.dashboard_text()):
            self.assertIsNone(re.search(r"\b\d{1,2}:\d{2}\b", text))
            self.assertIn("\ngenerator: finance\n", text)

    def test_note_shapes(self):
        daily = render.daily_text(sample_model())
        self.assertTrue(daily.startswith("---\ntype: finance-daily\ndate: 2026-10-26\ngenerator: finance\ntags: [finance]\n"))
        self.assertNotIn("\n## ", daily)  # embedded under `## 💰 Money`: headings start at ###
        for h in ("### Yesterday", "### Month to date", "### Investments", "### Next dollar"):
            self.assertIn(h, daily)
        self.assertIn("> [!warning] Checking below the &#36;1,350 floor", daily)
        self.assertIn('<progress value="88" max="100"', daily)
        with TempEnv():
            dash = render.dashboard_text()
        self.assertIn("cssclasses: [wide-page, home]", dash)
        self.assertEqual(dash.count("```dataviewjs\n"), 1)   # the finance view and nothing else
        self.assertIn('```dataviewjs\nawait dv.view("Finance/_view/finance", { dataPath: "Finance/_data/finance.json" });\n```', dash)
        self.assertIn("refreshed by `finance render`;", dash)
        monthly = render.monthly_text(sample_month())
        for h in ("## Categories", "## Income vs spend", "## Surplus vs target", "## Recurring changes", "## Capacity",
                  "## Business vs personal", "## Amortized", "## Notes"):
            self.assertIn(h, monthly)

    def test_links_and_the_view_follow_the_output_folder(self):
        with TempEnv() as env:
            self.assertIn("[[Finance/💰 Finance|💰 Dashboard]]", render.daily_text(sample_model()))
            self.assertIn("[[Finance/💰 Finance|💰 Dashboard]]", render.monthly_text(sample_month()))
            with mock.patch.dict(os.environ, {"FINANCE_OUTPUT": str(env.vault / "Money" / "Tracker")}):
                self.assertIn("· [[Money/Tracker/💰 Finance|💰 Dashboard]]\n", render.daily_text(sample_model()))
                self.assertIn("· [[Money/Tracker/💰 Finance|💰 Dashboard]]\n", render.monthly_text(sample_month()))
                self.assertNotIn("[[Finance/", render.daily_text(sample_model()) + render.monthly_text(sample_month()))
                dash = render.dashboard_text()
                self.assertIn('await dv.view("Money/Tracker/_view/finance", { dataPath: "Money/Tracker/_data/finance.json" });', dash)
                with mock.patch.dict(os.environ, {"FINANCE_VIEW": "Scripts/views/finance.js"}):
                    self.assertEqual(render.view_path(), "Scripts/views/finance")
                    self.assertIn('await dv.view("Scripts/views/finance", { dataPath: "Money/Tracker/_data/finance.json" });',
                                  render.dashboard_text())
                res = quiet(render.render_all, sample_model(), [sample_month()])
                self.assertEqual(sorted(res["written"]), sorted(OUTPUTS))
                self.assertTrue((env.vault / "Money" / "Tracker" / "💰 Finance.md").is_file())
                self.assertEqual([p.name for p in (env.vault / "Finance").iterdir()], ["_store"])   # nothing rendered there
            # a folder name a wikilink cannot carry, or a folder outside the vault: link by note name
            with mock.patch.dict(os.environ, {"FINANCE_OUTPUT": str(env.vault / "Money [2026]")}):
                self.assertIn("· [[💰 Finance|💰 Dashboard]]\n", render.daily_text(sample_model()))
            with mock.patch.dict(os.environ, {"FINANCE_OUTPUT": str(env.root / "elsewhere")}):
                self.assertIn("· [[elsewhere/💰 Finance|💰 Dashboard]]\n", render.daily_text(sample_model()))

    def test_bad_month_key_is_not_a_path(self):
        with TempEnv() as env:
            res = quiet(render.render_all, sample_model(), [{"month": "../../escape"}])
            self.assertEqual(sorted(res["written"]), sorted(o for o in OUTPUTS if not o.startswith("Monthly")))
            self.assertFalse((env.vault / "escape.md").exists())


class NotifyTests(unittest.TestCase):
    def setUp(self):
        self.env = TempEnv()
        self.env.__enter__()
        self.addCleanup(self.env.__exit__, None, None, None)
        # TempEnv sets FINANCE_NO_NOTIFY=1; these tests send to the fake script, so lift it for the
        # duration of each test (patch.dict restores the environment before TempEnv's own exit)
        env_patch = mock.patch.dict(os.environ)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        os.environ.pop("FINANCE_NO_NOTIFY", None)
        self.conn = self.env.conn()
        self.addCleanup(self.conn.close)
        self.log = self.env.root / "argv.log"
        fake = self.env.root / "fake-notify"
        fake.write_text(f"#!/bin/sh\nfor a in \"$@\"; do printf '%s\\n' \"$a\"; done >> {shlex.quote(str(self.log))}\n"
                        f"printf '%s\\n' '--END--' >> {shlex.quote(str(self.log))}\n", encoding="utf-8")
        os.chmod(fake, 0o755)
        render.NOTIFY_CMD, render.SESSION_CHECK = [str(fake)], ["true"]
        self.addCleanup(setattr, render, "NOTIFY_CMD", ["false"])
        self.addCleanup(setattr, render, "SESSION_CHECK", ["false"])

    def calls(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        return [c.strip("\n").split("\n") for c in self.log.read_text(encoding="utf-8").split("--END--\n") if c.strip()]

    def notify(self, alerts, day, **kw):
        return quiet(render.notify, self.conn, alerts, day, **kw)

    def last_notified(self, key):
        r = self.conn.execute("SELECT last_notified FROM alert_log WHERE key=?", (key,)).fetchone()
        return r[0] if r else "missing"

    def test_sends_once_then_waits_a_week(self):
        alerts = sample_model()["alerts"]
        self.assertEqual(self.notify(alerts, "2026-10-26"), 1)
        self.assertEqual(self.calls(), [["-a", "Finance", "-i", "dialog-warning", "--", "Checking below the floor",
                                         "See today's 💰 Money note"]])
        self.assertEqual((self.last_notified("checking-floor"), self.last_notified("autopay")), ("2026-10-26", None))
        self.assertEqual(self.notify(alerts, "2026-10-27"), 0)
        self.assertEqual(self.notify(alerts, "2026-11-01"), 0)
        self.assertEqual(self.notify(alerts, "2026-11-02"), 1)
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(self.conn.execute("SELECT last_seen FROM alert_log WHERE key='autopay'").fetchone()[0], "2026-11-02")

    def test_no_notify_env_sends_nothing(self):
        os.environ["FINANCE_NO_NOTIFY"] = "1"  # restored by the patch.dict cleanup
        self.assertEqual(self.notify(sample_model()["alerts"], "2026-10-26"), 0)
        self.assertEqual(self.calls(), [])
        self.assertIsNone(self.last_notified("checking-floor"))  # still touched, not marked notified

    def test_no_graphical_session_sends_nothing(self):
        render.SESSION_CHECK = ["false"]
        self.assertEqual(self.notify(sample_model()["alerts"], "2026-10-26"), 0)
        self.assertEqual(self.calls(), [])
        self.assertIsNone(self.last_notified("checking-floor"))  # touched, not marked notified

    def test_argv_never_carries_amounts(self):
        alerts = [{"key": f"k{i}", "severity": sev, "title": t, "detail": "short $65.85", "notify": True}
                  for i, (sev, t) in enumerate([("crit", "Card $1,234.56 over limit"), ("warn", "Pay -$5 to …4444 by 2026-11-13"),
                                                ("info", "Rent 1,350.00 due"), ("warn", "**Bold** `code` [[link]] <b>x</b>")])]
        self.assertEqual(self.notify(alerts, "2026-10-26"), 4)
        argv = [a for call in self.calls() for a in call]
        for a in argv:
            self.assertNotIn("$", a)
            self.assertIsNone(re.search(r"\d{4,}|\d,\d{3}|\d\.\d\d", a), a)
            self.assertIsNone(re.search(r"[`*\[\]<>]", a), a)
        self.assertNotIn("short", " ".join(argv))  # details never leave the note
        self.assertEqual([c[3] for c in self.calls()], ["dialog-warning", "dialog-warning", "dialog-information", "dialog-warning"])

    def test_failed_send_is_retried_next_run(self):
        render.NOTIFY_CMD = ["false"]
        self.assertEqual(self.notify(sample_model()["alerts"], "2026-10-26"), 0)
        self.assertIsNone(self.last_notified("checking-floor"))

    def test_dry_run_sends_and_writes_nothing(self):
        self.assertEqual(self.notify(sample_model()["alerts"], "2026-10-26", dry=True), 0)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM alert_log").fetchone()[0], 0)

    def test_never_raises(self):
        self.assertEqual(quiet(render.notify, None, sample_model()["alerts"], "2026-10-26"), 0)
        self.assertEqual(self.notify(sample_model()["alerts"], "not-a-date"), 0)
        self.assertEqual(self.notify([{"key": "x", "notify": True, "title": None}, "junk", None], "2026-10-26"), 1)
        self.assertEqual(self.calls()[-1][5], "Finance alert")


if __name__ == "__main__":
    unittest.main()
