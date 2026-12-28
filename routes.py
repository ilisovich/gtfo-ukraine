#!/usr/bin/env python3
"""Ukraine exit planner - schedule-aware comparison of ways out of Ukraine.

  python3 routes.py --from Kyiv --to Amsterdam --date 2027-01-15 --window 3 --adults 2
  python3 routes.py --from Kyiv --to randstad --offline
  python3 routes.py --from Kyiv --to Amsterdam --matrix --offline     # day-by-day table
  python3 routes.py --from Kyiv --to Amsterdam --refresh             # re-fetch live bus fares

Ground data is curated in data/graph.json (stamped as_of, edges carry real
departure times where known or an average frequency); flights are live
Ryanair/Wizz fares; Flixbus route pages are live-overlaid from
data/live_ground.json (refresh_ground.py, 7-day freshness).
"""
import argparse
import html as htmlmod
import json
import sys
import time as _time
import unicodedata
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
DATA = HERE / "data" / "graph.json"
CACHE = HERE / "data" / "fares_cache.json"
GROUND = HERE / "data" / "live_ground.json"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
FLIGHT_H = 2.5  # shortcut: one block time for all flights
MAX_LEGS = 6
MAX_PATHS = 60000
NIGHT_EUR = 25  # note only, not added to ticket cost


def _norm(s):
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if not unicodedata.combining(c)).casefold().strip()


# ---------- graph ----------

def load_ground_live():
    if not GROUND.is_file():
        return {}
    d = json.loads(GROUND.read_text())
    try:
        age = (date.today() - date.fromisoformat(d["fetched"])).days
    except Exception:
        return {}
    if age > 7:
        return {}
    return {k: {**v, "fetched": d["fetched"]} for k, v in d.get("routes", {}).items()}


def load_graph():
    g = json.loads(DATA.read_text())
    overlay = load_ground_live()
    for e in g["edges"]:
        live = overlay.get(e.get("flixbus", ""))
        if live and "price" in live and "hours" in live:
            e["price"], e["cur"], e["hours"] = live["price"], live.get("cur", "EUR"), live["hours"]
            e["est"] = False
            e["note"] = f'live Flixbus {live["fetched"]}'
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
    import re
    found = re.findall(r"be\.wizzair\.com/([0-9.]+)", page)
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

    best = {}  # (orig, dest, date) -> (row, eur)
    for r in rows:
        cur = r.get("cur")
        if cur not in g["fx"]:
            continue
        eur = r["price"] * g["fx"][cur]
        k = (r["orig"], r["dest"], r["date"])
        if k not in best or eur < best[k][1]:
            best[k] = (r, eur)
    out = []
    for (o, d, dt), (r, eur) in best.items():
        fr = r["airline"] == "FR"
        times = [x.strip() for x in (r.get("time") or "12:00").split(",") if x.strip()]
        for hm in times:
            out.append({"from": o, "to": d, "mode": "flight",
                        "operator": "Ryanair" if fr else "Wizz Air",
                        "hours": FLIGHT_H, "price": r["price"], "cur": r["cur"], "_eur": eur,
                        "link": "https://www.ryanair.com/" if fr else "https://wizzair.com/",
                        "dep_abs": f"{dt} {hm}", "time": f"{dt} {hm}",
                        "note": "live fare, seat only, bags extra", "est": False})
    return out


# ---------- schedule-aware routing ----------

def find_paths(edges, src, dsts, max_legs=MAX_LEGS):
    adj = {}
    for e in edges:
        adj.setdefault(e["from"], []).append(e)
    out = []

    def dfs(node, seen, path, cost):
        if node in dsts and path:
            out.append({"legs": path, "cost": cost})
            return
        if len(path) >= max_legs or len(out) >= MAX_PATHS:
            return
        for e in adj.get(node, ()):
            if e["to"] in seen:
                continue
            dfs(e["to"], seen | {e["to"]}, path + [e], cost + e["_eur"])

    dfs(src, {src}, [], 0.0)
    return out


