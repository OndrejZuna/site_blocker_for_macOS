#!/usr/bin/python3
"""
Site Blocker — a system-wide website blocker for macOS.

Rules (config.json):
  always_blocked   blocked at all times
  time_limited     open until today's minutes are used up, then blocked until
                   midnight. Minutes count only while the site is open in a
                   browser tab or one of its listed apps (reported by
                   tabguard.py). If that report is missing, time counts anyway.
  forbidden_hours  blocked inside a daily window, e.g. 23:00–06:00

How a site is blocked:
  /etc/hosts       the site and its www. name point at localhost
  /etc/resolver/   every subdomain is sent to a DNS sinkhole inside the daemon,
                   which answers "no such domain". If the daemon is down the
                   lookups still fail, so the block fails closed.

Commands:
  sudo siteblocker daemon       run the enforcement loop (launchd does this)
  sudo siteblocker block        apply the rules once, right now
       siteblocker status [-a]  show blocks and time left (-a: list every site)
       siteblocker check FILE   validate a config file
"""

import datetime
import fcntl
import json
import os
import pwd
import re
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

# ── Paths ──────────────────────────────────────────────────────────────────────
# Installed root-owned, so neither the code nor today's usage can be changed
# without sudo. SITEBLOCKER_DIR exists for the tests.
APP_DIR     = Path(os.environ.get("SITEBLOCKER_DIR", "/Library/Application Support/SiteBlocker"))
CONFIG_FILE = APP_DIR / "config.json"
STATE_FILE  = APP_DIR / "state.json"
STATUS_FILE = APP_DIR / "status.json"   # published for tabguard
LOCK_FILE   = APP_DIR / ".lock"
LOG_FILE    = APP_DIR / "daemon.log"

HOSTS_FILE   = Path("/etc/hosts")
MARKER_START = "# --- SITE-BLOCKER START ---"
MARKER_END   = "# --- SITE-BLOCKER END ---"

RESOLVER_DIR  = Path("/etc/resolver")
RESOLVER_TAG  = "# SITE-BLOCKER managed file — do not edit"
SINKHOLE_ADDR = "127.0.0.1"
SINKHOLE_PORT = 53535

# ── Tuning ─────────────────────────────────────────────────────────────────────
CYCLE_SEC          = 20      # how often the daemon re-checks everything
MAX_TICK_GAP_MIN   = 2.0     # most time one cycle may charge (sleep, restarts)
MONITOR_STALE_SEC  = 60      # older tab reports are ignored => time counts
SAFE_SEARCH_TTL    = 1800    # re-resolve safe-search hosts every 30 min
MAX_IPS_PER_FAMILY = 2
LOG_MAX_BYTES      = 1_000_000
LOG_KEEP_LINES     = 3000

DEFAULT_CONFIG = {
    "always_blocked": [],
    "time_limited": {},
    "forbidden_hours": {},
    "block_www": True,
    "block_subdomains": True,
    "safe_search": {"enabled": False, "engines": {}},
}

_DOMAIN_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}$")
_TIME_RE   = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d$")


