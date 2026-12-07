"""render.update_daily_notes(): policy.day_metrics() figures as money_* keys in the frontmatter of
existing daily notes, written through the bundled frontmatter.py, and that helper on its own.
Temp vaults only (TempEnv): every note path is checked to lie inside the test's vault before it is
written, and the FINANCE_DAILY_LOCK pid file is a temp file."""
import ast
import contextlib
import datetime as dt
import io
import os
import stat
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from util import TempEnv
from test_policy import TODAY, seed_day_ledger
import finance
import frontmatter
import model as M
import policy
import render

PATTERN = "Journal/%Y/%B/%Y-%m-%d.md"
MONEY = [k for k, _ in render.DAILY_KEYS]
FRONT = """---
type: daily
tags: [daily]
cssclasses: [daily]
cover: cover-07.jpg
mood:
sleep: 7.4
focus_blocks: 3
words: 812
reading_min: 95
fitness: 41.2
fatigue: 55.7
rhr: 48
steps: 10234
synced: 2026-10-26
actual:
  - {start: "08:00", end: "09:15", tag: class/example101}
apps: {code: 2.5, browse: 1.25}
"""
BODY = """![[Attachments/cover-07.jpg|cover]]
<< [[2026-10-25|Yesterday]] | [[2026-10-27|Tomorrow]] >> · [[Home]]

# 🗓 Monday, October 26th, 2026

## 💰 Money
![[Finance/_Daily/2026-10-26]]
---
trailing rule and text
"""
NOTE = FRONT + "---\n" + BODY


def metrics(day=TODAY, **cents) -> dict:
    m = {"day": day, "net_worth_cents": None, "cash_cents": None, "card_cents": None, "invested_cents": None,
         "spent_cents": None, "spent_mtd_cents": None, "complete": True}
    m.update(cents)
    return m


FULL = metrics(net_worth_cents=1260891, cash_cents=796993, card_cents=52402, invested_cents=516300, spent_cents=1287,
               spent_mtd_cents=31166)
FULL_KEYS = {"money_net_worth": 12608.91, "money_cash": 7969.93, "money_card": 524.02, "money_invested": 5163.0,
             "money_spent": 12.87, "money_spent_mtd": 311.66}
FULL_LINES = "".join(f"{k}: {v!r}\n" for k, v in FULL_KEYS.items())


def money(fm: dict) -> dict:
    return {k: v for k, v in fm.items() if k.startswith("money_")}


def read(p: Path) -> dict:
    return frontmatter.read_frontmatter(p)[0]


