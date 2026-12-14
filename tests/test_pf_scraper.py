import json
import random
import re
from pathlib import Path

import httpx
import pyarrow.parquet as pq
import pytest

from scraper import pf_scraper as pf

FIXTURE = (Path(__file__).parent / "fixtures" / "pf_category_page.html").read_text(encoding="utf-8")
BASE = "https://www.propertyfinder.ae/en/buy/dubai/apartments-for-sale-jumeirah-village-circle.html"
AREA = {"name": "jvc-apartments", "url": BASE, "offering": "buy", "key": "jvc-apartments_buy"}


def page_html(page: int, pages: int, ids=None) -> str:
    """The fixture page, renumbered: its own ids on each page unless `ids` are given."""
    data = json.loads(pf.NEXT_DATA_RE.search(FIXTURE).group(1))
    sr = data["props"]["pageProps"]["searchResult"]
    sr["meta"].update(page=page, page_count=pages)
    props = [i for i in sr["listings"] if i["listing_type"] == "property"]
    for n, item in enumerate(props):
        item["property"]["id"] = str(ids[n]) if ids else f"{page}-{n}"
    sr["listings"] = props + [i for i in sr["listings"] if i["listing_type"] != "property"]
    return f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script></html>'


class Site:
    """A fake Property Finder: serves `pages` pages, or whatever `script` says for each request in turn."""

    def __init__(self, pages=3, script=None):
        self.pages, self.script, self.urls = pages, list(script or []), []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.urls.append(str(request.url))
        if self.script:
            step = self.script.pop(0)
            if isinstance(step, Exception):
                raise step
            if step != 200:
                return httpx.Response(step)
        return httpx.Response(200, text=page_html(int(request.url.params.get("page", 1)), self.pages))


def make_fetcher(site, gate=None):
    sleeps = []
    client = httpx.Client(transport=httpx.MockTransport(site))
    f = pf.Fetcher(client, sleep=sleeps.append, rng=random.Random(1), gate=gate or pf.VpnGate())
    return f, sleeps


def backoffs(sleeps):
    return [s for s in sleeps if s >= 30]


# ---------------------------------------------------------------- parsing

def test_parse_fields_and_row_count():
    meta, listings, projects = pf.parse_page(FIXTURE)
    assert pf.page_count(meta) == 422 and meta["per_page"] == 25
    assert len(listings) == 25
    assert len(projects) == 10 and {p["listing_type"] for p in projects} == {"project", "project_unit"}
    expected = set(pf.LISTING_SCHEMA.names) - {"snapshot_date", "source_url", "page", "scraped_at"}
    assert all(set(r) == expected for r in listings)
    first = listings[0]
    assert first["id"] == "171035511" and first["listing_id"]
    assert first["price_value"] == 1215000 and first["price_period"] == "sell"
    assert first["price_per_area"] == 1194 and first["size_value"] == 1017 and first["size_unit"] == "sqft"
    assert first["bedrooms"] == "1" and first["property_type"] == "Apartment"
    assert first["community"] == "Jumeirah Village Circle" and first["sub_community"] == "District 12"
    assert first["tower"] == "AB Cavalier" and 24 < first["lat"] < 26 and 54 < first["lon"] < 56
    assert first["is_price_drop"] is True and first["is_verified"] is True
    assert first["broker_name"] and first["details_path"].startswith("/en/plp/buy/")
    proj = next(p for p in projects if p["listing_type"] == "project")
    assert proj["developer_name"] and proj["price_from"] > 0 and proj["handover_date"] and "down_payment" in proj["payment_plan"]
    unit = next(p for p in projects if p["listing_type"] == "project_unit")
    assert unit["project_id"] and unit["price_from"] <= unit["price_to"] and unit["handover_date"]


def test_project_location_is_split_like_listings():
    assert pf.split_location("Dubai,Jumeirah Village Circle,District 11,Beverly Crown") == {
        "community": "Jumeirah Village Circle", "sub_community": "District 11", "tower": "Beverly Crown"}
    assert pf.split_location("Dubai,Arjan,Ashley Hills") == {"community": "Arjan", "sub_community": None, "tower": "Ashley Hills"}
    assert pf.split_location("Dubai,Dubai Marina") == {"community": "Dubai Marina", "sub_community": None, "tower": None}
    assert pf.split_location("Dubai,JVC,District 12,Maison Elysee,Maison Elysee 2")["sub_community"] == "District 12 > Maison Elysee"
    assert pf.split_location(None) == {"community": None, "sub_community": None, "tower": None}
    _, _, projects = pf.parse_page(FIXTURE)
    assert all(p["community"] == "Jumeirah Village Circle" and p["tower"] for p in projects)


