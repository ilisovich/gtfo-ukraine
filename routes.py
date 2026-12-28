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
:root{--bg:#0c0d0a;--panel:#14160f;--ink:#ece5d0;--mut:#8b8672;--line:#262820;--line2:#3d4033;
  --acc:#ff5a1f;--gold:#e7c14b;
  --mono:ui-monospace,"SF Mono","JetBrains Mono",Menlo,Consolas,monospace;
  --serif:"Iowan Old Style","Palatino Linotype",Palatino,"Book Antiqua",Georgia,serif}
*{box-sizing:border-box}
html{background:var(--bg)}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 var(--serif);-webkit-font-smoothing:antialiased}
.page{max-width:72em;margin:0 auto;padding:2em 1.6em 4em}
a{color:var(--ink);text-decoration:underline;text-decoration-color:var(--line2);text-underline-offset:2px}
a:hover{text-decoration-color:var(--acc)}
.masthead{display:flex;justify-content:space-between;align-items:flex-end;gap:1em;
  border-bottom:2px solid var(--ink);padding-bottom:.45em}
.brand{font:400 2.1em/1.05 var(--serif);letter-spacing:-.01em;margin:0}
.brand b{color:var(--acc);font-weight:400}
.brand i{font-style:italic;color:var(--mut);font-size:.62em;padding:0 .15em}
.stamp{font:10.5px/1.55 var(--mono);letter-spacing:.12em;text-transform:uppercase;color:var(--mut);
  text-align:right;white-space:nowrap}
.sub{font:11px/1.6 var(--mono);letter-spacing:.06em;color:var(--mut);text-transform:uppercase;margin:.7em 0 1.4em}
h2{font:400 1.05em/1.2 var(--serif);margin:2.2em 0 .45em;display:flex;align-items:baseline;gap:.6em;font-weight:400}
h2 .num{font:10px var(--mono);letter-spacing:.14em;color:var(--acc)}
h2 .pk{margin-left:auto;font:11px var(--mono);color:var(--mut);letter-spacing:.06em}
table.board{width:100%;border-collapse:collapse;font-family:var(--mono);font-size:12.5px}
table.board th{font:9.5px var(--mono);letter-spacing:.16em;text-transform:uppercase;color:var(--mut);
  font-weight:400;text-align:left;padding:0 .7em .35em 0;border-bottom:1px solid var(--line2)}
table.board td{border-bottom:1px solid var(--line);padding:.55em .7em .55em 0;vertical-align:top}
td.c-rank{color:var(--mut);width:2.4em}
td.price{font-size:19px;letter-spacing:-.03em;white-space:nowrap;line-height:1.1}
td.price span{display:block;font-size:10px;letter-spacing:.06em;color:var(--mut);margin-top:.25em}
td.dur{white-space:nowrap}
td.dur small{color:var(--mut);font-size:.85em}
td.c-arr{white-space:nowrap}
td.c-arr .wait{display:block;color:var(--gold);font-size:10.5px;letter-spacing:.02em}
td.route{line-height:1.95}
.nd{white-space:nowrap}
.m{display:inline-block;font:9px/1.5 var(--mono);letter-spacing:.1em;text-transform:uppercase;
  padding:0 .35em;border:1px solid var(--line2);color:var(--mut);vertical-align:1px;margin:0 .15em;white-space:nowrap}
