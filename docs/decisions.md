# Decisions

Each real choice: what, options, why, evidence.

## 1. Read the embedded JSON, not the HTML or an internal API (2026-12-14)

- **Options:** parse the rendered HTML cards; call the site's internal search API; read `<script id="__NEXT_DATA__">` from the normal category page.
- **Chosen:** `__NEXT_DATA__`.
- **Why:** it is the same public page a browser gets, it already holds structured fields (price, size, coordinates, location tree), and `robots.txt` allows category pages with a standalone `?page=N` while it disallows `/search` and filtered URLs.
- **Evidence:** `robots.txt` fetched 14 Dec 2026 (`Allow: *?page=*`, `Disallow: *?*page=*&*`). One page gives 25 `property` items plus about 10 `project` / `project_unit` items.

## 2. Personal data is never read, not removed afterwards (2026-12-14)

- **Options:** save the whole item and drop columns later; pick only the wanted fields while parsing.
- **Chosen:** pick fields while parsing. Agent, contact options, emails, phones, titles and descriptions never reach memory structures that are written to disk. Broker and developer *company* names are kept.
- **Why:** nothing personal can leak through a staging file, a log or a forgotten column.
- **Evidence:** `test_no_agent_fields_or_phone_numbers_in_output` puts fake agent details into a page and checks every parquet, staging and report file.

## 3. Failure rules (2026-12-14)

- **What:** 429, 403, 5xx, network errors and unreadable pages (a 200 without listing data, such as a challenge page) all count as failures. The same page is retried after 30, 60, 120 s (longer if the site sends `Retry-After`, up to 15 min). After 3 retries the category is skipped. Five failures in a row, across pages and categories, stop the run. Only a good page resets the count.
- **Why 403 is retried at all:** the brief says to back off on 403; it is still counted, so a real block ends the run within five tries (about 4 minutes) instead of hammering.
- **404 / redirect:** not retried (it will not change), counted, category skipped. A redirect means the category does not exist on the site.

## 4. VPN: a container beside the scraper, read-only for the scraper (2026-12-14)

- **Options:** NordVPN client on the host; NordVPN's own client in a container; gluetun container with the scraper sharing its network.
- **Chosen:** gluetun (`network_mode: service:vpn`), started for the run and removed after it.
- **Why:** the host and the other stacks keep their normal network; gluetun's firewall means no request leaves outside the VPN; it reconnects by itself. The scraper only reads `GET /v1/vpn/status` and waits (up to 15 min, then stops and reports).
- **Rule kept:** the VPN is for reliability, not for getting around limits. Waiting for the VPN touches neither the failure count nor a backoff wait, so a new server never buys a fresh start (`test_vpn_change_does_not_reset_failures_or_shorten_backoff`). One fixed server is the default suggestion (`NORDVPN_HOSTNAME`); no scheduled server rotation was built.
- **Not yet proven:** the VPN container has not been run here (no NordVPN credentials on hand). Compose file validated only.

## 5. Checkpoint per page, parquet per category (2026-12-14)

- **What:** each fetched page is appended to a staging JSONL, then the checkpoint is saved. When a category ends (or the run stops) the staged rows are deduplicated on `id` and written as one parquet file. A run that finds an unfinished checkpoint up to 6 days old continues that snapshot under its original `snapshot_date`.
- **Why:** a crash loses at most one page; listings that move between pages while paging are stored once.
- **Limit:** deduplication is within a category file. The categories do not overlap (area × type × buy/rent), so the same `id` in two files would be a site quirk; `validate.py` should check it.

## 6. Projects go to their own dataset (2026-12-14)

- **What:** `project` and `project_unit` rows are written to `data/raw/pf_projects/…`, not next to the listings.
- **Why:** different columns; keeps `data/raw/pf/` one clean table for DuckDB. `project_unit` sizes have no unit on the page, so `size_unit` is left empty there instead of guessed.

## 7. Area list (2026-12-14)

- **What:** 10 areas, 34 categories. Left out because the site has none: villas for sale in Downtown, Business Bay, JLT, Arjan; villas for rent in Business Bay, JLT.
- **Evidence:** trial run 14 Dec 2026, those URLs answered 301 to the generic Dubai page.

## 8. Project rows get the same location columns as listings (2026-12-14)

- **What:** the site gives a project's location as one string ("Dubai,Jumeirah Village Circle,District 11,Beverly Crown"). The scraper now splits it into `community`, `sub_community`, `tower`, the same columns the listings have. `project` rows come without coordinates; they take `lat`/`lon` from a `project_unit` row of the same project anywhere in the snapshot. `coords_source` says which: `page` (given by the site) or `project_unit` (filled).
- **Options:** leave both to the cleaning SQL; do them in the scraper.
- **Why:** less cleaning later, and projects join to listings and DLD areas by `community` straight away. `location_full_name` is kept so the split can be checked.
- **Evidence:** on the trial data (142 project rows) `community` is filled on all rows; coordinates went from 56 to 116 rows. The rest have no unit row to borrow from.
- **Limit:** the split assumes commas only separate levels. A place name containing a comma would be split wrongly; none seen so far.

## 9. First pages first, so the run can say how long it will take (2026-12-14)

- **What:** a run fetches page 1 of every category before any page 2. Each first page carries the category's page count, so after about 3 minutes the total is known and the plan (pages, time left, finish time) is sent; progress messages then show percent done and time left.
- **Options:** estimate from last week's report; fetch first pages up front.
- **Why:** no extra requests (those pages are needed anyway and are saved as normal), and the number is this week's, not last week's.
- **How time left is worked out:** pages to go × 5 s (the planned pace) until 20 pages are in, then × the measured seconds per page of this run, which includes backoff and VPN waits. Page counts drift a little during a run, so it is "about".
- **Side effect:** a run stopped early leaves many categories with only their first page saved; resume continues each from page 2.

## 10. The VPN is optional and off by default (2026-12-14)

- **What:** the scheduled run uses `deploy/docker-compose.yml` alone (normal connection). The NordVPN container moved to `deploy/docker-compose.vpn.yml`, added with a second `-f` when wanted. This replaces the default in decision 4; the scraper-side rules there are unchanged.
- **Why:** tested from the home server. The login is accepted and the tunnel comes up, but no traffic passes (the container's health check times out and it restarts the connection in a loop). A VPN that cannot carry traffic makes the run less reliable, which is the opposite of its purpose.
- **Also:** a VPN does not make a scraper more welcome; pace and manners do. A shared VPN address is more likely to be challenged than an ordinary one, and changing address after a block would be evading it, which this project does not do. Trial runs on the normal connection had no blocks.
- **Found on the way:** inline comments after a value in `.env` are read as part of the value; comments now sit on their own lines. The VPN container's built-in server list only knows ae54–ae61 by name, so newer servers (ae71, ae72) cannot be pinned by name without updating its list.

## 11. Two 403s in a row stop the run (2026-12-14)

- **What:** a 429 or a server error means "slow down" and is retried with backoff (decision 3). A 403 means "no". One 403 is retried once after 30 s in case it was a blip; a second in a row stops the whole run and reports it.
- **Why:** if the site refuses access, the right response is to stop and find out why, not to keep trying.