def test_project_coordinates_filled_from_units_across_categories(tmp_path):
    def page(with_unit):
        data = json.loads(pf.NEXT_DATA_RE.search(page_html(1, 1)).group(1))
        sr = data["props"]["pageProps"]["searchResult"]
        project = next(i for i in sr["listings"] if i["listing_type"] == "project")
        unit = next(i for i in sr["listings"] if i["listing_type"] == "project_unit")
        unit["project_unit"]["project_id"] = project["project"]["id"]
        unit["project_unit"]["location"]["coordinates"] = {"lat": 25.06, "lon": 55.21}
        other = dict(project, project=dict(project["project"], id="no-unit-anywhere"))
        sr["listings"] = [unit] if with_unit else [i for i in sr["listings"] if i["listing_type"] == "property"][:1] + [project, other]
        return f'<script id="__NEXT_DATA__">{json.dumps(data)}</script>'
    # the project is in category a, its unit only in category b
    site = lambda request: httpx.Response(200, text=page("rent" in str(request.url)))
    areas = [{**AREA, "key": "a_buy"}, {**AREA, "url": BASE.replace("/buy/", "/rent/"), "key": "b_rent"}]
    f, _ = make_fetcher(site)
    report = pf.Run(areas, tmp_path, f).execute()
    rows = pq.read_table(tmp_path / "raw" / "pf_projects" / f"snapshot_date={report['snapshot_date']}" / "a_buy.parquet").to_pylist()
    got = {r["id"]: (r["lat"], r["lon"], r["coords_source"]) for r in rows}
    assert got.pop("no-unit-anywhere") == (None, None, None)
    assert list(got.values()) == [(25.06, 55.21, "project_unit")]
    assert report["project_coords_filled"] == 1


def test_parse_rejects_page_without_data():
    with pytest.raises(pf.ParseError):
        pf.parse_page("<html><body>Access denied</body></html>")
    with pytest.raises(pf.ParseError):
        pf.parse_page('<script id="__NEXT_DATA__">{"props": {"pageProps": {}}}</script>')


def test_no_agent_fields_or_phone_numbers_in_output(tmp_path):
    """Put people's details back into the page (the fixture has none) and check none reach the output."""
    data = json.loads(pf.NEXT_DATA_RE.search(page_html(1, 1)).group(1))
    for item in data["props"]["pageProps"]["searchResult"]["listings"]:
        o = item.get("property") or item.get("project") or item.get("project_unit")
        o["agent"] = {"id": "1", "name": "Zed Testperson", "email": "zed@example.com", "phone": "+971501234567"}
        o["contact_options"] = [{"type": "phone", "value": "+971501234567", "link": "tel:+971501234567"},
                                {"type": "whatsapp", "value": "971501234567", "link": "https://wa.me/971501234567"}]
        o["agent_preview"] = {"agents": [{"name": "Zed Testperson"}]}
        o["description"] = "Call Zed Testperson on 0501234567"
        if item.get("property"):
            o["broker"].update(email="office@example.com", phone="+97141234567", address="Office 1, Dubai")
            o["client"] = dict(o["broker"])
    html = f'<script id="__NEXT_DATA__">{json.dumps(data)}</script>'
    site = lambda request: httpx.Response(200, text=html)
    f, _ = make_fetcher(site)
    pf.Run([AREA], tmp_path, f).execute()

    files = list(tmp_path.rglob("*.parquet")) + list(tmp_path.rglob("*.jsonl")) + list((tmp_path / "runs").glob("*.json"))
    assert len(list(tmp_path.rglob("*.parquet"))) == 2
    banned_cols = re.compile(r"agent|phone|email|whatsapp|contact|address|description", re.I)
    banned_text = re.compile(r"Testperson|example\.com|501234567|41234567|wa\.me|tel:|mailto:|(?<![\d.])(?:\+|00)?971[\s-]?\d{8,9}(?!\d)")
    for path in files:
        if path.suffix == ".parquet":
            t = pq.read_table(path)
            assert not [c for c in t.column_names if banned_cols.search(c)]
            text = json.dumps(t.to_pylist())
        else:
            text = path.read_text(encoding="utf-8")
        assert not banned_text.search(text), path


