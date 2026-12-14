"""After a run: a short Telegram message and a metrics file for node-exporter.

Same pattern as the Job Hunter bot: TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID from the
environment, plain Bot API call, and the token never appears in a log or an error.
Both outputs are optional: with no token nothing is sent; neither can fail a run.
"""
from __future__ import annotations

import html
import os
import time
from pathlib import Path

import httpx


def _duration(seconds: float) -> str:
    m = int(seconds) // 60
    return f"{m // 60} h {m % 60:02d} min" if m >= 60 else f"{m} min {int(seconds) % 60:02d} s"


def summary_text(r: dict) -> str:
    if r["stopped_early"]:
        head = f"🔴 <b>PF scraper stopped early</b>\n{html.escape(str(r['stop_reason']))}"
    elif r["unfinished_categories"]:
        head = f"🟠 <b>PF scraper finished with {len(r['unfinished_categories'])} unfinished categories</b>"
    else:
        head = "🟢 <b>PF scraper finished</b>"
    lines = [
        head,
        f"Snapshot {r['snapshot_date']}" + (" (resumed)" if r.get("resumed") else ""),
        f"Pages: {r['pages_fetched']:,}",
        f"Listings: {r['listings_saved']:,} · projects: {r['projects_saved']:,}",
        f"Errors: {r['error_count']}",
        f"Duration: {_duration(r['duration_s'])}",
    ]
    if r.get("vpn_pauses"):
        lines.append(f"VPN pauses: {r['vpn_pauses']} ({_duration(r['vpn_paused_s'])})")
    if r["unfinished_categories"]:
        names = r["unfinished_categories"]
        lines.append("Unfinished: " + html.escape(", ".join(names[:8])) + (" …" if len(names) > 8 else ""))
    return "\n".join(lines)


def start_text(s: dict) -> str:
    return "\n".join([
        "🔵 <b>PF scraper started</b>" + (" (resuming)" if s["resumed"] else ""),
        f"Snapshot {s['snapshot_date']}",
        f"Categories: {s['categories_total']}" + (f" ({s['categories_done']} already done)" if s["categories_done"] else ""),
        "Checking the first page of each category to size the run…",
    ])


def _finish_time(eta_s: float) -> str:
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    now = datetime.now(ZoneInfo("Asia/Dubai"))
    end = now + timedelta(seconds=eta_s)
    return f"{end:%H:%M}" + ("" if end.date() == now.date() else f" on {end:%a}")


def _time_left(s: dict) -> str:
    return f"Time left: about {_duration(s['eta_s'])} (around {_finish_time(s['eta_s'])} Dubai time)"


def plan_text(s: dict) -> str:
    lines = [
        "🗺 <b>PF scraper plan</b>",
        f"Pages: {s['pages_total']:,} in total, {s['pages_remaining']:,} to go",
        _time_left(s),
    ]
    if s["categories_unknown"]:
        lines.append(f"Not counted: {s['categories_unknown']} categories whose first page failed")
    if s["error_count"]:
        lines.append(f"Errors so far: {s['error_count']}")
    return "\n".join(lines)


def progress_text(s: dict) -> str:
    lines = [
        "⏳ <b>PF scraper running</b>",
        f"Elapsed: {_duration(s['elapsed_s'])}",
        f"Categories: {s['categories_done']} of {s['categories_total']} done",
    ]
    c = s.get("current")
    if c:
        lines.append(f"Now: {html.escape(c['key'])}, page {c['page']:,} of {c['page_count'] or '?'}")
    done = s["pages_total"] - s["pages_remaining"]
    pct = f" ({done / s['pages_total']:.0%})" if s["pages_total"] else ""
    lines.append(f"Pages: {done:,} of {s['pages_total']:,}{pct}")
    lines.append(_time_left(s))
    lines.append(f"Listings so far: {s['listings_seen']:,}")
    if s["pages_fetched"] and s["elapsed_s"]:
        lines.append(f"Speed: {s['pages_fetched'] / s['elapsed_s'] * 60:.1f} pages a minute")
    if s.get("error_count") is not None:
        lines.append(f"Errors: {s['error_count']}" + (f" ({s['consecutive_failures']} in a row now)" if s["consecutive_failures"] else ""))
    if s.get("vpn_pauses"):
        lines.append(f"VPN pauses: {s['vpn_pauses']} ({_duration(s['vpn_paused_s'])})")
    return "\n".join(lines)


def send_start(stats: dict) -> bool:
    return send(start_text(stats))


def send_plan(stats: dict) -> bool:
    return send(plan_text(stats), silent=True)


def send_progress(stats: dict) -> bool:
    return send(progress_text(stats), silent=True)          # no sound: only start and end ring


