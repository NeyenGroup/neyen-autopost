"""YouTube Shorts uploaded by hand in YouTube Studio (D, 2026-12-31), while Buffer Free can't post to YouTube.

  python youtube_next.py                      open days in the next 3 (Toronto) and what to upload for each
  python youtube_next.py --log DATE ID URL    record an upload scheduled in Studio (DATE = YYYY-MM-DD, 5 pm Toronto)

Uploads are logged in state.json "youtube_manual"; schedule.py never picks those videos again and counts their day.
No network, no Buffer key.
"""
import datetime as dt
import re
import sys

import schedule as s

DAYS = 3


def main(argv):
    queue, state = s.load("queue.json", None), s.load("state.json", None)
    st, now = queue["settings"], dt.datetime.now(dt.timezone.utc)
    log = state.setdefault("youtube_manual", [])
    due_of = lambda day: f"{day}T{st.get('youtube_time_utc', '22:00')}:00.000Z"
    if argv[:1] == ["--log"]:
        day, vid, url = argv[1:]
        dt.date.fromisoformat(day)
        v = next(v for v in queue["videos"] if v["id"] == vid)
        assert re.fullmatch(r"https://(www\.)?youtube\.com/shorts/[\w-]{11}", url), "URL must look like https://youtube.com/shorts/XXXXXXXXXXX"
        assert vid not in [m["video"] for m in log], f"{vid} is already logged"
        assert day not in [m["date"] for m in log], f"{day} already has an upload (1 a day)"
        log.append({"date": day, "due": due_of(day), "video": vid, "title": v.get("youtube_title_short") or v["youtube_title"],
                    "url": url, "logged_at": now.strftime("%Y-%m-%dT%H:%MZ")})
        log.sort(key=lambda m: m["date"])
        s.save("state.json", state)
        print("logged", log[-1] if log[-1]["video"] == vid else vid)
        return
    today = s.tday(now)
    taken = {m["date"] for m in log} | {s.tday(r.get("due_by", {}).get("youtube") or r["due"]).isoformat()
                                        for r in state["scheduled"].values() if "youtube" in r["posts"]}
    days = []
    for i in range(DAYS + 1):
        day = (today + dt.timedelta(days=i)).isoformat()
        if dt.datetime.fromisoformat(due_of(day).replace("Z", "+00:00")) > now + dt.timedelta(hours=1):
            days.append(day)
    days = days[:DAYS]
    for day in days:
        if day in taken:
            print(f"{day}: already has a Short")
    free = [d for d in days if d not in taken]
    pool, have_stats = s.youtube_pool(queue, state, now, by_hand=True)
    for day, (score, first, v, rec) in zip(free, pool):
        tags = " ".join(x for x in (v.get("extra_tags", ""), st.get("hashtags", "")) if x).strip()
        print(f"\n=== {day} 5:00 PM Toronto: {v['id']} (score {score:.0f}{'' if have_stats else ', no stats: oldest first'})\n"
              f"FILE  {v['file']}\nTITLE {v.get('youtube_title_short') or v['youtube_title']}\nDESCRIPTION\n{v['caption']}\n\n{tags}")
    if len(pool) < len(free):
        print(f"\nOnly {len(pool)} eligible videos for {len(free)} open days")
    if not free:
        print("Nothing to upload: all of the next", DAYS, "days are covered")


if __name__ == "__main__":
    main(sys.argv[1:])
