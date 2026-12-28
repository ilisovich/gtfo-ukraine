#!/usr/bin/env python3
"""Ukraine exit planner - compare ways out of Ukraine to a destination.

  python3 routes.py --from Kyiv --to Amsterdam --date 2027-01-15 --window 3 --adults 2
  python3 routes.py --from Kyiv --to randstad --offline
  python3 routes.py --from Kyiv --to Amsterdam --json out.json --html out.html

Ground data is curated in data/graph.json (stamped as_of); flights are live
fares from the Ryanair/Wizz APIs when --offline is not passed (cached 12h).

shortcut: connections are flat (1h layover, +1h after foot/car/flight), no clock
times; real timetables can force an overnight stop between legs.
"""
import argparse
import html
import json
import sys
import time as _time
import unicodedata
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE / "data" / "graph.json"
CACHE = HERE / "data" / "fares_cache.json"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
FLIGHT_H = 2.5  # shortcut: one block time for all flights; refine per route when it matters
MAX_LEGS = 6
MAX_PATHS = 50000


def _norm(s):
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if not unicodedata.combining(c)).casefold().strip()


def load_graph():
    g = json.loads(DATA.read_text())
    for e in g["edges"]:
        e["_eur"] = e["price"] * g["fx"][e["cur"]]
    return g


# ---------- live flights (Ryanair fare-finder + Wizz timetable) ----------

def _req(url, data=None):
    h = {"User-Agent": UA, "Accept": "application/json"}
    if data is not None:
        h.update({"Content-Type": "application/json", "Origin": "https://wizzair.com",
                  "Referer": "https://wizzair.com/"})
    req = urllib.request.Request(url, data=data, headers=h)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def ryanair(orig, d1, d2, dests):
    url = ("https://www.ryanair.com/api/farfnd/v4/oneWayFares"
           f"?departureAirportIataCode={orig}&outboundDepartureDateFrom={d1}"
           f"&outboundDepartureDateTo={d2}&market=en-gb&adultPaxCount=1")
    out = []
    for f in _req(url).get("fares", []):
        o = f["outbound"]
        a = o["arrivalAirport"]
        p = o.get("price") or {}
        if a["iataCode"] in dests and p.get("value"):
            out.append({"airline": "FR", "orig": orig, "dest": a["iataCode"],
                        "date": o["departureDate"][:10], "time": o["departureDate"][11:16],
                        "price": p["value"], "cur": p["currencyCode"]})
    return out


