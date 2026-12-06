"""Tests for Site Blocker. Run from the project folder:

    /usr/bin/python3 -m unittest discover -s tests -v

Everything runs against temporary files; nothing touches /etc or the browsers.
"""

import datetime as dt
import importlib.util
import json
import os
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="siteblocker-test-"))
os.environ["SITEBLOCKER_DIR"] = str(TMP / "app")
os.environ["SITEBLOCKER_TABS"] = str(TMP / "tabs.json")
(TMP / "app").mkdir()


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


b = load("blocker")
g = load("tabguard")
b.log = lambda msg: None
g.log = lambda msg: None

YT_DOMAINS = ["youtu.be", "ytimg.com"]
CFG = {
    "always_blocked": ["instagram.com"],
    "time_limited": {"youtube.com": {"daily_minutes": 30, "domains": YT_DOMAINS,
                                     "apps": ["YouTube"]}},
    "forbidden_hours": {"youtube.com": {"start": "23:00", "end": "06:00"},
                        "netflix.com": {"start": "23:00", "end": "06:00"}},
}


def config(**over):
    c = json.loads(json.dumps(b.DEFAULT_CONFIG))
    c.update(json.loads(json.dumps(CFG)))
    c.update(over)
    return c


NOON = dt.datetime(2026, 12, 6, 12, 0)
OPEN, CLOSED, STALE = (True, {"youtube.com"}), (True, set()), (False, set())


class ConfigTests(unittest.TestCase):
    def test_shipped_config_is_valid(self):
        cfg = json.loads((ROOT / "config.json").read_text())
        self.assertEqual(b.validate_config(cfg), [])

    def test_shipped_config_blocks_youtube_and_linkedin_at_night(self):
        cfg = json.loads(json.dumps(b.DEFAULT_CONFIG))
        cfg.update(json.loads((ROOT / "config.json").read_text()))
        state = b.new_state("2026-12-06")
        for hour, blocked in [(22, False), (23, True), (3, True), (6, False)]:
            now = dt.datetime(2026, 12, 6, hour, 30)
            groups = b.limited_groups(cfg, state)
            sites = b.sites_to_block(cfg, state, now, groups)
            for site in ("youtube.com", "youtu.be", "ytimg.com", "linkedin.com", "licdn.com"):
                self.assertEqual(site in sites, blocked, f"{site} at {hour}:30")

    def test_catches_mistakes(self):
        bad = {"always_blocked": ["not a domain"], "time_limited": {"youtube.com": {"daily_minutes": "30"}},
               "forbidden_hours": {"tiktok.com": {"start": "25:00", "end": "6"}}, "typo": 1}
        problems = " | ".join(b.validate_config(bad))
        for needle in ("not a valid domain", "daily_minutes", "start must be HH:MM",
                       "end must be HH:MM", "unknown setting 'typo'"):
            self.assertIn(needle, problems)

    def test_broken_file_keeps_last_good(self):
        b.CONFIG_FILE.write_text(json.dumps(CFG))
        self.assertEqual(b.load_config()["always_blocked"], ["instagram.com"])
        b.CONFIG_FILE.write_text("{ broken")
        self.assertEqual(b.load_config()["always_blocked"], ["instagram.com"])


