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
import math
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
html{background:#e6eef6}
body{margin:0;padding:22px 8px 44px;color:#22313f;
  font:13px/1.5 "Helvetica Neue",Helvetica,Arial,sans-serif;
  background:linear-gradient(#d9e6f3 0,#edf4fa 420px,#f7fafc 100%) fixed}
a{color:#2f7ed8;text-decoration:none}
a:hover{color:#ff7a1a;text-decoration:underline}
.page{max-width:960px;margin:0 auto;background:#fff;border:1px solid #c3d1e0;border-radius:8px;
  box-shadow:0 3px 16px rgba(30,60,90,.28)}
.masthead{position:relative;padding:20px 26px 14px;
  background:linear-gradient(#fcfdff,#eaf2fb);border-bottom:1px solid #d7e1ec}
.brand{font:bold 34px/1.05 "Helvetica Neue",Helvetica,Arial,sans-serif;letter-spacing:-.02em;
  margin:0;color:#1c3d5e}
.brand b{color:#ff7a1a}
.brand i{font-style:normal;color:#93a7b9;font-weight:normal;font-size:.52em;padding:0 .3em;vertical-align:middle}
.tagline{font:13px Helvetica,Arial,sans-serif;color:#5a6d80;margin:6px 0 0}
.stamp{position:absolute;right:26px;top:22px;text-align:right;font:11px/1.65 Helvetica,Arial,sans-serif;
  color:#5a6d80}
.stamp .on{color:#2e9e44;font-weight:bold}
.beta{display:inline-block;font:bold 10px Helvetica,Arial,sans-serif;color:#fff;padding:1px 7px;
  border-radius:9px;background:linear-gradient(#ffb26b,#ff8a2a 50%,#f26a0a);
  text-shadow:0 1px 1px rgba(0,0,0,.3);text-transform:lowercase;vertical-align:2px;margin-left:6px}
.marquee{overflow:hidden;white-space:nowrap;padding:5px 0;color:#fff;
  font:bold 11px Helvetica,Arial,sans-serif;text-shadow:0 1px 1px rgba(0,0,0,.35);
  background:linear-gradient(#5aa3ee,#2f7ed8 55%,#1f66bf);
  border-top:1px solid #7fb8f4;border-bottom:1px solid #17509a}
.marquee span{display:inline-block;animation:scroll 40s linear infinite}
@keyframes scroll{from{transform:translateX(0)}to{transform:translateX(-50%)}}
nav{display:flex;gap:4px;padding:12px 26px 0;border-bottom:3px solid #2f7ed8;
  background:linear-gradient(#e8f1fa,#f8fbfd)}
nav a{font:bold 12px Helvetica,Arial,sans-serif;color:#2b5f9e;text-decoration:none;padding:6px 15px;
  border-radius:6px 6px 0 0;background:linear-gradient(#f4f8fc,#dbe8f5);border:1px solid #c3d1e0;border-bottom:0}
nav a:hover{background:linear-gradient(#fff,#eaf3fc);color:#ff7a1a;text-decoration:none}
.wrap{padding:4px 26px 18px}
h2{font:bold 17px/1.3 Helvetica,Arial,sans-serif;color:#1c3d5e;margin:24px 0 8px;
  display:flex;align-items:center;gap:8px}
h2 .num{display:inline-block;font:bold 11px Helvetica,Arial,sans-serif;color:#fff;padding:2px 7px;
  border-radius:10px;background:linear-gradient(#5aa3ee,#2f7ed8 55%,#1f66bf);
  border:1px solid #1a559f;text-shadow:0 1px 1px rgba(0,0,0,.3)}
h2 .pk{margin-left:auto;font:11px Helvetica,Arial,sans-serif;color:#6b7c8f}
.new{display:inline-block;font:bold 10px Helvetica,Arial,sans-serif;color:#fff;padding:1px 7px;
  border-radius:9px;background:linear-gradient(#ff9a6b,#e0421c);border:1px solid #b52c0c;
  text-shadow:0 1px 1px rgba(0,0,0,.3);transform:rotate(-6deg);animation:blink 1.5s steps(1) infinite}
@keyframes blink{60%{opacity:1}}
table.board{width:100%;margin:0 0 16px;border-collapse:separate;border-spacing:0;background:#fff;
  border:1px solid #c3d1e0;border-radius:8px;overflow:hidden;
  box-shadow:0 1px 4px rgba(30,60,90,.10);font:12px Helvetica,Arial,sans-serif}
table.board th{background:linear-gradient(#f2f7fc,#dce8f5);color:#3b5f84;font:bold 10.5px Helvetica,Arial,sans-serif;
  text-transform:uppercase;letter-spacing:.04em;text-align:left;padding:7px 8px;border-bottom:1px solid #c3d1e0}
table.board td{padding:7px 8px;vertical-align:top;border-top:1px solid #e4ebf3}
table.board tbody tr:nth-child(even) td{background:#f7fafd}
table.board tbody tr:hover td{background:#fffbe0}
td.c-rank{color:#9aa8b6;text-align:center;width:2.2em}
td.price{font:bold 17px Helvetica,Arial,sans-serif;color:#e05a00;white-space:nowrap;line-height:1.1}
td.price span{display:block;font:normal 10px Helvetica,Arial,sans-serif;color:#6b7c8f;margin-top:2px}
td.dur{font:bold 13px Helvetica,Arial,sans-serif;white-space:nowrap}
td.dur small{font:normal 10px Helvetica,Arial,sans-serif;color:#6b7c8f}
td.c-arr{white-space:nowrap;font-size:11px}
td.c-arr .wait{display:block;color:#c07800;font-size:10px;font-weight:bold}
td.route{line-height:2.05}
.nd{white-space:nowrap}
.m{display:inline-block;font:bold 9.5px Helvetica,Arial,sans-serif;text-transform:uppercase;
  padding:1px 7px;border-radius:9px;border:1px solid #9fb0c0;background:linear-gradient(#f2f5f8,#dfe6ee);
  color:#51606f;vertical-align:1px;margin:0 2px;white-space:nowrap;letter-spacing:.02em}
.m.train{background:linear-gradient(#5aa3ee,#2f7ed8 55%,#1f66bf);border-color:#1a559f;color:#fff;
  text-shadow:0 1px 1px rgba(0,0,0,.25)}
.m.bus{background:linear-gradient(#7cc47f,#3f9a44 55%,#2f7d32);border-color:#256628;color:#fff;
  text-shadow:0 1px 1px rgba(0,0,0,.25)}
.m.marshrutka{background:linear-gradient(#ffd166,#f5a623 55%,#e08c00);border-color:#a86600;color:#4a2c00}
.m.foot{background:#f7f9fb;border-style:dashed;color:#6b7c8f}
.m.flight{background:linear-gradient(#ff8a80,#e53935 55%,#c62828);border-color:#9c1f1f;color:#fff;
  text-shadow:0 1px 1px rgba(0,0,0,.25)}
.est{color:#c07800;font-weight:bold}
.win{margin:16px 0 6px;border:1px solid #c3d1e0;border-radius:8px;background:#fff;overflow:hidden;
  box-shadow:0 1px 4px rgba(30,60,90,.12)}
.win .bar{background:linear-gradient(#5aa3ee,#2f7ed8 55%,#1f66bf);color:#fff;padding:7px 12px;
  font:bold 12px Helvetica,Arial,sans-serif;text-shadow:0 1px 1px rgba(0,0,0,.35);
  border-bottom:1px solid #1a559f}
.win .bar .btns{display:none}
.win .in{padding:12px 14px 14px}
.fields{display:grid;grid-template-columns:repeat(auto-fit,minmax(8.5em,1fr));gap:10px 14px}
.f label{display:block;font:bold 11px Helvetica,Arial,sans-serif;color:#4a607a;margin-bottom:3px;
  text-transform:uppercase;letter-spacing:.03em}
.f input{width:100%;border:1px solid #b9c7d6;border-radius:5px;background:#fff;color:#22313f;
  font:13px Helvetica,Arial,sans-serif;padding:4px 7px;box-shadow:inset 0 1px 2px rgba(30,60,90,.12)}
.f input:focus{outline:none;border-color:#5aa3ee;box-shadow:0 0 0 3px rgba(90,163,238,.30)}
.rowbar{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-top:12px;flex-wrap:wrap}
.toggles label{font:12px Helvetica,Arial,sans-serif;color:#3b4a59;margin-right:18px;cursor:pointer}
.toggles input{vertical-align:-1px;margin-right:4px}
button{font:bold 12px Helvetica,Arial,sans-serif;color:#fff;padding:8px 20px;cursor:pointer;border-radius:6px;
  border:1px solid #c95800;text-shadow:0 1px 1px rgba(0,0,0,.35);
  background:linear-gradient(#ffc07a,#ff9a3c 50%,#ff8421 52%,#f26d0a);
  box-shadow:0 1px 3px rgba(0,0,0,.25), inset 0 1px 0 rgba(255,255,255,.55)}
button:hover{filter:brightness(1.08)}
button:active{background:linear-gradient(#e06a10,#ff9a3c)}
.ticket{margin:0 0 14px;border:1px solid #c3d1e0;border-radius:8px;background:#fff;overflow:hidden;
  box-shadow:0 1px 4px rgba(30,60,90,.12)}
.ticket .bar{background:linear-gradient(#5aa3ee,#2f7ed8 55%,#1f66bf);color:#fff;padding:7px 12px;
  font:bold 12px Helvetica,Arial,sans-serif;text-shadow:0 1px 1px rgba(0,0,0,.35);
  border-bottom:1px solid #1a559f}
.leg{display:grid;grid-template-columns:6.6em 1fr auto;gap:0 12px;padding:8px 12px;border-bottom:1px dotted #cfdae6}
.leg:last-child{border-bottom:0}
.leg .t b{display:block;font:bold 16px Helvetica,Arial,sans-serif;color:#1c3d5e}
.leg .t span{display:block;font:10px Helvetica,Arial,sans-serif;color:#6b7c8f}
.leg .where{font:bold 13px Helvetica,Arial,sans-serif;color:#22313f}
.leg .where i{font-style:normal;font-weight:normal;color:#8fa3b5}
.leg .op{font:12px Helvetica,Arial,sans-serif;color:#2f7ed8}
.leg .lnk{font:10.5px Helvetica,Arial,sans-serif;color:#6b7c8f;word-break:break-all}
.leg .p{font:bold 16px Helvetica,Arial,sans-serif;color:#e05a00;white-space:nowrap;align-self:center}
.night{padding:5px 12px;background:#fff6d9;border-top:1px solid #ecd28a;
  font:bold 11px Helvetica,Arial,sans-serif;color:#8a6100}
.err{margin:12px 0 0;border:1px solid #e0a0a0;border-radius:6px;background:#ffecec;padding:8px 11px;
  font:bold 12px Helvetica,Arial,sans-serif;color:#a01818}
.sub{margin:6px 0 2px;font:11px Helvetica,Arial,sans-serif;color:#6b7c8f}
footer{margin:22px 26px 0;padding:12px 0 16px;border-top:1px solid #d7e1ec;color:#7a8b9c;
  font:11px Helvetica,Arial,sans-serif;display:flex;justify-content:space-between;gap:8px 18px;
  flex-wrap:wrap;align-items:center}
.counter{font:bold 11px Helvetica,Arial,sans-serif;color:#fff;padding:1px 8px;border-radius:9px;
  background:linear-gradient(#4a5560,#232c34);border:1px solid #1b2228;letter-spacing:.08em}
.rss{display:inline-block;font:bold 9px Helvetica,Arial,sans-serif;color:#fff;padding:1px 5px;border-radius:3px;
  background:linear-gradient(#ffb26b,#f26a0a);border:1px solid #c25a00;margin-right:4px;vertical-align:1px}
.dead{color:#a9b6c3}

.flagband{height:7px;background:linear-gradient(#0057b7 0 50%,#ffd700 50% 100%)}
.flagband.btm{border-radius:0 0 8px 8px}
.brand-ua{display:inline-block;font:bold .42em Helvetica,Arial,sans-serif;color:#0057b7;letter-spacing:.08em;
  background:linear-gradient(#ffffff 0 48%,#ffd700 48% 100%);border:1px solid #0057b7;border-radius:4px;
  padding:2px 7px;vertical-align:middle;margin-left:10px}
.flagdot{display:inline-block;width:11px;height:11px;border-radius:50%;
  background:linear-gradient(#0057b7 50%,#ffd700 50%);border:1px solid #3b5f84;vertical-align:-1px;margin-right:4px}
.uaword{font:normal 12px Helvetica,Arial,sans-serif;color:#0057b7;background:#eaf3fc;border:1px solid #cfe0f2;
  border-radius:10px;padding:1px 9px}
.cyr{color:#7a8b9c;font-weight:normal;font-size:.88em;margin-right:4px}
.leg .p span{display:block;font:normal 10px Helvetica,Arial,sans-serif;color:#6b7c8f;text-align:right}

.mapbox{margin:0 0 16px;border:1px solid #c3d1e0;border-radius:8px;overflow:hidden;background:#eef4fb;
  box-shadow:0 1px 4px rgba(30,60,90,.10)}
.mapbox .bar{background:linear-gradient(#5aa3ee,#2f7ed8 55%,#1f66bf);color:#fff;padding:7px 12px;
  font:bold 12px Helvetica,Arial,sans-serif;text-shadow:0 1px 1px rgba(0,0,0,.35);border-bottom:1px solid #1a559f}
.mapbox svg{display:block;width:100%;height:auto}
.mapbox .legend{padding:6px 10px;font:11px Helvetica,Arial,sans-serif;color:#5a6d80;background:#fff;
  border-top:1px solid #d7e1ec}
@media (max-width:720px){
  body{padding:8px 4px 30px}
  .page{border-radius:6px}
  .masthead{padding:14px 14px 10px}
  .brand{font-size:21px}
  .tagline{font-size:11px}
  .stamp{position:static;text-align:left;margin-top:6px}
  nav{padding:9px 14px 0}
  .wrap{padding:2px 14px 12px}
  footer{margin:16px 14px 0}
  .c-tot,.c-legs{display:none}
  td.route{font-size:11px}
  .leg{grid-template-columns:4.9em 1fr auto;gap:0 7px;padding:6px 8px}
  h2{font-size:15px;margin:16px 0 6px}
}
"""

MODE_LABEL = {"train": "train", "bus": "bus", "marshrutka": "marshrutka", "foot": "on foot", "flight": "fly"}

MARQUEE = ("GTFO: Ukraine — виїзд з України додому: поїзди · автобуси · маршрутки · пішки · літаки з-за "
           "кордону · UZ timetable 28.12.2026 · flights + Flixbus live · ")
NAV = ('<nav><a href="/">home</a><a href="https://github.com/ilisovich/gtfo-ukraine">project page</a>'
       '<a href="https://github.com/ilisovich/gtfo-ukraine#readme">readme / help</a></nav>')
FOOT = ('<footer>'
        '<span><b class="rss">RSS</b> You are visitor <span class="counter">004217</span></span>'
        '<span>Last updated 28.12.2026 · best viewed in Firefox 3 at 1024×768</span>'
        '<span class="dead">Add to del.icio.us · Digg this · Technorati</span>'
        '<span>© 2009–2026 GTFO: Ukraine · hosted on borsch</span>'
        '<span style="flex-basis:100%">Слава Україні! · Героям слава! · <span class="flagdot"></span>Київ → додому</span>'
        '</footer>')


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


CYR = {"Kyiv": "Київ", "Lviv": "Львів", "Kharkiv": "Харків", "Dnipro": "Дніпро", "Odesa": "Одеса",
       "Uzhhorod": "Ужгород", "Mukachevo": "Мукачево", "Chop": "Чоп", "Chernivtsi": "Чернівці",
       "Shehyni": "Шегині", "Przemyśl": "Перемишль", "Warsaw": "Варшава", "Kraków": "Краків",
       "Budapest": "Будапешт", "Košice": "Кошице", "Vienna": "Відень", "Chișinău": "Кишинів",
       "Bucharest": "Бухарест", "Berlin": "Берлін", "Prague": "Прага", "Amsterdam": "Амстердам"}


def cyr(name):
    c = CYR.get(name)
    return f'<span class="cyr">{c}</span>' if c else ""


def shell(title, brand_html, stamp_html, inner, tagline=None):
    tagline = tagline or ("Compare every way out of Ukraine and home — train, bus, marshrutka, on foot, "
                          "budget airline — by price, travel time and number of legs.")
    return ("<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{htmlmod.escape(title)}</title><style>{CSS}</style></head><body><div class='page'>"
            "<div class='flagband'></div>"
            f"<header class='masthead'><h1 class='brand'>{brand_html}</h1>{stamp_html}"
            f"<p class='tagline'>{htmlmod.escape(tagline)}</p></header>"
            f"<div class='marquee'><span>{MARQUEE}&nbsp;&nbsp;&nbsp;{MARQUEE}</span></div>{NAV}"
            f"<div class='wrap'>{inner}</div>{FOOT}<div class='flagband btm'></div></div></body></html>")


MAP_STYLE = {"train": ("#2f7ed8", 3.2, ""), "bus": ("#3a9a44", 3.2, "6 4"),
             "marshrutka": ("#f5a623", 3.2, "2 4"), "foot": ("#7a8b9c", 2.4, "1 5"),
             "flight": ("#e53935", 2.6, "7 5")}


def map_svg(routes, top, g):
    co = g.get("coords") or {}
    if not co:
        return ""
    used = []
    for r in routes:
        for e in r["legs"]:
            for n in (e["from"], e["to"]):
                if n in co and n not in used:
                    used.append(n)
    if not used:
        return ""
    lats = [co[n][0] for n in used]
    lons = [co[n][1] for n in used]
    lat0, lon0 = (min(lats) + max(lats)) / 2, (min(lons) + max(lons)) / 2
    kx = math.cos(math.radians(lat0))
    xs = [(co[n][1] - lon0) * kx for n in used]
    ys = [-(co[n][0] - lat0) for n in used]
    W, H, pad = 900, 420, 46
    sx = (W - 2 * pad) / max(max(xs) - min(xs), 1e-6)
    sy = (H - 2 * pad) / max(max(ys) - min(ys), 1e-6)
    S = min(sx, sy, 240.0)
    cx0, cy0 = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2

    def xy(n):
        x = (co[n][1] - lon0) * kx
        y = -(co[n][0] - lat0)
        return W / 2 + (x - cx0) * S, H / 2 + (y - cy0) * S

    out = [f'<svg viewBox="0 0 {W} {H}" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="route map">',
           f'<rect width="{W}" height="{H}" fill="#eaf2fb"/>']
    # faint context dots for every other place in the graph
    for n, (la, lo) in co.items():
        if n in used:
            continue
        x = W / 2 + ((lo - lon0) * kx - cx0) * S
        y = H / 2 + (-(la - lat0) - cy0) * S
        if 6 < x < W - 6 and 6 < y < H - 6:
            out.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="1.6" fill="#b9c9dc"/>')
    # other Pareto options, thin grey
    for r in routes:
        if r is top:
            continue
        pts = " ".join("%.1f,%.1f" % xy(n) for n in [r["legs"][0]["from"]] + [e["to"] for e in r["legs"]]
                       if n in co)
        out.append(f'<polyline points="{pts}" fill="none" stroke="#b9c9dc" stroke-width="1.3"/>')
    # the chosen route, one styled segment per leg
    for e in top["legs"]:
        if e["from"] not in co or e["to"] not in co:
            continue
        (x1, y1), (x2, y2) = xy(e["from"]), xy(e["to"])
        col, wd, dash = MAP_STYLE.get(e["mode"], ("#2f7ed8", 3, ""))
        da = f' stroke-dasharray="{dash}"' if dash else ""
        if e["mode"] == "flight":
            dx, dy = x2 - x1, y2 - y1
            L = math.hypot(dx, dy) or 1.0
            nx, ny = -dy / L, dx / L
            if ny > 0:
                nx, ny = -nx, -ny
            k = 0.20 * L
            cx, cy = (x1 + x2) / 2 + nx * k, (y1 + y2) / 2 + ny * k
            out.append(f'<path d="M{x1:.1f} {y1:.1f} Q{cx:.1f} {cy:.1f} {x2:.1f} {y2:.1f}" fill="none" '
                       f'stroke="{col}" stroke-width="{wd}"{da} stroke-linecap="round"/>')
        else:
            out.append(f'<path d="M{x1:.1f} {y1:.1f} L{x2:.1f} {y2:.1f}" fill="none" stroke="{col}" '
                       f'stroke-width="{wd}"{da} stroke-linecap="round"/>')
    # route stops + labels (Ukrainian name where we have one), placed on the first free side
    boxes = []
    for n in [top["legs"][0]["from"]] + [e["to"] for e in top["legs"]]:
        if n not in co:
            continue
        x, y = xy(n)
        out.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4.2" fill="#fff" stroke="#1c3d5e" stroke-width="1.8"/>')
        label = CYR.get(n, n)
        tw = len(label) * 6.6
        placed = None
        for dx, dy, anchor in [(9, -7, "start"), (-9, -7, "end"), (9, 14, "start"), (-9, 14, "end"),
                               (0, -13, "middle"), (0, 20, "middle")]:
            x1 = x + dx - (0 if anchor == "start" else tw if anchor == "end" else tw / 2)
            rect = (x1 - 2, y + dy - 11, x1 + tw + 2, y + dy + 3)
            if all(rect[2] < b[0] or rect[0] > b[2] or rect[3] < b[1] or rect[1] > b[3] for b in boxes):
                placed = (dx, dy, anchor, rect)
                break
        if not placed:
            placed = (9, -7, "start", (x + 7, y - 18, x + 9 + tw, y - 4))
        dx, dy, anchor, rect = placed
        boxes.append(rect)
        out.append(f'<text x="{x + dx:.1f}" y="{y + dy:.1f}" text-anchor="{anchor}" font-family="Helvetica,Arial,sans-serif" '
                   f'font-size="11.5" font-weight="bold" fill="#1c3d5e" stroke="#eaf2fb" stroke-width="3" '
                   f'paint-order="stroke">{htmlmod.escape(label)}</text>')
    out.append('</svg>')
    return "".join(out)


MAP_LEGEND = ('<div class="legend">solid <span class="m train">train</span> · dashed <span class="m bus">bus</span> · '
              'dotted <span class="m marshrutka">marshrutka</span> · specks <span class="m foot">on foot</span> · '
              'arc <span class="m flight">fly</span> · thin grey = other options on the list</div>')


def render_body(origin, to_label, routes, args, g, live, n_ground):
    che = sorted(routes, key=lambda r: (r["cost"], r["hours"]))[:args.top]
    fas = sorted(routes, key=lambda r: (r["hours"], r["cost"]))[:5]
    nowait = sorted([r for r in routes if all(n["hours"] < 12 for n in r["nights"])],
                    key=lambda r: (r["cost"], r["hours"]))[:5]
    top = che[0]
    out = [f'<p class="sub">per person · total for {args.adults} in ( ) · data as of {g["as_of"]} · '
           f'flights {"live" if live else "off"} · bus overlay {n_ground} · <span class="est">~</span> typical price</p>']
    out.append('<section><h2><span class="num">&#9678;</span>Map<span class="uaword">карта</span></h2>'
               f'<div class="mapbox"><div class="bar">Route map · карта маршруту: '
               f'{htmlmod.escape(top["legs"][0]["from"])} → {htmlmod.escape(top["legs"][-1]["to"])}</div>'
               + map_svg(routes, top, g) + MAP_LEGEND + '</div></section>')

    def board(title, num, rows, new=False, ua=""):
        b = [f'<section><h2><span class="num">{num}</span>{htmlmod.escape(title)}'
             + (f'<span class="uaword">{ua}</span>' if ua else '')
             + ('<span class="new">new!</span>' if new else '')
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

    out.append(board("Cheapest", "01", che, ua="найдешевше"))
    if nowait:
        out.append(board("Cheapest with no wait over 12h", "02", nowait, new=True, ua="без довгих пересадок"))
    out.append(board("Fastest", "03", fas, ua="найшвидше"))

    tk = [f'<div class="ticket"><div class="bar">Top pick · обраний маршрут — €{top["cost"]:.0f} · '
          f'{top["hours"]:.1f}h · {len(top["legs"])} legs</div>']
    for i, x in enumerate(leg_rows(top, g["tz"])):
        d, t = x["dep"].rsplit(" ", 1)
        est = ' <span class="est">~</span>' if x["est"] else ""
        tk.append(f'<div class="leg"><div class="t"><b>{htmlmod.escape(t)}</b><span>{htmlmod.escape(d)}</span></div>'
                  f'<div class="mid"><div class="where">{cyr(x["from"])}{htmlmod.escape(x["from"])} <i>→</i> '
                  f'{cyr(x["to"])}{htmlmod.escape(x["to"])} {mode_tag(x["mode"])}</div>'
                  f'<div class="op">{htmlmod.escape(x["operator"])} · {x["hours"]:.1f}h{est}</div>'
                  f'<div class="lnk"><a href="{htmlmod.escape(x["link"])}">{htmlmod.escape(x["link"].split("/")[2])}</a>'
                  + (f' · {htmlmod.escape(x["note"])}' if x["note"] else "") + '</div></div>'
                  f'<div class="p">€{x["eur"]:.0f}'
                  + (f'<span>{x["cur"]} {x["price"]:,.0f}</span>' if x["cur"] != "EUR" else '')
                  + '</div></div>')
        if i < len(top["nights"]) and top["nights"][i]["city"] == x["to"]:
            tk.append(f'<div class="night">long wait in {htmlmod.escape(x["to"])} ~{top["nights"][i]["hours"]}h — '
                      f'budget ~€{NIGHT_EUR}/night</div>')
    tk.append('</div>')
    out.append('<section><h2><span class="num">→</span>Route details<span class="uaword">маршрут</span></h2>' + "\n".join(tk) + '</section>')
    out.append('<p class="sub">Connections: 1h, or 2h before a flight / after a foot crossing. Frequent services use '
               'an average wait; UZ timetable is curated (as of the date above), flights and Flixbus fares are live '
               'and move by the hour. Visas and exit rules are not checked. ~ marks a typical price.</p>')
    return "\n".join(out)


def render_html(origin, to_label, routes, args, g, live, n_ground):
    brand = f'{htmlmod.escape(origin)} <i>to</i> {htmlmod.escape(to_label)}<span class="brand-ua">УКРАЇНА</span>'
    stamp = (f'<div class="stamp">GTFO: Ukraine<br>depart {args.date} {args.start}<br>'
             f'±{args.window}d flights · {args.adults} adult(s)<br><span class="on">● online</span></div>')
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