def next_departure(e, earliest, tzs):
    tzf = ZoneInfo(tzs[e["from"]])
    if "dep_abs" in e:  # flights: fixed date+time, local at origin airport
        d = datetime.fromisoformat(e["dep_abs"]).replace(tzinfo=tzf)
        return d if d >= earliest else None
    if e.get("dep"):  # discrete daily departures, local time at origin
        base = earliest.astimezone(tzf).date() - timedelta(days=1)
        best = None
        for k in range(5):
            dd = base + timedelta(days=k)
            for hm in e["dep"]:
                hh, mm = hm.split(":")
                cand = datetime.combine(dd, dtime(int(hh), int(mm)), tzinfo=tzf)
                if cand >= earliest and (best is None or cand < best):
                    best = cand
        return best
    return earliest + timedelta(minutes=e.get("freq_min", 60) / 2)  # average wait on a frequent service


def simulate(legs, start, tzs):
    t = start
    first_dep = None
    nights, info = [], []
    for i, e in enumerate(legs):
        if i == 0:
            earliest = t
        else:
            # 1h connection; 2h before a flight (check-in) or after a foot/car crossing
            need = 120 if (e["mode"] == "flight" or legs[i - 1]["mode"] in ("foot", "car")) else 60
            earliest = t + timedelta(minutes=need)
        dep = next_departure(e, earliest, tzs)
        if dep is None:
            return None
        if i and (dep - earliest) >= timedelta(hours=8):
            nights.append({"city": legs[i - 1]["to"], "hours": round((dep - earliest).total_seconds() / 3600)})
        if first_dep is None:
            first_dep = dep
        t = dep + timedelta(minutes=round((e["hours"] + e.get("buffer_h", 0.0)) * 60))
        info.append({"dep": dep, "arr": t})
    return {"dep": first_dep, "arr": t, "hours": (t - first_dep).total_seconds() / 3600,
            "nights": nights, "info": info}


def evaluate(paths, start, tzs):
    out = []
    for p in paths:
        s = simulate(p["legs"], start, tzs)
        if s:
            out.append({"legs": p["legs"], "cost": p["cost"], **s})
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


def _fmt(dt, tzs, node):
    return dt.astimezone(ZoneInfo(tzs[node])).strftime("%d %b %H:%M")


def leg_rows(r, tzs):
    rows = []
    for e, x in zip(r["legs"], r["info"]):
        rows.append({"from": e["from"], "to": e["to"], "mode": e["mode"], "operator": e["operator"],
                     "hours": round(e["hours"] + e.get("buffer_h", 0.0), 1), "price": e["price"],
                     "cur": e["cur"], "eur": round(e["_eur"], 2),
                     "dep": _fmt(x["dep"], tzs, e["from"]), "arr": _fmt(x["arr"], tzs, e["to"]),
                     "planned": e.get("time", ""), "note": e.get("note", ""),
                     "est": e.get("est", False), "link": e["link"]})
    return rows


# ---------- output ----------

