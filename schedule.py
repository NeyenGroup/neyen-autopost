"""
NEYEN GROUP auto-poster: keeps the next N days of videos scheduled in Buffer (Instagram Reels, TikTok, YouTube Shorts).

Runs daily from GitHub Actions (.github/workflows/schedule.yml). Standard library only.

  BUFFER_API_KEY   Buffer personal API key (GitHub secret; never commit it)
  MEDIA_BASE_URL   public base URL of the media/ folder, e.g. https://<user>.github.io/neyen-autopost
  DRY_RUN=1        print what would be scheduled, call nothing

Each run: picks the next unscheduled videos from queue.json for TikTok + Instagram at their slots, until the schedule
reaches today + settings.lookahead_days, and records the result in state.json. YouTube gets one "pick" a day: the best
TikTok/Instagram performer not yet on YouTube (see the YOUTUBE comment in main).
An entry with "images" (1 = still, 2-10 = carousel) posts those pictures instead of a video; "services" limits its channels.
A channel that fails is retried on the next run (if its date is still in the future).
"""
import datetime as dt
import hashlib
import json
import os
import struct
import sys
import urllib.error
import urllib.request

API = "https://api.buffer.com"
ROOT = os.path.dirname(os.path.abspath(__file__))
SERVICES = ("instagram", "tiktok", "youtube")
COVER_TAIL_MS = 600  # each post video ends on its cover for 0.6 s
try:
    from zoneinfo import ZoneInfo
    TORONTO = ZoneInfo("America/Toronto")
except Exception:  # no tz database (e.g. Windows without tzdata): EST is close enough for day counting
    TORONTO = dt.timezone(dt.timedelta(hours=-5))


def tday(when):
    """Toronto calendar date of a datetime or an ISO 'Z' string."""
    if isinstance(when, str):
        when = dt.datetime.fromisoformat(when.replace("Z", "+00:00"))
    return when.astimezone(TORONTO).date()


def load(name, default):
    p = os.path.join(ROOT, name)
    return json.load(open(p, encoding="utf-8")) if os.path.exists(p) else default


def save(name, data):
    with open(os.path.join(ROOT, name), "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")


def mp4_duration_ms(path):
    """Read the duration from the mp4 'mvhd' box (no ffprobe needed)."""
    with open(path, "rb") as f:
        data = f.read()
    i = data.find(b"mvhd")
    if i < 0:
        raise ValueError(f"no mvhd box in {path}")
    version = data[i + 4]
    if version == 1:
        timescale, duration = struct.unpack(">IQ", data[i + 24 : i + 36])
    else:
        timescale, duration = struct.unpack(">II", data[i + 16 : i + 24])
    return int(duration * 1000 / timescale)


def gql(key, query, variables=None):
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    req = urllib.request.Request(API, data=body, headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            out = json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Buffer API HTTP {e.code}: {e.read().decode(errors='replace')[:500]}")
    if out.get("errors"):
        raise RuntimeError(f"Buffer API error: {json.dumps(out['errors'])[:500]}")
    return out["data"]


def url_ok(url):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=30) as r:
            return r.status == 200
    except Exception:
        return False


def get_channels(key):
    orgs = gql(key, "query { account { organizations { id name } } }")["account"]["organizations"]
    found = {}
    for org in orgs:
        chans = gql(key, "query($id: OrganizationId!) { channels(input: { organizationId: $id }) { id name service } }", {"id": org["id"]})["channels"]
        for c in chans:
            svc = c["service"].lower()
            if svc in SERVICES and svc not in found:
                found[svc] = dict(c, org=org["id"])
    return found


CREATE = """
mutation CreatePost($input: CreatePostInput!) {
  createPost(input: $input) {
    __typename
    ... on PostActionSuccess { post { id } }
    ... on MutationError { message }
  }
}"""


EDIT = """
mutation EditPost($input: EditPostInput!) {
  editPost(input: $input) {
    __typename
    ... on PostActionSuccess { post { id } }
    ... on MutationError { message }
  }
}"""


DELETE = """
mutation DeletePost($input: DeletePostInput!) {
  deletePost(input: $input) {
    __typename
    ... on MutationError { message }
  }
}"""


