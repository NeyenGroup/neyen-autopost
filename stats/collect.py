#!/usr/bin/env python3
"""collect.py - snapshot public YouTube Shorts stats for NEYEN and the benchmark channels.

    python3 stats/collect.py              # NEYEN every run; benchmarks too on Mondays (UTC)
    python3 stats/collect.py --all        # benchmarks too, whatever the day

Reads stats/channels.json. For each channel it lists the newest Shorts on the public /shorts page
(up to `max_shorts`), then reads each video's public page for exact views, likes, length and
publish time. No login, no API key, nothing but public pages.

Writes stats/snapshots/<YYYY-MM-DD>/<handle>.csv and appends NEYEN's rows to stats/neyen_history.csv,
which the weekly review reads to see how each video grows day by day.
"""
import csv, datetime as dt, json, os, re, sys, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
UA = {"User-Agent": "Mozilla/5.0", "Accept-Language": "en-US,en;q=0.9"}
FIELDS = ["captured_at", "channel", "video_id", "title", "views", "likes", "length_s", "published"]


def get(url, tries=3):
    for i in range(tries):
        try:
            return urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30).read().decode("utf-8", "replace")
        except Exception as e:
            if i == tries - 1:
                raise
            time.sleep(3 * (i + 1))


def initial_data(html):
    m = re.search(r"ytInitialData\"?\]?\s*=\s*(\{.*?\});\s*(?:</script>|window)", html, re.S)
    return json.loads(m.group(1)) if m else {}


def short_ids(handle, limit):
    d = initial_data(get(f"https://www.youtube.com/@{handle}/shorts"))
    ids = []
    def walk(o):
        if isinstance(o, dict):
            v = o.get("shortsLockupViewModel")
            if v:
                vid = v.get("onTap", {}).get("innertubeCommand", {}).get("reelWatchEndpoint", {}).get("videoId")
                if vid and vid not in ids:
                    ids.append(vid)
            for x in o.values():
                walk(x)
        elif isinstance(o, list):
            for x in o:
                walk(x)
    walk(d)
    return ids[:limit]


def video_stats(vid):
    h = get(f"https://www.youtube.com/watch?v={vid}")
    def pick(pat):
        m = re.search(pat, h)
        return m.group(1) if m else ""
    title = pick(r'"videoDetails":\{"videoId":"[^"]+","title":"((?:[^"\\]|\\.)*)"')
    try:
        title = json.loads(f'"{title}"')
    except Exception:
        pass
    return {
        "video_id": vid,
        "title": title,
        "views": pick(r'"viewCount":"(\d+)"'),
        "likes": pick(r'"likeCount":"(\d+)"'),
        "length_s": pick(r'"lengthSeconds":"(\d+)"'),
        "published": pick(r'"publishDate":"([^"]+)"'),
    }


def main():
    cfg = json.load(open(os.path.join(HERE, "channels.json"), encoding="utf-8"))
    now = dt.datetime.now(dt.timezone.utc)
    stamp = now.strftime("%Y-%m-%dT%H:%MZ")
    run_all = "--all" in sys.argv or now.weekday() == 0
    chans = [c for c in cfg["channels"] if c.get("own") or run_all]
    outdir = os.path.join(HERE, "snapshots", now.strftime("%Y-%m-%d"))
    os.makedirs(outdir, exist_ok=True)
    failures = 0
    for c in chans:
        handle = c["handle"]
        try:
            ids = short_ids(handle, int(c.get("max_shorts", cfg.get("max_shorts", 30))))
        except Exception as e:
            print(f"FAIL listing @{handle}: {e}")
            failures += 1
            continue
        rows = []
        for vid in ids:
            try:
                r = video_stats(vid)
            except Exception as e:
                print(f"  FAIL {vid}: {e}")
                failures += 1
                continue
            rows.append({"captured_at": stamp, "channel": handle, **r})
            time.sleep(0.7)
        with open(os.path.join(outdir, f"{handle}.csv"), "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            w.writeheader()
            w.writerows(rows)
        if c.get("own"):
            hist = os.path.join(HERE, "neyen_history.csv")
            new = not os.path.exists(hist)
            with open(hist, "a", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=FIELDS)
                if new:
                    w.writeheader()
                w.writerows(rows)
        print(f"@{handle}: {len(rows)} shorts")
    # a channel that fails to list one week is not worth failing the whole run for
    sys.exit(1 if failures and not any(os.scandir(outdir)) else 0)


if __name__ == "__main__":
    main()
