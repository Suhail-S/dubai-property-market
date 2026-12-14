# Dubai Property Market

Where are Dubai property prices rising, what is good value, how do asking prices compare with
what actually sold, what is the rental yield by area, and what is in the off-plan pipeline?

An end-to-end analysis on real, messy, public data: Dubai Land Department records (what sold,
what rented) next to a weekly snapshot of asking prices from Property Finder, cleaned in DuckDB
and reported in Power BI.

## If you run a site this project reads

You may have found this page from the `DubaiPropertyResearch` User-Agent in your logs. This is a
personal, non-commercial portfolio project by one data analyst (Suhail Sabrah, Dubai), built to
practise and show analysis work alongside the Power BI PL-300 certificate.

- **What it does:** once a week it reads public category pages (the same pages any visitor sees)
  and keeps area-level facts about listings: price, size, bedrooms, location, listing date. The
  output is aggregate charts such as median asking price per area compared with DLD sale prices.
- **What it does not do:** no personal data (agent names, phone numbers and emails are never
  stored), no photos or descriptions, no detail pages, no logins, no republishing or resale of
  listings, and the raw data is not shared; it stays on one home server and is not in this repository.
- **How it behaves:** one request every 3–5 seconds, once a week, at 02:00 on a Sunday (Dubai time),
  only on URLs your `robots.txt` allows, always with the User-Agent above. It never changes
  address or identity to get around a limit. If you answer 429 it slows down; if you answer 403
  twice it stops.
- **If you would like it to stop or change:** [open an issue](https://github.com/Suhail-S/dubai-property-market/issues)
  or block the User-Agent. Either will be respected, and an issue will get a reply.

**Status:** the weekly Property Finder snapshot is built and tested. DLD ingest, cleaning SQL and
the Power BI report come next.

## Data sources

| Source | What | Frequency |
|---|---|---|
| DLD transactions (Dubai Pulse) | Actual sales and mortgages: ground truth | Monthly |
| DLD rent contracts (Ejari) | Actual rents, for yield | Monthly |
| DLD projects | Developer, expected dates, status | Monthly snapshot |
| Property Finder listing pages | Asking prices and rents | Weekly |

## The Property Finder snapshot

`scraper/pf_scraper.py` reads the category pages listed in `config/areas.yaml` (10 areas, buy and
rent, apartments and villas) and saves one parquet file per category per week:

```
data/raw/pf/snapshot_date=YYYY-MM-DD/<area>_<buy|rent>.parquet            listings
data/raw/pf_projects/snapshot_date=YYYY-MM-DD/<area>_<buy|rent>.parquet   off-plan projects shown on the same pages
data/runs/<run_id>.json                                                   pages, listings, errors, duration
```

How it behaves towards the site:

- Identifies itself: `DubaiPropertyResearch/1.0 (+https://github.com/Suhail-S/dubai-property-market)`.
- Reads only what `robots.txt` allows: plain category pages and `?page=N`.
- One request at a time, 3–5 seconds apart.
- On 429, 403 or a server error it waits 30, 60, then 120 seconds. After five failures in a row,
  or two 403s in a row, it stops the whole run and reports it.
- Keeps no personal data: agent names, phone numbers and emails are never read from the page.
- An interrupted run resumes at the last completed page of the same snapshot.

### Run it

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q                                     # tests, no network needed
.venv/bin/python -m scraper.pf_scraper --max-pages 1 --data-dir /tmp/pf-trial    # small trial
.venv/bin/python -m scraper.pf_scraper                            # full snapshot (several hours)
```

### On the home server

A small stack of its own (`deploy/docker-compose.yml`). A systemd timer starts it on Sundays at
02:00 Dubai time and the container is removed when the run ends. It runs on the server's normal
connection.

1. Create a private `.env` file in the project folder (it is git-ignored) with:
   ```
   TELEGRAM_BOT_TOKEN=
   TELEGRAM_CHAT_ID=
   PF_PROGRESS_MINUTES=30
   PF_DATA_DIR=/path/to/data
   ```
   Telegram is optional. To use it: create a bot with @BotFather, put its token in `.env`, send the
   bot any message, then run `.venv/bin/python -m scraper.notify setup` (it saves your chat id and
   sends a test). Keep comments on their own lines: text after a value is read as part of it.
2. `sudo deploy/install.sh` installs and enables the timer.
3. `sudo systemctl start pf-scraper.service` runs it once now; `journalctl -u pf-scraper -f` follows it.
4. `docker compose -f deploy/docker-compose.bot.yml --env-file .env up -d --build` starts the Telegram
   command listener: `/stats` shows how the current run is going, `/last` the last finished run. It
   only reads the data folder and answers only your chat.

**Optional VPN.** `deploy/docker-compose.vpn.yml` adds a NordVPN container
([gluetun](https://github.com/qdm12/gluetun)) and routes the scraper through it. It is for a stable
connection, not to get around limits: the scraper cannot change the VPN, it pauses while the VPN
reconnects, and a VPN change never resets the failure count or a backoff wait. It is off by
default: on the home server the tunnel carried no traffic, and a VPN adds nothing the pacing rules
do not already cover; see decision 10.

Every run first reads page 1 of each category, which tells it the total number of pages, then does
the rest. Telegram gets a message when a run starts, the plan (total pages, time left, expected finish
time), a silent progress update every 30 minutes (percent done, time left, categories
done, current page, pages, listings so far, speed, errors) and a summary when it ends. Each run also writes
`data/metrics/pf_scraper.prom` for Grafana. To show it in the existing node-exporter, add to the
`node-exporter` service in the lab stack:

```yaml
    command:
      - --collector.textfile.directory=/host/mnt/combined/projects/dubai-property-market/data/metrics
```

## Docs

- [docs/decisions.md](docs/decisions.md): each real choice and why.
- [docs/log.md](docs/log.md): three lines per working day.
- `docs/data_quality.md`: written by `ingest/validate.py` (not built yet).
