# NEYEN GROUP auto-poster

Free, fully automated posting of the "How Buildings Work" reels to Instagram, TikTok and YouTube.

- `media/` — post-ready videos (each ends on its cover for 0.6 s; that frame is used as the IG/TikTok thumbnail) + cover PNGs. Served publicly by GitHub Pages so Buffer can fetch them.
- `queue.json` — posting order, captions, YouTube titles, hashtags, post time, lookahead.
- `schedule.py` — runs daily in GitHub Actions; keeps the next `lookahead_days` scheduled in Buffer (1 video/day to all 3 channels).
- `state.json` — what has been scheduled (written by the workflow).

**Add a new batch:** copy the new `<Name>.mp4` (Post- version) and `<Name>_Cover.png` into `media/`, append entries to `queue.json`, commit, push. The next daily run picks them up.

**Pause:** disable the workflow in the Actions tab. **Test:** Actions → "Schedule posts in Buffer" → Run workflow → tick Dry run.