# ---------------------------------------------------------------- URLs and config

def test_build_url_adds_only_page():
    assert pf.build_url(BASE, 1) == BASE
    assert pf.build_url(BASE, 2) == BASE + "?page=2"
    assert pf.build_url(BASE + "?ob=mr&page=7", 421) == BASE + "?page=421"


def test_run_walks_every_page(tmp_path):
    site = Site(pages=3)
    f, sleeps = make_fetcher(site)
    report = pf.Run([AREA], tmp_path, f).execute()
    assert site.urls == [BASE, BASE + "?page=2", BASE + "?page=3"]
    assert report["pages_fetched"] == 3 and report["listings_saved"] == 75 and not report["stopped_early"]
    assert len(sleeps) == 2 and all(3 <= s <= 5 for s in sleeps)          # between requests only
    t = pq.read_table(tmp_path / "raw" / "pf" / f"snapshot_date={report['snapshot_date']}" / "jvc-apartments_buy.parquet")
    assert t.num_rows == 75 and t.schema.names == pf.LISTING_SCHEMA.names
    assert sorted(set(t["page"].to_pylist())) == [1, 2, 3]
    assert set(t["source_url"].to_pylist()) == set(site.urls) and set(t["snapshot_date"].to_pylist()) == {report["snapshot_date"]}
    assert json.loads((tmp_path / "runs" / f"{report['run_id']}.json").read_text())["pages_fetched"] == 3


def test_dedupe_on_id_within_snapshot(tmp_path):
    same_ids = list(range(25))                                           # page 2 repeats page 1 (listings shift while paging)
    site = lambda request: httpx.Response(200, text=page_html(int(request.url.params.get("page", 1)), 2, same_ids))
    f, _ = make_fetcher(site)
    report = pf.Run([AREA], tmp_path, f).execute()
    assert report["pages_fetched"] == 2 and report["listings_saved"] == 25


def test_load_areas(tmp_path):
    cfg = tmp_path / "areas.yaml"
    cfg.write_text(f"areas:\n  - name: jvc-apartments\n    url: {BASE}\n  - name: jvc-apartments\n    url: {BASE.replace('/buy/', '/rent/')}\n")
    assert [a["key"] for a in pf.load_areas(cfg)] == ["jvc-apartments_buy", "jvc-apartments_rent"]
    real = pf.load_areas(pf.ROOT / "config" / "areas.yaml")
    assert len(real) >= 20 and all(a["url"].startswith("https://www.propertyfinder.ae/en/") and "?" not in a["url"] for a in real)


# ---------------------------------------------------------------- backoff and stopping

def test_retry_with_exponential_backoff_then_success():
    site = Site(script=[429, 503, 500, 200])
    f, sleeps = make_fetcher(site)
    _, listings, _ = f.fetch_page(BASE)
    assert len(listings) == 25 and len(site.urls) == 4
    assert backoffs(sleeps) == [30, 60, 120]
    assert f.consecutive_failures == 0 and len(f.errors) == 3


def test_403_backs_off_and_retry_after_is_respected():
    site = Site(script=[403, 200])
    f, sleeps = make_fetcher(site)
    f.fetch_page(BASE)
    assert backoffs(sleeps) == [30]

    slow = lambda request: httpx.Response(429, headers={"Retry-After": "300"})
    f, sleeps = make_fetcher(slow)
    with pytest.raises(pf.SkipCategory):
        f.fetch_page(BASE)
    assert backoffs(sleeps) == [300, 300, 300]


def test_second_403_in_a_row_stops_the_run(tmp_path):
    site = Site(pages=3, script=[200, 403, 403] + [200] * 10)
    f, sleeps = make_fetcher(site)
    report = pf.Run([AREA], tmp_path, f).execute()
    assert len(site.urls) == 3 and backoffs(sleeps) == [30]              # one backoff, one retry, then stop
    assert report["stopped_early"] and "403" in report["stop_reason"] and report["error_count"] == 2

    site = Site(pages=1, script=[403, 429, 403, 200])                    # not in a row: keeps going
    f, _ = make_fetcher(site)
    assert len(f.fetch_page(BASE)[1]) == 25


