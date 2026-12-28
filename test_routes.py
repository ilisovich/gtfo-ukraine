#!/usr/bin/env python3
"""Self-check for routes.py and data/graph.json. Run: python3 test_routes.py"""
from routes import load_graph, find_paths, pareto, _norm

# toy graph: 3 ways A -> D; expects a 3-point Pareto front
TOY = [
    {"from": "A", "to": "B", "mode": "train", "hours": 5, "_eur": 10},
    {"from": "B", "to": "D", "mode": "bus", "hours": 5, "_eur": 10},       # €20, 11h (1h layover)
    {"from": "A", "to": "C", "mode": "flight", "hours": 2, "_eur": 60},
    {"from": "C", "to": "D", "mode": "train", "hours": 2, "_eur": 5},      # €65, 5h (1h layover)
    {"from": "A", "to": "E", "mode": "bus", "hours": 30, "_eur": 1},
    {"from": "E", "to": "D", "mode": "bus", "hours": 1, "_eur": 1},        # €2, 32h
    {"from": "D", "to": "A", "mode": "bus", "hours": 1, "_eur": 1},        # cycle must be ignored
]
rs = pareto(find_paths(TOY, "A", {"D"}))
got = sorted((round(r["cost"]), round(r["hours"], 1)) for r in rs)
assert got == [(2, 32.0), (20, 11.0), (65, 5.0)], got
assert all(r["legs"][-1]["to"] == "D" for r in rs)

g = load_graph()
assert g["origins"] and g["edges"] and g["fx"]["UAH"] > 0
for e in g["edges"]:
    assert e["from"] != e["to"], e
    assert e["hours"] > 0 and e["price"] >= 0, e
    assert e["cur"] in g["fx"], e["cur"]
    assert e["link"].startswith("http"), e
# every origin reaches every Randstad city on the curated graph alone
for o in g["origins"]:
    for d in g["destination_sets"]["randstad"]:
        assert find_paths(g["edges"], o, {d}, max_legs=6), f"{o} cannot reach {d}"
# every flight origin airport is reachable from Kyiv by ground, every arrival airport reaches Amsterdam
for ap in g["flights"]["origins"]:
    assert find_paths(g["edges"], "Kyiv", {ap}, max_legs=6), ap
for ap in g["flights"]["arrivals"]:
    assert find_paths(g["edges"], ap, {"Amsterdam"}, max_legs=3), ap
# with a fake flight edge a plane route shows up
edges2 = list(g["edges"]) + [{"from": "KRK", "to": "EIN", "mode": "flight", "operator": "t", "hours": 2.5,
                              "price": 40, "cur": "EUR", "_eur": 40, "link": "https://x", "est": False}]
paths = find_paths(edges2, "Kyiv", {"Eindhoven"}, max_legs=6)
assert any(r["legs"][-1]["mode"] != "flight" and any(l["mode"] == "flight" for l in r["legs"]) for r in paths)
print("ok:", len(g["edges"]), "edges;", len(rs), "toy routes;", len(paths), "Kyiv->Eindhoven paths with a flight")