def log(msg):
    print(f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def normalise(site):
    site = site.lower().strip().rstrip(".")
    return site[4:] if site.startswith("www.") else site


def valid_domain(site):
    return bool(_DOMAIN_RE.match(site))


def tabs_file():
    """Where tabguard writes its report: the user's Library, set by launchd."""
    env = os.environ.get("SITEBLOCKER_TABS")
    if env:
        return Path(env)
    user = os.environ.get("SUDO_USER") or pwd.getpwuid(os.getuid()).pw_name
    try:
        home = Path(pwd.getpwnam(user).pw_dir)
    except KeyError:
        home = Path.home()
    return home / "Library/Application Support/SiteBlocker/tabs.json"


def atomic_write(path, text, mode=0o644):
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@contextmanager
def file_lock():
    """Serialise the daemon against one-off `block` runs."""
    fd = os.open(str(LOCK_FILE), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


# ── Config ─────────────────────────────────────────────────────────────────────

def validate_config(cfg):
    """Return a list of problems; empty means the config is usable."""
    if not isinstance(cfg, dict):
        return ["config must be a JSON object"]
    errors = []

    def check_domain(d, where):
        if not isinstance(d, str) or not valid_domain(normalise(d)):
            errors.append(f"{where}: {d!r} is not a valid domain")

    ab = cfg.get("always_blocked", [])
    if not isinstance(ab, list):
        errors.append("always_blocked must be a list")
    else:
        for d in ab:
            check_domain(d, "always_blocked")

    tl = cfg.get("time_limited", {})
    if not isinstance(tl, dict):
        errors.append("time_limited must be an object")
    else:
        for site, opts in tl.items():
            where = f"time_limited.{site}"
            check_domain(site, "time_limited")
            if not isinstance(opts, dict):
                errors.append(f"{where} must be an object")
                continue
            m = opts.get("daily_minutes")
            if isinstance(m, bool) or not isinstance(m, (int, float)) or m < 0:
                errors.append(f"{where}.daily_minutes must be a number >= 0")
            domains = opts.get("domains", [])
            if not isinstance(domains, list):
                errors.append(f"{where}.domains must be a list")
            else:
                for d in domains:
                    check_domain(d, f"{where}.domains")
            apps = opts.get("apps", [])
            if not isinstance(apps, list) or not all(isinstance(a, str) and a.strip() for a in apps):
                errors.append(f"{where}.apps must be a list of app names")

    fh = cfg.get("forbidden_hours", {})
    if not isinstance(fh, dict):
        errors.append("forbidden_hours must be an object")
    else:
        for site, opts in fh.items():
            where = f"forbidden_hours.{site}"
            check_domain(site, "forbidden_hours")
            if not isinstance(opts, dict):
                errors.append(f"{where} must be an object")
                continue
            for key in ("start", "end"):
                if not isinstance(opts.get(key), str) or not _TIME_RE.match(opts[key]):
                    errors.append(f"{where}.{key} must be HH:MM")
            apps = opts.get("apps", [])
            if not isinstance(apps, list) or not all(isinstance(a, str) and a.strip() for a in apps):
                errors.append(f"{where}.apps must be a list of app names")

    for key in ("block_www", "block_subdomains"):
        if key in cfg and not isinstance(cfg[key], bool):
            errors.append(f"{key} must be true or false")

    ss = cfg.get("safe_search", {})
    if not isinstance(ss, dict) or not isinstance(ss.get("engines", {}), dict):
        errors.append("safe_search must be {\"enabled\": bool, \"engines\": {domain: target}}")
    else:
        for d, target in ss.get("engines", {}).items():
            check_domain(d, "safe_search.engines")
            check_domain(target, f"safe_search.engines.{d}")

    known = set(DEFAULT_CONFIG)
    errors += [f"unknown setting {k!r}" for k in cfg if k not in known]
    return errors


_last_good_config = None


def load_config():
    """Read config.json. A broken file never loosens anything: the last good
    config is kept, and with none, nothing is unblocked by accident because
    the daemon refuses to start (install.sh validates before installing)."""
    global _last_good_config
    try:
        cfg = json.loads(CONFIG_FILE.read_text())
        problems = validate_config(cfg)
        if problems:
            raise ValueError("; ".join(problems[:3]))
    except (OSError, ValueError) as e:
        if _last_good_config is None:
            raise RuntimeError(f"config.json unusable ({e})")
        log(f"WARNING: config.json unusable ({e}); keeping the last good config")
        return _last_good_config
    merged = json.loads(json.dumps(DEFAULT_CONFIG))
    merged.update(cfg)
    _last_good_config = merged
    return merged


# ── State (today's usage) ──────────────────────────────────────────────────────

def new_state(today):
    return {"date": today, "minutes_used": {}, "limits": {}, "last_tick": ""}


def load_state(today):
    """Today's usage. A corrupt file is treated as 'everything used up'."""
    try:
        data = json.loads(STATE_FILE.read_text())
        if not isinstance(data, dict) or not isinstance(data.get("minutes_used"), dict) \
                or not isinstance(data.get("date"), str):
            raise ValueError("unexpected structure")
    except FileNotFoundError:
        return new_state(today)
    except (OSError, ValueError) as e:
        log(f"WARNING: state.json unreadable ({e}); limits count as used up today")
        state = new_state(today)
        state["fail_closed"] = True
        return state

    if not isinstance(data.get("limits"), dict):
        data["limits"] = {}
    data.setdefault("last_tick", "")
    # Only a real new day resets usage. Setting the clock back keeps today's
    # count; there is nothing to gain from it.
    if data["date"] < today:
        return new_state(today)
    return data


def save_state(state):
    atomic_write(STATE_FILE, json.dumps(state, indent=2))


# ── Rules ──────────────────────────────────────────────────────────────────────

def in_window(now_time, start, end):
    s = datetime.time(*map(int, start.split(":")))
    e = datetime.time(*map(int, end.split(":")))
    if s <= e:
        return s <= now_time < e
    return now_time >= s or now_time < e      # overnight, e.g. 23:00–06:00


def forbidden_now(config, site, now):
    for raw, opts in config["forbidden_hours"].items():
        if normalise(raw) == site and in_window(now.time(), opts["start"], opts["end"]):
            return True
    return False


def apps_for(config, site):
    apps = set()
    for section in ("time_limited", "forbidden_hours"):
        for raw, opts in config[section].items():
            if normalise(raw) == site:
                apps |= set(opts.get("apps", []))
    return sorted(apps)


def limited_groups(config, state):
    """Today's time-limited sites: {site: {"limit": minutes, "domains": set}}.

    Extra "domains" share the site's budget (YouTube needs ytimg.com etc.).
    The rules are snapshotted for the day: tightening applies now, loosening
    (a higher limit, or deleting the entry) only from tomorrow.
    """
    groups = {}
    for raw, opts in config["time_limited"].items():
        site = normalise(raw)
        doms = {site} | {normalise(d) for d in opts.get("domains", [])}
        groups[site] = {"limit": float(opts.get("daily_minutes", 30)), "domains": doms}

    snap = state.setdefault("limits", {})
    for site, old in snap.items():
        try:
            limit, doms = float(old["limit"]), {d for d in old["domains"] if valid_domain(d)}
        except (KeyError, TypeError, ValueError):
            continue
        g = groups.setdefault(site, {"limit": limit, "domains": set()})
        g["limit"] = min(g["limit"], limit)
        g["domains"] |= doms

    for site, g in groups.items():
        snap[site] = {"limit": g["limit"], "domains": sorted(g["domains"])}
    return groups


def read_monitor(now_ts=None, path=None):
    """tabguard's latest report as (fresh, open_sites).

    The file is user-writable and read by root, so: regular files only, never
    block (a FIFO would hang the daemon), and read a bounded amount.
    """
    now_ts = time.time() if now_ts is None else now_ts
    path = path or tabs_file()
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return False, set()
            raw = os.read(fd, 65536)
        finally:
            os.close(fd)
        data = json.loads(raw)
        fresh = data.get("ok") is True and -5 <= now_ts - float(data["ts"]) <= MONITOR_STALE_SEC
        return fresh, {normalise(x) for x in data.get("open", []) if isinstance(x, str)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False, set()


def tick_usage(config, state, now, monitor):
    """Charge the time since the last cycle to each limited site in use."""
    groups = limited_groups(config, state)
    used = state["minutes_used"]

    if state.pop("fail_closed", False):
        for site, g in groups.items():
            used[site] = g["limit"]

    elapsed = 0.0
    try:
        if state.get("last_tick"):
            elapsed = (now - datetime.datetime.fromisoformat(state["last_tick"])).total_seconds() / 60
    except ValueError:
        pass
    elapsed = max(0.0, min(elapsed, MAX_TICK_GAP_MIN))
    state["last_tick"] = now.isoformat(timespec="seconds")

    fresh, open_sites = monitor
    for site, g in groups.items():
        before = float(used.get(site, 0.0))
        if before >= g["limit"] or forbidden_now(config, site, now):
            continue
        if elapsed and (site in open_sites or not fresh):
            after = min(before + elapsed, g["limit"])
            used[site] = round(after, 3)
            if after >= g["limit"]:
                log(f"Daily limit reached for {site} ({g['limit']:g} min): blocked until midnight")
    return groups


def sites_to_block(config, state, now, groups):
    sites = {normalise(s) for s in config["always_blocked"]}
    for site, g in groups.items():
        if state["minutes_used"].get(site, 0) >= g["limit"] or forbidden_now(config, site, now):
            sites |= g["domains"]
    for raw in config["forbidden_hours"]:
        site = normalise(raw)
        if site not in groups and forbidden_now(config, site, now):
            sites.add(site)
    return sites


def write_status(config, state, groups, sites, now=None):
    """Publish what tabguard needs: per site its domains, apps, whether it is
    blocked right now (and whether that is forbidden hours), and minutes left
    (None for forbidden-hours-only)."""
    now = now or datetime.datetime.now()
    out = {}
    for site, g in groups.items():
        used = float(state["minutes_used"].get(site, 0.0))
        out[site] = {"limit": g["limit"], "used": round(used, 2),
                     "remaining": round(max(0.0, g["limit"] - used), 2),
                     "blocked": site in sites, "forbidden": forbidden_now(config, site, now),
                     "domains": sorted(g["domains"]), "apps": apps_for(config, site)}
    for raw in config["forbidden_hours"]:
        site = normalise(raw)
        if site not in out:
            out[site] = {"limit": None, "used": None, "remaining": None,
                         "blocked": site in sites, "forbidden": forbidden_now(config, site, now),
                         "domains": [site], "apps": apps_for(config, site)}
    atomic_write(STATUS_FILE, json.dumps({"ts": time.time(), "date": state["date"],
                                          "sites": out}, indent=2))


# ── Safe search ────────────────────────────────────────────────────────────────

_resolve_cache = {}   # host -> (when, [v4], [v6])


def _usable_ip(ip, family):
    if family == socket.AF_INET:
        return not (ip.startswith("127.") or ip == "0.0.0.0")
    return ip not in ("::1", "::") and not ip.lower().startswith("::ffff:")


def resolve_host(host, now_ts=None):
    """(ipv4s, ipv6s) for a safe-search host, cached. Keeps the last good
    answer through DNS blips; ([], []) only if it never resolved."""
    now_ts = time.time() if now_ts is None else now_ts
    cached = _resolve_cache.get(host)
    if cached and now_ts - cached[0] < SAFE_SEARCH_TTL:
        return cached[1], cached[2]

    v4, v6 = [], []
    try:
        for family, _, _, _, addr in socket.getaddrinfo(host, None):
            bucket = v4 if family == socket.AF_INET else v6
            if _usable_ip(addr[0], family) and addr[0] not in bucket:
                bucket.append(addr[0])
    except OSError:
        pass
    # getaddrinfo hides AAAA records on IPv4-only networks; ask for them so a
    # later switch to IPv6 cannot resolve straight past the override.
    try:
        out = subprocess.run(["dig", "+short", "+time=3", "+tries=1", "AAAA", host],
                             capture_output=True, text=True, timeout=8).stdout
        for line in out.split():
            try:
                socket.inet_pton(socket.AF_INET6, line)
            except OSError:
                continue
            if _usable_ip(line, socket.AF_INET6) and line not in v6:
                v6.append(line)
    except (OSError, subprocess.SubprocessError):
        pass

    if not v4 and not v6:
        return (cached[1], cached[2]) if cached else ([], [])
    v4, v6 = v4[:MAX_IPS_PER_FAMILY], v6[:MAX_IPS_PER_FAMILY]
    _resolve_cache[host] = (now_ts, v4, v6)
    return v4, v6


def safe_search_redirects(config, blocked):
    """Point search engines at their forced-SafeSearch servers (whose TLS
    certificates cover the normal domain), so SafeSearch can't be turned off."""
    ss = config["safe_search"]
    if not ss.get("enabled"):
        return {}
    redirects = {}
    for raw, target in ss.get("engines", {}).items():
        domain = normalise(raw)
        if domain in blocked:
            continue
        v4, v6 = resolve_host(normalise(target))
        if v4 or v6:
            redirects[domain] = (v4, v6)
            if config["block_www"]:
                redirects[f"www.{domain}"] = (v4, v6)
    return redirects


# ── /etc/hosts ─────────────────────────────────────────────────────────────────

def _strip_block(text):
    """Remove our section line by line (an unterminated one runs to the end,
    since we always append it last)."""
    out, inside = [], False
    for line in text.splitlines(keepends=True):
        s = line.strip()
        if s == MARKER_START:
            inside = True
        elif s == MARKER_END:
            inside = False
        elif not inside:
            out.append(line)
    return "".join(out)


def render_hosts(original, sites, block_www, redirects):
    base = _strip_block(original).rstrip("\n") + "\n"
    if not sites and not redirects:
        return base
    lines = [MARKER_START]
    for site in sorted(sites):
        names = [site] + ([f"www.{site}"] if block_www else [])
        for name in names:
            lines += [f"127.0.0.1 {name}", f"::1 {name}"]
    if redirects:
        lines.append("# forced SafeSearch")
        for host, (v4, v6) in sorted(redirects.items()):
            lines += [f"{ip} {host}" for ip in v4 + v6]
    lines.append(MARKER_END)
    return base + "\n" + "\n".join(lines) + "\n"


def update_hosts(sites, block_www, redirects):
    """Rewrite /etc/hosts only if it differs; True if it changed. Called every
    cycle, so hand edits are repaired within CYCLE_SEC."""
    original = HOSTS_FILE.read_text()
    content = render_hosts(original, sites, block_www, redirects)
    if content == original:
        return False
    st = HOSTS_FILE.stat()
    atomic_write(HOSTS_FILE, content, st.st_mode & 0o7777)
    try:
        os.chown(str(HOSTS_FILE), st.st_uid, st.st_gid)
    except OSError:
        pass
    return True


# ── /etc/resolver (subdomains) ─────────────────────────────────────────────────

_RESOLVER_BODY = (f"{RESOLVER_TAG}\nnameserver {SINKHOLE_ADDR}\n"
                  f"port {SINKHOLE_PORT}\ntimeout 1\n")


def managed_resolvers():
    """Names of resolver files this blocker wrote (never anyone else's)."""
    found = set()
    try:
        entries = list(RESOLVER_DIR.iterdir())
    except OSError:
        return found
    for p in entries:
        try:
            if p.is_file() and not p.is_symlink() and \
                    p.read_text(errors="replace").startswith(RESOLVER_TAG):
                found.add(p.name)
        except OSError:
            pass
    return found


def sync_resolvers(domains):
    """Make the managed resolver files match `domains`; True if anything changed."""
    domains = {d for d in domains if valid_domain(d)}
    current = managed_resolvers()
    changed = False
    for name in current - domains:
        try:
            (RESOLVER_DIR / name).unlink()
            changed = True
        except OSError:
            pass
    missing = domains - current
    if missing:
        RESOLVER_DIR.mkdir(mode=0o755, parents=True, exist_ok=True)
    for name in sorted(missing):
        path = RESOLVER_DIR / name
        if path.exists() or path.is_symlink():
            continue      # the user's own resolver file: leave it alone
        atomic_write(path, _RESOLVER_BODY)
        changed = True
    return changed


# ── DNS sinkhole ───────────────────────────────────────────────────────────────

def sinkhole_reply(query):
    """NXDOMAIN answer for a raw DNS query, or None to ignore it."""
    if len(query) < 12:
        return None
    qid, flags, qdcount = struct.unpack(">HHH", query[:6])
    if flags & 0x8000:
        return None                       # a response, not a query
    opcode = (flags >> 11) & 0xF
    question = b""
    if qdcount:
        i = 12
        while True:
            if i >= len(query):
                return None
            n = query[i]
            if n == 0:
                break
            if n & 0xC0:
                return None               # no compression in a query name
            i += 1 + n
        if i + 5 > len(query):
            return None
        question = query[12:i + 5]
    rcode = 3 if opcode == 0 else 4       # NXDOMAIN, or NOTIMP
    rflags = 0x8000 | (opcode << 11) | 0x0400 | (flags & 0x0100) | 0x0080 | rcode
    return struct.pack(">HHHHHH", qid, rflags, 1 if question else 0, 0, 0, 0) + question


def _sinkhole_loop():
    while True:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((SINKHOLE_ADDR, SINKHOLE_PORT))
            log(f"DNS sinkhole listening on {SINKHOLE_ADDR}:{SINKHOLE_PORT}")
            while True:
                data, addr = sock.recvfrom(4096)
                reply = sinkhole_reply(data)
                if reply:
                    sock.sendto(reply, addr)
        except OSError as e:
            log(f"WARNING: DNS sinkhole: {e}; retrying in 10s")
        finally:
            sock.close()
        time.sleep(10)


def start_sinkhole():
    threading.Thread(target=_sinkhole_loop, name="dns-sinkhole", daemon=True).start()


# ── Applying ───────────────────────────────────────────────────────────────────

def flush_dns():
    subprocess.run(["dscacheutil", "-flushcache"], capture_output=True)
    subprocess.run(["killall", "-HUP", "mDNSResponder"], capture_output=True)


def apply_blocks(config, sites, redirects):
    """Bring /etc/hosts and /etc/resolver in line; flush DNS only on change."""
    changed = update_hosts(sites, config["block_www"], redirects)
    try:
        changed |= sync_resolvers(sites if config["block_subdomains"] else set())
    except OSError as e:
        log(f"WARNING: /etc/resolver update failed: {e}")
    if changed:
        flush_dns()
    return changed


def run_cycle(now=None):
    """One enforcement pass. Caller holds file_lock(). Returns (sites, redirects, changed)."""
    now = now or datetime.datetime.now()
    config = load_config()
    state  = load_state(now.date().isoformat())
    groups = tick_usage(config, state, now, read_monitor())
    sites  = sites_to_block(config, state, now, groups)
    redirects = safe_search_redirects(config, sites)
    changed = apply_blocks(config, sites, redirects)
    save_state(state)
    try:
        write_status(config, state, groups, sites, now)
    except OSError as e:
        log(f"WARNING: cannot write status.json: {e}")
    return sites, redirects, changed


# ── Commands ───────────────────────────────────────────────────────────────────

def require_root():
    if os.geteuid() != 0:
        sys.exit("This command needs sudo.")


def trim_log():
    """Keep daemon.log small. launchd appends to the same inode, so rewriting
    it in place is safe."""
    try:
        if LOG_FILE.stat().st_size <= LOG_MAX_BYTES:
            return
        tail = LOG_FILE.read_text(errors="replace").splitlines()[-LOG_KEEP_LINES:]
        with open(LOG_FILE, "w") as f:
            f.write("\n".join(tail) + "\n")
    except OSError:
        pass


def cmd_daemon():
    require_root()
    load_config()                         # refuse to start on a broken config
    log(f"Daemon started ({CYCLE_SEC}s cycle)")
    start_sinkhole()
    last_summary, last_heartbeat = None, 0.0
    while True:
        try:
            with file_lock():
                sites, redirects, changed = run_cycle()
            summary = (len(sites), len(redirects))
            if changed or summary != last_summary or time.time() - last_heartbeat > 3600:
                log(f"{'Applied' if changed else 'OK'}: {len(sites)} sites blocked, "
                    f"{len(redirects)} safe-search overrides")
                last_summary, last_heartbeat = summary, time.time()
        except Exception as e:            # keep enforcing whatever happens
            log(f"ERROR: {type(e).__name__}: {e}")
        trim_log()
        time.sleep(CYCLE_SEC)


def cmd_block():
    require_root()
    with file_lock():
        sites, redirects, _ = run_cycle()
    print(f"Blocking {len(sites)} sites, {len(redirects)} safe-search overrides.")


def cmd_check(path):
    try:
        cfg = json.loads(Path(path).read_text())
    except (OSError, ValueError) as e:
        sys.exit(f"{path}: cannot read JSON: {e}")
    problems = validate_config(cfg)
    if problems:
        print(f"{path} has problems:")
        for p in problems:
            print(f"  - {p}")
        sys.exit(1)
    print(f"{path}: OK")


def cmd_status(show_all=False):
    now = datetime.datetime.now()
    try:
        config = load_config()
    except RuntimeError as e:
        sys.exit(str(e))
    state = load_state(now.date().isoformat())
    if state.get("fail_closed"):
        state["minutes_used"] = {}
    groups = limited_groups(config, json.loads(json.dumps(state)))
    fresh, open_sites = read_monitor()

    print(f"\n  Site Blocker — {now:%Y-%m-%d %H:%M}\n  {'─' * 52}")
    ab = config["always_blocked"]
    print(f"\n  Always blocked: {len(ab)} sites" + ("" if show_all else "  (status -a lists them)"))
    if show_all:
        for s in ab:
            print(f"    • {s}")

    if groups:
        print("\n  Time limited (counted while open in a tab or app):")
        for site, g in sorted(groups.items()):
            limit = g["limit"]
            used = float(state["minutes_used"].get(site, 0.0))
            if used >= limit:
                tag = "USED UP — blocked until midnight"
            elif forbidden_now(config, site, now):
                tag = "forbidden hours — blocked"
            elif fresh and site in open_sites:
                tag = f"OPEN — {limit - used:.1f} min left"
            else:
                tag = f"{limit - used:.1f} min left"
            filled = int(min(used / limit, 1.0) * 20) if limit else 20
            print(f"    • {site:<14} [{'█' * filled}{'░' * (20 - filled)}] "
                  f"{used:4.1f}/{limit:g} min  {tag}")
        print("    Tab monitor: " + ("OK" if fresh else
              "NOT REPORTING — time counts as if every limited site were open"))

    if config["forbidden_hours"]:
        print("\n  Forbidden hours:")
        for site, o in config["forbidden_hours"].items():
            active = in_window(now.time(), o["start"], o["end"])
            print(f"    • {site:<16} {o['start']}–{o['end']}  "
                  f"{'BLOCKED NOW' if active else 'open'}")

    if config["block_subdomains"]:
        print(f"\n  Subdomain blocking: on ({len(managed_resolvers())} sites)")
    ss = config["safe_search"]
    if ss.get("enabled") and ss.get("engines"):
        print(f"  Forced SafeSearch: on ({', '.join(ss['engines'])})")
    print()


def main():
    args = sys.argv[1:]
    cmd = args[0] if args else "status"
    if cmd == "daemon":
        cmd_daemon()
    elif cmd == "block":
        cmd_block()
    elif cmd == "status":
        cmd_status(show_all="-a" in args or "--all" in args)
    elif cmd == "check" and len(args) == 2:
        cmd_check(args[1])
    else:
        print(__doc__.strip())
        sys.exit(1)


if __name__ == "__main__":
    main()