def show(origin, to_label, routes, args, g, live, n_ground):
    print(f'\n{origin} -> {to_label} · depart {args.date} {args.start} · ±{args.window}d window for flights · {args.adults} adult(s)')
    print(f'data as of {g["as_of"]} · flights: {"live" if live else "off"} · live bus overlay: {n_ground} routes '
          f'· per person (total for {args.adults})')
    if not routes:
        print("  no route within", args.max_legs, "legs")
        return
    che = sorted(routes, key=lambda r: (r["cost"], r["hours"]))[:args.top]
    fas = sorted(routes, key=lambda r: (r["hours"], r["cost"]))[:5]
    print("\n  CHEAPEST")
    for i, r in enumerate(che, 1):
        nt = f' +{r["nights"][0]["hours"]}h in {r["nights"][0]["city"]}' if r["nights"] else ""
        print(f'  {i:2}. €{r["cost"]:5.0f} (€{r["cost"]*args.adults:5.0f}) {r["hours"]:5.1f}h {len(r["legs"])} legs  '
              f'arr {_fmt(r["arr"], g["tz"], r["legs"][-1]["to"])}{nt}  {route_str(r)}')
    nowait = sorted([r for r in routes if all(n["hours"] < 12 for n in r["nights"])],
                    key=lambda r: (r["cost"], r["hours"]))[:5]
    if nowait:
        print("\n  CHEAPEST WITH NO WAIT OVER 12h")
        for i, r in enumerate(nowait, 1):
            print(f'  {i:2}. €{r["cost"]:5.0f} (€{r["cost"]*args.adults:5.0f}) {r["hours"]:5.1f}h {len(r["legs"])} legs  '
                  f'arr {_fmt(r["arr"], g["tz"], r["legs"][-1]["to"])}  {route_str(r)}')
    print("\n  FASTEST")
    for r in fas:
        print(f'      €{r["cost"]:5.0f} (€{r["cost"]*args.adults:5.0f}) {r["hours"]:5.1f}h {len(r["legs"])} legs  '
              f'arr {_fmt(r["arr"], g["tz"], r["legs"][-1]["to"])}  {route_str(r)}')
    print("\n  TOP PICK DETAIL")
    top = che[0]
    for i, x in enumerate(leg_rows(top, g["tz"])):
        est = " ~" if x["est"] else ""
        print(f'    {x["from"]:>15} -> {x["to"]:<15} {x["mode"]:<11} {x["operator"]:<32} {x["hours"]:4.1f}h  €{x["eur"]:6.1f}{est}')
        print(f'        dep {x["dep"]}  arr {x["arr"]}' + (f'  (planned: {x["planned"]})' if x["planned"] else ""))
        print(f'        {x["link"]}' + (f'  ({x["note"]})' if x["note"] else ""))
        if i < len(top["nights"]) and top["nights"][i]["city"] == x["to"]:
            print(f'        >> long wait in {x["to"]} ~{top["nights"][i]["hours"]}h (budget ~€{NIGHT_EUR}/night, e.g. hotel or sleeper)')


def show_matrix(origin, to_label, paths, args, g):
    print(f'\n{origin} -> {to_label} · day-by-day {args.date} ±{args.window}d · depart {args.start} · {args.adults} adult(s)'
          f' · {"live flights" if not args.offline else "offline"}')
    print(f'  {"date":<11} {"cheapest":>44} | {"fastest"}')
    base = date.fromisoformat(args.date)
    tz0 = ZoneInfo(g["tz"][origin])
    for k in range(-args.window, args.window + 1):
        d = base + timedelta(days=k)
        st = datetime.combine(d, dtime(*map(int, args.start.split(":"))), tzinfo=tz0)
        rs = pareto(evaluate(paths, st, g["tz"]))
        if not rs:
            print(f'  {d.isoformat():<11} none')
            continue
        c = min(rs, key=lambda r: (r["cost"], r["hours"]))
        f = min(rs, key=lambda r: (r["hours"], r["cost"]))
        print(f'  {d.isoformat():<11} €{c["cost"]:5.0f} {c["hours"]:5.1f}h  {route_str(c)[:58]:<58} | '
              f'€{f["cost"]:5.0f} {f["hours"]:5.1f}h  {route_str(f)[:58]}')


CSS = """
:root{color-scheme:dark}
body{background:#14161a;color:#e6e6e6;font:14px/1.5 system-ui,sans-serif;max-width:86em;margin:0 auto;padding:1.2em}
h1{font-size:1.3em;margin:.2em 0}h2{font-size:1.05em;margin:1.4em 0 .4em;color:#ffb454}
table{border-collapse:collapse;width:100%;margin:.4em 0 1em}
th,td{border-bottom:1px solid #2a2f37;padding:.35em .5em;text-align:left;vertical-align:top}
th{color:#9aa4b2;font-weight:500;font-size:.85em;text-transform:uppercase;letter-spacing:.03em}
td.n{text-align:right;white-space:nowrap}
.route{font-family:ui-monospace,monospace;font-size:.92em}
.est{color:#c9a227}.mut{color:#8b95a3;font-size:.85em}
a{color:#7fb8ff;text-decoration:none}a:hover{text-decoration:underline}
"""