def test_page_is_given_up_after_three_retries():
    site = Site(script=[500, 500, 500, 500])
    f, sleeps = make_fetcher(site)
    with pytest.raises(pf.SkipCategory):
        f.fetch_page(BASE)
    assert len(site.urls) == 4 and backoffs(sleeps) == [30, 60, 120] and f.consecutive_failures == 4


def test_run_stops_after_five_consecutive_failures(tmp_path):
    site = Site(pages=2, script=[200, 200] + [429] * 50)
    areas = [AREA, {**AREA, "key": "b_buy"}, {**AREA, "key": "c_buy"}, {**AREA, "key": "d_buy"}]
    f, sleeps = make_fetcher(site)
    report = pf.Run(areas, tmp_path, f).execute()
    assert len(site.urls) == 2 + 5                                       # not one request after the fifth failure
    assert report["stopped_early"] and "5 consecutive failures" in report["stop_reason"]
    assert report["error_count"] == 5 and report["listings_saved"] == 50
    assert report["unfinished_categories"] == ["jvc-apartments_buy", "b_buy", "c_buy", "d_buy"]   # first pages only
    assert backoffs(sleeps) == [30, 60, 120]                             # 4 on one page, the 5th on the next category


def test_success_resets_the_failure_count_and_404_skips_without_retry(tmp_path):
    site = Site(pages=1, script=[404, 200, 404, 200])
    areas = [{**AREA, "key": f"{k}_buy"} for k in "abcd"]
    f, sleeps = make_fetcher(site)
    report = pf.Run(areas, tmp_path, f).execute()
    assert len(site.urls) == 4 and not backoffs(sleeps) and not report["stopped_early"]
    assert report["unfinished_categories"] == ["a_buy", "c_buy"] and report["error_count"] == 2


def test_network_errors_count_as_failures():
    site = Site(script=[httpx.ConnectError("down")] * 5)
    f, _ = make_fetcher(site)
    with pytest.raises(pf.SkipCategory):
        f.fetch_page(BASE)
    with pytest.raises(pf.StopRun):
        f.fetch_page(BASE)
    assert len(site.urls) == 5


# ---------------------------------------------------------------- VPN gate

class FakeVpn:
    """Status endpoint that answers from a list, then stays 'running'."""

    def __init__(self, statuses):
        self.statuses, self.calls = list(statuses), 0

    def __call__(self, url):
        self.calls += 1
        status = self.statuses.pop(0) if self.statuses else "running"
        if status == "error":
            raise httpx.ConnectError("no control server")
        return httpx.Response(200, json={"status": status})


def test_requests_pause_while_vpn_reconnects():
    site = Site()
    order = []
    vpn = FakeVpn(["stopped", "stopped", "error", "running"])
    gate = pf.VpnGate("http://vpn/status", sleep=lambda s: order.append(("vpn-wait", s)), get=vpn)
    f, _ = make_fetcher(lambda request: order.append(("request", 0)) or site(request), gate)
    f.fetch_page(BASE)
    assert [o[0] for o in order] == ["vpn-wait"] * 3 + ["request"]       # 2 polls + settle, then the request
    assert gate.pauses == 1 and f.consecutive_failures == 0


def test_vpn_change_does_not_reset_failures_or_shorten_backoff():
    site = Site(script=[429, 429, 200])
    vpn = FakeVpn(["running", "stopped", "running"])                     # the VPN switches server after the first 429
    gate_sleeps = []
    gate = pf.VpnGate("http://vpn/status", sleep=gate_sleeps.append, get=vpn)
    f, sleeps = make_fetcher(site, gate)
    seen = []
    real_get = f.client.get
    f.client.get = lambda url: seen.append(f.consecutive_failures) or real_get(url)
    f.fetch_page(BASE)
    assert seen == [0, 1, 2]                                             # still counting across the VPN change
    assert backoffs(sleeps) == [30, 60]                                  # second wait is longer, not restarted at 30
    assert gate.pauses == 1 and gate_sleeps


