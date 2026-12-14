"""Telegram commands for the scraper: ask the bot how a run is going.

    /stats   where the current run stands (or the last one, if none is running)
    /last    summary of the last finished run
    /help    this list

It runs on its own, next to the scraper, and only reads files in the data folder:
it cannot start, stop or change a run. It answers only the chat in TELEGRAM_CHAT_ID.

Run:  python -m scraper.bot
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

from . import notify
from .pf_scraper import ROOT, SLEEP_RANGE_S

RUNNING_IF_UPDATED_WITHIN_S = 20 * 60        # longest silence of a live run: a 15 min Retry-After wait
HELP = "/stats  how the current run is going\n/last  summary of the last finished run\n/help  this list"


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _first_scraped_at(path: Path) -> float | None:
    try:
        with path.open(encoding="utf-8") as f:
            at = json.loads(f.readline())["scraped_at"]
        return datetime.strptime(at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except (OSError, ValueError, KeyError):
        return None


def _count_lines(path: Path) -> int:
    try:
        with path.open("rb") as f:
            return sum(chunk.count(b"\n") for chunk in iter(lambda: f.read(1 << 20), b""))
    except OSError:
        return 0


def stats_from_checkpoint(data: Path, now: float | None = None) -> dict | None:
    """Works out where a run stands from the files it leaves behind (checkpoint and staged pages).

    Used when the run itself wrote no status file. Errors are not known this way.
    """
    cp_path = data / "checkpoints" / "pf_checkpoint.json"
    cp = _read_json(cp_path)
    if not cp:
        return None
    now = now or time.time()
    entries = cp.get("entries", {})
    staging = data / "staging" / f"snapshot_date={cp['snapshot_date']}"
    total = remaining = 0
    current = None
    for key, st in entries.items():
        n = st.get("page_count") or 0
        total += n
        if not st.get("done"):
            remaining += max(n - st.get("last_page", 0), 0)
            if current is None or st.get("last_page", 0) > current["page"]:      # the one being paged is furthest along
                current = {"key": key, "page": st.get("last_page", 0), "page_count": n}
    done_pages = total - remaining
    starts = [t for t in (_first_scraped_at(f) for f in staging.glob("*.listings.jsonl")) if t]
    updated = cp_path.stat().st_mtime
    running = cp.get("status") == "in_progress" and now - updated <= RUNNING_IF_UPDATED_WITHIN_S
    elapsed = (now if running else updated) - min(starts) if starts else 0
    per_page = elapsed / done_pages if done_pages >= 20 and elapsed > 0 else sum(SLEEP_RANGE_S) / 2 + 1.0
    return {
        "state": "running" if running else ("finished" if cp.get("status") == "complete" else "stopped"),
        "updated_at": updated, "snapshot_date": cp["snapshot_date"],
        "categories_total": len(entries), "categories_done": sum(bool(s.get("done")) for s in entries.values()),
        "pages_total": total, "pages_remaining": remaining, "pages_fetched": done_pages,
        "eta_s": round(remaining * per_page), "elapsed_s": round(elapsed),
        "listings_seen": sum(_count_lines(f) for f in staging.glob("*.listings.jsonl")),
        "error_count": None, "consecutive_failures": 0, "current": current if running else None,
    }


def current_stats(data: Path, now: float | None = None) -> dict | None:
    """The run's own status file when it is the freshest thing there, else the checkpoint."""
    status = _read_json(data / "status.json")
    from_cp = stats_from_checkpoint(data, now)
    if status and (not from_cp or status.get("updated_at", 0) >= from_cp["updated_at"] - 60):
        if status.get("state") == "running" and (now or time.time()) - status.get("updated_at", 0) > RUNNING_IF_UPDATED_WITHIN_S:
            status["state"] = "stopped"                      # it died without saying so
        return status
    return from_cp


def stats_text(s: dict | None, now: float | None = None) -> str:
    if not s:
        return "No run found yet. The next one starts on Sunday at 02:00 Dubai time."
    if s["state"] == "running":
        return notify.progress_text(s) + f"\nSnapshot {s['snapshot_date']}"
    ago = notify._duration(max((now or time.time()) - s["updated_at"], 0))
    head = "⚪ <b>No run in progress</b>" if s["state"] == "finished" else "🟠 <b>No run in progress: the last one did not finish</b>"
    done = s["pages_total"] - s["pages_remaining"]
    lines = [head, f"Snapshot {s['snapshot_date']}, last activity {ago} ago",
             f"Categories: {s['categories_done']} of {s['categories_total']} done",
             f"Pages: {done:,} of {s['pages_total']:,}", f"Listings collected: {s['listings_seen']:,}"]
    if s.get("error_count") is not None:
        lines.append(f"Errors: {s['error_count']}")
    if s["state"] != "finished":
        lines.append("Starting it again continues from where it stopped.")
    return "\n".join(lines)


def last_text(data: Path) -> str:
    reports = sorted((data / "runs").glob("*.json"))
    report = _read_json(reports[-1]) if reports else None
    return notify.summary_text(report) if report else "No finished run yet."


def answer(text: str, data: Path) -> str | None:
    cmd = text.strip().split()[0].split("@")[0].lower() if text.strip() else ""
    if cmd in ("/stats", "/status"):
        return stats_text(current_stats(data))
    if cmd == "/last":
        return last_text(data)
    if cmd in ("/help", "/start"):
        return HELP
    return None


def main() -> None:
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), str(os.environ.get("TELEGRAM_CHAT_ID") or "")
    data = Path(os.environ.get("PF_DATA_DIR") or ROOT / "data")
    if not token or not chat:
        raise SystemExit("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set")
    api = f"https://api.telegram.org/bot{token}/"
    try:
        httpx.post(api + "setMyCommands", timeout=30, json={"commands": [
            {"command": "stats", "description": "How the current run is going"},
            {"command": "last", "description": "Summary of the last finished run"},
            {"command": "help", "description": "What this bot can do"}]})
    except Exception as e:
        print(f"setMyCommands: {type(e).__name__}", flush=True)
    print("bot listening", flush=True)
    offset = None
    while True:
        try:
            r = httpx.post(api + "getUpdates", timeout=40, json={"timeout": 25, "allowed_updates": ["message"], **({"offset": offset} if offset else {})}).json()
        except Exception as e:                               # never echo the URL: it holds the token
            print(f"getUpdates: {type(e).__name__}", flush=True)
            time.sleep(10)
            continue
        if not r.get("ok"):
            print(f"getUpdates: {r.get('description')}", flush=True)
            time.sleep(10)
            continue
        for u in r["result"]:
            offset = u["update_id"] + 1
            m = u.get("message") or {}
            if str((m.get("chat") or {}).get("id")) != chat:   # only the owner
                continue
            try:
                reply = answer(m.get("text") or "", data)
            except Exception as e:
                reply = f"Could not read the run's files: {type(e).__name__}"
            if reply:
                notify.send(reply)


if __name__ == "__main__":
    main()
