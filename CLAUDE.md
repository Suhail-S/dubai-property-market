# Dubai Property Market: project context

Portfolio project by Suhail Sabrah. Goal: show end-to-end data analyst work on real, messy,
public data, paired with the PL-300 (Power BI Data Analyst) certificate.

What it answers: where Dubai property prices are rising, what is good value, how asking prices
compare with what actually sold, rental yield by area, and the off-plan pipeline.

## Data sources

| Source | What | Frequency |
|---|---|---|
| DLD transactions (Dubai Pulse `dld_transactions-open`) | Actual sales and mortgages: ground truth | Monthly |
| DLD rent contracts (Ejari) | Actual rents, for yield | Monthly |
| DLD projects (`dld_projects-open`) | Developer, expected start/end dates, status | Monthly snapshot |
| Property Finder listing pages | Asking prices/rents, what is on the market | Weekly |

## Scraping rules (do not weaken these)

- One request at a time, random 3–5 s between requests, 30 s timeout.
- User-Agent: `DubaiPropertyResearch/1.0 (+https://github.com/Suhail-S/dubai-property-market)`.
- Only plain category pages and `?page=N` (what robots.txt allows). No filters, no detail pages.
- On 429, 403 or 5xx: back off (30 s, 60 s, 120 s). After five consecutive failures, or two 403s in a row, stop the run and report it.
- A block is an answer, not an obstacle: never change address, User-Agent or pace to get past one.
- Keep no personal data: no agent names, phones, emails. Broker and developer company names are kept.
- The scheduled run uses the server's normal connection. An optional NordVPN container exists
  (`deploy/docker-compose.vpn.yml`); if used, it is for reliability only and the scraper does not control it.
- Requests pause while the VPN switches or reconnects.
- A VPN change must never reset error counters or backoff timers.

## Repo layout

```
config/areas.yaml          category URLs to scrape (buy/rent × apartments/villas × area)
scraper/pf_scraper.py      Property Finder weekly snapshot
scraper/notify.py          Telegram messages + node-exporter metrics file
scraper/bot.py             Telegram commands (/stats, /last); read-only, runs on its own
ingest/dld_download.py     DLD files (monthly)                      (not built yet)
ingest/validate.py         checks → docs/data_quality.md            (not built yet)
sql/staging.sql            DuckDB cleaning                          (not built yet)
powerbi/                   .pbip project                            (not built yet)
web/                       summary JSON for the portfolio site      (not built yet)
tests/                     pytest; fixture has personal data stripped (tests/make_fixture.py)
docs/log.md, docs/decisions.md, docs/data_quality.md, docs/media/
deploy/                    Dockerfile, docker-compose.yml (scraper), docker-compose.vpn.yml (optional NordVPN), systemd service + timer
data/                      git-ignored
```

## Commands

```
.venv/bin/python -m pytest -q                                  # tests (no network)
.venv/bin/python -m scraper.pf_scraper --max-pages 1 --data-dir /tmp/pf-trial   # small trial
sudo systemctl start pf-scraper.service                        # full run now
```

## Documentation habits

- `docs/log.md`: three lines per working day: did · found · next.
- `docs/decisions.md`: each real choice: what, options, why, evidence.
- `docs/data_quality.md`: written by `validate.py`.
