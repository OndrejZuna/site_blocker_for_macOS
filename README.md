# Site Blocker

A system-wide website blocker for macOS. It works in every browser with no extension, blocks subdomains too, and enforces time limits that are hard to get around.

- **Always blocked**, **daily time limits** and **forbidden hours** per site
- Time counts **only while a site is actually open** (browser tab or desktop app)
- **Hard stop**: when time runs out, tabs are closed, apps quit, and the site stays blocked until midnight
- **Wildcard subdomain blocking** through macOS `/etc/resolver` and a built-in DNS sinkhole
- **Forced SafeSearch** for Google, Bing and DuckDuckGo
- **Fails closed**: a crash, a killed helper or a damaged file never adds time
- Pure Python standard library, no dependencies; tested on Python 3.9 and later

## Setup

Requires macOS and admin rights. `config.json` comes with a ready-made list: social media, adult sites, gambling, games and time-wasters, with YouTube and LinkedIn time-limited, and YouTube, LinkedIn and streaming services blocked at night (23:00–06:00).

```sh
git clone <this repo> site-blocker && cd site-blocker
# optional: adjust the rules in config.json
sudo sh install.sh
```

When macOS asks whether **python3** may control Safari and Google Chrome, click **Allow**.

## Everyday use

| What | Command |
|---|---|
| See what's blocked and how much time is left | `siteblocker status` (`-a` lists every site) |
| Apply changes to `config.json` | `sudo sh install.sh` |
| Pause everything (until resume or restart) | `sudo sh pause.sh` |
| Resume | `sudo sh install.sh` |

Edit `config.json` in this folder, then run `sudo sh install.sh`. The installer checks the file first and changes nothing if the file has a mistake.

## Rules (`config.json`)

```jsonc
{
  "always_blocked": ["instagram.com", "tiktok.com"],

  "time_limited": {
    "youtube.com": {
      "daily_minutes": 30,
      "domains": ["youtu.be", "ytimg.com"],   // share the same budget
      "apps": ["YouTube"]                     // desktop apps that count as "open"
    }
  },

  "forbidden_hours": {
    "netflix.com": { "start": "23:00", "end": "06:00" }  // optional "apps" too
  },

  "block_www": true,          // also block www.<site>
  "block_subdomains": true,   // also block every <anything>.<site>
  "safe_search": { "enabled": true, "engines": { "google.com": "forcesafesearch.google.com" } }
}
```

### How time limits work

- A time-limited site is **open until today's minutes are used up**. Nothing needs unlocking.
- Minutes count **only while the site is open**: a tab in Chrome or Safari, or one of its `apps` running. A background tab counts too, so close it to pause the timer.
- When you open it, a window says the **timer has started** and how much time is left. Notifications come at 5 and 1 minutes left.
- At 0 it's a **hard stop**. Every domain in the group is blocked until midnight, open tabs are closed, apps are quit, and a window tells you why.
- `forbidden_hours` sites are blocked inside their window, and their open tabs and apps get closed when it starts. A site can be in both sections: at night its whole group (e.g. `ytimg.com`, the YouTube app) is blocked even with minutes left, and the minutes don't count down.

### Why it's hard to get around

- Code, config and today's usage are installed root-owned in `/Library/Application Support/SiteBlocker`. Changing anything needs `sudo`.
- **Loosening waits until tomorrow.** Raising `daily_minutes`, or removing a site from `time_limited`, has no effect until midnight. Tightening applies immediately.
- There is no reset or unlock command. Restarting doesn't reset usage, and setting the clock back keeps it.
- Sleep doesn't use up time: one check can charge at most 2 minutes.
- If the tab monitor stops reporting (killed, or permission denied), time counts as if every limited site were open.
- A damaged usage file counts as "everything used up today". A broken config keeps the last good one.
- Hand-edits to `/etc/hosts` are undone within 20 seconds.

## How it works

| Part | Runs as | Does |
|---|---|---|
| `blocker.py daemon` (LaunchDaemon `com.siteblocker`) | root | Every 20s: counts usage, writes `/etc/hosts` for exact names and `/etc/resolver/<site>` for subdomains, runs a small DNS server (sinkhole) on `127.0.0.1:53535` that answers "no such domain", and flushes DNS only when something changed. |
| `tabguard.py` (LaunchAgent `com.siteblocker.tabguard`) | you | Every 10s: reads browser tabs and running apps, reports what is open, closes blocked tabs and apps, shows the windows and notifications. |

Files:
- `/Library/Application Support/SiteBlocker/`: installed code, config, `state.json` (today's usage), `status.json`, `daemon.log`
- `~/Library/Application Support/SiteBlocker/`: `tabs.json` (tab report), `tabguard.log`

On first start, macOS asks whether **python3** may control Safari and Google Chrome. Click **Allow**. Without it, time counts all the time. To change it later: System Settings → Privacy & Security → Automation.

## Limits

- DNS-over-HTTPS set to a custom provider in a browser skips the subdomain blocking. Exact-name blocking still works.
- Only Safari and Google Chrome (including its web apps) are monitored. Other browsers are still blocked when time runs out, but their open tabs aren't counted or closed.
- Anyone with `sudo` can, in the end, turn it off. That is what `pause.sh` is for.

## Development

```sh
/usr/bin/python3 -m unittest discover -s tests -v
```

Tests use temporary files only. The code must stay compatible with `/usr/bin/python3` (3.9).

## License

MIT, see [LICENSE](LICENSE).
