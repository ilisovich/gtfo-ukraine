#!/usr/bin/env python3
"""Refresh live bus data: Flixbus route pages (min duration + from-price) -> data/live_ground.json.

  python3 refresh_ground.py
"""
import html
import json
import re
import sys
import urllib.request
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE / "data" / "graph.json"
OUT = HERE / "data" / "live_ground.json"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36"


def _get(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", "ignore")


def parse(t):
    txt = re.sub(r"<script.*?</script>|<style.*?</style>", " ", t, flags=re.S)
    txt = html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", txt)))
    dur = re.search(r"(\d+)\s*hrs?\s*(\d+)\s*min", txt, re.I) or \
          re.search(r"(\d+)\s*hours?\s*(\d+)\s*min", txt, re.I)
    price = re.search(r"From\s*([\d.,]+)\s*€", txt)
    if not dur or not price:
        return None
    num = price.group(1)
    p = float(num.replace(".", "").replace(",", ".")) if "," in num else float(num)
    return {"hours": round(int(dur.group(1)) + int(dur.group(2)) / 60, 2), "price": p, "cur": "EUR"}


def refresh():
    g = json.loads(DATA.read_text())
    slugs = []
    for e in g["edges"]:
        s = e.get("flixbus")
        if s and s not in slugs:
            slugs.append(s)
    routes = {}
    for s in slugs:
        url = f"https://global.flixbus.com/bus-routes/bus-{s}"
        try:
            d = parse(_get(url))
        except Exception as ex:
            print(f"  ! {s}: {ex}", file=sys.stderr)
            continue
        if d:
            routes[s] = {**d, "url": url}
        else:
            print(f"  ! {s}: no duration/price parsed", file=sys.stderr)
    payload = {"fetched": date.today().isoformat(), "routes": routes}
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=1))
    return payload


if __name__ == "__main__":
    p = refresh()
    print(f"{len(p['routes'])} flixbus routes -> {OUT} (fetched {p['fetched']})")