def test_drop_during_request_is_waited_out_not_counted():
    site = Site(script=[httpx.ConnectError("vpn dropped"), 200])
    vpn = FakeVpn(["running", "stopped", "stopped", "running"])
    gate = pf.VpnGate("http://vpn/status", sleep=lambda s: None, get=vpn)
    f, sleeps = make_fetcher(site, gate)
    f.consecutive_failures = 3
    f.fetch_page(BASE)
    assert len(site.urls) == 2 and not f.errors and not backoffs(sleeps)


def test_vpn_down_too_long_stops_the_run(tmp_path):
    gate = pf.VpnGate("http://vpn/status", sleep=lambda s: None, max_wait_s=60, get=FakeVpn(["stopped"] * 100))
    site = Site()
    f, _ = make_fetcher(site, gate)
    report = pf.Run([AREA], tmp_path, f).execute()
    assert report["stopped_early"] and "VPN" in report["stop_reason"] and not site.urls


# ---------------------------------------------------------------- resume

def test_resume_from_checkpoint(tmp_path):
    first = Site(pages=4, script=[200, 200, 200] + [500] * 5)            # both first pages and one more arrive, then the site fails
    f, _ = make_fetcher(first)
    r1 = pf.Run([AREA, {**AREA, "key": "b_buy"}], tmp_path, f).execute()
    assert first.urls[:3] == [BASE, BASE, BASE + "?page=2"]              # first pages of every category come first
    assert r1["stopped_early"] and r1["listings_saved"] == 75
    cp = json.loads((tmp_path / "checkpoints" / "pf_checkpoint.json").read_text())
    assert cp["status"] == "in_progress" and cp["entries"]["jvc-apartments_buy"] == {"last_page": 2, "page_count": 4, "done": False}

    second = Site(pages=4)
    f, _ = make_fetcher(second)
    r2 = pf.Run([AREA, {**AREA, "key": "b_buy"}], tmp_path, f).execute()
    assert second.urls == [BASE + f"?page={n}" for n in (3, 4, 2, 3, 4)]   # nothing already saved is fetched again
    assert r2["resumed"] and r2["snapshot_date"] == r1["snapshot_date"]
    assert not r2["stopped_early"] and r2["unfinished_categories"] == []
    t = pq.read_table(tmp_path / "raw" / "pf" / f"snapshot_date={r1['snapshot_date']}" / "jvc-apartments_buy.parquet")
    assert t.num_rows == 100 and sorted(set(t["page"].to_pylist())) == [1, 2, 3, 4]
    assert json.loads((tmp_path / "checkpoints" / "pf_checkpoint.json").read_text())["status"] == "complete"

    third = Site(pages=4)                                                # a finished snapshot is not resumed
    f, _ = make_fetcher(third)
    r3 = pf.Run([AREA], tmp_path, f).execute()
    assert not r3["resumed"] and len(third.urls) == 4


def test_old_unfinished_checkpoint_starts_a_new_snapshot(tmp_path):
    pf.write_json(tmp_path / "checkpoints" / "pf_checkpoint.json", {
        "snapshot_date": "2020-01-05", "status": "in_progress",
        "entries": {"jvc-apartments_buy": {"last_page": 2, "page_count": 4, "done": False}}})
    site = Site(pages=2)
    f, _ = make_fetcher(site)
    r = pf.Run([AREA], tmp_path, f).execute()
    assert not r["resumed"] and r["snapshot_date"] != "2020-01-05" and site.urls[0] == BASE


# ---------------------------------------------------------------- notification and metrics

def test_summary_and_metrics(tmp_path, monkeypatch):
    from scraper import notify
    f, _ = make_fetcher(Site(pages=1, script=[200] + [429] * 9))
    report = pf.Run([AREA, {**AREA, "key": "b_buy"}, {**AREA, "key": "c_buy"}], tmp_path, f).execute()
    text = notify.summary_text(report)
    assert "stopped early" in text and "Pages: 1" in text and "Listings: 25" in text and "Errors: 5" in text and "Duration" in text
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    assert notify.send_summary(report) is False                          # no token: nothing sent, no error
    prom = notify.write_metrics(report, tmp_path).read_text()
    assert "pf_scraper_stopped_early 1\n" in prom and "pf_scraper_pages_fetched 1\n" in prom and "pf_scraper_last_run_success 0\n" in prom


