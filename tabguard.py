#!/usr/bin/python3
"""
Tab guard — the part of Site Blocker that runs as you (a LaunchAgent).

Every few seconds it:
  1. reads the open tabs of Google Chrome (including its web apps) and Safari,
     and checks which listed desktop apps are running,
  2. reports which time-limited sites are in use, so the root daemon can
     count minutes,
  3. closes tabs and quits apps of any limited site that is blocked now
     (time used up, or forbidden hours),
  4. shows a window when a timer starts and when time runs out, plus
     notifications at 5 and 1 minutes left.

Stopping this program never buys time: without its reports the daemon counts
time as if every limited site were open.
"""

import json
import os
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit

APP_DIR     = Path(os.environ.get("SITEBLOCKER_DIR", "/Library/Application Support/SiteBlocker"))
CONFIG_FILE = APP_DIR / "config.json"
STATUS_FILE = APP_DIR / "status.json"
TABS_FILE   = Path(os.environ.get(
    "SITEBLOCKER_TABS",
    str(Path.home() / "Library/Application Support/SiteBlocker/tabs.json")))

POLL_SEC        = 10
WARN_AT_MIN     = (5, 1)
NEW_SESSION_SEC = 120   # closed this long, then reopened => "timer started" window again
TITLE           = "Site Blocker"

BROWSERS = {
    "chrome": Path("/Applications/Google Chrome.app"),
    "safari": Path("/Applications/Safari.app"),
}

# One line per tab: window, tab, URL (tab-separated). Chrome has stable ids;
# Safari only positions, so closing re-checks the URL first.
LIST_SCRIPT = {
    "chrome": '''
set sep to character id 9
set out to ""
if application "Google Chrome" is running then
  tell application "Google Chrome"
    repeat with w in windows
      set wid to id of w
      repeat with t in tabs of w
        set out to out & wid & sep & (id of t) & sep & (URL of t) & linefeed
      end repeat
    end repeat
  end tell
end if
return out
''',
    "safari": '''
set sep to character id 9
set out to ""
if application "Safari" is running then
  tell application "Safari"
    set wi to 0
    repeat with w in windows
      set wi to wi + 1
      try
        set ti to 0
        repeat with t in tabs of w
          set ti to ti + 1
          set u to ""
          try
            set u to URL of t
          end try
          if u is missing value then set u to ""
          set out to out & wi & sep & ti & sep & u & linefeed
        end repeat
      end try
    end repeat
  end tell
end if
return out
''',
}


