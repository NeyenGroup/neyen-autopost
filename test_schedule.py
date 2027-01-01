"""YouTube booking rules, tested against a fake Buffer (no network, no key, state.json untouched). Run: python test_schedule.py"""
import copy
import datetime as dt
import json
import os

import schedule as s

QUEUE = s.load("queue.json", None)
STATE = s.load("state.json", None)
OFF = "Automatic publishing to YouTube is not available on the Free plan right now."


class Clock(dt.datetime):
    t = None

    @classmethod
    def now(cls, tz=None):
        return cls.t


class Buffer:
    """Fake Buffer: records every write as (action, service, due)."""
    def __init__(self, refuse_youtube=False):
        self.calls, self.n, self.refuse, self.live, self.inputs = [], 0, refuse_youtube, {}, []
        self.edits = []

    def __call__(self, key, query, variables=None):
        i = (variables or {}).get("input", {})
        if "createPost" in query:
            svc = i["channelId"]
            self.calls.append(("create", svc, i["dueAt"]))
            self.inputs.append(i)
            if svc == "youtube" and self.refuse:
                return {"createPost": {"__typename": "InvalidInputError", "message": OFF}}
            self.n += 1
            self.live[f"p{self.n}"] = svc
            return {"createPost": {"__typename": "PostActionSuccess", "post": {"id": f"p{self.n}"}}}
        if "deletePost" in query:
            self.calls.append(("delete", self.live.get(i["id"], "?"), i["id"]))
            return {"deletePost": {"__typename": "DeletePostSuccess"}}
        if "editPost" in query:
            self.calls.append(("edit", self.live.get(i["id"], "?"), i["id"]))
            self.edits.append(i)
            return {"editPost": {"__typename": "PostActionSuccess", "post": {"id": i["id"]}}}
        return {"posts": {"edges": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}}

    def youtube(self):
        return [c for c in self.calls if c[1] == "youtube"]


def simulate(auto, days=10, refuse=False):
    q, box = copy.deepcopy(QUEUE), {"state": copy.deepcopy(STATE)}
    q["settings"]["youtube_auto"] = auto
    fake = Buffer(refuse)
    s.gql = fake
    s.get_channels = lambda key: {x: {"id": x, "name": x, "org": "o"} for x in s.SERVICES}
    s.url_ok = lambda url: True
    s.load = lambda name, default: q if name == "queue.json" else box["state"]
    s.save = lambda name, data: box.update(state=json.loads(json.dumps(data)))
    s.dt.datetime = Clock
    os.environ.update(BUFFER_API_KEY="test-key", MEDIA_BASE_URL="https://example.test", DRY_RUN="0")
    for d in range(days):
        for h, m in ((13, 10), (19, 0)):
            Clock.t = Clock(2027, 1, 1, h, m, tzinfo=dt.timezone.utc) + dt.timedelta(days=d)
            try:
                s.main()
            except SystemExit:
                pass
    return fake, box["state"]


def main():
    # 1. YouTube paused: not one YouTube call of any kind, TikTok/Instagram carry on, no stale picks left
    fake, st = simulate(False)
    assert not fake.youtube(), fake.youtube()
    assert any(c[1] == "tiktok" for c in fake.calls)
    assert not [k for k, r in st["scheduled"].items() if "youtube" in r.get("due_by", {}) and "youtube" not in r["posts"]]

    # 2. YouTube on: create only (never delete/edit), max 1 per Toronto day, always more than 24 h apart
    fake, _ = simulate(True)
    yt = fake.youtube()
    assert len(yt) >= 7, yt
    assert all(c[0] == "create" for c in yt), yt
    dues = [dt.datetime.fromisoformat(c[2].replace("Z", "+00:00")) for c in yt]
    assert len({s.tday(x) for x in dues}) == len(dues), dues
    assert all(b - a > dt.timedelta(hours=24) for a, b in zip(dues, dues[1:])), dues

    # 3. YouTube on but Buffer refuses: at most one try per posting day, no pile-up of retries
    fake, _ = simulate(True, refuse=True)
    days = [s.tday(c[2]) for c in fake.youtube()]
    assert len(days) == len(set(days)), days

    # 4. Shorts uploaded in YouTube Studio (youtube_manual): never picked again, and their days stay free of Buffer posts
    log = [{"date": f"2027-01-0{n}", "due": f"2027-01-0{n}T22:00:00.000Z", "video": v["id"]} for n, v in zip((2, 3, 4), QUEUE["videos"][-20:])]
    old, STATE["youtube_manual"] = STATE.get("youtube_manual", []), log
    fake, st = simulate(True)
    STATE["youtube_manual"] = old
    assert st["youtube_manual"] == log
    assert fake.youtube() and not {s.tday(c[2]).isoformat() for c in fake.youtube()} & {m["date"] for m in log}
    picked = [p["video"] for p in st["youtube_picks"] if p not in STATE["youtube_picks"]]
    assert not set(picked) & {m["video"] for m in log}, picked

    # 5. Stills and carousels ("images"): Instagram only, once each, as a feed post with its pictures in order, never early
    pics = [v for v in QUEUE["videos"] if v.get("images")]
    fake, st = simulate(True)
    for v in pics:
        mine = [i for i in fake.inputs if i["text"].startswith(v["caption"])]
        if v["id"] in STATE["scheduled"]:
            assert not mine, v["id"]
            continue
        assert [i["channelId"] for i in mine] == ["instagram"], (v["id"], mine)
        i = mine[0]
        assert [a["image"]["url"].rsplit("/", 1)[1] for a in i["assets"]] == v["images"] and len(v["images"]) <= 10
        assert all(a["image"]["metadata"]["altText"] for a in i["assets"])
        assert i["metadata"]["instagram"]["type"] == "post"
        assert i["dueAt"][:10] >= v.get("not_before", ""), i["dueAt"]
        assert all(os.path.exists(os.path.join(s.ROOT, "media", f)) for f in v["images"])
    assert all("video" in a for i in fake.inputs for a in i["assets"] if i.get("metadata", {}).get("instagram", {}).get("type") == "reel") if fake.inputs else True

    # 6. Instagram grid: reels follow settings.instagram_reels_on_grid, stills/carousels always show; booked posts edited at most once
    on_grid = QUEUE["settings"].get("instagram_reels_on_grid", True)
    for i in fake.inputs + fake.edits:
        ig = i.get("metadata", {}).get("instagram")
        if ig:
            assert ig["shouldShareToFeed"] is (on_grid if ig["type"] == "reel" else True), i
    edited = [i["id"] for i in fake.edits]
    assert len(edited) == len(set(edited)), edited
    print(f"\nedits: {len(edited)}, off-grid: {sum(i.get('metadata', {}).get('instagram', {}).get('shouldShareToFeed') is False for i in fake.edits)}")
    print("\nALL YOUTUBE AND IMAGE RULES OK")


if __name__ == "__main__":
    main()