def send(text: str, silent: bool = False) -> bool:
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return False
    for attempt in range(3):
        try:
            d = httpx.post(f"https://api.telegram.org/bot{token}/sendMessage", timeout=30, json={
                "chat_id": chat, "text": text[:4096], "parse_mode": "HTML", "disable_notification": silent,
                "link_preview_options": {"is_disabled": True}}).json()
            if d.get("ok"):
                return True
            print(f"telegram: {d.get('description')}", flush=True)
            if d.get("error_code") != 429:
                return False
            time.sleep(d.get("parameters", {}).get("retry_after", 3) + 1)
        except Exception as e:                       # never echo the URL: it holds the token
            print(f"telegram: {type(e).__name__}", flush=True)
            time.sleep(2 * (attempt + 1))
    return False


def send_summary(report: dict) -> bool:
    return send(summary_text(report))


def send_crash(what: str) -> bool:
    return send(f"🔴 <b>PF scraper crashed</b>\n{html.escape(what[:500])}")


def write_metrics(report: dict, data_dir: Path) -> Path | None:
    """Prometheus text format, for node-exporter's textfile collector."""
    try:
        out = Path(os.environ.get("PF_METRICS_DIR") or Path(data_dir) / "metrics") / "pf_scraper.prom"
        out.parent.mkdir(parents=True, exist_ok=True)
        values = {
            "pf_scraper_last_run_timestamp_seconds": ("Unix time the last run ended", int(time.time())),
            "pf_scraper_last_run_success": ("1 if the last run finished every category", int(not report["stopped_early"] and not report["unfinished_categories"])),
            "pf_scraper_stopped_early": ("1 if the last run was stopped early", int(report["stopped_early"])),
            "pf_scraper_pages_fetched": ("Pages fetched in the last run", report["pages_fetched"]),
            "pf_scraper_listings_saved": ("Listings saved in the last run", report["listings_saved"]),
            "pf_scraper_projects_saved": ("Project rows saved in the last run", report["projects_saved"]),
            "pf_scraper_errors": ("Errors in the last run", report["error_count"]),
            "pf_scraper_unfinished_categories": ("Categories not finished in the last run", len(report["unfinished_categories"])),
            "pf_scraper_duration_seconds": ("Duration of the last run", report["duration_s"]),
            "pf_scraper_vpn_paused_seconds": ("Time the last run spent waiting for the VPN", report.get("vpn_paused_s", 0)),
        }
        text = "".join(f"# HELP {k} {h}\n# TYPE {k} gauge\n{k} {v}\n" for k, (h, v) in values.items())
        tmp = out.with_suffix(".prom.tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, out)
        return out
    except OSError as e:
        print(f"metrics: {type(e).__name__}: {e}", flush=True)
        return None


# ---------------------------------------------------------------- one-time setup

def setup(env_path: Path) -> int:
    """Finds your chat id for a new bot and saves it in .env, then sends a test message.

    Before running: create the bot with @BotFather, put its token in .env as
    TELEGRAM_BOT_TOKEN, and send the new bot any message from your own Telegram account.
    """
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    env = dict(l.split("=", 1) for l in lines if "=" in l and not l.lstrip().startswith("#"))
    token = env.get("TELEGRAM_BOT_TOKEN", "").split("#")[0].strip()
    if not token:
        print(f"Put the token from @BotFather in {env_path} as TELEGRAM_BOT_TOKEN first.")
        return 1
    try:
        d = httpx.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=30).json()
    except Exception as e:
        print(f"Could not reach Telegram: {type(e).__name__}")
        return 1
    if not d.get("ok"):
        print(f"Telegram refused the token: {d.get('description')}")
        return 1
    chats = {}
    for u in d["result"]:
        c = (u.get("message") or {}).get("chat") or {}
        if c.get("type") == "private":
            chats[c["id"]] = c.get("username") or c.get("first_name") or ""
    if not chats:
        print("No message found. Open the new bot in Telegram, send it any message, then run this again.")
        return 1
    if len(chats) > 1:
        print(f"More than one person has messaged this bot: {chats}. Put your own id in .env as TELEGRAM_CHAT_ID by hand.")
        return 1
    chat_id, who = next(iter(chats.items()))
    done = False
    for i, l in enumerate(lines):
        if l.startswith("TELEGRAM_CHAT_ID="):
            lines[i], done = f"TELEGRAM_CHAT_ID={chat_id}", True
    if not done:
        lines.append(f"TELEGRAM_CHAT_ID={chat_id}")
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(env_path, 0o600)
    os.environ.update(TELEGRAM_BOT_TOKEN=token, TELEGRAM_CHAT_ID=str(chat_id))
    ok = send("🟢 <b>PF scraper bot is set up</b>\nRun summaries will arrive here.")
    print(f"Saved chat id {chat_id} ({who}) to {env_path}. Test message {'sent' if ok else 'FAILED'}.")
    return 0 if ok else 1


if __name__ == "__main__":
    import sys
    if sys.argv[1:2] == ["setup"]:
        sys.exit(setup(Path(__file__).resolve().parent.parent / ".env"))
    print("usage: python -m scraper.notify setup")