def wizz_version():
    req = urllib.request.Request("https://wizzair.com/en-gb", headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        page = r.read().decode("utf8", "ignore")
    found = __import__("re").findall(r"be\.wizzair\.com/([0-9.]+)", page)
    if not found:
        raise RuntimeError("wizz api version not found")
    return found[0]


def wizz_one(ver, orig, dest, d1, d2):
    body = json.dumps({"flightList": [{"departureStation": orig, "arrivalStation": dest,
                                       "from": d1, "to": d2}],
                       "priceType": "regular", "adultCount": 1, "childCount": 0, "infantCount": 0}).encode()
    try:
        payload = _req(f"https://be.wizzair.com/{ver}/Api/search/timetable", body)
    except Exception:
        return []
    out = []
    for f in payload.get("outboundFlights", []):
        price = f.get("originalPrice") or {}
        if not price.get("amount"):
            continue
        out.append({"airline": "W6", "orig": orig, "dest": dest,
                    "date": f["departureDate"][:10],
                    "time": ",".join(t[11:16] for t in f.get("departureDates", [])),
                    "price": price["amount"], "cur": price.get("currencyCode")})
    return out


def live_flight_edges(g, d1, d2):
    origins = g["flights"]["origins"]
    dests = set(g["flights"]["arrivals"])
    key = f"{d1}|{d2}|{','.join(origins)}|{','.join(sorted(dests))}"
    cache = json.loads(CACHE.read_text()) if CACHE.is_file() else {}
    hit = cache.get(key)
    if hit and _time.time() - hit["ts"] < 12 * 3600:
        rows = hit["rows"]
    else:
        rows = []
        for o in origins:
            try:
                rows += ryanair(o, d1, d2, dests)
            except Exception as e:
                print(f"  ! ryanair {o}: {e}", file=sys.stderr)
        try:
            ver = wizz_version()
            pairs = [(o, d) for o in origins for d in sorted(dests)]
            with ThreadPoolExecutor(max_workers=6) as ex:
                for chunk in ex.map(lambda p: wizz_one(ver, p[0], p[1], d1, d2), pairs):
                    rows += chunk
        except Exception as e:
            print(f"  ! wizz: {e}", file=sys.stderr)
        cache[key] = {"ts": _time.time(), "rows": rows}
        CACHE.write_text(json.dumps(cache))

    best = {}
    for r in rows:
        cur = r.get("cur")
        if cur not in g["fx"]:
            continue
        eur = r["price"] * g["fx"][cur]
        k = (r["orig"], r["dest"])
        if k not in best or eur < best[k][1]:
            best[k] = (r, eur)
    out = []
    for (o, d), (r, eur) in best.items():
        fr = r["airline"] == "FR"
        out.append({"from": o, "to": d, "mode": "flight",
                    "operator": "Ryanair" if fr else "Wizz Air",
                    "hours": FLIGHT_H, "price": r["price"], "cur": r["cur"], "_eur": eur,
                    "link": "https://www.ryanair.com/" if fr else "https://wizzair.com/",
                    "time": f'{r["date"]} {r["time"]}',
                    "note": "live fare, seat only, bags extra", "est": False})
    return out


# ---------- routing ----------

def find_paths(edges, src, dsts, max_legs=MAX_LEGS):
    adj = {}
    for e in edges:
        adj.setdefault(e["from"], []).append(e)
    out = []

    def dfs(node, seen, path, cost, hours):
        if node in dsts and path:
            out.append({"legs": path, "cost": cost, "hours": hours})
            return
        if len(path) >= max_legs or len(out) >= MAX_PATHS:
            return
        for e in adj.get(node, ()):
            if e["to"] in seen:
                continue
            lay = 0.0
            if path:
                # 1h layover; +1h before a flight (check-in/security) or after a do-it-yourself crossing
                lay = 2.0 if (e["mode"] == "flight" or path[-1]["mode"] in ("foot", "car")) else 1.0
            dfs(e["to"], seen | {e["to"]}, path + [e], cost + e["_eur"],
                hours + e["hours"] + e.get("buffer_h", 0.0) + lay)

    dfs(src, {src}, [], 0.0, 0.0)
    return out


def pareto(routes):
    keep = []
    for r in sorted(routes, key=lambda r: (r["cost"], r["hours"], len(r["legs"]))):
        if any(o["cost"] <= r["cost"] and o["hours"] <= r["hours"]
               and len(o["legs"]) <= len(r["legs"]) for o in keep):
            continue
        keep.append(r)
    return keep


def route_str(r):
    s = r["legs"][0]["from"]
    for e in r["legs"]:
        s += f' -{e["mode"]}-> {e["to"]}'
    return s


def leg_rows(r):
    rows = []
    for e in r["legs"]:
        rows.append({"from": e["from"], "to": e["to"], "mode": e["mode"], "operator": e["operator"],
                     "hours": e["hours"] + e.get("buffer_h", 0.0), "price": e["price"], "cur": e["cur"],
                     "eur": round(e["_eur"], 2), "time": e.get("time", ""), "note": e.get("note", ""),
                     "est": e.get("est", False), "link": e["link"]})
    return rows


# ---------- output ----------

def show(origin, to_label, routes, args, g, live):
    print(f'\n{origin} -> {to_label} · date {args.date} ±{args.window}d · {args.adults} adult(s)')
    print(f'data as of {g["as_of"]} · flights: {"live" if live else "off"} · per person (total for {args.adults})')
    if not routes:
        print("  no route within", args.max_legs, "legs")
        return
    che = sorted(routes, key=lambda r: (r["cost"], r["hours"]))[:args.top]
    fas = sorted(routes, key=lambda r: (r["hours"], r["cost"]))[:5]
    print("\n  CHEAPEST")
    for i, r in enumerate(che, 1):
        print(f'  {i:2}. €{r["cost"]:5.0f} (€{r["cost"]*args.adults:5.0f}) {r["hours"]:5.1f}h {len(r["legs"])} legs  {route_str(r)}')
    print("\n  FASTEST")
    seen = set()
    for r in fas:
        key = id(r)
        if key in seen:
            continue
        seen.add(key)
        print(f'      €{r["cost"]:5.0f} (€{r["cost"]*args.adults:5.0f}) {r["hours"]:5.1f}h {len(r["legs"])} legs  {route_str(r)}')
    top = che[0]
    print("\n  TOP PICK DETAIL")
    for x in leg_rows(top):
        t = f'  [{x["time"]}]' if x["time"] else ""
        est = " ~" if x["est"] else ""
        print(f'    {x["from"]:>15} -> {x["to"]:<15} {x["mode"]:<5} {x["operator"]:<30} {x["hours"]:4.1f}h  €{x["eur"]:6.1f}{est}{t}')
        note = f'  ({x["note"]})' if x["note"] else ""
        print(f'        {x["link"]}{note}')


CSS = """
:root{color-scheme:dark}
body{background:#14161a;color:#e6e6e6;font:14px/1.5 system-ui,sans-serif;max-width:80em;margin:0 auto;padding:1.2em}
h1{font-size:1.3em;margin:.2em 0}h2{font-size:1.05em;margin:1.4em 0 .4em;color:#ffb454}
table{border-collapse:collapse;width:100%;margin:.4em 0 1em}
th,td{border-bottom:1px solid #2a2f37;padding:.35em .5em;text-align:left;vertical-align:top}
th{color:#9aa4b2;font-weight:500;font-size:.85em;text-transform:uppercase;letter-spacing:.03em}
td.n{text-align:right;white-space:nowrap}
.route{font-family:ui-monospace,monospace;font-size:.92em}
.est{color:#c9a227}.mut{color:#8b95a3;font-size:.85em}
.legs{margin:.2em 0 .9em 1.2em;padding:0;list-style:none}
.legs li{padding:.15em 0}
a{color:#7fb8ff;text-decoration:none}a:hover{text-decoration:underline}
"""


def write_html(path, origin, to_label, routes, args, g, live):
    che = sorted(routes, key=lambda r: (r["cost"], r["hours"]))[:args.top]
    fas = sorted(routes, key=lambda r: (r["hours"], r["cost"]))[:5]
    h = []
    h.append("<!doctype html><html lang='en'><head><meta charset='utf-8'>")
    h.append("<meta name='viewport' content='width=device-width,initial-scale=1'>")
    h.append(f"<title>{html.escape(origin)} → {html.escape(to_label)}</title><style>{CSS}</style></head><body>")
    h.append(f"<h1>{html.escape(origin)} → {html.escape(to_label)}</h1>")
    h.append(f"<p class='mut'>date {args.date} ±{args.window}d · {args.adults} adult(s) · data as of {g['as_of']} · "
             f"flights: {'live' if live else 'off'} · prices per person, total in brackets</p>")
    for title, rows in (("Cheapest", che), ("Fastest", fas)):
        h.append(f"<h2>{title}</h2><table><tr><th>#</th><th>€</th><th>total</th><th>time</th><th>legs</th><th>route</th></tr>")
        for i, r in enumerate(rows, 1):
            h.append(f"<tr><td class='n'>{i}</td><td class='n'>€{r['cost']:.0f}</td>"
                     f"<td class='n'>€{r['cost']*args.adults:.0f}</td><td class='n'>{r['hours']:.1f}h</td>"
                     f"<td class='n'>{len(r['legs'])}</td><td class='route'>{html.escape(route_str(r))}</td></tr>")
        h.append("</table>")
    h.append("<h2>Top pick detail</h2><table><tr><th>leg</th><th>mode</th><th>operator</th><th>time</th><th>€</th><th>note</th></tr>")
    for x in leg_rows(che[0]):
        est = " <span class='est'>~est</span>" if x["est"] else ""
        h.append(f"<tr><td class='route'>{html.escape(x['from'])} → {html.escape(x['to'])}</td>"
                 f"<td>{html.escape(x['mode'])}</td><td>{html.escape(x['operator'])}</td>"
                 f"<td>{html.escape(x['time'])}</td><td class='n'>€{x['eur']:.1f}{est}</td>"
                 f"<td>{html.escape(x['note'])} <a href='{html.escape(x['link'])}'>book</a></td></tr>")
    h.append("</table><p class='mut'>~est = typical price, not a published fare. Live flight fares move by the hour. "
             "Connections are flat (1h layover, +1h after foot/car/flight); check real departure times before booking.</p>")
    h.append("</body></html>")
    Path(path).write_text("\n".join(h))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="origins", default="Kyiv", help="origin city or comma list (default Kyiv)")
    ap.add_argument("--to", dest="dests", default="", help="city, set name (randstad) or comma list (default Amsterdam)")
    ap.add_argument("--date", default=(date.today() + timedelta(days=7)).isoformat(), help="YYYY-MM-DD")
    ap.add_argument("--window", type=int, default=3, help="± days around --date searched for flights (default 3)")
    ap.add_argument("--adults", type=int, default=1)
    ap.add_argument("--max-legs", type=int, default=MAX_LEGS)
    ap.add_argument("--offline", action="store_true", help="skip live flight fares")
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--json", dest="json_out", default="")
    ap.add_argument("--html", dest="html_out", default="")
    a = ap.parse_args()

    g = load_graph()
    nodes = {e["from"] for e in g["edges"]} | {e["to"] for e in g["edges"]}
    nodes |= set(g["flights"]["origins"]) | set(g["flights"]["arrivals"])
    lookup = {_norm(n): n for n in nodes}

    origins = [lookup.get(_norm(x), x) for x in a.origins.split(",") if x.strip()]
    bad = [o for o in origins if o not in nodes]
    to_raw = a.dests.strip() or g["default_destination"]
    if to_raw in g["destination_sets"]:
        dests, to_label = list(g["destination_sets"][to_raw]), to_raw
    else:
        dests = [lookup.get(_norm(x), x) for x in to_raw.split(",") if x.strip()]
        bad += [d for d in dests if d not in nodes]
        to_label = ", ".join(dests)
    if bad:
        sys.exit(f"unknown place(s): {', '.join(bad)}")

    edges = list(g["edges"])
    live = not a.offline
    if live:
        d = date.fromisoformat(a.date)
        d1, d2 = (d - timedelta(days=a.window)).isoformat(), (d + timedelta(days=a.window)).isoformat()
        print(f"fetching live flight fares {d1}..{d2} ...", file=sys.stderr)
        edges += live_flight_edges(g, d1, d2)
        print(f"  {len(edges) - len(g['edges'])} flight edges", file=sys.stderr)

    all_out = []
    for origin in origins:
        routes = pareto(find_paths(edges, origin, set(dests), a.max_legs))
        show(origin, to_label, routes, a, g, live)
        for r in routes:
            all_out.append({"origin": origin, "destinations": dests, "cost_eur": round(r["cost"], 2),
                            "cost_total_eur": round(r["cost"] * a.adults, 2), "hours": round(r["hours"], 1),
                            "legs": leg_rows(r)})
    if a.json_out:
        Path(a.json_out).write_text(json.dumps(all_out, ensure_ascii=False, indent=1))
    if a.html_out and len(origins) == 1:
        routes = pareto(find_paths(edges, origins[0], set(dests), a.max_legs))
        write_html(a.html_out, origins[0], to_label, routes, a, g, live)
    print()


if __name__ == "__main__":
    main()