def render_html(origin, to_label, routes, args, g, live, n_ground):
    che = sorted(routes, key=lambda r: (r["cost"], r["hours"]))[:args.top]
    fas = sorted(routes, key=lambda r: (r["hours"], r["cost"]))[:5]
    h = ["<!doctype html><html lang='en'><head><meta charset='utf-8'>",
         "<meta name='viewport' content='width=device-width,initial-scale=1'>",
         f"<title>{htmlmod.escape(origin)} → {htmlmod.escape(to_label)}</title><style>{CSS}</style></head><body>",
         f"<h1>{htmlmod.escape(origin)} → {htmlmod.escape(to_label)}</h1>",
         f"<p class='mut'>depart {args.date} {args.start} · flights ±{args.window}d · {args.adults} adult(s) · "
         f"data as of {g['as_of']} · flights: {'live' if live else 'off'} · live bus overlay: {n_ground} · per person (total)</p>"]
    for title, rows in (("Cheapest", che), ("Fastest", fas)):
        h.append(f"<h2>{title}</h2><table><tr><th>#</th><th>€</th><th>total</th><th>time</th><th>legs</th>"
                 f"<th>arrives</th><th>route</th></tr>")
        for i, r in enumerate(rows, 1):
            nt = f' +{r["nights"][0]["hours"]}h in {r["nights"][0]["city"]}' if r["nights"] else ""
            h.append(f"<tr><td class='n'>{i}</td><td class='n'>€{r['cost']:.0f}</td>"
                     f"<td class='n'>€{r['cost']*args.adults:.0f}</td><td class='n'>{r['hours']:.1f}h</td>"
                     f"<td class='n'>{len(r['legs'])}</td><td class='n'>{htmlmod.escape(_fmt(r['arr'], g['tz'], r['legs'][-1]['to'])+nt)}</td>"
                     f"<td class='route'>{htmlmod.escape(route_str(r))}</td></tr>")
        h.append("</table>")
    nowait = sorted([r for r in routes if all(n["hours"] < 12 for n in r["nights"])],
                    key=lambda r: (r["cost"], r["hours"]))[:5]
    if nowait:
        h.append("<h2>Cheapest with no wait over 12h</h2><table><tr><th>#</th><th>€</th><th>total</th><th>time</th>"
                 "<th>legs</th><th>arrives</th><th>route</th></tr>")
        for i, r in enumerate(nowait, 1):
            h.append(f"<tr><td class='n'>{i}</td><td class='n'>€{r['cost']:.0f}</td>"
                     f"<td class='n'>€{r['cost']*args.adults:.0f}</td><td class='n'>{r['hours']:.1f}h</td>"
                     f"<td class='n'>{len(r['legs'])}</td><td class='n'>{htmlmod.escape(_fmt(r['arr'], g['tz'], r['legs'][-1]['to']))}</td>"
                     f"<td class='route'>{htmlmod.escape(route_str(r))}</td></tr>")
        h.append("</table>")
    top = che[0]
    h.append("<h2>Top pick detail</h2><table><tr><th>leg</th><th>mode</th><th>operator</th><th>depart</th><th>arrive</th>"
             "<th>€</th><th>note</th></tr>")
    for x in leg_rows(top, g["tz"]):
        est = " <span class='est'>~est</span>" if x["est"] else ""
        h.append(f"<tr><td class='route'>{htmlmod.escape(x['from'])} → {htmlmod.escape(x['to'])}</td>"
                 f"<td>{htmlmod.escape(x['mode'])}</td><td>{htmlmod.escape(x['operator'])}</td>"
                 f"<td>{htmlmod.escape(x['dep'])}</td><td>{htmlmod.escape(x['arr'])}</td>"
                 f"<td class='n'>€{x['eur']:.1f}{est}</td>"
                 f"<td>{htmlmod.escape(x['note'])} <a href='{htmlmod.escape(x['link'])}'>book</a></td></tr>")
    h.append("</table>")
    if top["nights"]:
        h.append("<p class='mut'>Nights on the way: " +
                 ", ".join(f"{n['city']} (~{n['hours']}h wait)" for n in top["nights"]) +
                 f" — budget ~€{NIGHT_EUR}/night, not included in the ticket total.</p>")
    h.append("<p class='mut'>~est = typical price, not a published fare. Live flight fares move by the hour. "
             "Frequent services use an average wait; check the departure before booking.</p></body></html>")
    return "\n".join(h)


