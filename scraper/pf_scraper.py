"""Property Finder weekly snapshot.

Reads category pages listed in config/areas.yaml, takes the listing data embedded in
each page (<script id="__NEXT_DATA__">) and writes one parquet file per category:

    data/raw/pf/snapshot_date=YYYY-MM-DD/<area>_<offering>.parquet            listings
    data/raw/pf_projects/snapshot_date=YYYY-MM-DD/<area>_<offering>.parquet   off-plan projects
    data/runs/<run_id>.json                                                   run report

Rules it keeps: one request at a time, 3-5 s between requests, back off on 429/403/5xx,
stop the whole run after 5 consecutive failures or 2 consecutive 403s. It does not control the VPN; it only
waits while the VPN container says it is reconnecting.

Run:  python -m scraper.pf_scraper [--max-pages N] [--only NAME ...] [--fresh]
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import signal
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
import pyarrow as pa
import pyarrow.parquet as pq
import yaml

USER_AGENT = "DubaiPropertyResearch/1.0 (+https://github.com/Suhail-S/dubai-property-market)"
TIMEOUT_S = 30
SLEEP_RANGE_S = (3.0, 5.0)
BACKOFF_S = (30, 60, 120)             # wait before retry 1, 2, 3 of the same page
MAX_CONSECUTIVE_FAILURES = 5          # across the whole run
MAX_CONSECUTIVE_403 = 2               # a 403 is the site saying no: stop sooner
MAX_RETRY_AFTER_S = 900               # longest Retry-After we will honour before the next try
RESUME_WINDOW_DAYS = 6                # an unfinished snapshot older than this is abandoned
DUBAI = ZoneInfo("Asia/Dubai")
ROOT = Path(__file__).resolve().parent.parent

NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


class StopRun(Exception):
    """The run must end now (too many failures, VPN stayed down, interrupted)."""


class SkipCategory(Exception):
    """This category cannot continue; move to the next one."""


class ParseError(Exception):
    pass


# ---------------------------------------------------------------- parsing

LISTING_SCHEMA = pa.schema([
    ("id", pa.string()), ("listing_id", pa.string()), ("offering_type", pa.string()),
    ("price_value", pa.float64()), ("price_period", pa.string()),
    ("price_per_area", pa.float64()), ("price_per_area_unit", pa.string()),
    ("size_value", pa.float64()), ("size_unit", pa.string()),
    ("bedrooms", pa.string()), ("bathrooms", pa.string()),
    ("property_type", pa.string()), ("completion_status", pa.string()), ("furnished", pa.string()),
    ("listed_date", pa.string()), ("last_refreshed_at", pa.string()),
    ("is_price_drop", pa.bool_()), ("is_verified", pa.bool_()), ("is_direct_from_developer", pa.bool_()),
    ("lat", pa.float64()), ("lon", pa.float64()),
    ("community", pa.string()), ("sub_community", pa.string()), ("tower", pa.string()),
    ("broker_name", pa.string()), ("details_path", pa.string()),
    ("snapshot_date", pa.string()), ("source_url", pa.string()), ("page", pa.int32()), ("scraped_at", pa.string()),
])

PROJECT_SCHEMA = pa.schema([
    ("id", pa.string()), ("listing_type", pa.string()), ("project_id", pa.string()),
    ("name", pa.string()), ("slug", pa.string()), ("developer_name", pa.string()),
    ("property_type", pa.string()), ("bedrooms", pa.string()),
    ("price_from", pa.float64()), ("price_to", pa.float64()), ("down_payment_pct", pa.float64()),
    ("handover_date", pa.string()), ("sales_start_date", pa.string()),
    ("construction_phase", pa.string()), ("sales_phase", pa.string()), ("stock_availability", pa.string()),
    ("payment_plan", pa.string()),
    ("size_min", pa.float64()), ("size_max", pa.float64()), ("size_unit", pa.string()),
    ("location_full_name", pa.string()),
    ("community", pa.string()), ("sub_community", pa.string()), ("tower", pa.string()),
    ("lat", pa.float64()), ("lon", pa.float64()), ("coords_source", pa.string()),
    ("snapshot_date", pa.string()), ("source_url", pa.string()), ("page", pa.int32()), ("scraped_at", pa.string()),
])


def _num(v):
    try:
        return None if v is None or v == "" else float(v)
    except (TypeError, ValueError):
        return None


def _s(v):
    return None if v is None else str(v)


def _b(v):
    return v if isinstance(v, bool) else None


def _d(v) -> dict:
    return v if isinstance(v, dict) else {}


def extract_search_result(html: str) -> dict:
    m = NEXT_DATA_RE.search(html)
    if not m:
        raise ParseError("no __NEXT_DATA__ script in page")
    try:
        sr = json.loads(m.group(1))["props"]["pageProps"]["searchResult"]
    except (ValueError, KeyError, TypeError) as e:
        raise ParseError(f"searchResult missing: {type(e).__name__}") from None
    if not isinstance(sr, dict) or not isinstance(sr.get("listings"), list):
        raise ParseError("searchResult has no listings array")
    return sr


def property_row(p: dict) -> dict:
    """Only the fields we keep. Agent and contact details are never read."""
    price, size, ppa = _d(p.get("price")), _d(p.get("size")), _d(p.get("price_per_area"))
    coords = _d(_d(p.get("location")).get("coordinates"))
    tree = [t for t in (p.get("location_tree") or []) if isinstance(t, dict)]
    by_type = lambda kind: [t.get("name") for t in tree if t.get("type") == kind and t.get("name")]
    return {
        "id": _s(p.get("id")), "listing_id": _s(p.get("listing_id")), "offering_type": _s(p.get("offering_type")),
        "price_value": _num(price.get("value")), "price_period": _s(price.get("period")),
        "price_per_area": _num(ppa.get("price")), "price_per_area_unit": _s(ppa.get("unit")),
        "size_value": _num(size.get("value")), "size_unit": _s(size.get("unit")),
        "bedrooms": _s(p.get("bedrooms")), "bathrooms": _s(p.get("bathrooms")),
        "property_type": _s(p.get("property_type")), "completion_status": _s(p.get("completion_status")),
        "furnished": _s(p.get("furnished")),
        "listed_date": _s(p.get("listed_date")), "last_refreshed_at": _s(p.get("last_refreshed_at")),
        "is_price_drop": _b(p.get("is_price_drop")), "is_verified": _b(p.get("is_verified")),
        "is_direct_from_developer": _b(p.get("is_direct_from_developer")),
        "lat": _num(coords.get("lat")), "lon": _num(coords.get("lon")),
        "community": " > ".join(by_type("COMMUNITY")) or None,
        "sub_community": " > ".join(by_type("SUBCOMMUNITY")) or None,
        "tower": " > ".join(by_type("TOWER")) or None,
        "broker_name": _s(_d(p.get("broker")).get("name")),      # the company, not a person
        "details_path": _s(p.get("details_path")),
    }


def split_location(full_name: str | None) -> dict:
    """'Dubai,Jumeirah Village Circle,District 11,Beverly Crown' -> the same three columns the listings have.

    First part is the city, second the community, last the project's own place (when there are
    three or more parts), anything between is the sub-community.
    """
    parts = [p.strip() for p in (full_name or "").split(",") if p.strip()]
    return {
        "community": parts[1] if len(parts) >= 2 else None,
        "sub_community": " > ".join(parts[2:-1]) or None,
        "tower": parts[-1] if len(parts) >= 3 else None,
    }


def fill_project_coords(rows: list[dict], known: dict | None = None) -> int:
    """Gives `project` rows without coordinates those of a `project_unit` row of the same project.

    `known` maps project_id -> (lat, lon); by default it is built from `rows`. Returns how many were filled.
    """
    if known is None:
        known = unit_coords(rows)
    filled = 0
    for r in rows:
        if r.get("lat") is None and r.get("project_id") in known:
            r["lat"], r["lon"] = known[r["project_id"]]
            r["coords_source"] = "project_unit"
            filled += 1
    return filled


def unit_coords(rows: list[dict]) -> dict:
    return {r["project_id"]: (r["lat"], r["lon"]) for r in rows
            if r.get("coords_source") == "page" and r.get("project_id") and r.get("lat") is not None and r.get("lon") is not None}


def project_row(kind: str, o: dict) -> dict:
    """One row for a `project` or a `project_unit` item. No agent or contact fields."""
    loc = _d(o.get("location"))
    coords = _d(loc.get("coordinates"))
    if kind == "project":
        price = _d(o.get("price"))
        mn, mx = _d(o.get("min_size")), _d(o.get("max_size"))
        plan = o.get("payment_plans")
        row = {
            "project_id": _s(o.get("id")), "name": _s(o.get("name")),
            "price_from": _num(price.get("from")), "price_to": None,
            "down_payment_pct": _num(price.get("down_payment_percentage")),
            "handover_date": _s(o.get("delivery_date")), "sales_start_date": _s(o.get("sales_start_date")),
            "size_min": _num(mn.get("value")), "size_max": _num(mx.get("value")), "size_unit": _s(mn.get("unit") or mx.get("unit")),
        }
    else:
        price, area = _d(o.get("starting_price")), _d(o.get("area"))
        plan = o.get("payment_plan")
        first = plan[0] if isinstance(plan, list) and plan and isinstance(plan[0], dict) else {}
        row = {
            "project_id": _s(o.get("project_id")), "name": _s(o.get("title")),
            "price_from": _num(price.get("min")), "price_to": _num(price.get("max")),
            "down_payment_pct": _num(first.get("down_payment")),
            "handover_date": _s(o.get("completion_date")), "sales_start_date": _s(o.get("sales_started_date")),
            "size_min": _num(area.get("min")), "size_max": _num(area.get("max")), "size_unit": None,   # the page gives no unit here
        }
    beds = o.get("bedrooms")
    row.update({
        "id": _s(o.get("id")), "listing_type": kind, "slug": _s(o.get("slug")),
        "developer_name": _s(_d(o.get("developer")).get("name")),
        "property_type": _s(o.get("property_type")),
        "bedrooms": None if beds is None else json.dumps(beds),
        "construction_phase": _s(o.get("construction_phase_key")), "sales_phase": _s(o.get("sales_phase_key")),
        "stock_availability": _s(o.get("stock_availability")),
        "payment_plan": json.dumps(plan) if plan else None,
        "location_full_name": _s(loc.get("full_name")), **split_location(loc.get("full_name")),
        "lat": _num(coords.get("lat")), "lon": _num(coords.get("lon")),
    })
    row["coords_source"] = "page" if row["lat"] is not None and row["lon"] is not None else None
    return row


def parse_page(html: str) -> tuple[dict, list[dict], list[dict]]:
    """Returns (meta, listing rows, project rows) for one category page."""
    sr = extract_search_result(html)
    listings, projects = [], []
    for item in sr["listings"]:
        if not isinstance(item, dict):
            continue
        kind = item.get("listing_type")
        if kind == "property" and isinstance(item.get("property"), dict):
            listings.append(property_row(item["property"]))
        elif kind in ("project", "project_unit") and isinstance(item.get(kind), dict):
            projects.append(project_row(kind, item[kind]))
    return _d(sr.get("meta")), listings, projects


def page_count(meta: dict) -> int:
    try:
        return max(int(meta.get("page_count") or 0), 0)
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------- config and URLs

def build_url(base_url: str, page: int) -> str:
    """Page 1 is the category URL itself; later pages add only ?page=N."""
    base = base_url.split("?")[0].split("#")[0]
    return base if page <= 1 else f"{base}?page={page}"


def offering_of(url: str) -> str:
    path = urlsplit(url).path
    if "/rent/" in path:
        return "rent"
    if "/buy/" in path:
        return "buy"
    raise ValueError(f"cannot tell buy or rent from URL: {url}")


def load_areas(path: Path) -> list[dict]:
    """[{name, url, offering, key}] where key is the output file stem <area>_<offering>."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    entries = raw.get("areas", raw) if isinstance(raw, dict) else raw
    out, seen = [], set()
    for e in entries:
        name, url = str(e["name"]).strip(), str(e["url"]).strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
            raise ValueError(f"area name must be lowercase letters, digits and hyphens: {name!r}")
        key = f"{name}_{offering_of(url)}"
        if key in seen:
            raise ValueError(f"duplicate area entry: {key}")
        seen.add(key)
        out.append({"name": name, "url": url, "offering": offering_of(url), "key": key})
    return out