.m.flight{background:var(--acc);border-color:var(--acc);color:#120a05}
.m.foot{border-style:dotted;color:var(--ink)}
.m.marshrutka{border-color:var(--gold);color:var(--gold)}
.m.train{color:var(--ink)}
.est{color:var(--gold)}
.ticket{border:1px solid var(--line2);background:var(--panel)}
.leg{display:grid;grid-template-columns:7.2em 1fr auto;gap:0 1.2em;padding:.8em 1em;border-bottom:1px dashed var(--line2)}
.leg:last-child{border-bottom:0}
.leg .t b{display:block;font:18px/1.1 var(--mono);letter-spacing:-.02em}
.leg .t span{display:block;font:10px var(--mono);color:var(--mut);letter-spacing:.06em;margin-top:.2em}
.leg .where{font:15px var(--serif)}
.leg .where i{color:var(--mut);font-style:normal}
.leg .op{font:11px var(--mono);color:var(--mut);margin-top:.2em}
.leg .lnk{font:10.5px var(--mono);color:var(--mut);margin-top:.2em}
.leg .p{font:17px var(--mono);white-space:nowrap;align-self:center}
.night{font:11px var(--mono);color:var(--gold);padding:.5em 1em;border-top:1px dashed var(--line2)}
footer{margin-top:3em;border-top:1px solid var(--line2);padding-top:.8em;
  font:10.5px/1.7 var(--mono);letter-spacing:.04em;color:var(--mut)}
.search{border:1px solid var(--line2);background:var(--panel);padding:1.1em 1.2em;margin:1.4em 0 0}
.search .fields{display:grid;grid-template-columns:repeat(auto-fit,minmax(7.5em,1fr));gap:.9em 1.2em}
.f label{display:block;font:9.5px var(--mono);letter-spacing:.16em;text-transform:uppercase;color:var(--mut);margin-bottom:.3em}
.f input{width:100%;background:transparent;border:0;border-bottom:1px solid var(--line2);border-radius:0;
  color:var(--ink);font:15px var(--mono);padding:.2em 0}
.f input:focus{outline:0;border-bottom-color:var(--acc)}
.f input[type=date],.f input[type=time]{color-scheme:dark}
.search .row{display:flex;justify-content:space-between;align-items:center;gap:1em;margin-top:1.1em;flex-wrap:wrap}
.toggles{display:flex;gap:1.6em;flex-wrap:wrap}
.toggles label{font:10.5px var(--mono);letter-spacing:.08em;text-transform:uppercase;color:var(--mut);cursor:pointer}
.toggles input{accent-color:var(--acc);vertical-align:-1px;margin-right:.35em}
button{background:var(--acc);color:#120a05;border:0;border-radius:0;padding:.75em 1.8em;
  font:600 11px var(--mono);letter-spacing:.18em;text-transform:uppercase;cursor:pointer}
button:hover{background:var(--ink)}
.err{border-left:3px solid var(--acc);background:#2a1410;padding:.6em .9em;font:12px var(--mono);margin:1em 0}
@media (max-width:720px){
  .page{padding:1.2em 1em 3em}
  .brand{font-size:1.5em}
  .stamp{font-size:9px}
  .c-tot,.c-legs{display:none}
  td.route{font-size:11.5px}
  td.price{font-size:17px}
  .leg{grid-template-columns:5.2em 1fr auto;gap:0 .7em;padding:.7em .7em}
}
"""

MODE_LABEL = {"train": "train", "bus": "bus", "marshrutka": "marshrutka", "foot": "on foot", "flight": "fly"}


def mode_tag(mode):
    return f'<span class="m {htmlmod.escape(mode)}">{MODE_LABEL.get(mode, mode)}</span>'


def route_html(r):
    out = [f'<span class="nd">{htmlmod.escape(r["legs"][0]["from"])}</span>']
    for e in r["legs"]:
        out.append(mode_tag(e["mode"]))
        out.append(f'<span class="nd">{htmlmod.escape(e["to"])}</span>')
    return " ".join(out)


def render_body(origin, to_label, routes, args, g, live, n_ground):
    che = sorted(routes, key=lambda r: (r["cost"], r["hours"]))[:args.top]
    fas = sorted(routes, key=lambda r: (r["hours"], r["cost"]))[:5]
    nowait = sorted([r for r in routes if all(n["hours"] < 12 for n in r["nights"])],
                    key=lambda r: (r["cost"], r["hours"]))[:5]
    top = che[0]
    out = [f'<p class="sub">per person · total for {args.adults} in ( ) · data as of {g["as_of"]} · '
           f'flights {"live" if live else "off"} · bus overlay {n_ground} · <span class="est">~</span> typical price</p>']

    def board(title, num, rows):
        b = [f'<section><h2><span class="num">{num}</span>{htmlmod.escape(title)}</h2><table class="board"><thead><tr>'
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
        out.append(board("Cheapest, no wait over 12h", "02", nowait))
    out.append(board("Fastest", "03", fas))

    out.append(f'<section><h2><span class="num">→</span>Top pick<span class="pk">€{top["cost"]:.0f} · '
               f'{top["hours"]:.1f}h · {len(top["legs"])} legs</span></h2><div class="ticket">')
    for i, x in enumerate(leg_rows(top, g["tz"])):
        d, t = x["dep"].rsplit(" ", 1)
        _, ta = x["arr"].rsplit(" ", 1)
        est = ' <span class="est">~</span>' if x["est"] else ""
        out.append(f'<div class="leg"><div class="t"><b>{htmlmod.escape(t)}</b><span>{htmlmod.escape(d)}</span></div>'
                   f'<div class="mid"><div class="where">{htmlmod.escape(x["from"])} <i>→</i> {htmlmod.escape(x["to"])} '
                   f'{mode_tag(x["mode"])}</div>'
                   f'<div class="op">{htmlmod.escape(x["operator"])} · {x["hours"]:.1f}h{est}</div>'
                   f'<div class="lnk"><a href="{htmlmod.escape(x["link"])}">{htmlmod.escape(x["link"].split("/")[2])}</a>'
                   + (f' · {htmlmod.escape(x["note"])}' if x["note"] else "") + '</div></div>'
                   f'<div class="p">€{x["eur"]:.0f}</div></div>')
        if i < len(top["nights"]) and top["nights"][i]["city"] == x["to"]:
            out.append(f'<div class="night">long wait in {htmlmod.escape(x["to"])} ~{top["nights"][i]["hours"]}h — '
                       f'budget ~€{NIGHT_EUR}/night</div>')
    out.append('</div></section>')
    out.append('<footer>Connections: 1h, or 2h before a flight / after a foot crossing. Frequent services use an '
               'average wait; UZ timetable is curated (as of the date above), flights and Flixbus fares are live and '
               'move by the hour. Visas and exit rules are not checked. ~ marks a typical price.</footer>')
    return "\n".join(out)


def render_html(origin, to_label, routes, args, g, live, n_ground):
    return ("<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{htmlmod.escape(origin)} → {htmlmod.escape(to_label)}</title><style>{CSS}</style></head>"
            "<body><div class='page'>"
            f"<header class='masthead'><h1 class='brand'>{htmlmod.escape(origin)} <i>to</i> "
            f"{htmlmod.escape(to_label)}</h1><div class='stamp'>GTFO: Ukraine<br>depart {args.date} {args.start}"
            f"<br>±{args.window}d flights · {args.adults} adult(s)</div></header>"
            + render_body(origin, to_label, routes, args, g, live, n_ground)
            + "</div></body></html>")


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
