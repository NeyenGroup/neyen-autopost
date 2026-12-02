# One-time setup (about 20 minutes, all free)

You do steps 1–4 yourself. Each one is a sign-in or a terms screen I'm not allowed to complete for you. Tell me when each is done and I'll do the rest.

## 1. Make the social accounts "professional" (free)
- **Instagram:** Settings → Account type and tools → Switch to professional account (Creator or Business).
- **TikTok:** Settings → Account → Switch to Business account (or Creator).
- **YouTube:** any channel works. Make sure the channel exists for the NEYEN brand.

## 2. Buffer (free plan)
1. Sign up at buffer.com and choose the **Free** plan.
2. Connect 3 channels: **Instagram**, **TikTok**, **YouTube**.
3. Create the API key: go to **publish.buffer.com/settings/api** → Personal Access → **New Key**, name it "neyen-autopost". Copy it. You'll paste it into GitHub in step 4. Don't send it to me in chat.

## 3. GitHub (free)
1. Sign up at github.com, or use an existing account.
2. Create a **new public repository** named `neyen-autopost`, empty (no README).
3. Tell me the repo URL. I'll push the project from `C:\Claude\neyen-autopost`, and Git will open a browser window for you to sign in.

## 4. After the push (repo Settings)
1. **Settings → Pages:** Source = "Deploy from a branch", Branch = `main` / root → Save. Note the site URL, e.g. `https://<you>.github.io/neyen-autopost`.
2. **Settings → Secrets and variables → Actions:**
   - **Secrets** tab → New repository secret → Name `BUFFER_API_KEY`, Value = the key from step 2.3.
   - **Variables** tab → New repository variable → Name `MEDIA_BASE_URL`, Value = the Pages URL from 4.1 (no trailing slash).
3. **Actions** tab → enable workflows if asked.

## 5. First run (together)
- I trigger **Run workflow → Dry run** first, then a real run once you approve the list.
- After that it runs every day by itself. It keeps 7 days queued in Buffer, 1 video a day at 5 pm Toronto to all three platforms.

## Ongoing
- New batch approved → I add the videos and captions to `queue.json` and push. Nothing else to do.
- **Pause anytime:** GitHub → Actions → "Schedule posts in Buffer" → ⋯ → Disable workflow. Already-queued posts can be removed in Buffer.
