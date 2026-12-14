"""Turns a saved Property Finder category page into a test fixture with personal data removed.

    python tests/make_fixture.py saved_page.html tests/fixtures/pf_category_page.html

Keeps only searchResult (meta + listings). Removes agents, every contact detail, free
text (titles and descriptions can hold phone numbers) and images. Broker and developer
company names stay, because the scraper keeps them.
"""
import json
import re
import sys

DROP = {"agent", "agent_preview", "client", "contact_options", "description", "title", "images", "rera",
        "share_url", "project_expert", "scoring_factors", "ranking_factors", "floor_plans", "video_url", "view_360"}
PERSONAL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+|(?<![\d.])(?:\+|00)?971[\s-]?\d{8,9}(?!\d)|(?<![\d.])05\d{8}(?!\d)|wa\.me|tel:|mailto:")


def clean(o, parent=None):
    if isinstance(o, dict):
        if parent == "broker":
            return {"name": o.get("name")}
        if parent == "developer":
            return {"name": o.get("name")}
        return {k: clean(v, k) for k, v in o.items() if k not in DROP}
    if isinstance(o, list):
        return [clean(v, parent) for v in o]
    return o


def main(src: str, dst: str) -> None:
    html = open(src, encoding="utf-8").read()
    data = json.loads(re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S).group(1))
    sr = data["props"]["pageProps"]["searchResult"]
    slim = {"props": {"pageProps": {"searchResult": clean({"meta": sr["meta"], "listings": sr["listings"]})}}}
    body = json.dumps(slim, ensure_ascii=False)
    hits = sorted({m.group(0) for m in PERSONAL.finditer(body)})
    if hits:
        sys.exit(f"personal-looking strings left in the fixture: {hits[:10]}")
    with open(dst, "w", encoding="utf-8") as f:
        f.write(f'<!DOCTYPE html><html><body><script id="__NEXT_DATA__" type="application/json">{body}</script></body></html>\n')
    print(f"wrote {dst}: {len(sr['listings'])} items, {len(body) // 1024} KB")


if __name__ == "__main__":
    main(*sys.argv[1:3])