FAILED = """
query Failed($org: OrganizationId!, $ch: ChannelId!) {
  posts(first: 50, input: { organizationId: $org, filter: { status: [error], channelIds: [$ch] } }) {
    edges { node { id dueAt error { message supportUrl } } }
  }
}"""


def failed_posts(key, channel):
    """Read-only: posts on this channel that Buffer could not publish, with Buffer's error message."""
    edges = gql(key, FAILED, {"org": channel["org"], "ch": channel["id"]})["posts"]["edges"] or []
    return [e["node"] for e in edges]


SCHEDULED = """
query Scheduled($org: OrganizationId!, $ch: ChannelId!) {
  posts(first: 50, input: { organizationId: $org, filter: { status: [scheduled], channelIds: [$ch] } }) {
    edges { node { id dueAt text } }
  }
}"""


METRICS = """
query Sent($org: OrganizationId!, $ch: ChannelId!, $after: String) {
  posts(first: 50, after: $after, input: { organizationId: $org, filter: { status: [sent], channelIds: [$ch] } }) {
    edges { node { id metrics { type value unit } metricsUpdatedAt } }
    pageInfo { hasNextPage endCursor }
  }
}"""


def sent_posts_metrics(key, channel, pages=3):
    """Read-only: sent posts on this channel with Buffer's normalized metrics."""
    out, after = [], None
    for _ in range(pages):
        res = gql(key, METRICS, {"org": channel["org"], "ch": channel["id"], "after": after})["posts"]
        out += [e["node"] for e in (res["edges"] or [])]
        if not res["pageInfo"]["hasNextPage"]:
            break
        after = res["pageInfo"]["endCursor"]
    return out


WEIGHTS = {"views": 1, "reactions": 3, "comments": 5, "shares": 10, "reposts": 10, "saves": 10}


def pick_score(rec):
    """TikTok + Instagram performance of one video, weighted toward shares and saves."""
    total = 0.0
    for m in (rec.get("metrics") or {}).values():
        views = m.get("views") or m.get("impressions") or m.get("reach") or 0
        total += views + sum(w * (m.get(k) or 0) for k, w in WEIGHTS.items() if k != "views")
    return total


def sig(inp):
    """Fingerprint of the editable parts of a post (caption + YouTube title + Instagram reel kept off the grid)."""
    title = inp.get("metadata", {}).get("youtube", {}).get("title", "")
    off_grid = inp.get("metadata", {}).get("instagram", {}).get("shouldShareToFeed") is False
    return hashlib.sha1((inp["text"] + "|" + title + ("|off-grid" if off_grid else "")).encode()).hexdigest()[:12]