class LimitTests(unittest.TestCase):
    def setUp(self):
        self.cfg = config()
        self.state = b.new_state("2026-12-06")
        self.now = NOON

    def step(self, minutes, monitor, cfg=None):
        self.now += dt.timedelta(minutes=minutes)
        cfg = cfg or self.cfg
        groups = b.tick_usage(cfg, self.state, self.now, monitor)
        return groups, b.sites_to_block(cfg, self.state, self.now, groups)

    def used(self):
        return self.state["minutes_used"].get("youtube.com", 0)

    def test_counts_only_while_open(self):
        self.step(0, OPEN)
        for _ in range(30):
            self.step(0.5, CLOSED)
        self.assertEqual(self.used(), 0)
        for _ in range(20):
            self.step(0.5, OPEN)
        self.assertAlmostEqual(self.used(), 10)

    def test_sleep_gap_is_capped(self):
        self.step(0, OPEN)
        self.step(45, OPEN)
        self.assertAlmostEqual(self.used(), b.MAX_TICK_GAP_MIN)

    def test_missing_monitor_still_counts(self):
        self.step(0, STALE)
        self.step(1, STALE)
        self.assertAlmostEqual(self.used(), 1)

    def test_hard_stop_blocks_whole_group(self):
        self.step(0, OPEN)
        for _ in range(70):
            _, sites = self.step(0.5, OPEN)
        self.assertEqual(self.used(), 30)
        self.assertTrue({"youtube.com", "youtu.be", "ytimg.com", "instagram.com"} <= sites)

    def test_loosening_waits_until_tomorrow(self):
        self.step(0, OPEN)
        higher = config(time_limited={"youtube.com": {"daily_minutes": 120}})
        groups, _ = self.step(1, OPEN, higher)
        self.assertEqual(groups["youtube.com"]["limit"], 30)
        removed = config(time_limited={})
        groups, _ = self.step(1, OPEN, removed)
        self.assertEqual(groups["youtube.com"]["limit"], 30)
        self.assertIn("ytimg.com", groups["youtube.com"]["domains"])

    def test_tightening_applies_now(self):
        lower = config(time_limited={"youtube.com": {"daily_minutes": 5, "domains": YT_DOMAINS}})
        groups, _ = self.step(0, OPEN, lower)
        self.assertEqual(groups["youtube.com"]["limit"], 5)

    def test_forbidden_hours_block_and_do_not_charge(self):
        self.now = dt.datetime(2026, 12, 6, 23, 30)
        self.step(0, OPEN)
        _, sites = self.step(1, OPEN)
        self.assertEqual(self.used(), 0)
        self.assertTrue({"youtu.be", "netflix.com"} <= sites)

    def test_status_file_for_tabguard(self):
        groups, sites = self.step(0, OPEN)
        b.write_status(self.cfg, self.state, groups, sites, self.now)
        s = json.loads(b.STATUS_FILE.read_text())["sites"]
        self.assertEqual(s["youtube.com"]["remaining"], 30)
        self.assertEqual(s["youtube.com"]["apps"], ["YouTube"])
        self.assertIsNone(s["netflix.com"]["remaining"])
        self.assertFalse(s["youtube.com"]["forbidden"])

    def test_status_marks_forbidden_hours(self):
        self.now = dt.datetime(2026, 12, 6, 23, 30)
        groups, sites = self.step(0, OPEN)
        b.write_status(self.cfg, self.state, groups, sites, self.now)
        s = json.loads(b.STATUS_FILE.read_text())["sites"]["youtube.com"]
        self.assertTrue(s["blocked"] and s["forbidden"])
        self.assertEqual(s["remaining"], 30)


class StateTests(unittest.TestCase):
    def test_new_day_resets(self):
        b.save_state({"date": "2026-12-05", "minutes_used": {"youtube.com": 30}, "limits": {}, "last_tick": ""})
        self.assertEqual(b.load_state("2026-12-06")["minutes_used"], {})

    def test_clock_set_back_keeps_usage(self):
        b.save_state({"date": "2026-12-06", "minutes_used": {"youtube.com": 30}, "limits": {}, "last_tick": ""})
        self.assertEqual(b.load_state("2026-12-05")["minutes_used"], {"youtube.com": 30})

    def test_corrupt_state_fails_closed(self):
        b.STATE_FILE.write_text("garbage")
        state = b.load_state("2026-12-06")
        b.tick_usage(config(), state, NOON, CLOSED)
        self.assertEqual(state["minutes_used"]["youtube.com"], 30)


