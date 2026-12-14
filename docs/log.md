# Log

Three lines per working day: did · found · next.

## 2026-12-14

- **Did:** built the Property Finder weekly snapshot (`scraper/pf_scraper.py`), 20 tests, Docker image, VPN + scraper compose stack, systemd timer for Sundays 02:00 Dubai time. Trial run on the real site: page 1 of every category, 34 pages, 765 listings, 142 project rows, no blocks.
- **Found:** the 34 categories are about 3,990 pages, so a full snapshot is about 5 hours at 3–5 s a page (JVC rent alone is 581 pages). Six villa categories do not exist on the site (the URL redirects) and were removed. `price_per_area` is empty on every rent listing, `last_refreshed_at` is empty everywhere, `completion_status` is an empty string on rent listings.
- **Later the same day:** own Telegram bot set up and tested; project rows now have community / sub-community / tower columns and borrow coordinates from unit rows.
- **Evening:** start / plan / progress Telegram messages with time left (first pages of every category are fetched first). Timer installed. VPN container tested: tunnel carried no traffic, so the VPN became optional and the schedule runs without it.
- **Night:** first full snapshot started 21:29 (3,991 pages). Repository published. Added the Telegram command listener (`/stats`, `/last`) and a status file the run writes for it.
- **Next:** first full snapshot on Sunday 20 Dec; then `ingest/dld_download.py` and `ingest/validate.py`.