def log(msg):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def q(s):
    """Quote a Python string as an AppleScript string literal."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def osascript(script, timeout=15):
    """Run AppleScript; returns (ok, stdout, stderr)."""
    try:
        r = subprocess.run(["osascript", "-e", script], capture_output=True,
                           text=True, timeout=timeout)
        return r.returncode == 0, r.stdout, r.stderr.strip()
    except (OSError, subprocess.SubprocessError) as e:
        return False, "", str(e)


_windows = []   # open dialog processes, reaped as they close


def show_window(text):
    """A dialog that doesn't block the loop and closes itself after a minute."""
    global _windows
    _windows = [p for p in _windows if p.poll() is None]
    script = (f"display dialog {q(text)} with title {q(TITLE)} buttons {{\"OK\"}} "
              f"default button \"OK\" with icon note giving up after 60")
    try:
        _windows.append(subprocess.Popen(["osascript", "-e", script],
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    except OSError as e:
        log(f"cannot show window: {e}")


def notify(text):
    osascript(f"display notification {q(text)} with title {q(TITLE)} sound name \"Funk\"")


def _norm(d):
    d = d.lower().strip().rstrip(".")
    return d[4:] if d.startswith("www.") else d


def nice(site):
    """youtube.com -> YouTube-ish label for messages."""
    return site.split(".")[0].capitalize()


# ── What is limited ────────────────────────────────────────────────────────────

def load_sites():
    """{site: {"domains", "apps", "blocked", "remaining"}} from the daemon's
    status, topped up from config for sites it hasn't published yet."""
    sites = {}
    try:
        for site, v in json.loads(STATUS_FILE.read_text()).get("sites", {}).items():
            sites[site] = {"domains": set(v.get("domains") or [site]),
                           "apps": set(v.get("apps") or []),
                           "blocked": bool(v.get("blocked")),
                           "forbidden": bool(v.get("forbidden")),
                           "remaining": v.get("remaining")}
    except (OSError, ValueError, AttributeError):
        pass
    try:
        cfg = json.loads(CONFIG_FILE.read_text())
        for section in ("time_limited", "forbidden_hours"):
            for raw, opts in (cfg.get(section) or {}).items():
                site = _norm(raw)
                s = sites.setdefault(site, {"domains": {site}, "apps": set(), "blocked": False,
                                            "forbidden": False, "remaining": None})
                if isinstance(opts, dict):
                    s["domains"] |= {_norm(d) for d in opts.get("domains", []) if isinstance(d, str)}
                    s["apps"] |= {a for a in opts.get("apps", []) if isinstance(a, str)}
    except (OSError, ValueError, AttributeError):
        pass
    return sites


def site_for(url, sites):
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return None
    if host:
        for site, s in sites.items():
            if any(host == d or host.endswith("." + d) for d in s["domains"]):
                return site
    return None


# ── Browsers and apps ──────────────────────────────────────────────────────────

def list_tabs():
    """(ok, [(browser, window, tab, url)]); ok is False if a browser refused."""
    tabs, ok = [], True
    for browser, app in BROWSERS.items():
        if not app.exists():
            continue
        good, out, err = osascript(LIST_SCRIPT[browser])
        if not good:
            ok = False
            log(f"cannot read {browser} tabs: {err}")
            continue
        for line in out.splitlines():
            parts = line.split("\t", 2)
            if len(parts) == 3:
                tabs.append((browser, parts[0], parts[1], parts[2]))
    return ok, tabs


def close_tabs(tabs):
    chrome = [t for t in tabs if t[0] == "chrome"]
    safari = sorted((t for t in tabs if t[0] == "safari"),
                    key=lambda t: (int(t[1]), int(t[2])), reverse=True)  # last first
    if chrome:
        body = "\n".join(f"try\nclose (tab id {int(t)} of window id {int(w)})\nend try"
                         for _, w, t, _ in chrome)
        osascript(f'tell application "Google Chrome"\n{body}\nend tell')
    if safari:
        body = "\n".join(f"try\nif URL of tab {int(t)} of window {int(w)} is {q(u)} then "
                         f"close tab {int(t)} of window {int(w)}\nend try"
                         for _, w, t, u in safari)
        osascript(f'tell application "Safari"\n{body}\nend tell')


def running_apps(names):
    """Which of these apps are running. Never launches them; unknown names are skipped."""
    if not names:
        return set()
    body = "\n".join(f"try\nif application {q(n)} is running then set out to out & {q(n)} & linefeed\nend try"
                     for n in sorted(names))
    ok, out, err = osascript(f'set out to ""\n{body}\nreturn out')
    if not ok:
        log(f"cannot check apps: {err}")
        return set()
    return {line for line in out.splitlines() if line}


def quit_apps(names):
    for n in sorted(names):
        osascript(f"if application {q(n)} is running then tell application {q(n)} to quit")


def write_report(ok, open_sites):
    TABS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = TABS_FILE.with_name(TABS_FILE.name + ".tmp")
    tmp.write_text(json.dumps({"ts": time.time(), "ok": ok, "open": sorted(open_sites)}))
    os.replace(tmp, TABS_FILE)


# ── Main loop ──────────────────────────────────────────────────────────────────

class Guard:
    def __init__(self):
        self.last_open = {}   # site -> last time it was seen open
        self.warned = set()   # (date, site, threshold)

    def step(self, now=None):
        now = time.time() if now is None else now
        sites = load_sites()
        ok, tabs = list_tabs()
        running = running_apps(set().union(*(s["apps"] for s in sites.values())) if sites else set())

        in_use, doomed_tabs, doomed_apps = set(), [], {}
        for tab in tabs:
            site = site_for(tab[3], sites)
            if site:
                (doomed_tabs.append((site, tab)) if sites[site]["blocked"] else in_use.add(site))
        for site, s in sites.items():
            hits = s["apps"] & running
            if hits:
                if s["blocked"]:
                    doomed_apps[site] = hits
                else:
                    in_use.add(site)

        write_report(ok, in_use)
        self._enforce(sites, doomed_tabs, doomed_apps)
        self._announce(sites, in_use, now)

    def _enforce(self, sites, doomed_tabs, doomed_apps):
        if doomed_tabs:
            close_tabs([t for _, t in doomed_tabs])
        for site, apps in doomed_apps.items():
            quit_apps(apps)
        for site in sorted({s for s, _ in doomed_tabs} | set(doomed_apps)):
            log(f"closed {site}: blocked")
            if sites[site]["forbidden"] or sites[site]["remaining"] is None:
                show_window(f"{nice(site)} is blocked during forbidden hours.")
            else:
                show_window(f"Time's up — your daily {nice(site)} time is used.\n\n"
                            f"{nice(site)} is blocked until midnight.")

    def _announce(self, sites, in_use, now):
        today = time.strftime("%Y-%m-%d")
        for site in in_use:
            rem = sites[site]["remaining"]
            if rem is None:
                continue
            if now - self.last_open.get(site, 0) > NEW_SESSION_SEC:
                log(f"{site} timer started, {rem:.0f} min left")
                show_window(f"{nice(site)} timer started.\n\n"
                            f"{rem:.0f} min left today. It counts while {nice(site)} is "
                            f"open — close it to pause the timer.")
            due = {(today, site, th) for th in WARN_AT_MIN if rem <= th} - self.warned
            if due:
                self.warned |= due
                notify(f"{nice(site)}: {max(rem, 0):.0f} min left today.")
            self.last_open[site] = now


def main():
    log("tabguard started")
    guard = Guard()
    while True:
        try:
            guard.step()
        except Exception as e:      # never die; launchd would restart us anyway
            log(f"error: {type(e).__name__}: {e}")
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