def cover_ms(v, path):
    """TikTok/Instagram cover frame. A video with "cover_ms" in queue.json uses that frame: the story reels set it to
    the hook close-up (~50 ms in, before the first caption word: the topic's key visual, problem circled, headline), which media/<file>_Cover.png
    copies. Older videos without it end on their designed cover for 0.6 s, so they keep the last-frame offset."""
    if v.get("cover_ms") is not None:
        return max(0, int(v["cover_ms"]))
    return max(0, mp4_duration_ms(path) - COVER_TAIL_MS // 2)


def services_of(v):
    """Channels a queue entry goes to. "services": ["instagram"] limits it; default is every channel."""
    return v.get("services") or SERVICES


def media_files(v):
    """Files in media/ that an entry posts: its "images" in slide order (one = still, 2-10 = carousel), else its mp4."""
    return list(v["images"]) if v.get("images") else [f"{v['file']}.mp4"]


def image_assets(v, urls):
    alts = v.get("image_alts") or []
    return [{"image": {"url": u, "metadata": {"altText": alts[i] if i < len(alts) else v["caption"].split("\n")[0]}}} for i, u in enumerate(urls)]


def build_input(svc, channel_id, v, settings, due, video_url, thumb_ms):
    tags = " ".join(x for x in (v.get("extra_tags", ""), settings.get("hashtags", "")) if x).strip()
    text = f"{v['caption']}\n\n{tags}".strip()
    inp = {
        "channelId": channel_id,
        "text": text,
        "schedulingType": "automatic",
        "mode": "customScheduled",
        "dueAt": due,
        "assets": [{"video": {"url": video_url, "metadata": {"thumbnailOffset": thumb_ms}}}],
    }
    if v.get("images"):
        inp["assets"] = image_assets(v, video_url or [])
    if svc == "instagram":
        on_grid = bool(v.get("images")) or settings.get("instagram_reels_on_grid", True)
        inp["metadata"] = {"instagram": {"type": "post" if v.get("images") else "reel", "shouldShareToFeed": on_grid}}
    elif svc == "youtube":
        inp["metadata"] = {
            "youtube": {
                "title": (v.get("youtube_title_short") or v["youtube_title"])[:100],
                "categoryId": settings.get("youtube_category_id", "27"),
                "privacy": "public",
                "type": "short",
                "madeForKids": False,
                "notifySubscribers": True,
            }
        }
    return inp


def youtube_pool(queue, state, now, by_hand=False):
    """Videos that can go to YouTube next, best first: [(score, first_post, video, record)], have_stats.
    Videos in state["youtube_manual"] (uploaded in YouTube Studio, see youtube_next.py) are never offered again.
    by_hand=True: for Studio uploads, where an earlier failure inside Buffer does not rule a video out."""
    settings = queue["settings"]
    lanes = settings.get("lanes") or {}
    min_age = dt.timedelta(hours=float(settings.get("youtube_pick_min_hours", 48)))
    retries = int(settings.get("youtube_retries", 1))
    manual = {m["video"] for m in state.get("youtube_manual", [])}
    pool = []
    for v in queue["videos"]:
        rec = state["scheduled"].get(v["id"])
        on = [s for s in ("tiktok", "instagram") if rec and s in rec["posts"]]
        if not on or v["id"] in manual or v.get("youtube", True) is False or v.get("images"):
            continue
        if "youtube" in rec["posts"] or "youtube" in rec.get("due_by", {}):
            continue
        if not by_hand and (rec.get("youtube_skipped") or rec.get("youtube_failed", 0) > retries):
            continue
        first = min(dt.datetime.fromisoformat((rec.get("due_by", {}).get(s) or rec["due"]).replace("Z", "+00:00")) for s in on)
        if now - first < min_age:
            continue
        title = v.get("youtube_title_short") or v["youtube_title"]
        if len(title) >= 40:
            print(f"  (YouTube pick skips {v['id']}: title is {len(title)} chars, needs youtube_title_short under 40)")
            continue
        pool.append((pick_score(rec), first, v, rec))
    have_stats = any(sc > 0 for sc, *_ in pool)
    # no stats: D's oldest first, then the oldest of ours
    pool.sort(key=lambda x: (-x[0], x[1]) if have_stats else (x[2].get("lane") in lanes, x[1]))
    return pool, have_stats


def main():
    dry = os.environ.get("DRY_RUN") == "1"
    key = os.environ.get("BUFFER_API_KEY", "")
    base = os.environ.get("MEDIA_BASE_URL", "").rstrip("/")
    if not dry and (not key or not base):
        sys.exit("BUFFER_API_KEY and MEDIA_BASE_URL must be set (or DRY_RUN=1)")

    queue = load("queue.json", None)
    state = load("state.json", {"scheduled": {}})
    settings = queue["settings"]
    # post_times_utc: one or more daily slots, e.g. ["15:00", "22:00"] for two posts a day.
    # Falls back to the single post_time_utc.
    times = sorted(settings.get("post_times_utc") or [settings["post_time_utc"]])
    slots_of_day = [tuple(map(int, t.split(":"))) for t in times]
    now = dt.datetime.now(dt.timezone.utc)
    horizon = now.date() + dt.timedelta(days=int(settings.get("lookahead_days", 7)))

    # A dry run with a key still talks to Buffer read-only (checks the key and lists channels) but creates nothing.
    if key:
        channels = get_channels(key)
        print("Buffer channels found: " + ", ".join(f"{s} = {c['name']}" for s, c in channels.items()))
    else:
        channels = {s: {"id": f"<{s}-channel>", "name": s} for s in SERVICES}
    missing = [s for s in SERVICES if s not in channels]
    if missing:
        print(f"WARNING: no Buffer channel connected for: {', '.join(missing)}")

    # next free slot: the first daily slot after the last scheduled post, and at least 2 hours from now
    def next_slot(after, slots=None):
        day = after.date()
        while True:
            for h, m in (slots or slots_of_day):
                t = dt.datetime(day.year, day.month, day.day, h, m, tzinfo=dt.timezone.utc)
                if t > after:
                    return t
            day += dt.timedelta(days=1)

    dues = [dt.datetime.fromisoformat(x["due"].replace("Z", "+00:00")) for x in state["scheduled"].values()]

    # YOUTUBE (D, 2026-12-20): Buffer free + YouTube allow 1 Short a day, so YouTube is a daily "pick":
    # new videos go to TikTok + Instagram only; each run fills the next empty YouTube day (today or tomorrow, Toronto
    # time, at youtube_time_utc) with the best-performing video that has been on TikTok/IG for youtube_pick_min_hours
    # and was never on YouTube. Score = Buffer's TikTok + Instagram metrics, weighted toward shares and saves
    # (see pick_score). No metrics yet -> the oldest such video from D's queue (no lane), else the oldest of all.
    # Each pick is logged in state.json "youtube_picks". "youtube": false on a video keeps it off YouTube.
    # A YouTube post Buffer could not publish goes back into the pool (once, youtube_retries); Buffer's error text
    # is saved in state.json "youtube_errors".
    #
    # 2026-12-31 (D: "I keep getting emails of exceeding posting limits"):
    # - Buffer turned automatic YouTube posting off on the Free plan on Dec 28 (status.buffer.com, "temporary").
    #   settings.youtube_auto = false: nothing is sent to Buffer for YouTube at all. Set it to true once Buffer
    #   brings it back or the plan is upgraded.
    # - A YouTube post is created once and never edited, deleted or re-created. Creates that Buffer refuses are not
    #   retried that day.
    # - Buffer counts a rolling 24 h, so two posts at exactly 22:00 can be seconds too close: each one goes out at
    #   least 24 h 15 min after the last. When that drifts 2 h past the slot, one day is left out.
    yt_auto = settings.get("youtube_auto", True) is not False

    def svc_due(rec, svc):
        return rec.get("due_by", {}).get(svc, rec["due"])

    if key and "youtube" in channels:
        try:
            edges = gql(key, SCHEDULED, {"org": channels["youtube"]["org"], "ch": channels["youtube"]["id"]})["posts"]["edges"] or []
            live = [{"post": e["node"]["id"], "due": e["node"].get("dueAt"), "text": (e["node"].get("text") or "")[:60]} for e in edges]
            state["youtube_in_buffer"] = {"at": now.strftime("%Y-%m-%dT%H:%MZ"), "scheduled": live}
            print(f"YouTube posts scheduled in Buffer right now: {len(live)}")
            for x in live:
                print(f"  {x['due']}  {x['post']}  {x['text']}")
        except Exception as e:  # read-only check: must never stop the posting
            print(f"  (could not list scheduled YouTube posts: {e})")

    if key and "youtube" in channels:
        try:
            fails = failed_posts(key, channels["youtube"])
            by_post = {x["posts"].get("youtube"): (k, x) for k, x in state["scheduled"].items() if x["posts"].get("youtube")}
            log = state.setdefault("youtube_errors", [])
            seen = {e.get("post") for e in log}
            for p in fails:
                msg = (p.get("error") or {}).get("message", "")
                if p["id"] not in seen:
                    log.append({"post": p["id"], "due": p.get("dueAt"), "video": by_post.get(p["id"], ("?",))[0],
                                "message": msg, "help": (p.get("error") or {}).get("supportUrl")})
                    print(f"  YouTube post failed in Buffer ({p.get('dueAt')}): {msg}")
                if p["id"] in by_post and not dry:
                    vid, rec = by_post[p["id"]]
                    # the failed try still used that day's YouTube slot
                    rec.setdefault("youtube_failed_days", []).append(tday(svc_due(rec, "youtube")).isoformat())
                    del rec["posts"]["youtube"]
                    rec.get("due_by", {}).pop("youtube", None)
                    rec.get("sig", {}).pop("youtube", None)
                    rec["youtube_failed"] = rec.get("youtube_failed", 0) + 1
                    if rec["youtube_failed"] > int(settings.get("youtube_retries", 1)):
                        rec["youtube_skipped"] = "failed in Buffer"
                    print(f"  {vid}: YouTube {'gives up' if rec.get('youtube_skipped') else 'goes back into the YouTube pick pool'}")
            state["youtube_errors"] = log[-15:]
        except Exception as e:  # reading errors must never stop the posting
            print(f"  (could not read failed YouTube posts: {e})")

    # TikTok/Instagram performance from Buffer (read-only), saved per video in state.json "metrics"
    if key:
        by_post = {}
        for k, x in state["scheduled"].items():
            for sv in ("tiktok", "instagram"):
                if x["posts"].get(sv):
                    by_post[x["posts"][sv]] = (k, x, sv)
        for sv in ("tiktok", "instagram"):
            if sv not in channels:
                continue
            try:
                for p in sent_posts_metrics(key, channels[sv]):
                    if p["id"] in by_post:
                        k, x, s = by_post[p["id"]]
                        m = {q["type"]: q["value"] for q in (p.get("metrics") or []) if q.get("unit") == "count"}
                        x.setdefault("metrics", {})[s] = dict(m, at=p.get("metricsUpdatedAt"))
            except Exception as e:
                print(f"  (could not read {sv} metrics from Buffer: {e})")

    # a pick that never became a Buffer post and is past or paused goes back into the pool
    for x in state["scheduled"].values():
        if "youtube" in x.get("due_by", {}) and "youtube" not in x["posts"]:
            if not yt_auto or dt.datetime.fromisoformat(x["due_by"]["youtube"].replace("Z", "+00:00")) <= now:
                del x["due_by"]["youtube"]

    yt_max = int(settings.get("youtube_max_per_day") or 1)
    yh, ym = map(int, settings.get("youtube_time_utc", settings.get("post_time_utc", "22:00")).split(":"))
    yt_count = {}
    for x in state["scheduled"].values():
        for d in x.get("youtube_failed_days", []):
            yt_count[d] = yt_count.get(d, 0) + 1
        if "youtube" in x["posts"] or "youtube" in x.get("due_by", {}):
            d = tday(svc_due(x, "youtube")).isoformat()
            yt_count[d] = yt_count.get(d, 0) + 1
    manual = [m["due"] for m in state.get("youtube_manual", [])]  # Shorts uploaded in YouTube Studio use up their day too
    for due in manual:
        yt_count[tday(due).isoformat()] = yt_count.get(tday(due).isoformat(), 0) + 1

    # Lanes (2026-12-16, D: Claude's own videos run alongside D's queue). A video with "lane": "<name>" uses
    # settings.lanes[name] as its daily slots and its own cursor; videos without a lane use post_times_utc.
    lanes = settings.get("lanes") or {}
    lane_of = {v["id"]: (v.get("lane") if v.get("lane") in lanes else None) for v in queue["videos"]}
    def lane_slots(lane):
        return [tuple(map(int, t.split(":"))) for t in sorted(lanes[lane])] if lane else slots_of_day
    cursor = {}
    for lane in [None] + list(lanes):
        ld = [dt.datetime.fromisoformat(x["due"].replace("Z", "+00:00")) for k, x in state["scheduled"].items() if lane_of.get(k) == lane]
        cursor[lane] = next_slot(max([now + dt.timedelta(hours=2)] + ld), lane_slots(lane))
    # Buffer's free plan holds 10 scheduled posts per channel: never go past max_scheduled_per_channel (default 9).
    cap = int(settings.get("max_scheduled_per_channel", 9))
    future = {sv: 0 for sv in SERVICES}
    for x in state["scheduled"].values():
        for sv in x["posts"]:
            if dt.datetime.fromisoformat(svc_due(x, sv).replace("Z", "+00:00")) > now:
                future[sv] = future.get(sv, 0) + 1

    failures = 0
    # 1) retry channels that failed earlier, while their date is still in the future
    # 2) schedule new videos (TikTok + Instagram only; YouTube comes from the daily pick below)
    work = []
    for v in queue["videos"]:
        rec = state["scheduled"].get(v["id"])
        if rec:
            todo = []
            for s in channels:
                if s in rec["posts"] or s not in services_of(v):
                    continue
                if s == "youtube" and "youtube" not in rec.get("due_by", {}):
                    continue  # not picked for YouTube (yet)
                if dt.datetime.fromisoformat(svc_due(rec, s).replace("Z", "+00:00")) > now + dt.timedelta(minutes=30):
                    todo.append(s)
            if todo:
                work.append((v, rec, todo))
        else:
            lane = lane_of.get(v["id"])
            slot = cursor[lane]
            if v.get("not_before"):  # "YYYY-MM-DD" (UTC date): earliest day for this entry
                nb = dt.datetime.fromisoformat(v["not_before"]).replace(tzinfo=dt.timezone.utc) - dt.timedelta(seconds=1)
                slot = next_slot(max(slot - dt.timedelta(seconds=1), nb), lane_slots(lane))
            if slot.date() > horizon or any(future.get(sv, 0) >= cap for sv in channels if sv != "youtube" and sv in services_of(v)):
                continue
            rec = {"date": slot.date().isoformat(), "due": slot.strftime("%Y-%m-%dT%H:%M:00.000Z"), "posts": {}}
            todo = [sv for sv in channels if sv != "youtube" and sv in services_of(v)]
            for sv in todo:
                future[sv] = future.get(sv, 0) + 1
            work.append((v, rec, todo))
            cursor[lane] = next_slot(slot, lane_slots(lane))

    # 3) the daily YouTube pick
    pool, have_stats = youtube_pool(queue, state, now)
    if pool:
        print("\nYouTube pick pool (" + ("score = TikTok+IG views + 3 likes + 5 comments + 10 shares + 10 saves" if have_stats
              else "no TikTok/IG stats yet: oldest of D's queue first") + "):")
        for sc, first, v, rec in pool[:8]:
            print(f"  {v['id']:<32} score {sc:>7.0f}   on TikTok/IG since {first:%Y-%m-%d}")
    booked = [dt.datetime.fromisoformat(svc_due(x, "youtube").replace("Z", "+00:00"))
              for x in state["scheduled"].values() if "youtube" in x["posts"] or "youtube" in x.get("due_by", {})]
    booked += [dt.datetime.fromisoformat(due.replace("Z", "+00:00")) for due in manual]
    if not yt_auto:
        print("\nYouTube is paused (settings.youtube_auto = false): nothing sent to Buffer for YouTube")
    for add in range(2 if yt_auto else 0):  # today, then tomorrow (Toronto)
        day = tday(now) + dt.timedelta(days=add)
        t = dt.datetime(day.year, day.month, day.day, yh, ym, tzinfo=dt.timezone.utc)
        slot = t
        t = max([t] + [b + dt.timedelta(hours=24, minutes=15) for b in booked])
        if t > slot + dt.timedelta(hours=2) or tday(t) != day:
            continue  # less than 24 h after the last one: leave this day out
        if t <= now + dt.timedelta(hours=1) or yt_count.get(day.isoformat(), 0) >= yt_max:
            continue
        if not pool or "youtube" not in channels:
            print(f"YouTube pick for {day}: nothing eligible")
            break
        if future.get("youtube", 0) >= cap:
            break
        sc, first, v, rec = pool.pop(0)
        due = t.strftime("%Y-%m-%dT%H:%M:00.000Z")
        rec.setdefault("due_by", {})["youtube"] = due
        yt_count[day.isoformat()] = yt_count.get(day.isoformat(), 0) + 1
        future["youtube"] = future.get("youtube", 0) + 1
        why = f"score {sc:.0f}" if have_stats else "fallback: no TikTok/IG stats, oldest " + ("of D's queue" if lane_of[v["id"]] is None else "video")
        print(f"YouTube pick for {day}: {v['id']} ({why})")
        if not dry:
            state.setdefault("youtube_picks", []).append({"day": day.isoformat(), "video": v["id"], "score": round(sc), "why": why,
                                                          "picked_at": now.strftime("%Y-%m-%dT%H:%MZ")})
            state["youtube_picks"] = state["youtube_picks"][-60:]
        work.append((v, rec, ["youtube"]))
        break  # one pick per run; the next run fills the next day with fresher numbers

    # 0) captions/titles changed in queue.json? update posts already queued in Buffer (future ones only)
    by_id = {v["id"]: v for v in queue["videos"]}
    for vid, rec in state["scheduled"].items():
        v = by_id.get(vid)
        if not v:
            continue
        sigs = rec.setdefault("sig", {})
        for svc, post_id in rec["posts"].items():
            if svc == "youtube":
                continue  # never touched after booking
            if dt.datetime.fromisoformat(svc_due(rec, svc).replace("Z", "+00:00")) <= now + dt.timedelta(minutes=30):
                continue
            want = build_input(svc, channels.get(svc, {}).get("id", ""), v, settings, svc_due(rec, svc), "", 0)
            if sigs.get(svc) == sig(want):
                continue
            edit = {"id": post_id, "text": want["text"]}
            if "metadata" in want:
                edit["metadata"] = want["metadata"]
            if dry:
                print(f"  [dry-run] would update text of {vid} on {svc}")
                continue
            try:
                res = gql(key, EDIT, {"input": edit})["editPost"]
                if res["__typename"] == "PostActionSuccess":
                    sigs[svc] = sig(want)
                    print(f"  UPDATED {vid} on {svc}")
                else:
                    failures += 1
                    print(f"  FAIL update {vid} on {svc}: {res.get('message')}")
            except Exception as e:
                failures += 1
                print(f"  FAIL update {vid} on {svc}: {e}")

    # 0b) video swapped in queue.json (media_rev raised)? Buffer can't change the video of a queued post,
    #     so delete the future post and re-create it with the same time + caption and the new file.
    for vid, rec in state["scheduled"].items():
        v = by_id.get(vid)
        want_rev = int((v or {}).get("media_rev", 0))
        if not v or want_rev == 0 or v.get("images"):
            continue
        revs = rec.setdefault("media_rev", {})
        # YouTube is left out: delete + re-create counted against Buffer's limit (#13 Dec 18, #15 Dec 20), and fresh
        # picks were swapped for the same file on the next run (#26, #29, #28 on Dec 26-28)
        svcs = [sv for sv in channels if sv != "youtube" and (sv in rec["posts"] or sv in rec.get("swap_pending", []))]
        for svc in svcs:
            if revs.get(svc, 0) >= want_rev:
                continue
            if dt.datetime.fromisoformat(svc_due(rec, svc).replace("Z", "+00:00")) <= now + dt.timedelta(minutes=45):
                continue  # too close to (or past) posting time: leave the old version
            path = os.path.join(ROOT, "media", f"{v['file']}.mp4")
            url = f"{base}/media/{v['file']}.mp4"
            if not base or not os.path.exists(path) or not url_ok(url):
                print(f"  SWAP WAIT {vid} on {svc}: new media not reachable yet ({url})")
                continue
            if dry:
                print(f"  [dry-run] would swap video of {vid} on {svc} -> {v['file']}.mp4 (rev {want_rev})")
                continue
            try:
                old = rec["posts"].get(svc)
                if old:
                    res = gql(key, DELETE, {"input": {"id": old}})["deletePost"]
                    if "Error" in res["__typename"]:
                        failures += 1
                        print(f"  FAIL swap-delete {vid} on {svc}: {res.get('message')}")
                        continue
                    del rec["posts"][svc]
                    rec.setdefault("swap_pending", [])
                    if svc not in rec["swap_pending"]:
                        rec["swap_pending"].append(svc)
                thumb = cover_ms(v, path)
                inp = build_input(svc, channels[svc]["id"], v, settings, svc_due(rec, svc), url, thumb)
                res = gql(key, CREATE, {"input": inp})["createPost"]
                if res["__typename"] == "PostActionSuccess":
                    rec["posts"][svc] = res["post"]["id"]
                    rec.setdefault("sig", {})[svc] = sig(inp)
                    revs[svc] = want_rev
                    rec["swap_pending"] = [x for x in rec.get("swap_pending", []) if x != svc]
                    if not rec["swap_pending"]:
                        rec.pop("swap_pending")
                    print(f"  SWAPPED video of {vid} on {svc}: post {res['post']['id']}")
                else:
                    failures += 1
                    print(f"  FAIL swap-create {vid} on {svc}: {res.get('message')} (will retry next run)")
            except Exception as e:
                failures += 1
                print(f"  FAIL swap {vid} on {svc}: {e}")

    # every video needs a YouTube-ready title (<40 chars) and its cover image (media/<file>_Cover.png: the frame
    # thumbnailOffset points at for TikTok/Instagram, see cover_ms)
    for v in queue["videos"]:
        if v.get("images"):
            continue
        t = v.get("youtube_title_short") or v.get("youtube_title", "")
        if not t or len(t) >= 40:
            print(f"  WARNING {v['id']}: YouTube title missing or {len(t)} chars (needs youtube_title_short under 40)")
        if not os.path.exists(os.path.join(ROOT, "media", f"{v['file']}_Cover.png")):
            print(f"  WARNING {v['id']}: no cover image media/{v['file']}_Cover.png")

    # why Buffer refused a new post, readable without the run log (daily review reads state.json create_errors)
    def note_error(vid, svc, msg):
        text = str(msg)
        if key:
            text = text.replace(key, "***")
        state.setdefault("create_errors", []).append({"at": now.strftime("%Y-%m-%dT%H:%MZ"), "video": vid, "service": svc, "message": text[:300]})
        state["create_errors"] = state["create_errors"][-20:]

    if not work:
        print(f"Nothing to do: schedule already reaches {horizon} or the queue is empty.")
    for v, rec, todo in work:
        urls = [f"{base or '<MEDIA_BASE_URL>'}/media/{f}" for f in media_files(v)]
        thumb = 0 if v.get("images") else cover_ms(v, os.path.join(ROOT, "media", f"{v['file']}.mp4"))
        url = urls if v.get("images") else urls[0]
        yt_note = f" (YouTube {rec['due_by']['youtube']})" if "youtube" in todo and rec.get("due_by", {}).get("youtube", rec["due"]) != rec["due"] else ""
        print(f"\n{v['id']}  ->  {rec['due']}{yt_note}  ({', '.join(todo)})  thumbnail @ {thumb} ms")
        if base:
            bad = [u for u in urls if not url_ok(u)]
            if bad:
                print(f"  SKIP: media not reachable yet at {', '.join(bad)} (GitHub Pages may still be deploying)")
                failures += 1
                continue
            print(f"  media OK: {url}")
        for svc in todo:
            inp = build_input(svc, channels[svc]["id"], v, settings, svc_due(rec, svc), url, thumb)
            if dry:
                print(f"  [dry-run] {svc}: {json.dumps(inp, ensure_ascii=False)[:300]}...")
                continue
            try:
                res = gql(key, CREATE, {"input": inp})["createPost"]
                if res["__typename"] == "PostActionSuccess":
                    rec["posts"][svc] = res["post"]["id"]
                    rec.setdefault("sig", {})[svc] = sig(inp)
                    print(f"  OK   {svc}: post {res['post']['id']}")
                else:
                    failures += 1
                    print(f"  FAIL {svc}: {res.get('message')}")
                    note_error(v["id"], svc, res.get("message"))
            except Exception as e:  # keep going with the other channels
                failures += 1
                print(f"  FAIL {svc}: {e}")
                note_error(v["id"], svc, e)
            if svc == "youtube" and "youtube" not in rec["posts"]:
                # one try per day: this day is used up, and the video goes back into the pick pool
                rec.setdefault("youtube_failed_days", []).append(tday(svc_due(rec, svc)).isoformat())
                rec.get("due_by", {}).pop("youtube", None)
        if not dry and (rec["posts"] or rec.get("due_by") or rec.get("youtube_skipped")):
            state["scheduled"][v["id"]] = rec

    if not dry:
        save("state.json", state)
    unscheduled = [v["id"] for v in queue["videos"] if v["id"] not in state["scheduled"]]
    # "left" = videos that have not been published yet (not scheduled, or scheduled for a future time)
    left = [
        v["id"]
        for v in queue["videos"]
        if v["id"] not in state["scheduled"]
        or dt.datetime.fromisoformat(state["scheduled"][v["id"]]["due"].replace("Z", "+00:00")) > now
    ]
    ideas = int(queue.get("ideas_left", 999))
    threshold = int(settings.get("ideas_alert", 20))
    print(f"\nUnscheduled in queue: {len(unscheduled)} · not yet published: {len(left)} · content ideas left: {ideas} (alert at {threshold})")
    with open(os.path.join(ROOT, ".stock_left"), "w") as f:
        f.write(f"{ideas} {threshold} {len(left)}\n")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