class MonitorTests(unittest.TestCase):
    path = TMP / "tabs.json"

    def tearDown(self):
        if self.path.exists() or self.path.is_symlink():
            self.path.unlink()

    def test_fresh_report(self):
        self.path.write_text(json.dumps({"ts": time.time(), "ok": True, "open": ["youtube.com"]}))
        self.assertEqual(b.read_monitor(), (True, {"youtube.com"}))

    def test_stale_or_failed_report(self):
        self.path.write_text(json.dumps({"ts": time.time() - 300, "ok": True, "open": []}))
        self.assertFalse(b.read_monitor()[0])
        self.path.write_text(json.dumps({"ts": time.time(), "ok": False, "open": []}))
        self.assertFalse(b.read_monitor()[0])
        self.path.write_text("garbage")
        self.assertEqual(b.read_monitor(), (False, set()))

    def test_fifo_and_symlink_are_refused_without_hanging(self):
        os.mkfifo(self.path)
        self.assertEqual(b.read_monitor(), (False, set()))
        self.path.unlink()
        real = TMP / "real.json"
        real.write_text(json.dumps({"ts": time.time(), "ok": True, "open": []}))
        self.path.symlink_to(real)
        self.assertEqual(b.read_monitor(), (False, set()))


class HostsTests(unittest.TestCase):
    def setUp(self):
        b.HOSTS_FILE = TMP / "hosts"
        b.HOSTS_FILE.write_text("127.0.0.1 localhost\n")

    def test_write_once_then_idempotent_and_repairs(self):
        self.assertTrue(b.update_hosts({"youtube.com"}, True, {}))
        self.assertFalse(b.update_hosts({"youtube.com"}, True, {}))
        text = b.HOSTS_FILE.read_text()
        self.assertTrue(text.startswith("127.0.0.1 localhost\n"))
        self.assertIn("::1 www.youtube.com", text)
        b.HOSTS_FILE.write_text("127.0.0.1 localhost\n")          # hand edit
        self.assertTrue(b.update_hosts({"youtube.com"}, True, {}))

    def test_unblocking_restores_original(self):
        b.update_hosts({"youtube.com"}, True, {})
        b.update_hosts(set(), True, {})
        self.assertEqual(b.HOSTS_FILE.read_text(), "127.0.0.1 localhost\n")

    def test_unterminated_block_does_not_duplicate(self):
        b.HOSTS_FILE.write_text(f"127.0.0.1 localhost\n\n{b.MARKER_START}\n127.0.0.1 tiktok.com\n")
        b.update_hosts({"youtube.com"}, True, {})
        self.assertEqual(b.HOSTS_FILE.read_text().count(b.MARKER_START), 1)
        self.assertNotIn("tiktok.com", b.HOSTS_FILE.read_text())


class ResolverTests(unittest.TestCase):
    def setUp(self):
        b.RESOLVER_DIR = Path(tempfile.mkdtemp(dir=TMP))

    def test_sync(self):
        (b.RESOLVER_DIR / "instagram.com").write_text("nameserver 10.0.0.2\n")   # the user's own
        self.assertTrue(b.sync_resolvers({"youtube.com", "ytimg.com", "instagram.com", "bad name"}))
        self.assertEqual(b.managed_resolvers(), {"youtube.com", "ytimg.com"})
        self.assertEqual((b.RESOLVER_DIR / "instagram.com").read_text(), "nameserver 10.0.0.2\n")
        self.assertFalse(b.sync_resolvers({"youtube.com", "ytimg.com"}))
        self.assertTrue(b.sync_resolvers({"youtube.com"}))
        self.assertFalse((b.RESOLVER_DIR / "ytimg.com").exists())
        self.assertTrue((b.RESOLVER_DIR / "instagram.com").exists())


class SinkholeTests(unittest.TestCase):
    def test_malformed_queries_are_ignored(self):
        self.assertIsNone(b.sinkhole_reply(b""))
        self.assertIsNone(b.sinkhole_reply(b"\x12\x34\x01\x00\x00\x01" + b"\x00" * 6 + b"\x05abc"))

    def test_answers_nxdomain(self):
        b.SINKHOLE_PORT = 53998
        b.start_sinkhole()
        time.sleep(0.3)
        out = subprocess.run(["dig", "@127.0.0.1", "-p", "53998", "i.ytimg.com", "A", "+tries=1", "+time=2"],
                             capture_output=True, text=True).stdout
        self.assertIn("status: NXDOMAIN", out)


