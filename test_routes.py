#!/usr/bin/env python3
"""Self-check for routes.py and data/graph.json. Run: python3 test_routes.py"""
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from routes import load_graph, find_paths, simulate, evaluate, pareto

UTC = ZoneInfo("UTC")
TZS = {k: "UTC" for k in "ABCDEF"}
T0 = datetime(2027, 1, 15, 0, 0, tzinfo=UTC)

# toy graph: 3 ways A -> D
TOY = [
    {"from": "A", "to": "B", "mode": "train", "hours": 2, "dep": ["10:00"], "_eur": 10},
    {"from": "B", "to": "D", "mode": "bus", "hours": 5, "freq_min": 60, "_eur": 10},
    {"from": "A", "to": "C", "mode": "flight", "hours": 2, "dep_abs": "2027-01-15 09:00", "_eur": 60},
    {"from": "C", "to": "D", "mode": "train", "hours": 2, "freq_min": 60, "_eur": 5},
    {"from": "A", "to": "E", "mode": "bus", "hours": 30, "dep": ["03:00"], "_eur": 1},
    {"from": "E", "to": "D", "mode": "bus", "hours": 1, "freq_min": 60, "_eur": 1},
    {"from": "D", "to": "A", "mode": "bus", "hours": 1, "_eur": 1},  # cycle must be ignored
]
rs = pareto(evaluate(find_paths(TOY, "A", {"D"}), T0, TZS))
got = sorted((round(r["cost"]), round(r["hours"], 1)) for r in rs)
assert got == [(2, 32.5), (20, 8.5), (65, 5.5)], got
assert all(r["legs"][-1]["to"] == "D" for r in rs)

# a missed daily departure becomes a night stop
LATE = [
    {"from": "A", "to": "B", "mode": "bus", "hours": 1, "freq_min": 60, "_eur": 1},
    {"from": "B", "to": "C", "mode": "train", "hours": 1, "dep": ["05:00"], "_eur": 1},
]
s = simulate(LATE, datetime(2027, 1, 15, 14, 0, tzinfo=UTC), TZS)
assert s["dep"] == datetime(2027, 1, 15, 14, 30, tzinfo=UTC), s["dep"]
assert s["info"][1]["dep"] == datetime(2027, 1, 16, 5, 0, tzinfo=UTC), s["info"][1]["dep"]
assert s["nights"][0]["city"] == "B" and 11 <= s["nights"][0]["hours"] <= 13, s["nights"]

g = load_graph()
tzs = g["tz"]
assert g["origins"] and g["edges"] and g["fx"]["UAH"] > 0
for e in g["edges"]:
    assert e["from"] != e["to"], e
    assert e["hours"] > 0 and e["price"] >= 0, e
    assert e["cur"] in g["fx"], e["cur"]
    assert e["link"].startswith("http"), e
    assert e["from"] in tzs and e["to"] in tzs, (e["from"], e["to"])
    for hm in e.get("dep", []):
        hh, mm = hm.split(":")
        assert 0 <= int(hh) < 24 and 0 <= int(mm) < 60, e
    if "freq_min" in e:
        assert e["freq_min"] > 0, e
assert any(e["mode"] == "marshrutka" for e in g["edges"])
assert any(e["mode"] == "foot" for e in g["edges"])

# every origin reaches every Randstad city on the curated graph alone
for o in g["origins"]:
    for d in g["destination_sets"]["randstad"]:
        assert find_paths(g["edges"], o, {d}, max_legs=5), f"{o} cannot reach {d}"
# every flight origin airport is reachable from Kyiv by ground, every arrival airport reaches Amsterdam
for ap in g["flights"]["origins"]:
    assert find_paths(g["edges"], "Kyiv", {ap}, max_legs=6), ap
for ap in g["flights"]["arrivals"]:
    assert find_paths(g["edges"], ap, {"Amsterdam"}, max_legs=3), ap

# end-to-end schedule sim on the real graph (ground only)
t = time.time()
paths = find_paths(g["edges"], "Kyiv", {"Amsterdam"}, max_legs=6)
routes = pareto(evaluate(paths, datetime(2027, 1, 15, 0, 0, tzinfo=ZoneInfo("Europe/Kyiv")), tzs))
assert routes and all(r["hours"] > 0 for r in routes)
print(f"ok: {len(g['edges'])} edges; {len(paths)} Kyiv->Amsterdam paths; {len(routes)} Pareto routes; "
      f"{time.time()-t:.2f}s")