def write_html(path, origin, to_label, routes, args, g, live, n_ground):
    Path(path).write_text(render_html(origin, to_label, routes, args, g, live, n_ground))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="origins", default="Kyiv", help="origin city or comma list (default Kyiv)")
    ap.add_argument("--to", dest="dests", default="", help="city, set name (randstad) or comma list (default Amsterdam)")
    ap.add_argument("--date", default=(date.today() + timedelta(days=7)).isoformat(), help="YYYY-MM-DD (departure day)")
    ap.add_argument("--start", default="00:00", help="earliest departure time on --date, HH:MM (default 00:00)")
    ap.add_argument("--window", type=int, default=3, help="± days around --date searched for flights (default 3)")
    ap.add_argument("--adults", type=int, default=1)
    ap.add_argument("--max-legs", type=int, default=MAX_LEGS)
    ap.add_argument("--offline", action="store_true", help="skip live flight fares")
    ap.add_argument("--refresh", action="store_true", help="refresh the Flixbus live overlay first")
    ap.add_argument("--matrix", action="store_true", help="day-by-day table across the window")
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--json", dest="json_out", default="")
    ap.add_argument("--html", dest="html_out", default="")
    a = ap.parse_args()

    if a.refresh:
        import refresh_ground
        p = refresh_ground.refresh()
        print(f"refreshed {len(p['routes'])} flixbus routes", file=sys.stderr)

    g = load_graph()
    tzs = g["tz"]
    n_ground = len(load_ground_live())
    nodes = {e["from"] for e in g["edges"]} | {e["to"] for e in g["edges"]}
    nodes |= set(g["flights"]["origins"]) | set(g["flights"]["arrivals"])
    lookup = {_norm(n): n for n in nodes}

    origins = [lookup.get(_norm(x), x) for x in a.origins.split(",") if x.strip()]
    to_raw = a.dests.strip() or g["default_destination"]
    if to_raw in g["destination_sets"]:
        dests, to_label = list(g["destination_sets"][to_raw]), to_raw
    else:
        dests = [lookup.get(_norm(x), x) for x in to_raw.split(",") if x.strip()]
        to_label = ", ".join(dests)
    bad = [x for x in origins + dests if x not in nodes]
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

    hh, mm = map(int, a.start.split(":"))
    all_out = []
    for origin in origins:
        paths = find_paths(edges, origin, set(dests), a.max_legs)
        st = datetime.combine(date.fromisoformat(a.date), dtime(hh, mm), tzinfo=ZoneInfo(tzs[origin]))
        if a.matrix:
            show_matrix(origin, to_label, paths, a, g)
            continue
        routes = pareto(evaluate(paths, st, tzs))
        show(origin, to_label, routes, a, g, live, n_ground)
        for r in routes:
            all_out.append({"origin": origin, "destinations": dests, "depart": r["dep"].isoformat(),
                            "arrive": r["arr"].isoformat(), "cost_eur": round(r["cost"], 2),
                            "cost_total_eur": round(r["cost"] * a.adults, 2), "hours": round(r["hours"], 1),
                            "nights": r["nights"], "legs": leg_rows(r, tzs)})
    if a.json_out and all_out:
        Path(a.json_out).write_text(json.dumps(all_out, ensure_ascii=False, indent=1))
    if a.html_out and len(origins) == 1 and not a.matrix:
        paths = find_paths(edges, origins[0], set(dests), a.max_legs)
        st = datetime.combine(date.fromisoformat(a.date), dtime(hh, mm), tzinfo=ZoneInfo(tzs[origins[0]]))
        write_html(a.html_out, origins[0], to_label, pareto(evaluate(paths, st, tzs)), a, g, live, n_ground)
    print()


if __name__ == "__main__":
    main()