# ---------------------------------------------------------------- VPN gate

class VpnGate:
    """Waits while the VPN container reports that it is not connected.

    It only reads a status URL (gluetun: GET /v1/vpn/status -> {"status": "running"}).
    It never changes the VPN, and waiting here leaves error counters and backoff as they are.
    Without a status URL the gate is always open.
    """

    def __init__(self, status_url: str | None = None, sleep=time.sleep, poll_s: float = 10,
                 max_wait_s: float = 900, settle_s: float = 5, get=None):
        self.status_url, self.sleep = status_url or None, sleep
        self.poll_s, self.max_wait_s, self.settle_s = poll_s, max_wait_s, settle_s
        self._get = get or (lambda url: httpx.get(url, timeout=5))
        self.pauses = 0
        self.paused_s = 0.0

    def is_up(self) -> bool:
        if not self.status_url:
            return True
        try:
            return self._get(self.status_url).json().get("status") == "running"
        except Exception:
            return False

    def wait_until_up(self) -> None:
        if self.is_up():
            return
        self.pauses += 1
        waited = 0.0
        log(f"VPN is not connected: pausing requests (up to {int(self.max_wait_s)} s)")
        while not self.is_up():
            if waited >= self.max_wait_s:
                self.paused_s += waited
                raise StopRun(f"VPN stayed down for {int(waited)} s")
            self.sleep(self.poll_s)
            waited += self.poll_s
        self.sleep(self.settle_s)
        self.paused_s += waited + self.settle_s
        log(f"VPN is back after about {int(waited)} s: resuming")


