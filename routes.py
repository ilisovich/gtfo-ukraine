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
html{background:#06183c}
body{margin:0;padding:16px 6px 44px;color:#111;background:#06183c;
  background-image:radial-gradient(#1c4180 1px,transparent 1.6px),radial-gradient(#122c5c 1px,transparent 1.4px);
  background-size:26px 26px,17px 17px;background-position:0 0,9px 11px;
  font:11px/1.5 Verdana,Tahoma,Arial,Helvetica,sans-serif}
a{color:#0000cc;text-decoration:underline}
a:visited{color:#551a8b}
a:hover{color:#cc0000}
.page{max-width:860px;margin:0 auto;background:#fff;border:2px outset #b7c6e2;box-shadow:0 8px 26px rgba(0,0,0,.6)}
.masthead{position:relative;padding:12px 16px 10px;border-bottom:2px solid #000;
  background:linear-gradient(180deg,#2a5cae 0%,#0e3172 55%,#081f4c 100%)}
.brand{font:bold 27px/1.05 Verdana,Tahoma,sans-serif;letter-spacing:.01em;margin:0;color:#fff;
  text-shadow:2px 2px 0 #04102b}
.brand b{color:#ffe14d}
.brand i{font-style:normal;color:#9cc0ff;font-size:.55em;font-weight:normal;vertical-align:middle;padding:0 .25em}
.stamp{position:absolute;right:14px;top:12px;text-align:right;font:bold 10px Verdana,sans-serif;
  letter-spacing:.08em;text-transform:uppercase;color:#bcd3ff;line-height:1.6}
.stamp .on{color:#7dff6a}
.marquee{overflow:hidden;white-space:nowrap;background:#04122e;border-bottom:2px solid #000;
  color:#ffe14d;font:bold 11px Verdana,sans-serif;padding:4px 0}
.marquee span{display:inline-block;animation:scroll 38s linear infinite}
@keyframes scroll{from{transform:translateX(0)}to{transform:translateX(-50%)}}
nav{display:flex;gap:3px;background:#c9d6ea;padding:4px 10px 0;border-bottom:2px solid #8aa0c4}
nav a{font:bold 11px Verdana,sans-serif;color:#0a2a63;text-decoration:none;padding:2px 10px 3px;
  background:#e8eef8;border:2px outset #eef3fb;border-color:#fff #8ba2c7 #8ba2c7 #fff}
nav a:hover{background:#fff;color:#000}
.wrap{padding:2px 0 10px}
h2{font:bold 13px Verdana,sans-serif;color:#0a2a63;margin:16px 14px 5px;padding:3px 8px;
  background:linear-gradient(90deg,#dbe7f9 0%,#fff 75%);border-left:4px solid #33539e;
  display:flex;align-items:center;gap:7px}
h2 .num{font:bold 11px "Courier New",monospace;color:#fff;background:#33539e;padding:0 5px}
h2 .pk{margin-left:auto;font:normal 11px Verdana,sans-serif;color:#444}
.new{font:bold 10px Verdana,sans-serif;color:#fff;background:#cc0000;padding:0 4px;
  animation:blink 1s steps(1) infinite}
@keyframes blink{50%{opacity:0}}
table.board{width:calc(100% - 28px);margin:0 14px 12px;border-collapse:collapse;font:11px Verdana,sans-serif;
  background:#fff;border:1px solid #7d8ba6}
table.board th{background:linear-gradient(180deg,#4b7ccc,#1d4f9c 60%,#123a7e);color:#fff;
  font:bold 10px Verdana,sans-serif;text-transform:uppercase;letter-spacing:.05em;text-align:left;
  padding:4px 6px;border:1px solid #0a2a63}
table.board td{border:1px solid #b9c6dd;padding:4px 6px;vertical-align:top}
table.board tbody tr:nth-child(even) td{background:#eef4fd}
table.board tbody tr:hover td{background:#ffffd6}
td.c-rank{color:#777;text-align:center;width:2.2em}
td.price{font:bold 15px "Courier New",monospace;color:#9c1a00;white-space:nowrap}
td.price span{display:block;font:normal 10px Verdana,sans-serif;color:#555;font-weight:normal}
td.dur{font:bold 12px "Courier New",monospace;white-space:nowrap}
td.dur small{font:normal 10px Verdana,sans-serif;color:#555}
td.c-arr{white-space:nowrap}
td.c-arr .wait{display:block;color:#a35a00;font-size:10px;font-weight:bold}
td.route{line-height:2}
.nd{white-space:nowrap}
.m{display:inline-block;font:bold 9px Verdana,sans-serif;letter-spacing:.02em;text-transform:uppercase;
  padding:1px 4px;border:1px solid #555;background:#e6e6e6;color:#222;margin:0 2px;vertical-align:1px;
  white-space:nowrap}
.m.train{background:#1d4f9c;border-color:#0a2a63;color:#fff}
.m.bus{background:#2f7d32;border-color:#1a4c1c;color:#fff}
.m.marshrutka{background:#ffb03b;border-color:#8a5a00;color:#3a2300}
.m.foot{background:#fff;border-style:dashed;color:#444}
.m.flight{background:#d40000;border-color:#800000;color:#fff}
.est{color:#a35a00;font-weight:bold}
.win{margin:10px 14px 4px;border:2px outset #c8d2e4;background:#f4f4f0}
.win .bar{background:linear-gradient(90deg,#0a2a63 0%,#3a6fc0 55%,#0a2a63 100%);color:#fff;
  font:bold 11px Verdana,sans-serif;padding:3px 8px;letter-spacing:.04em;display:flex;
  justify-content:space-between;align-items:center}
.win .bar .btns i{font-style:normal;display:inline-block;width:14px;height:12px;line-height:12px;
  text-align:center;background:#d4d0c8;color:#000;border:1px solid #888;font:bold 9px Tahoma,sans-serif;
  margin-left:2px;vertical-align:middle}
.win .in{padding:10px 12px}
.fields{display:grid;grid-template-columns:repeat(auto-fit,minmax(8em,1fr));gap:8px 14px}
.f label{display:block;font:bold 10px Verdana,sans-serif;color:#1c3a73;margin-bottom:2px;
  text-transform:uppercase;letter-spacing:.04em}
.f input{width:100%;border:2px inset #b9c3d3;background:#fff;font:12px Verdana,sans-serif;padding:2px 4px;color:#000}
.f input:focus{outline:1px dotted #000;background:#ffffe0}
.rowbar{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-top:10px;flex-wrap:wrap}
.toggles label{font:11px Verdana,sans-serif;color:#222;margin-right:16px;cursor:pointer}
.toggles input{vertical-align:-1px;margin-right:3px}
button{font:bold 11px Verdana,sans-serif;color:#000;padding:4px 16px;cursor:pointer;
  background:linear-gradient(180deg,#fff,#cfd8e8 55%,#b9c6dc);
  border:2px outset #e4e9f2;border-color:#fff #7d8ba6 #7d8ba6 #fff}
button:hover{background:linear-gradient(180deg,#fff,#dbe6fb 55%,#c3d3f0)}
button:active{border-style:inset}
.ticket{margin:0 14px 12px;border:2px outset #c8d2e4;background:#fff}
.ticket .bar{background:linear-gradient(90deg,#0a2a63 0%,#3a6fc0 55%,#0a2a63 100%);color:#fff;
  font:bold 11px Verdana,sans-serif;padding:3px 8px;letter-spacing:.04em}
.leg{display:grid;grid-template-columns:6.4em 1fr auto;gap:0 10px;padding:6px 10px;border-bottom:1px dotted #9aa8c4}
.leg:last-child{border-bottom:0}
.leg .t b{display:block;font:bold 14px "Courier New",monospace}
.leg .t span{display:block;font:10px Verdana,sans-serif;color:#555}
.leg .where{font:bold 12px Verdana,sans-serif}
.leg .where i{font-style:normal;font-weight:normal;color:#555}
.leg .op{font:11px Verdana,sans-serif;color:#33539e}
.leg .lnk{font:10px Verdana,sans-serif;color:#555;word-break:break-all}
.leg .p{font:bold 14px "Courier New",monospace;color:#9c1a00;white-space:nowrap;align-self:center}
.night{padding:4px 10px;background:#fff7cc;border-top:1px dotted #c9a227;font:bold 10px Verdana,sans-serif;color:#7a5a00}
.err{margin:10px 14px 0;border:2px inset #e0b0b0;background:#ffecec;padding:6px 9px;
  font:bold 11px Verdana,sans-serif;color:#900}
.sub{margin:8px 14px 2px;font:10px Verdana,sans-serif;color:#555}
footer{margin:18px 14px 0;padding:10px 0 14px;border-top:2px solid #9fb6d9;font:10px Verdana,sans-serif;
  color:#555;display:flex;justify-content:space-between;gap:10px 18px;flex-wrap:wrap;align-items:center}
.counter{font:bold 11px "Courier New",monospace;background:#000;color:#7dff6a;letter-spacing:.14em;
  border:2px inset #888;padding:1px 6px}
@media (max-width:720px){
  body{padding:6px 3px 30px}
  .brand{font-size:18px}
  .stamp{font-size:8.5px;line-height:1.4;top:8px;right:8px}
  .c-tot,.c-legs{display:none}
  td.route{font-size:10.5px}
  .leg{grid-template-columns:4.6em 1fr auto;gap:0 6px;padding:5px 7px}
  h2{margin:12px 8px 4px;font-size:12px}
  table.board,.win,.ticket,.err,footer,.sub{margin-left:8px;margin-right:8px}
  table.board{width:calc(100% - 16px)}
  footer{flex-direction:column;align-items:flex-start}
}
"""

MODE_LABEL = {"train": "train", "bus": "bus", "marshrutka": "marshrutka", "foot": "on foot", "flight": "fly"}

MARQUEE = ("*** GTFO: UKRAINE *** trains · buses · marshrutki · on foot · planes from the far side of the "
           "border *** UZ timetable as of 2026-12-28 · flights + Flixbus live *** best viewed at 1024×768 ***")
NAV = ('<nav><a href="/">home</a>'
       '<a href="https://github.com/ilisovich/gtfo-ukraine">source</a>'
       '<a href="https://github.com/ilisovich/gtfo-ukraine#readme">help</a></nav>')
FOOT = ('<footer><span>You are visitor No. <span class="counter">004217</span></span>'
        '<span>Last updated 28.12.2026 · best viewed in Internet Explorer 6 at 1024×768</span>'
        '<span>© 2006–2026 GTFO: Ukraine · hosted on borsch over Tailscale</span></footer>')


def mode_tag(mode):
    return f'<span class="m {htmlmod.escape(mode)}">{MODE_LABEL.get(mode, mode)}</span>'


def route_html(r):
    out = [f'<span class="nd">{htmlmod.escape(r["legs"][0]["from"])}</span>']
    for e in r["legs"]:
        out.append(mode_tag(e["mode"]))
        out.append(f'<span class="nd">{htmlmod.escape(e["to"])}</span>')
    return " ".join(out)


def window(title, inner):
    return (f'<div class="win"><div class="bar">{htmlmod.escape(title)}<span class="btns">'
            f'<i>_</i><i>□</i><i>×</i></span></div><div class="in">{inner}</div></div>')


def shell(title, brand_html, stamp_html, inner):
    return ("<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{htmlmod.escape(title)}</title><style>{CSS}</style></head><body><div class='page'>"
            f"<header class='masthead'><h1 class='brand'>{brand_html}</h1>"
            f"<div class='stamp'>{stamp_html}</div></header>"
            f"<div class='marquee'><span>{MARQUEE}&nbsp;&nbsp;&nbsp;{MARQUEE}</span></div>{NAV}"
            f"<div class='wrap'>{inner}</div>{FOOT}</div></body></html>")


def render_body(origin, to_label, routes, args, g, live, n_ground):
    che = sorted(routes, key=lambda r: (r["cost"], r["hours"]))[:args.top]
    fas = sorted(routes, key=lambda r: (r["hours"], r["cost"]))[:5]
    nowait = sorted([r for r in routes if all(n["hours"] < 12 for n in r["nights"])],
                    key=lambda r: (r["cost"], r["hours"]))[:5]
    top = che[0]
    out = [f'<p class="sub">per person · total for {args.adults} in ( ) · data as of {g["as_of"]} · '
           f'flights {"live" if live else "off"} · bus overlay {n_ground} · <span class="est">~</span> typical price</p>']

    def board(title, num, rows, new=False):
        b = [f'<section><h2><span class="num">{num}</span>{htmlmod.escape(title)}'
             + ('<span class="new">NEW!</span>' if new else '')
             + '</h2><table class="board"><thead><tr>'
             '<th class="c-rank"></th><th>€</th><th class="c-tot">total</th><th>time</th>'
             '<th class="c-legs">legs</th><th class="c-arr">arrives</th><th>route</th></tr></thead><tbody>']
        for i, r in enumerate(rows, 1):
            nt = (f'<span class="wait">+{r["nights"][0]["hours"]}h in {htmlmod.escape(r["nights"][0]["city"])}</span>'
                  if r["nights"] else "")
            b.append(f'<tr><td class="c-rank">{i:02d}</td>'
                     f'<td class="price">€{r["cost"]:.0f}<span>€{r["cost"] * args.adults:.0f}</span></td>'
                     f'<td class="c-tot">€{r["cost"] * args.adults:.0f}</td>'
                     f'<td class="dur">{r["hours"]:.0f}<small>h</small></td>'
                     f'<td class="c-legs">{len(r["legs"])}</td>'
                     f'<td class="c-arr">{htmlmod.escape(_fmt(r["arr"], g["tz"], r["legs"][-1]["to"]))}{nt}</td>'
                     f'<td class="route">{route_html(r)}</td></tr>')
        b.append('</tbody></table></section>')
        return "\n".join(b)

    out.append(board("Cheapest", "01", che))
    if nowait:
        out.append(board("Cheapest with no wait over 12h", "02", nowait, new=True))
    out.append(board("Fastest", "03", fas))

    tk = [f'<div class="ticket"><div class="bar">TOP PICK — €{top["cost"]:.0f} · {top["hours"]:.1f}h · '
          f'{len(top["legs"])} legs</div>']
    for i, x in enumerate(leg_rows(top, g["tz"])):
        d, t = x["dep"].rsplit(" ", 1)
        est = ' <span class="est">~</span>' if x["est"] else ""
        tk.append(f'<div class="leg"><div class="t"><b>{htmlmod.escape(t)}</b><span>{htmlmod.escape(d)}</span></div>'
                  f'<div class="mid"><div class="where">{htmlmod.escape(x["from"])} <i>→</i> {htmlmod.escape(x["to"])} '
                  f'{mode_tag(x["mode"])}</div>'
                  f'<div class="op">{htmlmod.escape(x["operator"])} · {x["hours"]:.1f}h{est}</div>'
                  f'<div class="lnk"><a href="{htmlmod.escape(x["link"])}">{htmlmod.escape(x["link"].split("/")[2])}</a>'
                  + (f' · {htmlmod.escape(x["note"])}' if x["note"] else "") + '</div></div>'
                  f'<div class="p">€{x["eur"]:.0f}</div></div>')
        if i < len(top["nights"]) and top["nights"][i]["city"] == x["to"]:
            tk.append(f'<div class="night">long wait in {htmlmod.escape(x["to"])} ~{top["nights"][i]["hours"]}h — '
                      f'budget ~€{NIGHT_EUR}/night</div>')
    tk.append('</div>')
    out.append('<section><h2><span class="num">→</span>Route details</h2>' + "\n".join(tk) + '</section>')
    out.append('<p class="sub">Connections: 1h, or 2h before a flight / after a foot crossing. Frequent services use '
               'an average wait; UZ timetable is curated (as of the date above), flights and Flixbus fares are live '
               'and move by the hour. Visas and exit rules are not checked. ~ marks a typical price.</p>')
    return "\n".join(out)


def render_html(origin, to_label, routes, args, g, live, n_ground):
    brand = (f'{htmlmod.escape(origin)} <i>to</i> {htmlmod.escape(to_label)}')
    stamp = (f'GTFO: Ukraine<br>depart {args.date} {args.start}<br>±{args.window}d flights · '
             f'{args.adults} adult(s)<br><span class="on">● ONLINE</span>')
    return shell(f"{origin} → {to_label}", brand, stamp,
                 render_body(origin, to_label, routes, args, g, live, n_ground))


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