class TabGuardTests(unittest.TestCase):
    def setUp(self):
        self.windows, self.notes, self.closed, self.quit = [], [], [], []
        g.show_window = self.windows.append
        g.notify = self.notes.append
        g.close_tabs = self.closed.extend
        g.quit_apps = self.quit.append
        self.tabs, self.running = [], set()
        g.list_tabs = lambda: (True, list(self.tabs))
        g.running_apps = lambda names: self.running & names
        self.status(blocked=False, remaining=30)

    def status(self, blocked, remaining, forbidden=False):
        g.STATUS_FILE.write_text(json.dumps({"sites": {
            "youtube.com": {"domains": ["youtube.com", "youtu.be", "ytimg.com"], "apps": ["YouTube"],
                            "blocked": blocked, "forbidden": forbidden, "remaining": remaining},
            "netflix.com": {"domains": ["netflix.com"], "apps": [], "blocked": True,
                            "forbidden": True, "remaining": None}}}))

    def report(self):
        return json.loads(g.TABS_FILE.read_text())

    def test_url_matching(self):
        sites = g.load_sites()
        for url, want in [("https://www.youtube.com/watch?v=1", "youtube.com"), ("https://youtu.be/x", "youtube.com"),
                          ("https://www.google.com/search?q=youtube.com", None), ("https://notyoutube.com/", None),
                          ("about:blank", None), ("", None)]:
            self.assertEqual(g.site_for(url, sites), want, url)

    def test_timer_window_once_per_session(self):
        guard = g.Guard()
        self.tabs = [("safari", "1", "1", "https://www.youtube.com/")]
        guard.step(now=1000)
        self.assertEqual(len(self.windows), 1)
        self.assertIn("timer started", self.windows[0])
        self.assertIn("30 min left", self.windows[0])
        self.assertEqual(self.report()["open"], ["youtube.com"])
        guard.step(now=1010)                       # still open: no new window
        self.tabs = []
        guard.step(now=1020)
        self.tabs = [("safari", "1", "1", "https://www.youtube.com/")]
        guard.step(now=1060)                       # reopened quickly: no window
        self.assertEqual(len(self.windows), 1)
        self.tabs = []
        guard.step(now=1070)
        self.tabs = [("safari", "1", "1", "https://www.youtube.com/")]
        guard.step(now=1400)                       # new session
        self.assertEqual(len(self.windows), 2)

    def test_app_counts_as_open(self):
        self.running = {"YouTube"}
        g.Guard().step(now=1000)
        self.assertEqual(self.report()["open"], ["youtube.com"])

    def test_blocked_site_is_closed(self):
        self.status(blocked=True, remaining=0)
        self.tabs = [("chrome", "5", "9", "https://www.youtube.com/"),
                     ("safari", "1", "2", "https://www.netflix.com/"),
                     ("safari", "1", "3", "https://example.com/")]
        self.running = {"YouTube"}
        g.Guard().step(now=1000)
        self.assertEqual([t[3] for t in self.closed],
                         ["https://www.youtube.com/", "https://www.netflix.com/"])
        self.assertEqual(self.quit, [{"YouTube"}])
        self.assertEqual(self.report()["open"], [])
        text = " ".join(self.windows)
        self.assertIn("Time's up", text)
        self.assertIn("forbidden hours", text)

    def test_limited_site_closed_at_night_says_forbidden_hours(self):
        self.status(blocked=True, remaining=20, forbidden=True)
        self.tabs = [("chrome", "5", "9", "https://www.youtube.com/")]
        g.Guard().step(now=1000)
        self.assertEqual(len(self.closed), 1)
        self.assertNotIn("Time's up", " ".join(self.windows))
        self.assertIn("forbidden hours", " ".join(self.windows))

    def test_low_time_notifications(self):
        guard = g.Guard()
        self.tabs = [("safari", "1", "1", "https://youtu.be/x")]
        self.status(blocked=False, remaining=4.5)
        guard.step(now=1000)
        guard.step(now=1010)
        self.status(blocked=False, remaining=0.8)
        guard.step(now=1020)
        self.assertEqual(len(self.notes), 2)


if __name__ == "__main__":
    unittest.main()