# ---------------------------------------------------------------- fetching

@dataclass
class Fetcher:
    """One client, one request at a time, polite pacing, backoff, and the 5-failures stop."""
    client: httpx.Client
    sleep: callable = time.sleep
    rng: random.Random = field(default_factory=random.Random)
    gate: VpnGate = field(default_factory=VpnGate)
    consecutive_failures: int = 0          # reset only by a good page, never by a VPN change
    consecutive_403: int = 0
    requests: int = 0
    errors: list = field(default_factory=list)

    def _fail(self, url: str, what: str) -> None:
        self.consecutive_failures += 1
        self.errors.append({"at": now_utc(), "url": url, "error": what})
        log(f"failure {self.consecutive_failures}/{MAX_CONSECUTIVE_FAILURES}: {what}  {url}")
        if self.consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
            raise StopRun(f"{MAX_CONSECUTIVE_FAILURES} consecutive failures (last: {what})")

    def fetch_page(self, url: str) -> tuple[dict, list[dict], list[dict]]:
        """Returns the parsed page. Raises SkipCategory when this page cannot be had, StopRun when the run must end."""
        attempt = 0                         # failed tries of this page
        while True:
            self.gate.wait_until_up()
            if self.requests:
                self.sleep(self.rng.uniform(*SLEEP_RANGE_S))
            self.requests += 1
            retry_after = 0.0
            try:
                r = self.client.get(url)
            except httpx.TransportError as e:
                if not self.gate.is_up():   # the VPN dropped mid-request: wait for it, count nothing, reset nothing
                    continue
                what = f"network: {type(e).__name__}"
            else:
                if r.status_code == 200:
                    try:
                        parsed = parse_page(r.text)
                    except ParseError as e:
                        what = f"unreadable page: {e}"       # e.g. a challenge page: treat like a block
                    else:
                        self.consecutive_failures = self.consecutive_403 = 0
                        return parsed
                elif r.status_code in (403, 429) or r.status_code >= 500:
                    what = f"HTTP {r.status_code}"
                    self.consecutive_403 = self.consecutive_403 + 1 if r.status_code == 403 else 0
                    if self.consecutive_403 >= MAX_CONSECUTIVE_403:
                        self.errors.append({"at": now_utc(), "url": url, "error": what})
                        raise StopRun(f"{MAX_CONSECUTIVE_403} consecutive 403 responses: the site is refusing access")
                    retry_after = min(_num(r.headers.get("retry-after")) or 0.0, MAX_RETRY_AFTER_S)
                else:                       # 404, a redirect, ...: retrying will not help
                    self._fail(url, f"HTTP {r.status_code}")
                    raise SkipCategory(f"HTTP {r.status_code}")
            self._fail(url, what)
            if attempt >= len(BACKOFF_S):
                raise SkipCategory(f"gave up after {attempt + 1} tries ({what})")
            wait = max(BACKOFF_S[attempt], retry_after)
            log(f"backing off {int(wait)} s")
            self.sleep(wait)
            attempt += 1