def test_start_plan_and_progress_messages(tmp_path, monkeypatch):
    from scraper import notify
    clock = [0.0]
    monkeypatch.setattr(pf.time, "monotonic", lambda: clock[0])
    events = []
    site = Site(pages=6)
    f, _ = make_fetcher(site)
    f.sleep = lambda s: clock.__setitem__(0, clock[0] + 60)              # every request "takes" a minute
    run = pf.Run([AREA, {**AREA, "key": "b_buy"}], tmp_path, f,
                 on_start=lambda s: events.append(("start", s)), on_plan=lambda s: events.append(("plan", s)),
                 on_progress=lambda s: events.append(("progress", s)), progress_every_s=180)
    run.execute()
    assert site.urls[:3] == [BASE, BASE, BASE + "?page=2"]               # both first pages, then the rest
    assert [e[0] for e in events] == ["start", "plan", "progress", "progress", "progress"]   # 11 minutes, one every 3
    start, plan, first, last = events[0][1], events[1][1], events[2][1], events[-1][1]
    assert "started" in notify.start_text(start) and "Categories: 2" in notify.start_text(start)
    assert plan["pages_total"] == 12 and plan["pages_remaining"] == 10 and plan["eta_s"] == 50   # 10 pages at the planned 5 s
    assert "12 in total, 10 to go" in notify.plan_text(plan) and "Time left: about 0 min 50 s" in notify.plan_text(plan)
    assert first["pages_fetched"] == 4 and first["listings_seen"] == 100 and first["current"] == {"key": "jvc-apartments_buy", "page": 3, "page_count": 6}
    assert last["pages_remaining"] == 2 and last["current"]["key"] == "b_buy"
    text = notify.progress_text(last)
    assert "Categories: 1 of 2 done" in text and "Now: b_buy, page 4 of 6" in text and "Pages: 10 of 12 (83%)" in text
    assert "Listings so far: 250" in text and "Errors: 0" in text and "Time left" in text

    def broken(stats):
        raise RuntimeError("telegram is down")
    f, _ = make_fetcher(Site(pages=2))
    report = pf.Run([AREA], tmp_path / "x", f, on_start=broken, on_progress=broken, progress_every_s=0).execute()
    assert report["pages_fetched"] == 2 and not report["stopped_early"]  # a failed message never breaks a run


def test_stats_command_reads_run_files(tmp_path, monkeypatch):
    from scraper import bot
    assert "No run found" in bot.stats_text(bot.current_stats(tmp_path))
    assert bot.answer("/last", tmp_path) == "No finished run yet."

    f, _ = make_fetcher(Site(pages=3, script=[200] * 4 + [500] * 5))
    pf.Run([AREA, {**AREA, "key": "b_buy"}], tmp_path, f).execute()      # stops with a 3 pages, b 1 page of 3
    (tmp_path / "status.json").unlink()                                  # as left by a run that wrote no status file
    s = bot.stats_from_checkpoint(tmp_path)
    assert s["state"] == "running" and s["pages_total"] == 6 and s["pages_remaining"] == 2
    assert s["categories_done"] == 1 and s["listings_seen"] == 100 and s["current"] == {"key": "b_buy", "page": 1, "page_count": 3}
    text = bot.answer("/stats@SomeBot", tmp_path)
    assert "running" in text and "Pages: 4 of 6 (67%)" in text and "Now: b_buy, page 1 of 3" in text and "Errors" not in text
    later = bot.stats_from_checkpoint(tmp_path, now=__import__("time").time() + 3600)
    assert later["state"] == "stopped" and "did not finish" in bot.stats_text(later)

    f, _ = make_fetcher(Site(pages=3))
    pf.Run([AREA, {**AREA, "key": "b_buy"}], tmp_path, f).execute()      # resumed and finished; writes status.json
    status = json.loads((tmp_path / "status.json").read_text())
    assert status["state"] == "finished" and status["pages_remaining"] == 0
    text = bot.answer("/stats", tmp_path)
    assert "No run in progress" in text and "Pages: 6 of 6" in text and "Errors: 0" in text
    assert "finished" in bot.answer("/last", tmp_path) and bot.answer("hello", tmp_path) is None and "/stats" in bot.answer("/help", tmp_path)