class Base(unittest.TestCase):
    def setUp(self):
        self.env = TempEnv(today=TODAY).__enter__()
        self.addCleanup(self.env.__exit__, None, None, None)
        self.lock = self.env.root / "other-tool.lock"
        for p in (mock.patch.dict(os.environ, {"FINANCE_DAILY_PATTERN": PATTERN, "FINANCE_DAILY_LOCK": str(self.lock)}),
                  mock.patch.multiple(render, DAILY_LOCK_WAIT=1, DAILY_LOCK_POLL=0.02)):
            p.start()
            self.addCleanup(p.stop)

    def note(self, day, text) -> Path:
        p = render.daily_note_path(day)
        self.assertTrue(p.is_relative_to(self.env.vault / "Journal"), p)   # never a real note
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, bytes):
            p.write_bytes(text)
        else:
            p.write_text(text, encoding="utf-8", newline="")
        return p

    def update(self, ms, dry=False) -> tuple[dict, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            res = render.update_daily_notes(ms, dry=dry)
        return res, out.getvalue()

    def age(self, p: Path, seconds: float = 3600) -> float:
        t = time.time() - seconds
        os.utime(p, (t, t))
        return p.stat().st_mtime

    def hold(self, text: str, age: float = 0) -> None:
        self.lock.write_text(text)
        self.age(self.lock, age)


class WriteTests(Base):
    def test_keys_values_and_rounding(self):
        p = self.note(TODAY, NOTE)
        res, log = self.update([metrics(net_worth_cents=123456789, cash_cents=10, card_cents=-5, invested_cents=0,
                                        spent_cents=1, spent_mtd_cents=None)])
        self.assertEqual(res, {"updated": [TODAY], "unchanged": 0, "missing": []})
        self.assertEqual(log, "")
        fm = read(p)
        self.assertEqual(money(fm), {"money_net_worth": 1234567.89, "money_cash": 0.1, "money_card": -0.05,
                                     "money_invested": 0.0, "money_spent": 0.01})   # spent_mtd unknown: left out
        for k, v in money(fm).items():
            self.assertIs(type(v), float, k)
            self.assertEqual(v, round(v, 2), k)
        text = p.read_text(encoding="utf-8")
        for line in ("money_net_worth: 1234567.89\n", "money_cash: 0.1\n", "money_card: -0.05\n", "money_invested: 0.0\n",
                     "money_spent: 0.01\n"):
            self.assertIn(line, text)
        self.assertNotIn("money_spent_mtd", text)
        self.update([FULL])
        self.assertEqual(money(read(p)), FULL_KEYS)

    def test_other_keys_and_the_body_are_kept(self):
        p = self.note(TODAY, NOTE)
        before, body = frontmatter.read_frontmatter(p)
        self.assertEqual(body, BODY)
        self.assertEqual((before["mood"], before["sleep"], before["steps"], before["synced"]), (None, 7.4, 10234, "2026-10-26"))
        self.update([FULL])
        self.assertEqual(p.read_text(encoding="utf-8"), FRONT + FULL_LINES + "---\n" + BODY)   # byte for byte around the new lines
        after, body = frontmatter.read_frontmatter(p)
        self.assertEqual(body, BODY)
        self.assertEqual({k: v for k, v in after.items() if k not in MONEY}, before)   # other keys, None, dates, lists
        self.assertEqual(list(after), list(before) + MONEY)
        # a later run moves only what changed; an unknown (None) figure never removes the earlier value
        res, _ = self.update([dict(FULL, cash_cents=800000, spent_mtd_cents=None)])
        self.assertEqual(res["updated"], [TODAY])
        later, body = frontmatter.read_frontmatter(p)
        self.assertEqual(later, {**after, "money_cash": 8000.0})
        self.assertEqual(body, BODY)
        self.assertEqual(p.read_text(encoding="utf-8"),
                         FRONT + FULL_LINES.replace("money_cash: 7969.93\n", "money_cash: 8000.0\n") + "---\n" + BODY)

    def test_an_unchanged_note_is_not_rewritten(self):
        p = self.note(TODAY, NOTE)
        self.update([FULL])
        data, mtime = p.read_bytes(), self.age(p)
        res, _ = self.update([FULL])
        self.assertEqual(res, {"updated": [], "unchanged": 1, "missing": []})
        self.assertEqual((p.read_bytes(), p.stat().st_mtime), (data, mtime))
        # whole dollars someone typed as integers are equal, not a change
        q = self.note("2026-10-25", "---\ntype: daily\nmoney_cash: 7969\n---\nbody\n")
        mtime = self.age(q)
        res, _ = self.update([metrics("2026-10-25", cash_cents=796900)])
        self.assertEqual((res["unchanged"], q.stat().st_mtime), (1, mtime))

    def test_dry_run_writes_nothing_and_does_not_wait(self):
        p = self.note(TODAY, NOTE)
        data, mtime = p.read_bytes(), self.age(p)
        self.hold(str(os.getpid()))
        with mock.patch.object(render, "DAILY_LOCK_WAIT", 30):
            t0 = time.monotonic()
            res, _ = self.update([FULL, metrics("2026-10-25", cash_cents=1)], dry=True)
            self.assertLess(time.monotonic() - t0, 5)
        self.assertEqual(res, {"updated": [TODAY], "unchanged": 0, "missing": ["2026-10-25"]})
        self.assertEqual((p.read_bytes(), p.stat().st_mtime), (data, mtime))
        self.assertFalse(render.daily_note_path("2026-10-25").exists())

    def test_missing_notes_are_never_created(self):
        res, _ = self.update([metrics("2026-10-24", cash_cents=1), FULL])
        self.assertEqual(res, {"updated": [], "unchanged": 0, "missing": ["2026-10-24", TODAY]})
        self.assertFalse((self.env.vault / "Journal").exists())
        p = self.note(TODAY, NOTE)
        res, _ = self.update([metrics("2026-10-24", cash_cents=1), FULL, metrics("2026-11-02", cash_cents=1)])
        self.assertEqual(res, {"updated": [TODAY], "unchanged": 0, "missing": ["2026-10-24", "2026-11-02"]})
        self.assertEqual(sorted((self.env.vault / "Journal").rglob("*")), [p.parent.parent, p.parent, p])

    def test_a_note_without_frontmatter_gets_one(self):
        body = "# A note without properties\n\nSome text and a [[link]]\n---\nafter a rule\n"
        p = self.note(TODAY, body)
        res, _ = self.update([FULL])
        self.assertEqual(res["updated"], [TODAY])
        self.assertEqual(frontmatter.read_frontmatter(p), (FULL_KEYS, body))
        self.assertEqual(p.read_text(encoding="utf-8"), "---\n" + FULL_LINES + "---\n" + body)
        # an empty block is filled in place
        q = self.note("2026-10-25", "---\n---\nbody\n")
        self.update([metrics("2026-10-25", cash_cents=150)])
        self.assertEqual(q.read_text(encoding="utf-8"), "---\nmoney_cash: 1.5\n---\nbody\n")

    def test_line_endings_comments_and_mode_survive(self):
        p = self.note(TODAY, "---\r\ntype: daily\r\nmoney_cash: 1.0   # typed by hand\r\n\"money_card\": 2\r\n---\r\nbody\r\n")
        os.chmod(p, 0o600)
        res, _ = self.update([metrics(cash_cents=250, card_cents=300, spent_cents=0)])
        self.assertEqual(res["updated"], [TODAY])
        self.assertEqual(p.read_bytes(), b"---\r\ntype: daily\r\nmoney_cash: 2.5   # typed by hand\r\n\"money_card\": 3.0\r\n"
                                         b"money_spent: 0.0\r\n---\r\nbody\r\n")
        self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
        self.assertEqual([x.name for x in p.parent.iterdir()], [p.name])   # no temp file left behind

    def test_bad_notes_are_logged_and_skipped(self):
        bad = {"2026-10-19": "---\nmood: [unclosed\n---\nbody\n",                 # a flow list that never closes
               "2026-10-20": "---\nmood: 3\nno closing fence\n",                    # no closing fence
               "2026-10-21": "---\n- a list\n- not a mapping\n---\nbody\n",         # not a mapping
               "2026-10-22": "\ufeff---\nmood: 3\n---\nbody\n",                     # BOM before the fence
               "2026-10-23": "---\nmoney_cash:\n  - 1\n---\nbody\n",                # the key holds a list
               "2026-10-24": "",                                                    # Templater has not filled it yet
               "2026-10-25": "<%*\nconst day = 1;\n-%>\n---\ntype: daily\n---\n"}   # the raw template
        paths = {d: self.note(d, t) for d, t in bad.items()}
        paths["2026-10-18"] = self.note("2026-10-18", b"---\nmood: \xff\xfe\n---\nbody\n")   # not UTF-8
        paths["2026-10-17"] = self.note("2026-10-17", NOTE)
        os.chmod(paths["2026-10-17"], 0)                                               # unreadable
        self.addCleanup(os.chmod, paths["2026-10-17"], 0o644)
        before = {d: p.read_bytes() if os.access(p, os.R_OK) else None for d, p in paths.items()}
        good = self.note(TODAY, NOTE)
        res, log = self.update([metrics(d, cash_cents=100) for d in sorted(paths)] + [FULL])
        self.assertEqual(res, {"updated": [TODAY], "unchanged": 0, "missing": []})
        self.assertEqual(money(read(good)), FULL_KEYS)
        for d, p in paths.items():
            if before[d] is not None:
                self.assertEqual(p.read_bytes(), before[d], d)
        self.assertEqual(log.count("does not parse"), 5)
        self.assertEqual(log.count("not filled from the template yet"), 2)
        self.assertIn("UnicodeDecodeError", log)
        self.assertIn("PermissionError", log)
        os.chmod(paths["2026-10-17"], 0o644)
        self.assertNotIn("money_cash", paths["2026-10-17"].read_text(encoding="utf-8"))
        self.assertNotRegex(log, r"\d\.\d\d")                                          # no amounts in the journal

    def test_entries_without_a_day_are_skipped(self):
        p = self.note(TODAY, NOTE)
        res, log = self.update([{"cash_cents": 1}, {"day": "nope", "cash_cents": 1}, "x", None, FULL])
        self.assertEqual(res, {"updated": [TODAY], "unchanged": 0, "missing": []})
        self.assertEqual(log.count("without a valid day"), 2)
        self.assertEqual(render.update_daily_notes(None), {"updated": [], "unchanged": 0, "missing": []})
        self.assertEqual(money(read(p)), FULL_KEYS)


class OptInTests(Base):
    def test_nothing_happens_without_a_pattern(self):
        p = self.note(TODAY, NOTE)
        data, mtime = p.read_bytes(), self.age(p)
        for unset in ({"FINANCE_DAILY_PATTERN": ""}, {"FINANCE_DAILY_PATTERN": "  "}):
            with self.subTest(unset=unset), mock.patch.dict(os.environ, unset):
                self.assertIsNone(render.daily_pattern())
                self.assertIsNone(render.daily_note_path(TODAY))
                self.assertEqual(self.update([FULL]), ({"updated": [], "unchanged": 0, "missing": []}, ""))
        with mock.patch.dict(os.environ):
            del os.environ["FINANCE_DAILY_PATTERN"]
            self.assertEqual(self.update([FULL]), ({"updated": [], "unchanged": 0, "missing": []}, ""))
        self.assertEqual((p.read_bytes(), p.stat().st_mtime), (data, mtime))

    def test_render_step_only_touches_daily_notes_when_asked(self):
        conn = self.env.conn()
        self.addCleanup(conn.close)
        seed_day_ledger(conn)
        rules, budget = self.env.rules(), self.env.budget()
        p = self.note(TODAY, NOTE)
        with mock.patch.dict(os.environ, {"FINANCE_DAILY_PATTERN": ""}), contextlib.redirect_stdout(io.StringIO()):
            out = finance.render_step(conn, rules, budget, M.to_date(TODAY), dry=False)
        self.assertNotIn("daily_notes", out["render"])
        self.assertEqual(p.read_text(encoding="utf-8"), NOTE)
        with contextlib.redirect_stdout(io.StringIO()):
            out = finance.render_step(conn, rules, budget, M.to_date(TODAY), dry=False)
        self.assertEqual(out["render"]["daily_notes"]["updated"], [TODAY])
        self.assertEqual(len(out["render"]["daily_notes"]["missing"]), 6)
        self.assertIn("money_net_worth", read(p))

    def test_a_pattern_that_leaves_the_vault_is_refused(self):
        outside = self.env.root / "outside" / f"{TODAY}.md"
        outside.parent.mkdir()
        outside.write_text(NOTE, encoding="utf-8")
        for pattern in ("../outside/%Y-%m-%d.md", str(self.env.root / "outside" / "%Y-%m-%d.md"), "Journal/../../outside/%Y-%m-%d.md"):
            with self.subTest(pattern=pattern), mock.patch.dict(os.environ, {"FINANCE_DAILY_PATTERN": pattern}):
                with self.assertRaises(ValueError):
                    render.daily_note_path(TODAY)
                res, log = self.update([FULL])
                self.assertEqual(res, {"updated": [], "unchanged": 0, "missing": []})
                self.assertIn("inside the vault", log)
        self.assertEqual(outside.read_text(encoding="utf-8"), NOTE)


class PathTests(Base):
    def test_pattern_is_strftime_under_the_vault(self):
        self.assertEqual(render.daily_note_path("2026-10-26"),
                         self.env.vault / "Journal" / "2026" / "October" / "2026-10-26.md")
        for d in (dt.date(2026, 1, 1), dt.date(2026, 9, 30), dt.date(2026, 12, 31), dt.date(2028, 2, 29)):
            self.assertEqual(render.daily_note_path(d), render.daily_note_path(d.isoformat()), d)
            self.assertEqual(render.daily_note_path(d), self.env.vault / "Journal" / f"{d:%Y}" / f"{d:%B}" / f"{d:%Y-%m-%d}.md")
        with mock.patch.dict(os.environ, {"FINANCE_DAILY_PATTERN": "Daily/%Y-%m-%d.md"}):
            self.assertEqual(render.daily_note_path(TODAY), self.env.vault / "Daily" / f"{TODAY}.md")

    def test_resolved_on_every_call(self):
        with TempEnv() as other, mock.patch.dict(os.environ, {"FINANCE_DAILY_PATTERN": PATTERN}):
            self.assertTrue(render.daily_note_path(TODAY).is_relative_to(other.vault))   # VAULT changed: the path follows
        self.assertTrue(render.daily_note_path(TODAY).is_relative_to(self.env.vault))


class LockTests(Base):
    def test_waits_for_a_live_holder_then_skips(self):
        p = self.note(TODAY, NOTE)
        data = p.read_bytes()
        for text in (str(os.getpid()), ""):   # a live pid; a pid file its owner has not written into yet
            with self.subTest(text=text), mock.patch.multiple(render, DAILY_LOCK_WAIT=0.3, DAILY_LOCK_POLL=0.05):
                self.hold(text)
                t0 = time.monotonic()
                res, log = self.update([FULL])
                waited = time.monotonic() - t0
                self.assertEqual(res, {"updated": [], "unchanged": 0, "missing": []})
                self.assertGreaterEqual(waited, 0.3)
                self.assertLess(waited, 5)
                self.assertIn("FINANCE_DAILY_LOCK was held", log)
                self.assertEqual(p.read_bytes(), data)

    def test_writes_once_the_holder_finishes(self):
        p = self.note(TODAY, NOTE)
        self.hold(str(os.getpid()))
        timer = threading.Timer(0.3, lambda: self.lock.unlink(missing_ok=True))
        self.addCleanup(timer.cancel)
        with mock.patch.multiple(render, DAILY_LOCK_WAIT=10, DAILY_LOCK_POLL=0.05):
            t0 = time.monotonic()
            timer.start()
            res, _ = self.update([FULL])
            waited = time.monotonic() - t0
        self.assertEqual(res["updated"], [TODAY])
        self.assertGreaterEqual(waited, 0.25)
        self.assertLess(waited, 5)
        self.assertEqual(money(read(p)), FULL_KEYS)

    def test_stale_dead_or_garbage_lock_is_ignored(self):
        p = self.note(TODAY, NOTE)
        proc = subprocess.Popen(["true"])
        proc.wait()
        cases = ((str(os.getpid()), render.DAILY_LOCK_STALE + 5), (str(proc.pid), 0), ("not a pid", 0), ("0", 0),
                 ("-1", 0))
        for i, (text, age) in enumerate(cases):
            with self.subTest(text=text, age=age), mock.patch.object(render, "DAILY_LOCK_WAIT", 30):
                self.hold(text, age)
                t0 = time.monotonic()
                res, _ = self.update([dict(FULL, cash_cents=100 + i)])
                self.assertLess(time.monotonic() - t0, 5)
                self.assertEqual(res["updated"], [TODAY])
                self.assertEqual(read(p)["money_cash"], (100 + i) / 100)
        self.assertEqual(self.lock.read_text(), "-1")   # waited on, never taken or removed

    def test_no_lock_configured_means_no_wait(self):
        p = self.note(TODAY, NOTE)
        self.hold(str(os.getpid()))
        with mock.patch.dict(os.environ, {"FINANCE_DAILY_LOCK": ""}), mock.patch.object(render, "DAILY_LOCK_WAIT", 30):
            self.assertIsNone(render.daily_lock())
            t0 = time.monotonic()
            res, log = self.update([FULL])
            self.assertLess(time.monotonic() - t0, 5)
        self.assertEqual((res["updated"], log), ([TODAY], ""))
        self.assertEqual(money(read(p)), FULL_KEYS)


class HelperTests(unittest.TestCase):
    """frontmatter.py on its own (pure text in, text out)."""

    def test_bundled_next_to_render_and_stdlib_only(self):
        src = Path(frontmatter.__file__)
        self.assertEqual(src.parent, Path(render.__file__).parent)
        names = set()
        for node in ast.walk(ast.parse(src.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add((node.module or "").split(".")[0])
        self.assertLessEqual(names, set(sys.stdlib_module_names), names)

    def test_merge_changes_only_its_lines(self):
        text = "---\na: 1\nlist:\n- x\n- y\nb: two  # note\n'c d': {k: [1, 2]}\n---\nbody\n"
        self.assertEqual(frontmatter.merge(text, {}), (text, {}))
        self.assertEqual(frontmatter.merge(text, {"a": 1.0, "z": None}), (text, {}))
        new, changed = frontmatter.merge(text, {"a": 2, "b": 3.5, "e": 0.25})
        self.assertEqual(new, "---\na: 2\nlist:\n- x\n- y\nb: 3.5  # note\n'c d': {k: [1, 2]}\ne: 0.25\n---\nbody\n")
        self.assertEqual(changed, {"a": (1, 2), "b": ("two", 3.5), "e": (None, 0.25)})
        self.assertEqual(frontmatter.merge("no front matter\n", {"a": 1}), ("---\na: 1\n---\nno front matter\n", {"a": (None, 1)}))
        self.assertEqual(frontmatter.merge("", {"a": 1})[0], "---\na: 1\n---\n")
        self.assertEqual(frontmatter.merge("----\nfour dashes are a rule\n", {"a": 1})[0], "---\na: 1\n---\n----\nfour dashes are a rule\n")
        self.assertEqual(frontmatter.merge("---\na: true\n---\n", {"a": 1})[1], {"a": (True, 1)})   # a boolean is not the number 1

    def test_blocks_it_cannot_edit_raise(self):
        for bad in ("---\na: 1\n", "---\njust text\n---\n", "---\n  indented: 1\n---\n", "---\na: 1\na: 2\n---\n",
                    "---\na: {x: 1\n---\n", "---\na: [1, 2]]\n---\n", "---\na: |\n  text\n---\n", "\ufeff---\na: 1\n---\n"):
            with self.subTest(bad=bad), self.assertRaises(frontmatter.FrontmatterError) as cm:
                frontmatter.merge(bad, {"a": 1.5})
            self.assertNotRegex(str(cm.exception), r"\d")   # fixed messages: nothing of the note
        for value in ("text", True, [1], float("nan"), float("inf")):
            with self.subTest(value=value), self.assertRaises(TypeError):
                frontmatter.merge("---\na: 1\n---\n", {"a": value})

    def test_upsert_never_creates_and_keeps_a_symlink(self):
        with TempEnv() as env:
            with self.assertRaises(FileNotFoundError):
                frontmatter.upsert_frontmatter(env.vault / "nope.md", {"a": 1})
            self.assertFalse((env.vault / "nope.md").exists())
            real, link = env.vault / "real.md", env.vault / "link.md"
            real.write_text("---\na: 1\n---\nbody\n", encoding="utf-8")
            link.symlink_to(real)
            self.assertEqual(frontmatter.upsert_frontmatter(link, {"a": 2}, dry_run=True), {"a": (1, 2)})
            self.assertEqual(real.read_text(encoding="utf-8"), "---\na: 1\n---\nbody\n")
            self.assertEqual(frontmatter.upsert_frontmatter(link, {"a": 2}), {"a": (1, 2)})
            self.assertTrue(link.is_symlink())
            self.assertEqual(real.read_text(encoding="utf-8"), "---\na: 2\n---\nbody\n")
            self.assertEqual(frontmatter.upsert_frontmatter(link, {"a": 2}), {})


class EndToEndTests(Base):
    def test_seven_days_of_day_metrics(self):
        conn = self.env.conn()
        self.addCleanup(conn.close)
        seed_day_ledger(conn)
        rules, budget = self.env.rules(), self.env.budget()
        days = [M.to_date(TODAY) - i * policy.DAY for i in range(6, -1, -1)]     # what render_step passes
        notes = {d.isoformat(): self.note(d, NOTE) for d in days if d.isoformat() != "2026-10-23"}
        ms = [policy.day_metrics(conn, rules, budget, d) for d in days]
        res, _ = self.update(ms)
        self.assertEqual(res, {"updated": sorted(notes), "unchanged": 0, "missing": ["2026-10-23"]})
        for m in ms:
            if m["day"] in notes:
                want = {k: m[f] / 100 for k, f in render.DAILY_KEYS if m[f] is not None}
                self.assertEqual(money(read(notes[m["day"]])), want, m["day"])
        self.assertEqual(money(read(notes["2026-10-20"])), {
            "money_net_worth": 12672.2, "money_cash": 7982.8, "money_card": 473.6, "money_invested": 5163.0,
            "money_spent": 15.0, "money_spent_mtd": 248.37})
        self.assertEqual(self.update(ms)[0], {"updated": [], "unchanged": 6, "missing": ["2026-10-23"]})
        # a day whose card and Roth have no anchor yet gets only the figures that are known
        early = self.note("2026-10-15", NOTE)
        self.update([policy.day_metrics(conn, rules, budget, dt.date(2026, 10, 15))])
        self.assertEqual(money(read(early)), {"money_cash": 7997.8, "money_spent": 0.0, "money_spent_mtd": 233.37})


if __name__ == "__main__":
    unittest.main()
