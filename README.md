# Rome Trip Watcher (100% free)

Checks Wizz Air Kutaisi ⇄ Rome Fiumicino (2 people) and Booking.com Rome hotels 4× a day, emails bargains, shows a dashboard.

## Setup (≈15 min)
1. **GitHub**: push all files to `https://github.com/gchikovanii/Rome` (keep it **public**: unlimited free Actions minutes).
2. **Gmail app password**: Google Account → Security → turn on 2-Step Verification → search "App passwords" → create one → copy the 16 characters.
3. **Repo secrets** (repo → Settings → Secrets and variables → Actions → New repository secret):
   - `GMAIL_USER` = your Gmail address (the sender)
   - `GMAIL_APP_PASSWORD` = the 16-char app password (no spaces)
   - `NOTIFY_TO` = the address that should receive alerts
4. **Allow the bot to save results**: Settings → Actions → General → Workflow permissions → **Read and write permissions** → Save.
5. **First run**: Actions tab → enable workflows if asked → `price-check` → **Run workflow**. Check the log and `data/history.json`.
6. **Netlify**: Add new site → Import an existing project → GitHub → pick `Rome` → no build command, publish directory `.` → Deploy.

The dashboard already reads `https://raw.githubusercontent.com/gchikovanii/Rome/main/data/history.json`
(set in `index.html` as `DATA_URL`). Bot commits contain `[skip netlify]`, so they don't trigger deploys.

Schedule: 09:00, 14:00, 16:00 and 20:00 Tbilisi time (edit the cron in `.github/workflows/check.yml`).
Thresholds, dates and filters: `config.json`.

## If a check fails
Wizz Air and Booking.com sometimes block cloud-server IPs. Download the `debug-screens` artifact from the failed run to see what happened.

Fallback: run it from your own PC (home IP, still free). In **cmd.exe**, from the repo folder:
```
pip install -r checker\requirements.txt
python -m playwright install chromium
set "GMAIL_USER=you@gmail.com"
set "GMAIL_APP_PASSWORD=xxxxxxxxxxxxxxxx"
python checker\check.py
git add data && git commit -m "price check [skip netlify]" && git pull --rebase && git push
```
Put those lines in a `.bat` file and schedule it 4× a day with Windows Task Scheduler. Then disable the GitHub workflow (Actions → price-check → ⋯ → Disable workflow) so the two don't clash.