def make_client() -> httpx.Client:
    return httpx.Client(timeout=TIMEOUT_S, follow_redirects=False,
                        headers={"User-Agent": USER_AGENT, "Accept": "text/html", "Accept-Language": "en"})


# ---------------------------------------------------------------- storage

def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg: str) -> None:
    print(f"{datetime.now(DUBAI):%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def append_jsonl(path: Path, rows: list[dict]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write("".join(json.dumps(r) + "\n" for r in rows))


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            pass                            # a line cut off by a crash; the page is fetched again on resume
    return rows


def dedupe(rows: list[dict], key: str = "id") -> list[dict]:
    seen, out = set(), []
    for r in rows:
        k = r.get(key)
        if k is None or k in seen:
            continue
        seen.add(k)
        out.append(r)
    return out


def write_parquet(path: Path, rows: list[dict], schema: pa.Schema) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    table = pa.Table.from_pylist([{n: r.get(n) for n in schema.names} for r in rows], schema=schema)
    tmp = path.with_suffix(".parquet.tmp")
    pq.write_table(table, tmp, compression="zstd")
    os.replace(tmp, path)


# ---------------------------------------------------------------- the run

class Run:
    def __init__(self, areas: list[dict], data_dir: Path, fetcher: Fetcher, max_pages: int | None = None,
                 fresh: bool = False, now: datetime | None = None,
                 on_start=None, on_plan=None, on_progress=None, progress_every_s: float = 1800):
        self.areas, self.data, self.fetcher, self.max_pages = areas, Path(data_dir), fetcher, max_pages
        self.started = now or datetime.now(DUBAI)
        self.t0 = time.monotonic()
        self.cp_path = self.data / "checkpoints" / "pf_checkpoint.json"
        cp = None if fresh else self._load_checkpoint()
        self.resumed = cp is not None
        self.cp = cp or {"snapshot_date": self.started.strftime("%Y-%m-%d"), "status": "in_progress", "entries": {}}
        self.snapshot_date = self.cp["snapshot_date"]
        self.run_id = f"pf_{self.started:%Y%m%dT%H%M%S}"
        self.pages_fetched = 0
        self.listings_seen = 0                  # before removing repeats; for progress messages
        self.on_start, self.on_plan, self.on_progress, self.progress_every_s = on_start, on_plan, on_progress, progress_every_s
        self._last_progress = time.monotonic()
        self.current = None
        self.categories: dict[str, dict] = {}
        self.stopped_early, self.stop_reason = False, None

    def _load_checkpoint(self) -> dict | None:
        try:
            cp = json.loads(self.cp_path.read_text(encoding="utf-8"))
            age = self.started.date() - datetime.strptime(cp["snapshot_date"], "%Y-%m-%d").date()
        except (OSError, ValueError, KeyError):
            return None
        if cp.get("status") != "in_progress" or not timedelta(0) <= age <= timedelta(days=RESUME_WINDOW_DAYS):
            return None
        return cp

    def _staging(self, key: str, kind: str) -> Path:
        return self.data / "staging" / f"snapshot_date={self.snapshot_date}" / f"{key}.{kind}.jsonl"

    def _finalize(self, key: str) -> None:
        """Staged pages -> parquet, one row per id. Safe to call again after more pages arrive."""
        part = f"snapshot_date={self.snapshot_date}"
        listings = dedupe(read_jsonl(self._staging(key, "listings")))
        projects = dedupe(read_jsonl(self._staging(key, "projects")))
        if listings:
            write_parquet(self.data / "raw" / "pf" / part / f"{key}.parquet", listings, LISTING_SCHEMA)
        if projects:
            write_parquet(self.data / "raw" / "pf_projects" / part / f"{key}.parquet", projects, PROJECT_SCHEMA)
        self.categories[key] = {**self.categories.get(key, {}), "listings": len(listings), "projects": len(projects)}

    def stats(self) -> dict:
        """Where the run stands right now, for the start and progress messages."""
        entries = self.cp["entries"]
        total = remaining = unknown = 0
        for a in self.areas:
            st = entries.get(a["key"], {})
            n = st.get("page_count")
            if n is None:
                unknown += not st.get("done")            # not reached yet, or its first page failed
                continue
            n = min(n, self.max_pages) if self.max_pages else n
            total += n
            remaining += 0 if st.get("done") or a["key"] in getattr(self, "skipped", ()) else max(n - st.get("last_page", 0), 0)
        elapsed = time.monotonic() - self.t0
        # measured speed once there is enough of it (it includes backoff and VPN waits), else the planned pace
        per_page = elapsed / self.pages_fetched if self.pages_fetched >= 20 else sum(SLEEP_RANGE_S) / 2 + 1.0
        return {
            "pages_total": total, "pages_remaining": remaining, "categories_unknown": unknown,
            "eta_s": round(remaining * per_page),
            "run_id": self.run_id, "snapshot_date": self.snapshot_date, "resumed": self.resumed,
            "categories_total": len(self.areas),
            "categories_done": sum(bool(entries.get(a["key"], {}).get("done")) for a in self.areas),
            "pages_fetched": self.pages_fetched, "listings_seen": self.listings_seen,
            "error_count": len(self.fetcher.errors), "consecutive_failures": self.fetcher.consecutive_failures,
            "elapsed_s": round(time.monotonic() - self.t0),
            "vpn_pauses": self.fetcher.gate.pauses, "vpn_paused_s": round(self.fetcher.gate.paused_s),
            "current": self.current,
        }

    def _write_status(self, state: str) -> None:
        """data/status.json: what the Telegram /stats command reads."""
        try:
            write_json(self.data / "status.json", {**self.stats(), "state": state, "updated_at": time.time()})
        except OSError as e:
            log(f"status file: {type(e).__name__}")

    def _tell(self, callback) -> None:
        if callback:
            try:
                callback(self.stats())
            except Exception as e:              # a message must never break a run
                log(f"notify: {type(e).__name__}")

    def _fill_project_coords(self) -> None:
        """Across the whole snapshot: a project seen without coordinates in one category takes them
        from a unit of the same project seen in any category."""
        files = sorted((self.data / "raw" / "pf_projects" / f"snapshot_date={self.snapshot_date}").glob("*.parquet"))
        tables = {f: pq.read_table(f).to_pylist() for f in files}
        known = unit_coords([r for rows in tables.values() for r in rows])
        self.project_coords_filled = 0
        for f, rows in tables.items():
            n = fill_project_coords(rows, known)
            if n:
                write_parquet(f, rows, PROJECT_SCHEMA)
            self.project_coords_filled += sum(r.get("coords_source") == "project_unit" for r in rows)

    def _state(self, key: str) -> dict:
        self.categories.setdefault(key, {"pages": 0})
        return self.cp["entries"].setdefault(key, {"last_page": 0, "page_count": None, "done": False})

    def _do_page(self, area: dict, page: int) -> bool:
        """Fetches and stores one page, saves the checkpoint. Returns True when it was the category's last page."""
        key, st = area["key"], self._state(area["key"])
        url = build_url(area["url"], page)
        meta, listings, projects = self.fetcher.fetch_page(url)
        extra = {"snapshot_date": self.snapshot_date, "source_url": url, "page": page, "scraped_at": now_utc()}
        append_jsonl(self._staging(key, "listings"), [{**r, **extra} for r in listings])
        append_jsonl(self._staging(key, "projects"), [{**r, **extra} for r in projects])
        self.dirty.add(key)
        self.pages_fetched += 1
        self.listings_seen += len(listings)
        self.categories[key]["pages"] += 1
        st["last_page"], st["page_count"] = page, page_count(meta) or st["page_count"]
        self.current = {"key": key, "page": page, "page_count": st["page_count"]}
        last = not listings or page >= (st["page_count"] or 0) or (self.max_pages and page >= self.max_pages)
        st["done"] = bool(last)
        write_json(self.cp_path, self.cp)                # the page is now complete
        self._write_status("running")
        if page == 1 or page % 25 == 0 or last:
            log(f"{key}: page {page}/{st['page_count']}")
        if time.monotonic() - self._last_progress >= self.progress_every_s:
            self._last_progress = time.monotonic()
            self._tell(self.on_progress)
        return bool(last)

    def _skip(self, key: str, why) -> None:
        log(f"{key}: skipped ({why})")
        self._state(key)
        self.categories[key]["skipped"] = str(why)
        self.skipped.add(key)

    def _survey(self) -> None:
        """Page 1 of every category not started yet. These pages are needed anyway; fetching them
        first tells us how many pages the whole run has, so the plan and the time left can be reported."""
        for area in self.areas:
            st = self._state(area["key"])
            if st["done"] or st["last_page"]:
                continue
            try:
                self._do_page(area, 1)
            except SkipCategory as e:
                self._skip(area["key"], e)

    def _scrape_category(self, area: dict) -> None:
        st = self._state(area["key"])
        page = st["last_page"] + 1
        if page > 2:
            log(f"{area['key']}: continuing at page {page}")
        while not self._do_page(area, page):
            page += 1

    def execute(self) -> dict:
        log(f"run {self.run_id}: snapshot {self.snapshot_date}, {len(self.areas)} categories" + (" (resumed)" if self.resumed else ""))
        self.dirty, self.skipped = set(), set()
        self._tell(self.on_start)
        try:
            self._survey()
            s = self.stats()
            log(f"plan: {s['pages_remaining']} pages to go of {s['pages_total']}, about {s['eta_s'] // 60} min")
            self._tell(self.on_plan)
            for area in self.areas:
                key = area["key"]
                if self._state(key)["done"] or key in self.skipped:
                    continue
                try:
                    self._scrape_category(area)
                except SkipCategory as e:
                    self._skip(key, e)
                finally:
                    self._finalize(key)
                    self.dirty.discard(key)
        except StopRun as e:
            self.stopped_early, self.stop_reason = True, str(e)
            log(f"STOPPED EARLY: {e}")
        for key in sorted(self.dirty):                   # categories with only their first page, or cut off by a stop
            self._finalize(key)
        self._fill_project_coords()
        todo = [a["key"] for a in self.areas if not self.cp["entries"].get(a["key"], {}).get("done")]
        if not todo:
            self.cp["status"] = "complete"
        write_json(self.cp_path, self.cp)
        self._write_status("stopped" if self.stopped_early or todo else "finished")
        report = self.report(todo)
        write_json(self.data / "runs" / f"{self.run_id}.json", report)
        return report

    def report(self, unfinished: list[str]) -> dict:
        f = self.fetcher
        return {
            "run_id": self.run_id, "snapshot_date": self.snapshot_date, "resumed": self.resumed,
            "started_at": self.started.isoformat(timespec="seconds"),
            "finished_at": datetime.now(DUBAI).isoformat(timespec="seconds"),
            "duration_s": round(time.monotonic() - self.t0, 1),
            "pages_fetched": self.pages_fetched, "requests": f.requests,
            "listings_saved": sum(c.get("listings", 0) for c in self.categories.values()),
            "projects_saved": sum(c.get("projects", 0) for c in self.categories.values()),
            "project_coords_filled": getattr(self, "project_coords_filled", 0),
            "error_count": len(f.errors), "errors": f.errors[-200:],
            "stopped_early": self.stopped_early, "stop_reason": self.stop_reason,
            "unfinished_categories": unfinished,
            "vpn_pauses": f.gate.pauses, "vpn_paused_s": round(f.gate.paused_s),
            "categories": self.categories,
        }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Property Finder weekly snapshot")
    ap.add_argument("--config", type=Path, default=ROOT / "config" / "areas.yaml")
    ap.add_argument("--data-dir", type=Path, default=Path(os.environ.get("PF_DATA_DIR") or ROOT / "data"))
    ap.add_argument("--max-pages", type=int, help="pages per category (for a small trial run)")
    ap.add_argument("--only", nargs="+", metavar="NAME", help="only these areas (name or name_offering)")
    ap.add_argument("--fresh", action="store_true", help="ignore an unfinished checkpoint and start a new snapshot")
    args = ap.parse_args(argv)

    from . import notify                    # here so the parser can be used without it

    areas = load_areas(args.config)
    if args.only:
        areas = [a for a in areas if a["name"] in args.only or a["key"] in args.only]
    if not areas:
        print("no areas to scrape", file=sys.stderr)
        return 1

    def interrupted(*_):
        raise StopRun("interrupted")
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)

    gate = VpnGate(os.environ.get("PF_VPN_STATUS_URL"), max_wait_s=float(os.environ.get("PF_VPN_MAX_WAIT_S") or 900))
    try:
        with make_client() as client:
            report = Run(areas, args.data_dir, Fetcher(client, gate=gate), args.max_pages, args.fresh,
                         on_start=notify.send_start, on_plan=notify.send_plan, on_progress=notify.send_progress,
                         progress_every_s=60 * float(os.environ.get("PF_PROGRESS_MINUTES") or 30)).execute()
    except Exception as e:                  # a bug or a full disk: still tell someone
        notify.send_crash(f"{type(e).__name__}: {e}")
        raise
    notify.write_metrics(report, args.data_dir)
    notify.send_summary(report)
    return 2 if report["stopped_early"] else 0


if __name__ == "__main__":
    sys.exit(main())
